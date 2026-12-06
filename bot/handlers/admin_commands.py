"""
Privileged admin commands:
/message, /all, /users, /stats, /ban, /unban, /setwelcome, /maintenance.
"""

from __future__ import annotations

import html
import logging
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ContextTypes

from bot import config
from bot.database import crud
from bot.handlers.decorators import admin_only, is_admin
from bot.services.broadcast import request_broadcast_cancel, spawn_broadcast_task
from bot.services.membership import is_valid_member_status, set_membership_cache_entry
from bot.services.monitoring import monitor
from bot.utils.logging_group import log_event

logger = logging.getLogger(__name__)


def _parse_int_arg(raw: str) -> int | None:
    try:
        return int(raw.strip())
    except (ValueError, AttributeError):
        return None


@admin_only
async def message_user_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/message USER_ID TEXT"""
    message = update.message
    admin = update.effective_user
    if message is None or admin is None:
        return

    parts = message.text.split(None, 2) if message.text else []
    if len(parts) < 3:
        await message.reply_text("Usage: /message <user_id> <message>")
        return

    target_id = _parse_int_arg(parts[1])
    if target_id is None:
        await message.reply_text("⚠️ Invalid user ID.")
        return

    text = parts[2].strip()
    if not text:
        await message.reply_text("⚠️ Message text cannot be empty.")
        return

    try:
        await context.bot.send_message(chat_id=target_id, text=text)
        await message.reply_text("✅ Message sent.")
        try:
            await crud.log_message(
                sender_id=admin.id,
                receiver_id=target_id,
                content_type="text",
                content_reference=text[:160],
                telegram_message_id=message.message_id,
            )
        except Exception:
            logger.debug("Non-fatal error logging direct message", exc_info=True)
    except Forbidden:
        await message.reply_text("❌ Failed to send: user blocked the bot or never started it.")
    except TelegramError as exc:
        await message.reply_text(f"❌ Failed to send message: {config.sanitize_secrets(str(exc))}")


@admin_only
async def broadcast_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/all TEXT — creates a persistent pending broadcast with Confirm/Cancel preview."""
    admin = update.effective_user
    message = update.message
    if admin is None or message is None:
        return

    text = message.text.split(None, 1)[1].strip() if message.text and len(message.text.split(None, 1)) > 1 else None
    source_message = message.reply_to_message

    if not text and source_message is None:
        await message.reply_text(
            "Usage: /all <message>\n(or reply to a photo/video/voice/audio/document with /all)"
        )
        return

    user_ids = await crud.get_all_active_user_ids()
    if not user_ids:
        await message.reply_text("⚠️ There are no active (non-banned) users to broadcast to.")
        return

    broadcast = await crud.create_pending_broadcast(
        admin_id=admin.id,
        user_ids=user_ids,
        message_text=text,
        source_chat_id=source_message.chat_id if source_message else None,
        source_message_id=source_message.message_id if source_message else None,
    )

    preview = html.escape(text) if text else "[Media message attached above]"
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Confirm", callback_data=f"broadcast_confirm:{broadcast.id}"),
                InlineKeyboardButton("❌ Cancel", callback_data=f"broadcast_cancel:{broadcast.id}"),
            ]
        ]
    )
    await message.reply_text(
        f"📢 <b>Broadcast #{broadcast.id} Preview</b>\n\n"
        f"Recipients: {broadcast.total_users} users\n\n"
        f"Message:\n{preview}",
        reply_markup=keyboard,
        parse_mode=ParseMode.HTML,
    )


def _extract_broadcast_id(data: str | None) -> int | None:
    if not data or ":" not in data:
        return None
    return _parse_int_arg(data.split(":", 1)[1])


@admin_only
async def broadcast_confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    admin = update.effective_user
    if query is None or admin is None:
        return

    broadcast_id = _extract_broadcast_id(query.data)
    if broadcast_id is None:
        await query.answer("⚠️ Invalid broadcast reference.", show_alert=True)
        return

    broadcast = await crud.start_broadcast_job(broadcast_id)
    if broadcast is None:
        await query.answer("⚠️ Broadcast not found or already started/cancelled.", show_alert=True)
        try:
            await query.edit_message_text("⚠️ Broadcast is no longer pending.")
        except TelegramError:
            pass
        return

    await query.answer("📤 Broadcast started!")
    abort_keyboard = InlineKeyboardMarkup(
        [[InlineKeyboardButton("🛑 Cancel Broadcast", callback_data=f"broadcast_abort:{broadcast.id}")]]
    )
    await query.edit_message_text(
        f"📤 Sending broadcast #{broadcast.id} to {broadcast.total_users} user(s) in the background...",
        reply_markup=abort_keyboard,
    )
    spawn_broadcast_task(context.bot, broadcast.id)


@admin_only
async def broadcast_cancel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return

    broadcast_id = _extract_broadcast_id(query.data)
    if broadcast_id is None:
        await query.answer("⚠️ Invalid broadcast reference.", show_alert=True)
        return

    ok = await crud.cancel_broadcast(broadcast_id)
    await query.answer("❌ Broadcast cancelled." if ok else "⚠️ Already finished or cancelled.")
    try:
        await query.edit_message_text(f"❌ Broadcast #{broadcast_id} cancelled.")
    except TelegramError:
        pass


@admin_only
async def broadcast_abort_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return

    broadcast_id = _extract_broadcast_id(query.data)
    if broadcast_id is None:
        await query.answer("⚠️ Invalid broadcast reference.", show_alert=True)
        return

    request_broadcast_cancel(broadcast_id)
    ok = await crud.cancel_broadcast(broadcast_id)
    await query.answer("🛑 Stopping broadcast..." if ok else "⚠️ Broadcast already completed.")
    try:
        await query.edit_message_text(
            f"🛑 Cancellation requested for broadcast #{broadcast_id}. Remaining deliveries stopped."
        )
    except TelegramError:
        pass


@admin_only
async def users_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/users — quick headcount."""
    if update.message is None:
        return
    stats = await crud.get_stats()
    await update.message.reply_text(f"👥 Total registered users: {stats['total_users']}")


@admin_only
async def stats_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/stats — bot analytics."""
    if update.message is None:
        return
    stats = await crud.get_stats()
    text = (
        "📊 <b>Bot Analytics</b>\n\n"
        f"👥 Total Users: {stats['total_users']}\n"
        f"🟢 Active Today: {stats['active_today']}\n"
        f"📅 Active This Week: {stats['active_week']}\n"
        f"🚫 Banned Users: {stats['banned_users']}\n"
        f"💬 Total Messages: {stats['total_messages']}\n"
        f"📢 Total Broadcasts: {stats['total_broadcasts']}"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


@admin_only
async def ban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/ban USER_ID"""
    message = update.message
    if message is None:
        return
    if not context.args:
        await message.reply_text("Usage: /ban <user_id>")
        return
    target_id = _parse_int_arg(context.args[0])
    if target_id is None:
        await message.reply_text("⚠️ Invalid user ID.")
        return
    if is_admin(target_id):
        await message.reply_text("⚠️ Administrators cannot be banned.")
        return

    ok = await crud.ban_user(target_id)
    if ok:
        await message.reply_text(f"🚫 User {target_id} has been banned.")
        await log_event(context.bot, f"🚫 <b>User Banned</b>\n\nUser ID: <code>{target_id}</code>")
    else:
        await message.reply_text("⚠️ User not found.")


@admin_only
async def unban_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/unban USER_ID"""
    message = update.message
    if message is None:
        return
    if not context.args:
        await message.reply_text("Usage: /unban <user_id>")
        return
    target_id = _parse_int_arg(context.args[0])
    if target_id is None:
        await message.reply_text("⚠️ Invalid user ID.")
        return

    ok = await crud.unban_user(target_id)
    if ok:
        await message.reply_text(f"✅ User {target_id} has been unbanned.")
        await log_event(context.bot, f"✅ <b>User Unbanned</b>\n\nUser ID: <code>{target_id}</code>")
    else:
        await message.reply_text("⚠️ User not found.")


@admin_only
async def set_welcome_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/setwelcome <new welcome message>"""
    message = update.message
    if message is None:
        return
    parts = message.text.split(None, 1) if message.text else []
    if len(parts) < 2 or not parts[1].strip():
        await message.reply_text("Usage: /setwelcome <new welcome message>")
        return
    new_message = parts[1].strip()
    if len(new_message) > 4000:
        await message.reply_text("⚠️ Welcome message must be 4000 characters or fewer.")
        return
    await crud.set_welcome_message(new_message)
    await message.reply_text("✅ Welcome message updated.")


@admin_only
async def maintenance_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/maintenance [on|off] [optional custom message]"""
    message = update.message
    admin = update.effective_user
    if message is None or admin is None:
        return

    args = context.args or []
    if not args or args[0].lower() == "status":
        enabled, current_msg = await crud.get_maintenance_status()
        state_str = "ON 🛠️" if enabled else "OFF ✅"
        await message.reply_text(
            f"<b>Maintenance Mode:</b> {state_str}\n\n"
            f"Usage:\n"
            f"<code>/maintenance on [optional message]</code>\n"
            f"<code>/maintenance off</code>\n\n"
            f"Current notice:\n{current_msg}",
            parse_mode=ParseMode.HTML,
        )
        return

    action = args[0].lower()
    if action in ("on", "enable", "true", "1"):
        parts = message.text.split(None, 2) if message.text else []
        custom_msg = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None
        await crud.set_maintenance_mode(True, message=custom_msg)
        await message.reply_text("🛠️ Maintenance mode is now <b>ON</b>. Regular users will see the maintenance notice.", parse_mode=ParseMode.HTML)
        await monitor.notify_info(
            "MAINTENANCE MODE ENABLED",
            component="Administration",
            details=f"Maintenance mode enabled by admin {admin.id}.",
            action="Regular user interactions are paused; admin commands remain active.",
        )
    elif action in ("off", "disable", "false", "0"):
        await crud.set_maintenance_mode(False)
        await message.reply_text("✅ Maintenance mode is now <b>OFF</b>. Normal user access resumed.", parse_mode=ParseMode.HTML)
        await monitor.notify_info(
            "MAINTENANCE MODE DISABLED",
            component="Administration",
            details=f"Maintenance mode disabled by admin {admin.id}.",
            action="Normal user access resumed.",
        )
    else:
        await message.reply_text("Usage: /maintenance [on|off|status] [optional message]")


@admin_only
async def join_request_decision_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle admin ✅ Approve / ❌ Dismiss inline buttons for pending join requests."""
    query = update.callback_query
    if query is None or not query.data:
        return

    parts = query.data.split(":", 2)
    if len(parts) != 3:
        await query.answer("⚠️ Invalid join request action.", show_alert=True)
        return

    action_raw, chat_key, target_uid_raw = parts
    target_user_id = _parse_int_arg(target_uid_raw)
    if target_user_id is None:
        await query.answer("⚠️ Invalid user ID.", show_alert=True)
        return

    chat_id_arg: int | str = int(chat_key) if chat_key.lstrip("-").isdigit() else chat_key
    chat_title = chat_key
    for item in config.FORCE_JOIN_CHATS:
        if crud.normalize_chat_id(item["chat_id"]) == chat_key:
            chat_title = str(item.get("title", chat_key))
            break

    now_dt = datetime.now(timezone.utc)
    safe_title = html.escape(chat_title)

    if action_raw == "jr_approve":
        try:
            await context.bot.approve_chat_join_request(chat_id=chat_id_arg, user_id=target_user_id)
            await crud.upsert_user_membership(
                user_id=target_user_id,
                chat_id=chat_key,
                status="member",
                is_member=True,
                verified_at=now_dt,
                changed=True,
            )
            set_membership_cache_entry(target_user_id, chat_key, True, "member")
            await query.answer("✅ Approved!")
            await query.edit_message_text(
                f"✅ <b>Approved</b> user <code>{target_user_id}</code> for <b>{safe_title}</b>.",
                parse_mode=ParseMode.HTML,
            )
        except BadRequest as exc:
            # Request may have already been approved/cancelled/handled — reconcile from Telegram
            status_str = "left"
            is_member = False
            try:
                member = await context.bot.get_chat_member(chat_id=chat_id_arg, user_id=target_user_id)
                is_member, status_str = is_valid_member_status(member)
            except TelegramError:
                pass
            await crud.upsert_user_membership(
                user_id=target_user_id,
                chat_id=chat_key,
                status=status_str,
                is_member=is_member,
                verified_at=now_dt,
                changed=True,
            )
            set_membership_cache_entry(target_user_id, chat_key, is_member, status_str)
            await query.answer("ℹ️ Request already handled or cancelled.", show_alert=True)
            await query.edit_message_text(
                f"ℹ️ Request for <code>{target_user_id}</code> in <b>{safe_title}</b> was already handled/cancelled "
                f"(current status: <code>{html.escape(status_str)}</code>).",
                parse_mode=ParseMode.HTML,
            )
        except TelegramError as exc:
            await query.answer(f"❌ Error: {str(exc)[:180]}", show_alert=True)
        return

    if action_raw == "jr_dismiss":
        note = ""
        try:
            await context.bot.decline_chat_join_request(chat_id=chat_id_arg, user_id=target_user_id)
        except BadRequest as exc:
            note = f" ({html.escape(str(exc))})"
        except TelegramError as exc:
            await query.answer(f"❌ Error: {str(exc)[:180]}", show_alert=True)
            return

        await crud.upsert_user_membership(
            user_id=target_user_id,
            chat_id=chat_key,
            status="left",
            is_member=False,
            verified_at=now_dt,
            changed=True,
        )
        set_membership_cache_entry(target_user_id, chat_key, False, "left")
        await query.answer("❌ Dismissed!")
        await query.edit_message_text(
            f"❌ <b>Dismissed</b> user <code>{target_user_id}</code>'s request for <b>{safe_title}</b>."
            f" Bot access revoked.{note}",
            parse_mode=ParseMode.HTML,
        )
