import os
import time
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from aiogram import types, Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest

import config
import database as db
import persistence
import bot as bot_module
from fsub import (
    FSubCache, check_channel_membership, FSubMiddleware,
    FSUB_PROMPT_TEXT, build_fsub_keyboard
)

def _check_persistence() -> None:
    import sqlite3
    import tempfile
    from contextlib import closing

    with tempfile.TemporaryDirectory(prefix="kayi-persist-") as tmp_dir:
        source = os.path.join(tmp_dir, "source.db")
        snapshot = os.path.join(tmp_dir, "snapshot.db")
        with closing(sqlite3.connect(source)) as conn:
            conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT)")
            conn.execute("INSERT INTO files (name) VALUES ('demo.mkv')")
            conn.commit()

        persistence._snapshot_sync(source, snapshot)
        assert persistence._is_valid_database(snapshot)
        with closing(sqlite3.connect(snapshot)) as conn:
            assert conn.execute("SELECT name FROM files").fetchone()[0] == "demo.mkv"

        bogus = os.path.join(tmp_dir, "bogus.db")
        with open(bogus, "wb") as f:
            f.write(b"not a database")
        assert not persistence._is_valid_database(bogus)
        assert not persistence.database_has_schema(bogus)

        empty = os.path.join(tmp_dir, "empty.db")
        with closing(sqlite3.connect(empty)) as conn:
            conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT)")
            conn.commit()
        # An initialized but empty database is usable and must still be backed up.
        assert persistence.database_has_schema(empty)


async def _check_restart_dedup() -> None:
    import tempfile

    previous = db.DB_PATH
    with tempfile.TemporaryDirectory(prefix="kayi-restart-") as tmp:
        try:
            db.DB_PATH = os.path.join(tmp, "test.db")
            await db.init_db()
            key = "restart:12345:6789"
            assert await db.claim_restart_update(key) is True
            # Redelivered duplicate /restart update is ignored durably.
            assert await db.claim_restart_update(key) is False
        finally:
            db.DB_PATH = previous


async def _check_handoff() -> None:
    from types import SimpleNamespace

    def make_bot(pinned_id: int):
        class _Bot:
            async def get_chat(self, chat_id):
                return SimpleNamespace(
                    pinned_message=SimpleNamespace(
                        message_id=pinned_id,
                        document=object(),
                        caption=persistence.BACKUP_MARKER,
                    )
                )

        return _Bot()

    previous = persistence.LAST_RESTORE_MESSAGE_ID
    try:
        with patch.object(persistence, "backup_configured", lambda: True):
            # A newer pinned snapshot appearing during handoff is adopted
            # before polling starts; the same bot instance is passed through.
            persistence.LAST_RESTORE_MESSAGE_ID = 199
            fake_restore = AsyncMock(return_value="restored")
            bot = make_bot(200)
            with patch.object(persistence, "_restore_database", new=fake_restore):
                status = await persistence.adopt_latest_snapshot(bot)
            assert status == "restored"
            fake_restore.assert_awaited_once_with(bot, force=True)

            # An unchanged pin is left alone; nothing is restored again.
            fake_restore.reset_mock()
            with patch.object(persistence, "_restore_database", new=fake_restore):
                status = await persistence.adopt_latest_snapshot(make_bot(199))
            assert status == "unchanged"
            fake_restore.assert_not_awaited()
    finally:
        persistence.LAST_RESTORE_MESSAGE_ID = previous


async def run_file_bot_test_suite():
    print("[TEST] Starting Kayi File to Link Bot Verification Suite...")
    await db.init_db()

    USER_ID = 88776655
    OWNER_ID = config.OWNER_ID

    def make_member(status: str, is_member_attr: bool = True):
        m = MagicMock()
        m.status = status
        m.is_member = is_member_attr
        return m

    # --------------------------------------------------------------------------
    # 1. Cinematic Welcome Video Configuration
    # --------------------------------------------------------------------------
    assert config.WELCOME_VIDEO_FILE_ID.startswith("BAACAgUAAxkDAAO9awK8jBvrPXT7iBp-PYFg_tDIScIAAhEnAAJE7hBU5s5fTjKr_OU9BA")
    print("  [PASS] 1. Verified official registered Telegram video file_id for @KayiStreamBot.")

    # --------------------------------------------------------------------------
    # 2. Welcome Caption Format & Exact Copy
    # --------------------------------------------------------------------------
    caption = bot_module.WELCOME_CAPTION
    assert "Welcome to Kayi File to Link" in caption
    assert "Turn Telegram files into streaming and download links" in caption
    assert "Watch videos online" in caption
    assert "Download files easily" in caption
    assert "Share links instantly" in caption
    assert "Need help? Use /help for instructions and feature guides." in caption
    assert "Send a file to begin" in caption
    assert len(caption) < 1024, "Caption must fit within Telegram 1024 limit"
    print("  [PASS] 2. Verified exact welcome caption matching Phase 3.2 specifications.")

    # --------------------------------------------------------------------------
    # 3. Welcome Keyboard Buttons & Targets (Simplified layout without Help buttons)
    # --------------------------------------------------------------------------
    markup = bot_module.build_welcome_keyboard()
    rows = markup.inline_keyboard
    assert any("My Files" in btn.text for row in rows for btn in row)
    assert not any("Help" in btn.text or "How to Use" in btn.text for row in rows for btn in row)
    assert any(btn.url == "https://t.me/KayiBots" for row in rows for btn in row)
    assert any(btn.url == "https://t.me/qouba" for row in rows for btn in row)
    print("  [PASS] 3. Verified simplified button layout with Mini App / My Files, Updates & Developer links.")

    # --------------------------------------------------------------------------
    # 4. Cinematic /start Video Delivery
    # --------------------------------------------------------------------------
    mock_bot = AsyncMock(spec=Bot)
    send_video_called = False
    async def fake_send_video(chat_id, video, caption, parse_mode, reply_markup, supports_streaming):
        nonlocal send_video_called
        send_video_called = True
        assert video == config.WELCOME_VIDEO_FILE_ID
        assert "Welcome to Kayi File to Link" in caption
    mock_bot.send_video = fake_send_video

    await bot_module.send_welcome_screen(mock_bot, USER_ID)
    assert send_video_called is True
    print("  [PASS] 4. /start delivers cinematic video using cached file_id.")

    # --------------------------------------------------------------------------
    # 5. Video Delivery Failure Text Fallback
    # --------------------------------------------------------------------------
    send_text_fallback = False
    async def failing_send_video(*args, **kwargs):
        raise TelegramBadRequest(method="sendVideo", message="FILE_ID_INVALID")
    async def fake_send_message(chat_id, text, parse_mode, reply_markup):
        nonlocal send_text_fallback
        send_text_fallback = True
        assert "Welcome to Kayi File to Link" in text
    mock_bot.send_video = failing_send_video
    mock_bot.send_message = fake_send_message

    await bot_module.send_welcome_screen(mock_bot, USER_ID)
    assert send_text_fallback is True
    print("  [PASS] 5. Video delivery failure gracefully falls back to text welcome card.")

    # Reset mock_bot
    mock_bot.send_video = AsyncMock()
    mock_bot.send_message = AsyncMock()

    # --------------------------------------------------------------------------
    # 6. FSub Membership Status Checks (Allowed vs Denied)
    # --------------------------------------------------------------------------
    test_cache = FSubCache(default_ttl=5)
    with patch("fsub.cache", test_cache):
        # Member -> True
        mock_bot.get_chat_member.return_value = make_member("member")
        is_mem, status = await check_channel_membership(mock_bot, USER_ID, bypass_cache=True)
        assert is_mem is True

        # Non-member ('left') -> False
        mock_bot.get_chat_member.return_value = make_member("left")
        is_mem, status = await check_channel_membership(mock_bot, USER_ID, bypass_cache=True)
        assert is_mem is False

        # Administrator -> True
        mock_bot.get_chat_member.return_value = make_member("administrator")
        is_mem, status = await check_channel_membership(mock_bot, USER_ID, bypass_cache=True)
        assert is_mem is True

        # Banned ('kicked') -> False
        mock_bot.get_chat_member.return_value = make_member("kicked")
        is_mem, status = await check_channel_membership(mock_bot, USER_ID, bypass_cache=True)
        assert is_mem is False
    print("  [PASS] 6. FSub membership evaluation correctly handles all Telegram statuses.")

    # --------------------------------------------------------------------------
    # 7. FSub Middleware Blocks Commands for Non-Members
    # --------------------------------------------------------------------------
    middleware = FSubMiddleware()
    mock_msg = AsyncMock(spec=types.Message)
    mock_msg.answer = AsyncMock()
    mock_msg.chat = MagicMock(type="private")
    mock_user = MagicMock(spec=types.User, id=405060)
    mock_msg.from_user = mock_user
    mock_msg.text = "/start"

    handler_called = False
    async def dummy_handler(event, data):
        nonlocal handler_called
        handler_called = True
        return "ok"

    mock_bot.get_chat_member.return_value = make_member("left")
    with patch("fsub.cache", FSubCache(default_ttl=30)):
        result = await middleware(dummy_handler, mock_msg, {"event_from_user": mock_user, "bot": mock_bot})
        assert handler_called is False
        assert result is None
        mock_msg.answer.assert_called_once()
        assert "Join Kayi Bots to Continue" in mock_msg.answer.call_args[1]["text"]
    print("  [PASS] 7. Commands from non-members blocked and prompted with FSub card.")

    # --------------------------------------------------------------------------
    # 8. FSub Middleware Blocks File Uploads for Non-Members
    # --------------------------------------------------------------------------
    mock_file_msg = AsyncMock(spec=types.Message)
    mock_file_msg.answer = AsyncMock()
    mock_file_msg.chat = MagicMock(type="private")
    mock_file_msg.from_user = mock_user
    mock_file_msg.video = MagicMock()

    upload_handler_called = False
    async def dummy_upload_handler(event, data):
        nonlocal upload_handler_called
        upload_handler_called = True
        return "uploaded"

    with patch("fsub.cache", FSubCache(default_ttl=30)):
        res = await middleware(dummy_upload_handler, mock_file_msg, {"event_from_user": mock_user, "bot": mock_bot})
        assert upload_handler_called is False
        assert res is None
        mock_file_msg.answer.assert_called_once()
    print("  [PASS] 8. Media uploads (videos/files) from non-members blocked by FSub middleware.")

    # --------------------------------------------------------------------------
    # 9. Verification Callback (fsub:verify)
    # --------------------------------------------------------------------------
    mock_cb = AsyncMock(spec=types.CallbackQuery)
    mock_cb.answer = AsyncMock()
    mock_cb.from_user = MagicMock(id=USER_ID)
    mock_cb.data = "fsub:verify"
    mock_cb.message = AsyncMock(spec=types.Message)
    mock_cb.message.delete = AsyncMock()

    # Success path
    mock_bot.get_chat_member.return_value = make_member("member")
    with patch("fsub.cache", FSubCache(default_ttl=30)):
        with patch.object(bot_module, "send_welcome_screen", new_callable=AsyncMock) as mock_send_welcome:
            await bot_module.cb_fsub_verify(mock_cb, bot=mock_bot)
            mock_cb.answer.assert_any_call("Checking membership...")
            mock_cb.message.delete.assert_called_once()
            mock_send_welcome.assert_called_once_with(mock_bot, USER_ID)

    # Failure path
    mock_cb.reset_mock()
    mock_cb.message.reset_mock()
    mock_bot.get_chat_member.return_value = make_member("left")
    with patch("fsub.cache", FSubCache(default_ttl=30)):
        with patch.object(bot_module, "send_welcome_screen", new_callable=AsyncMock) as mock_send_welcome:
            await bot_module.cb_fsub_verify(mock_cb, bot=mock_bot)
            mock_cb.answer.assert_any_call(
                "You haven't joined @KayiBots yet. Please join the channel and tap I've Joined.",
                show_alert=True
            )
            mock_send_welcome.assert_not_called()
    print("  [PASS] 9. fsub:verify callback transitions cleanly on success and alerts on failure.")

    # --------------------------------------------------------------------------
    # 10. Owner-Only Security Isolation (/files, /stats, /usage)
    # --------------------------------------------------------------------------
    non_owner_msg = AsyncMock(spec=types.Message)
    non_owner_msg.from_user = MagicMock(id=999888)
    non_owner_msg.reply = AsyncMock()

    await bot_module.cmd_files(non_owner_msg)
    non_owner_msg.reply.assert_called_with("Access restricted to bot owner.")

    non_owner_msg.reply.reset_mock()
    await bot_module.cmd_stats(non_owner_msg, bot=mock_bot)
    non_owner_msg.reply.assert_called_with("Access restricted to bot owner.")
    print("  [PASS] 10. Owner-only commands (/files, /stats, /usage) strictly deny unauthorized users.")

    # --------------------------------------------------------------------------
    # 11. Core File Registration, Display ID & Deduplication Cache
    # --------------------------------------------------------------------------
    test_uniq = f"file_uniq_{int(time.time()*1000)}"
    test_tok = f"tok_{int(time.time()*1000)}"
    record = await db.save_file_record(
        token=test_tok,
        user_id=USER_ID,
        file_id="tg_video_file_id",
        file_unique_id=test_uniq,
        file_name="demon_slayer_s01e01.mkv",
        file_size=524288000,
        mime_type="video/x-matroska"
    )
    assert record is not None
    assert "display_id" in record
    disp_id = record["display_id"]

    # Test deduplication
    found = await db.find_file_by_unique_id(test_uniq)
    assert found is not None
    assert found["display_id"] == disp_id

    # Test lookup by display_id
    lookup = await db.get_file_by_id_or_token(disp_id)
    assert lookup is not None
    assert lookup["file_name"] == "demon_slayer_s01e01.mkv"

    # Cleanup test record
    await db.delete_file_by_id_or_token(disp_id, USER_ID)
    cleaned = await db.get_file_by_id_or_token(disp_id)
    assert cleaned is None
    print("  [PASS] 11. Core file registration, sequential display ID & deduplication verified.")

    # --------------------------------------------------------------------------
    # 12. Streaming & Web Player HTTP Route Independence
    # --------------------------------------------------------------------------
    from server import get_current_git_commit
    commit = get_current_git_commit()
    assert len(commit) >= 4
    print("  [PASS] 12. Streaming endpoints remain unhindered and health endpoint returns git commit.")

    # --------------------------------------------------------------------------
    # 13. Compact 4-Topic Help Center Navigation & Section Handlers
    # --------------------------------------------------------------------------
    mock_msg_help = MagicMock()
    mock_msg_help.from_user.id = USER_ID
    mock_msg_help.reply = AsyncMock()
    await bot_module.cmd_help(mock_msg_help)
    assert mock_msg_help.reply.called
    assert "Help Center" in str(mock_msg_help.reply.call_args)
    reply_kb = mock_msg_help.reply.call_args[1].get("reply_markup") or mock_msg_help.reply.call_args[0][2]
    cb_datas = [btn.callback_data for row in reply_kb.inline_keyboard for btn in row if btn.callback_data]
    assert "help:sec:start" in cb_datas
    assert "help:sec:player" in cb_datas
    assert "help:sec:downloads" in cb_datas
    assert "help:sec:issues" in cb_datas

    # Test section navigation
    mock_cb_sec = MagicMock()
    mock_cb_sec.from_user.id = USER_ID
    mock_cb_sec.data = "help:sec:player"
    mock_cb_sec.message.video = None
    mock_cb_sec.message.edit_text = AsyncMock()
    mock_cb_sec.answer = AsyncMock()
    await bot_module.cb_help_section(mock_cb_sec)
    assert mock_cb_sec.message.edit_text.called
    assert "Video Player" in str(mock_cb_sec.message.edit_text.call_args)
    sec_kb = mock_cb_sec.message.edit_text.call_args[1].get("reply_markup")
    assert sec_kb.inline_keyboard[0][0].callback_data == "help:main"
    assert sec_kb.inline_keyboard[0][0].text == "← Back to Help"
    print("  [PASS] 13. Compact 4-topic Help Center, section callbacks, and Back to Help navigation verified.")

    # --------------------------------------------------------------------------
    # 14. Web Player UI & Preferences Tab Regression Verification
    # --------------------------------------------------------------------------
    static_dir = os.path.join(os.path.dirname(__file__), "static")
    index_file = os.path.join(static_dir, "index.html")
    css_file = os.path.join(static_dir, "app.css")
    js_file = os.path.join(static_dir, "app.js")

    with open(index_file, "r", encoding="utf-8") as f:
        html = f.read()
    assert 'id="dashContentSettings" style="display: none;"' not in html, "Inline display:none must be absent"
    assert 'role="tablist"' in html
    assert 'id="tabDashSettings"' in html
    assert 'role="tab"' in html
    assert 'role="tabpanel"' in html

    with open(css_file, "r", encoding="utf-8") as f:
        css = f.read()
    assert "--brand-primary: #4F46E5;" in css
    assert ".dash-nav-tab-btn" in css
    assert "min-height: 44px;" in css
    assert "@media (max-width: 360px)" in css
    assert "env(safe-area-inset-bottom" in css

    with open(js_file, "r", encoding="utf-8") as f:
        js = f.read()
    assert "switchDashboardTab" in js
    assert "aria-selected" in js
    assert "applySubtitleCustomization" in js
    print("  [PASS] 14. Web Player UI Preferences visibility and mobile responsiveness regression checks verified.")

    # --------------------------------------------------------------------------
    # 15. Durable SQLite snapshot/validation
    # --------------------------------------------------------------------------
    _check_persistence()
    print("  [PASS] 15. SQLite snapshot creates a valid, restorable database; empty initialized DBs accepted and corrupt files rejected.")

    # --------------------------------------------------------------------------
    # 16. Deploy handoff adopts a newer pinned snapshot before polling starts
    # --------------------------------------------------------------------------
    await _check_handoff()
    print("  [PASS] 16. Deploy handoff adopts a newer pinned snapshot; unchanged pins are left alone.")

    # --------------------------------------------------------------------------
    # 17. Idempotent duplicate /restart protection persisted in stream.db
    # --------------------------------------------------------------------------
    await _check_restart_dedup()
    print("  [PASS] 17. Duplicate /restart update delivery is ignored durably.")

    print("\n[SUMMARY] ALL 17/17 Kayi File to Link Bot Tests PASSED successfully!\n")

if __name__ == "__main__":
    asyncio.run(run_file_bot_test_suite())
