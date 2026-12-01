# Reliability & Render Free Tier Notes

## What was fixed

- **Render health checks are configured.** `render.yaml` now sets
  `healthCheckPath: /health` and `maxShutdownDelaySeconds: 30`.
- **Keep-alive is configurable.** `ENABLE_SELF_PING`, `SELF_PING_INITIAL_DELAY`,
  and `SELF_PING_INTERVAL` replace the hardcoded four-minute loop. The target is
  always `/health`; `RENDER_EXTERNAL_URL` is used automatically when `PING_URL`
  is not set.
- **`/health` reflects real state.** It reports database and MTProto status.
  Only a database failure returns `503`; MTProto outages return `200` with
  `"status": "degraded"` so a Telegram outage cannot trigger a restart loop.
  DB and MTProto probes are bounded by short timeouts so the response fits
  inside Render's health-check deadline.
- **Graceful shutdown.** `SIGTERM`/`SIGINT` stop polling with
  `dp.stop_polling()` (bounded), cancel the polling task as a fallback, then
  close HTTP/bot/server resources.
- **Owner `/restart` no longer uses `os.execv`.** It writes a restart note and
  exits; Render restarts the process and the note appears in the startup
  notification.

## Verified locally

- Full suite: `6 passed`.
- Simulations: `/health` returns `200` when only MTProto is unavailable,
  `503` when the database fails, and responds in ~2 s when the MTProto probe
  hangs. Restart notes are consumed exactly once and removed.

## Render free tier limits (December 2026)

Source: <https://render.com/docs/free>

- Free web services **spin down after 15 minutes without inbound traffic** and
  take about **one minute to spin back up**.
- Each workspace gets **750 free instance hours per calendar month**, shared by
  **all** free web services. An always-on service consumes roughly 720–744
  hours per month.
- If the workspace exhausts 750 hours, Render **suspends every free web service
  in the workspace until the next month**.
- Free instances have **512 MB RAM**, a fractional CPU, **no persistent disk**,
  and **may be restarted at any time**.
- **The filesystem is ephemeral.** `stream.db` (SQLite) and
  `restart_reason.txt` are lost on every spin-down, restart, or redeploy. Links
  stored in SQLite will not survive an instance restart.

## Why the bot can still appear offline

1. **Instance-hour exhaustion.** Keeping both Kayi bots awake 24/7 needs roughly
   twice the workspace allowance, so Render suspends all free services until
   the monthly reset. This is the most likely cause of repeated multi-day
   outages.
2. **Blueprint not synced.** If `render.yaml` changes were never applied, the
   service may still lack a health check or the keep-alive variables.
3. **Cold start.** Any request after a spin-down waits about a minute.
4. **Ephemeral data.** After a restart, the link database is empty even though
   the bot is online.

## Owner deployment checklist

1. In the Render dashboard, confirm the service is Blueprint-managed and run a
   **Blueprint sync** (or add the values manually under Environment).
2. Verify: `healthCheckPath=/health`, `ENABLE_SELF_PING=true`,
   `SELF_PING_INITIAL_DELAY=60`, `SELF_PING_INTERVAL=240`. `PING_URL` is
   optional; `RENDER_EXTERNAL_URL` is used automatically.
3. Deploy the latest commit and open `/health`; expect `200` with
   `"database_ok": true`.
4. Check **Billing → Included usage** for remaining free instance hours.
5. Do not keep both free services awake unless the workspace has enough hours.

## Realistic free alternatives (no migration without owner approval)

- Keep only the more important bot always awake and accept cold starts on the
  other.
- Use an external monitor/pinger sparingly; the service still consumes instance
  hours while awake.
- An always-free VM (for example Oracle Cloud Always Free) or an existing
  home/office server can host the bots continuously and provide durable storage,
  at the cost of maintenance.
- Render Starter ($7/month per service) removes spin-down and enables a
  persistent disk; this requires owner approval and is intentionally not
  enabled here.
