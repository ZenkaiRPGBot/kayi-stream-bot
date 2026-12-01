# Intelligent restart notifications

Kayi Arena-style branded HTML restart card. Typography: bold-serif uppercase +
small-caps, `<blockquote><b>WHAT'S NEW</b>`, section separator
`──────── ✦ ────────`, `◆` bullets, `🟢 Operational` / `🟡 Degraded`,
`⚙️ <code>commit</code> · <i>IST timestamp</i>`. Brand adapted: `Kayi File to Link`.

Recipients: `OWNER_ID` + `LOG_CHANNEL_ID`. Per-process `_attempted` dedup +
persisted `last_announced_build`/`last_announced_release_id`. Operational only
after `APP_INITIALIZED`, restore, deploy-handoff, mutation setup, `/health`
readiness; failed delivery retries and does not mark announced. No new updates:
`◆ No new updates in this restart.`. Versioned `data/release_notes.json`;
skipped releases aggregated; no runtime AI or GitHub API. `restart_reason.txt`
is best-effort manual note, removed only after delivery.

Persistence: `RESTART_STATE_PATH`; local JSON + `stream.db.restart_state`;
`stream.db` is snapshotted to Telegram; restart processed updates in
`processed_restart_updates`. Duplicate `/restart` same `chat_id:message_id`
ignored durably. `_stop_polling`, drain, final snapshot preserved.

See `restart_notify.py`, `BACKUP.md`, `RELIABILITY.md`, `KEEPALIVE.md`.
