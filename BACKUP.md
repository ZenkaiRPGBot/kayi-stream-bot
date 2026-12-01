# Kayi File to Link — database backup investigation

## What file is uploaded, and what is in it?

The owner sees a database-like file because this is intentional durable
persistence, not a random temporary. **Nothing needs to be disabled.**

- **Filename:** `kayi_stream_backup.db`
- **Caption:** `KayiStream database backup` (`BACKUP_MARKER`)
- **Format:** a consistent SQLite snapshot produced with
  `sqlite3.Connection.backup(...)`, copied to a temp file `kayi-stream-backup-*.db`.
  Temporary snapshot/verification files are deleted.
- **Contents:** a copy of `stream.db` after `init_db()`. Current schema includes:
  - `files`: `id`, `display_id`, `token`, `user_id`, `file_id`, `file_unique_id`,
    `file_name`, `file_size`, `mime_type`, `created_at`, `expires_at`,
    `download_count`
  - `user_activity`: `user_id`, `uploaded_at`
  - `restart_state`, `processed_restart_updates` (Kayi restart persistence)
  - indexes `idx_files_unique_id`, `idx_files_display_id`, `idx_files_user`
- **No ordinary-user exposure:** snapshots are sent only to `DB_BACKUP_CHAT_ID`
  (falls back to `LOG_CHANNEL_ID` for backwards compatibility). `disable_notification`
  is used. `_backup_chat_is_safe()` refuses public groups/channels and public
  usernames when `DB_BACKUP_REQUIRE_PRIVATE=true` (default). **Set a dedicated
  private backup channel/chat.** A token that cannot `send_document`/`pin_chat_message`/
  `delete_message` in that chat will fail safely and keep the previous pinned snapshot.

## Which chat/channel receives it?

`DB_BACKUP_CHAT_ID` (numeric chat id or `@username`; numeric private-channel ids
safest). `DB_BACKUP_ENABLED=true` (default). `DB_BACKUP_REQUIRE_PRIVATE=true`.
The bot must be able to send documents, pin messages, unpin/read pinned messages,
and delete its own backup messages in that chat. Prefer a **dedicated private
channel** with no ordinary members, or a private chat with the owner. Do **not**
use a public log channel for backups.

## Frequency and triggers

- Periodic: `backup_loop()` every `DB_BACKUP_INTERVAL_SECONDS` (default **120 s**),
  and only when `stream.db` mtime changed.
- Owner `/backup`.
- Graceful shutdown: `SIGTERM`/`SIGINT`, owner `/restart`, normal stop — bounded
  20 s final snapshot, after polling stops, HTTP DB mutations are drained, HTTP
  is stopped.
- Deploy handoff: replacement adopts a newer pinned snapshot before polling;
  `DB_HANDOFF_SECONDS` (default 130 s). Run `/backup` before a planned deploy.
- Startup restore does **not** upload; restore then init, then snapshot schedule.

## Why is the latest backup pinned?

`get_chat(...).pinned_message` returns only the most recently pinned message.
The bot pins the new verified snapshot so restarts can find it without scanning
history. `_pinned_backup_id()` reads a pinned `BACKUP_MARKER` document.
`_pinned_snapshot()` restores only `BACKUP_MARKER`. Unrelated newer pins cause
refusal to start fresh unless `DB_ALLOW_FRESH_START=true`. Use a dedicated
backup chat with exclusive pin ownership.

## Why are older backups deleted?

Currently **one-slot retention**: after a new snapshot is uploaded, downloaded
back, verified (`PRAGMA integrity_check`, schema, content match), and **pinned**,
the previous pinned message is deleted. This avoids clutter and stale backups.
Deletion is best-effort; failure leaves an extra old message but never deletes
the recoverable previous snapshot before replacement.

## Unchanged-database deduplication

- `backup_loop` skips when `stream.db` mtime is unchanged.
- `backup_database` computes a SHA-256 fingerprint of the SQLite snapshot and
  skips upload when it equals the last verified upload in this process
  (`_last_uploaded_fingerprint`). A no-change `/backup` after a periodic backup
  does not re-upload; `/backup`+shutdown with no changes does not duplicate.
  **Across a Render restart, the in-memory fingerprint is reset**; restore +
  no-change scheduling limits, but does not fully prove, cross-restart no-op.

## Verify-before-replace

A new backup is sent, downloaded back from Telegram, `_is_valid_database()`
passes, content hash matches, **then** `pin_chat_message`, **then** previous
pinned message is deleted. On send/verify/pin failure, the new unpinned message
is deleted and the **old pinned snapshot is kept**. `LAST_BACKUP_OK` /
`/health` reflect status. `_restore_database` uses `PRAGMA integrity_check`,
checks `files`, atomically `os.replace`, removes `-wal`/`-shm`, `retry=3`.

## Restoration after Render restarts

Render free filesystem is ephemeral. On startup, `restore_with_retries(bot)`:
`get_chat` pinned -> download -> `_is_valid_database` -> `os.replace(stream.db)`
-> `init_db` -> `cleanup_expired_files`. If local initialized `stream.db` already
exists, restore is skipped. `"missing"` fresh start only if no pinned snapshot.
Transient `get_chat`/download errors retry; unrecoverable refuses to start with
fresh DB to avoid overwriting recovery snapshot. `DB_ALLOW_FRESH_START` escape.
`DB_HANDOFF_SECONDS`, `adopt_latest_snapshot`, mutation gating, and final
snapshot preserve deploy handoff safeguards. **`MAX_BACKUP_BYTES = 20 MB`.**

## Are sensitive fields included?

Yes. `token`, `file_id`, `file_unique_id`, `user_id`, `file_name`, `mime_type`,
sizes, timestamps, `download_count`, `user_activity`, restart dedup keys are in
`stream.db`. `user_activity.user_id`. **Not encrypted.** Protect chat membership.

## Encryption and retention review

- **Encryption:** recommended but not implemented. Consider `age`/SQLCipher +
  separate key in `DB_BACKUP_ENCRYPTION_KEY`, encrypt temp before `send_document`,
  decrypt to temp before `_is_valid_database`. Doesn't break architecture if
  local `stream.db` stays unencrypted and key never leaves Render env. Not done
  here to avoid changing restore tests/recoverability.
- **Limited retention:** recommended but currently one-slot. Keeping `N`
  verified snapshots + one pinned latest would improve recovery; restore uses
  latest pinned; old pinned must be unpinned. Not implemented; current code
  deletes only after verified replacement.
- **Minimal schema:** could avoid backing up `user_activity`/restart keys; not
  done to preserve existing architecture.

See `persistence.py`, `database.py`, `render.yaml`, `RELIABILITY.md`.
