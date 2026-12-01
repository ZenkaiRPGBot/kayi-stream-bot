# Reliability & Render Free Tier Notes

## Current findings (evidence-based)

PDF Bot and File to Link Bot run in **separate Render workspaces/accounts**. Each
workspace has its **own** 750 free instance-hour allowance, so one bot cannot
consume the other's hours. The earlier "shared 750-hour pool" explanation was
incorrect and has been removed.

Live probe of this service returned `200` with the expected deployed commit and
a multi-hour uptime, so it was healthy at the time of the check. An audit
snapshot earlier showed a short uptime, which indicates a recent restart.

A self-ping can only run **while the process is already awake**. Once Render
spins the service down, the in-process loop is gone and cannot wake it. In-app
self-ping therefore reduces idle spin-downs but is not a guarantee.

**Confirmed root cause for data loss:** Render's free filesystem is ephemeral,
so `stream.db` is lost on every spin-down, restart, or redeploy.
**Unconfirmed:** whether the service is Blueprint-managed and auto-deploying;
the dashboard and deploy logs are not accessible from here.

## What was fixed

- **External keep-alive workflow template.** `deploy/keepalive.yml` pings
  `/health` every 5 minutes from GitHub Actions. It is committed as a template
  because GitHub only accepts workflow files pushed by a token with the
  `workflow` scope; copy it to `.github/workflows/keepalive.yml` (or recreate
  the schedule in the Actions UI). Unlike the in-process loop it also runs while
  the service is asleep, so it can wake it. It retries three times with a 100 s
  timeout to cover Render's ~1 minute cold start.
- **Self-ping is now supervised.** A supervisor restarts the loop if it crashes
  and records the restart, attempt/success/failure counts and last error in
  `/health`.
- **`/health` exposes diagnostics:** deployed `commit`, uptime, MTProto and
  database state, process RSS, self-ping state, and the last restore/backup
  outcome (`persistence.restore_status`, `restore_message_id`,
  `last_backup_at`, `last_backup_ok`).
- **`/health` gates deployment, then stays alive.** It returns `503` until the
  database has been restored/initialized, so Render does not promote a
  replacement that cannot serve links. After initialization it is
  liveness-only and returns `200` even if a dependency is degraded, so a
  Telegram outage cannot trigger a restart loop. **`/ready`** reports readiness
  and returns `503` when the database is unusable.
- **Durable database snapshots.** `persistence.py` writes a consistent SQLite
  snapshot (`sqlite3.Connection.backup`) and pins it as a document in the
  private log channel. On startup, if no usable local database exists, the
  pinned snapshot is validated (`PRAGMA integrity_check`) and restored. An
  initialized database with zero rows still counts as usable and is still
  backed up, so deleting the last file survives a restart. Snapshots are taken
  only when the database changed, at most every `DB_BACKUP_INTERVAL_SECONDS`,
  plus a best-effort snapshot on shutdown.
- **Restore failures stop startup.** A transient `get_chat`/`download` failure is
  retried; if it still fails the bot exits rather than writing a fresh database
  that could overwrite the only recovery snapshot. A fresh database is used only
  when no pinned message exists (or when `DB_ALLOW_FRESH_START=true` and the
  pinned message is not a snapshot). Because Telegram returns only the most
  recently pinned message, a dedicated backup chat with exclusive pin ownership
  is recommended.
- **Deploy handoff is coordinated through the pinned snapshot.** `/health`
  returns `503` until the replacement has restored and initialized its database.
  Deployment health is separate from the mutation gate: new HTTP database
  mutations are rejected and in-flight ones drained while reconciling. Render
  then switches traffic and sends `SIGTERM` to the old instance (~60 s later).
  Before polling starts, the replacement waits `DB_HANDOFF_SECONDS` (default
  130 s), checks whether the old instance pinned a newer final snapshot, and
  adopts it if so. Polling (and therefore all database writes) starts only
  afterwards, so the handoff snapshot is never overwritten by new writes.
  Runs whenever durable backup is configured, including when nothing was
  restored yet. If reconciliation still fails after 3 attempts, startup stops
  **without publishing a backup**, so an earlier snapshot cannot be re-pinned
  over a newer one. Run `/backup` before a planned deploy as an extra
  guaranteed recovery point. Set `DB_HANDOFF_SECONDS=0` to skip the wait
  (faster cold start, larger deploy gap). A persistent disk (paid plan) removes
  the limitation entirely.
- **Shutdown snapshots are ordered after polling stops.** Polling runs with
  sequential handler execution (`handle_as_tasks=False`), which also keeps
  database writes serialized. `stop_polling()` cancels the in-flight handler;
  because its update was not confirmed, Telegram redelivers it after restart.
  The snapshot is taken only after polling has stopped. Trade-off: a slow
  handler delays other users while running.
- **Snapshot size is bounded.** Telegram's cloud Bot API downloads files up to
  20 MB, so larger snapshots are refused instead of being reported as
  successful backups that could never be restored. If `stream.db` approaches
  that size, reduce `LINK_EXPIRY_HOURS` or prune expired rows.
- **Graceful shutdown.** `SIGTERM`/`SIGINT` stop polling (bounded), cancel the
  backup loop, block new HTTP database mutations and drain in-flight ones, stop
  accepting HTTP requests, snapshot, then close the HTTP/bot sessions. Nothing
  can mutate `stream.db` once the snapshot starts.
- **Owner `/restart` uses the graceful path.** It writes a restart note and
  schedules shutdown a few seconds later so the polling loop can confirm the
  command to Telegram first (otherwise the update is redelivered and restarts
  the bot again). The final database snapshot then runs. The note is best
  effort: if Render wipes the instance disk on the restart, the startup
  notification reports the restart without the reason.

## Verified locally

- Full suite: `16 passed` (`python test_file_bot.py`).
- Simulations: `/health` returns `200` when only MTProto is unavailable,
  `503` when the database fails, and responds in ~2 s when the MTProto probe
  hangs. Restart notes are consumed exactly once and removed. Snapshot
  creation and validation were exercised against a temporary SQLite file.

## Render free tier limits (December 2026)

Source: <https://render.com/docs/free>

- Free web services **spin down after 15 minutes without inbound traffic** and
  take about **one minute to spin back up**.
- Each **workspace** gets **750 free instance hours per calendar month**. The
  allowance is per workspace; the two bots are in different workspaces, so they
  do not share it.
- An always-on service consumes roughly 720–744 hours per month, so a single
  service plus deploys/restarts can approach its own workspace's cap.
- Free instances have **512 MB RAM**, a fractional CPU, **no persistent disk**,
  and **may be restarted at any time**.
- **The filesystem is ephemeral.** `stream.db`, `media_cache/`, and
  `restart_reason.txt` may be lost on any spin-down, restart, or redeploy. The
  Telegram snapshot restores links; cached media is regenerated on demand. The
  `/restart` note is therefore best effort.

## Why the bot can still appear offline or lose data

1. **Self-ping cannot wake a sleeping service.** Any gap in external traffic
   longer than 15 minutes causes a spin-down. The `deploy/keepalive.yml`
   template is a best-effort mitigation once published: GitHub can delay or
   drop scheduled runs, so a long enough gap can still allow a spin-down.
2. **Blueprint not synced / manual service.** If the service is manual, pushing
   to GitHub does not update it. Deploy from the dashboard or re-sync the
   Blueprint.
3. **Deployed commit drift.** Compare the `commit` field in `/health` with
   `git rev-parse --short HEAD`.
4. **Cold start.** Any request after a spin-down waits about a minute; the
   workflow retries to absorb this.
5. **Ephemeral data before the first snapshot.** A crash before the initial
   backup interval elapses can lose links created since the last snapshot.
   Lowering `DB_BACKUP_INTERVAL_SECONDS` narrows that window at the cost of
   more Telegram uploads.
6. **Unrelated pins in the backup chat.** Telegram exposes only the latest
   pinned message. If an operator pins something else, startup refuses to
   initialize a fresh database (by design). Unpin the newer unrelated messages
   so the snapshot is the most recent pin, then restart, or set
   `DB_ALLOW_FRESH_START=true`. Use a dedicated backup chat.
7. **Deploy handoff can still miss the last snapshot.** If the old instance's
   final snapshot is not pinned within `DB_HANDOFF_SECONDS` *and* the
   replacement cannot reconcile after 3 attempts, startup stops without
   publishing a backup (so no newer snapshot is overwritten); redeploy or
   recover from the last pinned snapshot. Run `/backup` before a planned deploy
   for a guaranteed pre-deploy point.

## Owner deployment checklist

1. In the Render dashboard, confirm the service is Blueprint-managed and run a
   **Blueprint sync** (or add the values manually under Environment).
2. Verify: `healthCheckPath=/health`, `ENABLE_SELF_PING=true`,
   `SELF_PING_INITIAL_DELAY=60`, `SELF_PING_INTERVAL=240`. `PING_URL` is
   optional; `RENDER_EXTERNAL_URL` is used automatically.
3. Verify backup settings: `DB_BACKUP_ENABLED=true` and, if the log channel is
   not the desired location, `DB_BACKUP_CHAT_ID=<private chat id>`. The bot must
   be an administrator allowed to send documents and pin messages.
4. Deploy the latest commit and open `/health`; expect `200` with
   `"database_ok": true`, a current `commit`, and `self_ping.task_alive: true`.
5. Send a test file, wait for one backup interval, then check that the pinned
   message **KayiStream database backup** exists in the backup chat.
6. Publish the keep-alive workflow: copy `deploy/keepalive.yml` to
   `.github/workflows/keepalive.yml` using a token/account with the GitHub
   `workflow` scope (or recreate the schedule in the Actions UI), then confirm
   **Keep Render service awake** is succeeding. Scheduled workflows are disabled
   automatically after 60 days without repository activity.
7. Run `/backup` in the bot before a planned deploy so the pinned snapshot is
   current; verify the admin command is available.
8. Check **Billing → Included usage** for the workspace's remaining hours.

## Realistic free alternatives (no migration without owner approval)

- Keep the GitHub Actions keep-alive running. Requests have no separate
  instance-hour charge, but keeping an otherwise idle service awake does
  increase usage toward continuous operation (~720–744 h/month) because Render
  counts running time and excludes spun-down time. Stay within the workspace's
  own 750 h allowance.
- An always-free VM (for example Oracle Cloud Always Free) or an existing
  home/office server can host the bot continuously and provide durable storage,
  at the cost of maintenance.
- Render Starter ($7/month per service) removes spin-down and enables a
  persistent disk; this requires owner approval and is intentionally not
  enabled here.
