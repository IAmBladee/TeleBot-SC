# Troubleshooting Guide

### Bot doesn't respond to `/start` at all
- In **webhook mode** (`BOT_MODE=webhook`), verify `WEBHOOK_URL` starts with `https://`, `WEBHOOK_SECRET_TOKEN` matches, and check `https://api.telegram.org/bot<TOKEN>/getWebhookInfo` for `last_error_message`.
- In **polling mode** (`BOT_MODE=polling`), check for `"Conflict: terminated by other getUpdates request"` — only one instance may poll at a time, and never run polling + webhook simultaneously.

### Force-join always prompts to join even though the user joined
- The bot must be an **Administrator** in every chat listed in `FORCE_JOIN_CHATS_JSON` so both `getChatMember` and `chat_member` updates work.
- Verify numeric chat IDs start with `-100` for private channels/supergroups.
- If a user is `restricted` with `is_member=false`, Telegram considers them not currently a member of the chat.

### Users lost access after leaving a channel
- This is intentional: `chat_member` updates and periodic `getChatMember` rechecks revoke access automatically when a user leaves or is kicked from any required chat, showing only the missing channel's Join button.

### Temporary Telegram API error message shown during verification
- If Telegram's API times out (`TimedOut` / `NetworkError`), the bot fails closed safely without marking the user as `left` in PostgreSQL, logs a `WARNING`, and asks the user to retry shortly.

### Database connection errors / `CRITICAL: DATABASE CONNECTION FAILED`
- Confirm `DATABASE_URL` uses `postgresql+asyncpg://`.
- Check the Supabase dashboard to confirm the free-tier project hasn't paused due to 7 days of inactivity.
- The bot retries transient DB errors with exponential backoff and sends a `RECOVERED` notification automatically when connectivity returns.

### `alembic upgrade head` fails or tables already exist
- Run `alembic current` and `alembic history`.
- If you previously created the initial `0001` schema manually without Alembic, run `alembic stamp 0001` then `alembic upgrade head`.

### Admin replies aren't reaching the user
- Support mappings are persisted in the `support_mappings` table (both the header message and copied message are mapped).
- If delivery fails with `Forbidden`, the user blocked the bot or deleted their Telegram account.
- As a manual fallback, use `/message <user_id> <text>`.

### Broadcast paused or incomplete after a restart
- Active broadcasts persist per-recipient status in `broadcast_deliveries`. When the service restarts, `resume_pending_broadcasts()` automatically resumes only `pending` recipients without resending to `sent` users.
