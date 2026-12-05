# Upgrade Guide

This project is structured so the features listed below can be added
without rewriting existing modules. General pattern: add a model (if
needed) → generate an Alembic migration → add `crud.py` functions → add a
handler module → register it in `bot/main.py`.

## Adding a new table

1. Add the model class to `bot/database/models.py`.
2. Generate a migration:
   ```bash
   alembic revision --autogenerate -m "add my_table"
   ```
3. **Review the generated file** in `alembic/versions/` — autogenerate is
   a starting point, not a guarantee (it won't detect every change,
   e.g. some constraint renames).
4. Apply it: `alembic upgrade head`.
5. Add corresponding functions to `bot/database/crud.py` — keep all
   queries there rather than in handlers.

## Planned extension points

**Scheduled broadcasts** — add a `scheduled_broadcasts` table
(payload, `send_at`, status) and a periodic job using
`telegram.ext.JobQueue` (already available on the `Application` object;
just call `app.job_queue.run_repeating(...)` in `main.py`) that polls for
due broadcasts and reuses the existing `broadcast_confirm_callback`
sending logic.

**Ticket system** — add a `tickets` table (status: open/closed,
linked to a `messages.id`); extend `admin_reply.py` so a reply can also
close a ticket via an inline button.

**Referral system** — add `referred_by` to `users`, parse a referral
code from `/start <payload>` (python-telegram-bot exposes this via
`context.args` on the `/start` deep-link payload).

**Premium memberships** — add `is_premium` + `premium_until` to `users`;
gate specific handlers with a new `@premium_only` decorator alongside
the existing `@admin_only` in `decorators.py`.

**Multi-language support** — externalize the hardcoded strings (currently
inline in handler files) into a `bot/i18n/` module keyed by locale; store
a `language_code` column on `users`, defaulting from
`update.effective_user.language_code` at registration.

**Web admin dashboard** — the async SQLAlchemy session factory in
`database/session.py` can be reused as-is by a separate FastAPI service
reading from the same Supabase database; no changes needed to the bot
itself.

**User verification levels** — add a `verification_level` int column to
`users`; gate sensitive commands/content behind a minimum level the same
way `@admin_only` works now.

**Advanced analytics / announcement categories** — both are additive:
new tables + new `/stats`-style read-only query functions, no changes to
existing tables required.

## Dependency upgrades

- Pin ranges in `requirements.txt` are deliberately loose
  (`>=X,<X+1`) to pick up patch/minor fixes automatically. Before bumping
  a major version (e.g. python-telegram-bot v22 → v23), read that
  library's changelog for breaking changes first — PTB in particular has
  changed `Updater`/`Application` APIs across majors before.
- After any dependency bump: re-run `python -m py_compile` over
  `bot/` and do a manual smoke test (`/start`, `/admin`, `/all`, `/stats`)
  against a test bot/group before deploying to production.
