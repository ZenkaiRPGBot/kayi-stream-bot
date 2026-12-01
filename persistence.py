"""Durable SQLite snapshots for Render's ephemeral free filesystem.

Render free web services lose all local files on spin-down, restart, or
redeploy. The bot keeps the latest database snapshot pinned in a Telegram
chat (the private log channel by default) and restores it on startup when no
usable local database exists.

This is intentionally opt-out via DB_BACKUP_ENABLED=false and requires no
external database or hosting change.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
import time
from contextlib import closing

from aiogram import Bot
from aiogram.types import FSInputFile

import config
import database as db

BACKUP_MARKER = "KayiStream database backup"

# Telegram's cloud Bot API serves files only up to 20 MB through getFile, so a
# larger upload could never be restored. Refuse those snapshots instead of
# reporting a backup the restore path cannot use.
MAX_BACKUP_BYTES = 20 * 1024 * 1024

_backup_lock = asyncio.Lock()

# Diagnostics surfaced by /health.
LAST_RESTORE_STATUS = "not_attempted"
LAST_RESTORE_MESSAGE_ID: int | None = None
LAST_BACKUP_AT: float | None = None
LAST_BACKUP_OK: bool | None = None


def _snapshot_sync(source: str, destination: str) -> None:
    with closing(sqlite3.connect(source)) as src, closing(
        sqlite3.connect(destination)
    ) as dst:
        src.backup(dst)
        dst.commit()


async def snapshot_database(destination: str) -> None:
    await asyncio.to_thread(_snapshot_sync, db.DB_PATH, destination)


def _is_valid_database(path: str) -> bool:
    try:
        with closing(sqlite3.connect(path)) as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                return False
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            return "files" in tables
    except Exception:
        return False


def database_has_schema(path: str | None = None) -> bool:
    """Return True when the local database exists and is initialized.

    An initialized database with zero rows is valid: the user may have deleted
    every file. It must still be backed up, otherwise a restart would restore
    an old snapshot and resurrect deleted records.
    """
    target = path or db.DB_PATH
    if not os.path.exists(target):
        return False
    return _is_valid_database(target)


def backup_configured() -> bool:
    return bool(
        config.DB_BACKUP_ENABLED
        and config.DB_BACKUP_CHAT_ID
        and config.BOT_TOKEN
    )


async def _pinned_backup_id(bot: Bot) -> int | None:
    try:
        chat = await bot.get_chat(config.DB_BACKUP_CHAT_ID)
        pinned = getattr(chat, "pinned_message", None)
        document = getattr(pinned, "document", None)
        caption = getattr(pinned, "caption", None) or ""
        if document and caption.startswith(BACKUP_MARKER):
            return pinned.message_id
    except Exception:
        pass
    return None


async def backup_database(bot: Bot) -> bool:
    """Upload a consistent snapshot and keep it as the pinned backup.

    Returns False on any failure. The previous snapshot is deleted only after
    the new one is pinned, so a failed pin never destroys the recovery point.
    """
    global LAST_BACKUP_AT, LAST_BACKUP_OK
    if not backup_configured():
        return False
    # The integrity check reads the whole database synchronously; keep it off
    # the event loop so active streams and /health are not paused.
    if not await asyncio.to_thread(database_has_schema):
        return False
    LAST_BACKUP_AT = time.time()
    LAST_BACKUP_OK = False
    async with _backup_lock:
        fd, temp_path = tempfile.mkstemp(prefix="kayi-stream-backup-", suffix=".db")
        os.close(fd)
        os.unlink(temp_path)
        try:
            await snapshot_database(temp_path)
            size = os.path.getsize(temp_path)
            if size > MAX_BACKUP_BYTES:
                print(
                    f"[backup] Snapshot is {size / (1024 * 1024):.1f} MB, above the "
                    f"20 MB restore limit; not uploading"
                )
                return False
            previous_id = await _pinned_backup_id(bot)
            message = await bot.send_document(
                chat_id=config.DB_BACKUP_CHAT_ID,
                document=FSInputFile(temp_path, filename="kayi_stream_backup.db"),
                caption=BACKUP_MARKER,
                disable_notification=True,
            )
            try:
                await bot.pin_chat_message(
                    chat_id=config.DB_BACKUP_CHAT_ID,
                    message_id=message.message_id,
                    disable_notification=True,
                )
            except Exception as exc:
                # The new message is not the pinned recovery point, so keep the
                # old one and let the loop retry later.
                print(f"[backup] Snapshot sent but pin failed; keeping previous: {exc}")
                try:
                    await bot.delete_message(
                        chat_id=config.DB_BACKUP_CHAT_ID,
                        message_id=message.message_id,
                    )
                except Exception:
                    pass
                return False
            if previous_id and previous_id != message.message_id:
                try:
                    await bot.delete_message(
                        chat_id=config.DB_BACKUP_CHAT_ID,
                        message_id=previous_id,
                    )
                except Exception:
                    pass
            print(f"[backup] Database snapshot uploaded (message {message.message_id})")
            LAST_BACKUP_OK = True
            return True
        except Exception as exc:
            print(f"[backup] Database snapshot failed: {exc}")
            return False
        finally:
            try:
                os.remove(temp_path)
            except OSError:
                pass


async def _pinned_snapshot(bot: Bot):
    """Return the pinned backup message, or None when there is no pin."""
    chat = await bot.get_chat(config.DB_BACKUP_CHAT_ID)
    pinned = getattr(chat, "pinned_message", None)
    if pinned is None:
        return None
    document = getattr(pinned, "document", None)
    caption = getattr(pinned, "caption", None) or ""
    if not document or not caption.startswith(BACKUP_MARKER):
        return pinned  # caller distinguishes "unrelated pin" from "no pin"
    return pinned


async def _restore_database(bot: Bot, *, force: bool = False) -> str:
    """Restore the pinned snapshot when no usable local database exists.

    Returns:
        "skipped"  - a local, initialized database already exists (even empty).
        "missing"  - backup is configured but no pinned snapshot was found.
        "restored" - the pinned snapshot was validated and installed.
        "error"    - a transient failure occurred; startup must not accept
                     writes, otherwise a later backup could overwrite the only
                     recovery point with a fresh database.
    """
    global LAST_RESTORE_MESSAGE_ID
    if not backup_configured():
        return "skipped"
    if not force and database_has_schema():
        return "skipped"
    try:
        pinned = await _pinned_snapshot(bot)
        if pinned is None:
            print("[backup] No pinned database snapshot found; starting fresh")
            return "missing"
        document = getattr(pinned, "document", None)
        caption = getattr(pinned, "caption", None) or ""
        if not document or not caption.startswith(BACKUP_MARKER):
            # Telegram only returns the most recently pinned message. An
            # unrelated pin does not prove that no snapshot exists, so treat it
            # as ambiguous rather than silently starting fresh.
            if config.DB_ALLOW_FRESH_START:
                print(
                    "[backup] Pinned message is not a snapshot; "
                    "DB_ALLOW_FRESH_START is set, starting fresh"
                )
                return "missing"
            print(
                "[backup] Pinned message is not a database snapshot; refusing to "
                "start fresh. Unpin newer unrelated messages so the snapshot is "
                "the most recent pin, or set DB_ALLOW_FRESH_START=true."
            )
            return "error"

        fd, temp_path = tempfile.mkstemp(
            prefix="kayi-stream-restore-",
            suffix=".db",
            dir=os.path.dirname(db.DB_PATH),
        )
        os.close(fd)
        try:
            await bot.download(document, destination=temp_path)
            if not _is_valid_database(temp_path):
                print("[backup] Pinned snapshot is not a valid database; ignoring")
                return "error"
            for suffix in ("-wal", "-shm"):
                sidecar = db.DB_PATH + suffix
                try:
                    os.remove(sidecar)
                except OSError:
                    pass
            os.replace(temp_path, db.DB_PATH)
            LAST_RESTORE_MESSAGE_ID = pinned.message_id
            print("[backup] Database restored from Telegram snapshot")
            return "restored"
        finally:
            try:
                os.remove(temp_path)
            except OSError:
                pass
    except Exception as exc:
        print(f"[backup] Database restore failed: {exc}")
        return "error"


async def adopt_latest_snapshot(bot: Bot) -> str:
    """Adopt a newer pinned snapshot published during a deploy handoff.

    Polling has not started yet, so the local database is idle. Returns
    "unchanged" when the pin is still the snapshot we already restored.
    """
    if not backup_configured():
        return "skipped"
    try:
        pinned = await _pinned_snapshot(bot)
    except Exception as exc:
        print(f"[backup] Handoff snapshot lookup failed: {exc}")
        return "error"
    if pinned is None:
        return "missing"
    if pinned.message_id == LAST_RESTORE_MESSAGE_ID:
        return "unchanged"
    print(
        f"[backup] A newer snapshot appeared during handoff "
        f"(message {pinned.message_id}); restoring it"
    )
    return await restore_database(bot, force=True)


async def restore_database(bot: Bot, *, force: bool = False) -> str:
    """Run the restore and record the outcome for /health."""
    global LAST_RESTORE_STATUS
    LAST_RESTORE_STATUS = await _restore_database(bot, force=force)
    return LAST_RESTORE_STATUS


async def restore_with_retries(bot: Bot, attempts: int = 3) -> str:
    """Retry transient restore failures before the bot accepts writes."""
    status = "error"
    for attempt in range(1, attempts + 1):
        status = await restore_database(bot)
        if status != "error":
            return status
        print(f"[backup] Restore attempt {attempt}/{attempts} failed; retrying")
        if attempt < attempts:
            await asyncio.sleep(5 * attempt)
    return status


async def backup_loop(bot: Bot) -> None:
    """Snapshot only when the database changed, at most every interval."""
    if not backup_configured():
        print("[backup] Durable database backup is disabled")
        return
    print(
        f"[backup] Durable database backup active every "
        f"{config.DB_BACKUP_INTERVAL_SECONDS}s"
    )
    last_mtime: float | None = None
    while True:
        try:
            await asyncio.sleep(config.DB_BACKUP_INTERVAL_SECONDS)
            try:
                mtime = os.path.getmtime(db.DB_PATH)
            except OSError:
                mtime = None
            if mtime and mtime != last_mtime:
                if await backup_database(bot):
                    last_mtime = mtime
        except asyncio.CancelledError:
            return
        except Exception as exc:
            print(f"[backup] Backup loop error: {exc}")
            await asyncio.sleep(30)
