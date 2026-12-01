import os
import sys
import time
import secrets
import html
import subprocess
import asyncio
import signal
from datetime import datetime
import aiohttp
import psutil
from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, CommandStart, CommandObject
from aiogram.enums import ParseMode
from aiogram.types import (
    InlineKeyboardMarkup, InlineKeyboardButton, CopyTextButton,
    BotCommand, BotCommandScopeDefault, BotCommandScopeChat,
    MenuButtonWebApp, WebAppInfo
)
from aiogram.exceptions import TelegramBadRequest

from config import (
    BOT_TOKEN, OWNER_ID, LOG_CHANNEL_ID, BOT_START_TIME,
    BRAND_NAME, BOT_USERNAME, CHANNEL_USERNAME, COMMUNITY_URL, DEVELOPER_URL,
    WELCOME_VIDEO_FILE_ID,
    LINK_EXPIRY_HOURS, API_ID, API_HASH, IST, get_server_url
)
import config
import database as db
import persistence
import server as server_module
from server import start_server, format_file_size, get_media_category
from fsub import (
    FSubMiddleware, check_channel_membership,
    set_pending_start_param, get_and_clear_pending_start_param
)

dp = Dispatcher()
dp.message.outer_middleware(FSubMiddleware())
dp.callback_query.outer_middleware(FSubMiddleware())

HTTP_SESSION: aiohttp.ClientSession | None = None
_shutdown_event: asyncio.Event | None = None

# ==============================================================================
# SYSTEM & METRICS HELPERS
# ==============================================================================

def get_uptime_string() -> str:
    uptime_sec = int((datetime.now(IST) - BOT_START_TIME).total_seconds())
    days, rem = divmod(uptime_sec, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)

    parts = []
    if days > 0: parts.append(f"{days}d")
    if hours > 0 or days > 0: parts.append(f"{hours}h")
    if minutes > 0 or hours > 0 or days > 0: parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts) if parts else "0s"

def get_system_load() -> dict:
    try:
        proc = psutil.Process()
        mem_info = proc.memory_info()
        rss_mb = mem_info.rss / (1024 * 1024)
        cpu_pct = proc.cpu_percent(interval=None)
        return {
            "proc_mem_mb": rss_mb,
            "cpu_pct": cpu_pct,
            "status": "Optimal" if rss_mb < 250 else "High"
        }
    except Exception:
        return {"proc_mem_mb": 0.0, "cpu_pct": 0.0, "status": "Normal"}

def format_date_str(iso_str: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt.strftime("%b %d, %Y, %I:%M %p IST")
    except Exception:
        return "Recent"

async def measure_gateway_latency(bot: Bot) -> float:
    t0 = time.perf_counter()
    try:
        await bot.get_me()
        return (time.perf_counter() - t0) * 1000.0
    except Exception:
        return 0.0

# ==============================================================================
# UI CARD BUILDERS
# ==============================================================================

def build_file_card_text(file_name: str, file_size: int, mime_type: str, watch_url: str, dl_url: str, is_cached: bool = False) -> str:
    category = get_media_category(mime_type, file_name)
    icon_map = {
        "video": "🎬 Video",
        "audio": "🎵 Audio",
        "image": "🖼️ Image",
        "pdf": "📄 PDF",
        "document": "📁 File"
    }
    type_label = icon_map.get(category, "📁 File")
    size_str = format_file_size(file_size)
    tag = " ⚡" if is_cached else ""

    # Clean single card WITHOUT showing technical ID to normal users
    return (
        f"<b>Stream Link Generated ✅{tag}</b>\n\n"
        f"• <b>File:</b> <code>{html.escape(file_name)}</code>\n"
        f"• <b>Size:</b> <code>{size_str}</code>\n"
        f"• <b>Type:</b> <code>{type_label}</code>\n"
        f"• <b>Engine:</b> <code>High-Speed RAM Stream</code> 🚀\n\n"
        f"<b>Stream / Watch Online 👇</b>\n"
        f"<code>{watch_url}</code>\n\n"
        f"<b>Direct Download URL 👇</b>\n"
        f"<code>{dl_url}</code>\n\n"
        "<i>Tap buttons below to stream, download, or copy:</i>"
    )

def build_file_markup(watch_url: str, dl_url: str, display_id: str) -> InlineKeyboardMarkup:
    # Telegram WebApp for seamless in-app streaming
    if watch_url.startswith("https://"):
        watch_btn = InlineKeyboardButton(text="Watch in WebApp 🍿", web_app=types.WebAppInfo(url=watch_url), style="primary")
    else:
        watch_btn = InlineKeyboardButton(text="Watch Online 🍿", url=watch_url, style="primary")

    return InlineKeyboardMarkup(inline_keyboard=[
        [
            watch_btn,
            InlineKeyboardButton(text="Fast Download ⚡", url=dl_url, style="success")
        ],
        [
            InlineKeyboardButton(text="Copy Stream 📋", copy_text=CopyTextButton(text=watch_url)),
            InlineKeyboardButton(text="Copy Download 📋", copy_text=CopyTextButton(text=dl_url))
        ],
        [
            InlineKeyboardButton(text="File Details ℹ️", callback_data=f"info_file_{display_id}"),
            InlineKeyboardButton(text="Delete Link 🗑️", callback_data=f"del:ask:{display_id}", style="danger")
        ]
    ])

# ==============================================================================
# BUTTONED STATS / USAGE BUILDER (Logical Tabs, No Channel Link)
# ==============================================================================

async def build_stats_view(bot: Bot, tab: str = "overview") -> tuple[str, InlineKeyboardMarkup]:
    stats = await db.get_global_stats()
    sys_metrics = get_system_load()
    uptime_str = get_uptime_string()
    latency_ms = await measure_gateway_latency(bot)
    now_ist_str = datetime.now(IST).strftime("%d %b %Y, %I:%M:%S %p IST")
    total_bandwidth = format_file_size(stats["total_bytes"])
    active_storage = format_file_size(stats["active_bytes"])

    if tab == "system":
        text = (
            f"<b>{BRAND_NAME} — Server & Hardware Load ⚙️</b>\n\n"
            "<b>Hardware Metrics:</b>\n"
            f"• <b>RAM Consumption:</b> <code>{sys_metrics['proc_mem_mb']:.1f} MB</code>\n"
            f"• <b>CPU Utilization:</b> <code>{sys_metrics['cpu_pct']:.1f}%</code>\n"
            f"• <b>Status:</b> <code>{sys_metrics['status']}</code>\n\n"
            "<b>Engine & Network:</b>\n"
            f"• <b>Gateway Latency:</b> <code>{latency_ms:.1f} ms</code>\n"
            f"• <b>MTProto Streaming:</b> <code>Active & Healthy</code> 🟢\n"
            f"• <b>System Uptime:</b> <code>{uptime_str}</code>\n\n"
            f"🕒 <i>Updated: {now_ist_str}</i>"
        )
    else:
        text = (
            f"<b>{BRAND_NAME} — Service Overview 📊</b>\n\n"
            "<b>Storage & Link Counts:</b>\n"
            f"• <b>Active Streaming Links:</b> <code>{stats['active_links']}</code>\n"
            f"• <b>Active Storage Footprint:</b> <code>{active_storage}</code>\n"
            f"• <b>Total Files Registered:</b> <code>{stats['total_files']}</code>\n\n"
            "<b>Transfer Statistics:</b>\n"
            f"• <b>Total Stream Downloads:</b> <code>{stats['total_downloads']}</code>\n"
            f"• <b>Total Bandwidth Served:</b> <code>{total_bandwidth}</code>\n\n"
            f"• <b>Uptime:</b> <code>{uptime_str}</code> · <b>Latency:</b> <code>{latency_ms:.1f} ms</code>\n"
            f"🕒 <i>Updated: {now_ist_str}</i>"
        )

    # Clean tab buttons: active tab marked, inactive tab switchable
    tab_overview_btn = InlineKeyboardButton(
        text="• Overview 📊 •" if tab == "overview" else "Overview 📊",
        callback_data="stats:tab:overview"
    )
    tab_system_btn = InlineKeyboardButton(
        text="• Server Load ⚙️ •" if tab == "system" else "Server Load ⚙️",
        callback_data="stats:tab:system"
    )

    markup = InlineKeyboardMarkup(inline_keyboard=[
        [tab_overview_btn, tab_system_btn],
        [InlineKeyboardButton(text="Refresh Metrics 🔄", callback_data=f"stats:refresh:{tab}", style="primary")]
    ])
    return text, markup

# ==============================================================================
# BUTTONED HELP GUIDE BUILDER (Pure Guide, No Command Shortcuts)
# ==============================================================================

HELP_MAIN_TEXT = (
    "<b>Kayi File to Link — Help Center</b>\n\n"
    "Turn Telegram files into streaming and download links.\n\n"
    "Choose a topic below to learn more."
)

HELP_SECTIONS = {
    "start": (
        "<b>Getting Started</b>\n\n"
        "Create a streaming or download link in a few steps.\n\n"
        "✦ Send a supported video or file to the bot.\n\n"
        "✦ Wait while your links are generated.\n\n"
        "✦ Open the streaming link to watch supported videos online.\n\n"
        "✦ Use the download link to save the original file.\n\n"
        "You can access your previously submitted files through <b>My Files</b>."
    ),
    "player": (
        "<b>Video Player</b>\n\n"
        "Watch supported videos directly in your browser.\n\n"
        "<b>Playback Controls</b>\n\n"
        "✦ <b>Play / Pause</b> — Start or pause the video.\n\n"
        "✦ <b>Seek</b> — Move forward or backward through the video.\n\n"
        "✦ <b>Playback Speed</b> — Adjust the playback speed when available.\n\n"
        "<b>Additional Options</b>\n\n"
        "Depending on the video and supported player features, you may also be able to select audio tracks or subtitles.\n\n"
        "<b>Tip:</b> For a better viewing experience, use an updated browser and a stable internet connection."
    ),
    "downloads": (
        "<b>Downloads & Sharing</b>\n\n"
        "Use the generated links to access your files.\n\n"
        "✦ <b>Watch Link</b> — Open supported videos in the web player.\n\n"
        "✦ <b>Download Link</b> — Download the original file.\n\n"
        "✦ <b>Share Link</b> — Copy and send a link to someone else.\n\n"
        "<b>Important:</b> Anyone with access to a working public link may be able to open the file.\n\n"
        "Use <b>My Files</b> to access your previously submitted files."
    ),
    "issues": (
        "<b>Common Issues</b>\n\n"
        "<b>Video not playing?</b>\n\n"
        "✦ Check your internet connection.\n\n"
        "✦ Try opening the link in an updated browser.\n\n"
        "✦ Some video formats may not support direct browser playback.\n\n"
        "<b>Download not working?</b>\n\n"
        "✦ Refresh the page and try again.\n\n"
        "✦ Check whether the link is still available.\n\n"
        "<b>Still need help?</b>\n\n"
        "Contact @qouba and briefly describe the issue."
    )
}

def build_help_main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Getting Started", callback_data="help:sec:start")],
        [InlineKeyboardButton(text="Video Player", callback_data="help:sec:player")],
        [InlineKeyboardButton(text="Downloads & Sharing", callback_data="help:sec:downloads")],
        [InlineKeyboardButton(text="Common Issues", callback_data="help:sec:issues")]
    ])

def build_help_subpage_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="← Back to Help", callback_data="help:main")]
    ])

def build_help_view(tab: str = "about") -> tuple[str, InlineKeyboardMarkup]:
    tab_map = {
        "howto": "start",
        "commands": "downloads",
        "players": "player",
        "about": "start"
    }
    sec_key = tab_map.get(tab)
    if sec_key and sec_key in HELP_SECTIONS:
        return HELP_SECTIONS[sec_key], build_help_subpage_keyboard()
    return HELP_MAIN_TEXT, build_help_main_keyboard()

# ==============================================================================
# STARTUP & RESTART NOTIFICATION
# ==============================================================================

async def setup_bot_commands(bot: Bot):
    # Default commands for regular users
    default_commands = [
        BotCommand(command="start", description="Start bot & overview"),
        BotCommand(command="myfiles", description="View your active stream links"),
        BotCommand(command="ping", description="Check server latency & uptime"),
        BotCommand(command="help", description="Player & streaming setup guide"),
    ]
    await bot.set_my_commands(default_commands, scope=BotCommandScopeDefault())

    # Owner commands: Admin tools strictly at the bottom with [Admin] tags
    owner_commands = default_commands + [
        BotCommand(command="files", description="[Admin] Browse all system files"),
        BotCommand(command="stats", description="[Admin] Service metrics & storage"),
        BotCommand(command="usage", description="[Admin] Live RAM & CPU hardware load"),
        BotCommand(command="backup", description="[Admin] Snapshot the database now"),
        BotCommand(command="restart", description="[Admin] Safe restart streaming service")
    ]
    try:
        await bot.set_my_commands(owner_commands, scope=BotCommandScopeChat(chat_id=OWNER_ID))
    except Exception:
        pass

    # Automatically set Telegram bottom menu button to WebApp if HTTPS is active
    srv_url = get_server_url()
    if srv_url.startswith("https://"):
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Open App", web_app=WebAppInfo(url=srv_url))
            )
            print(f"[menu] Bottom chat menu button configured to WebApp: {srv_url}")
        except Exception as e:
            print(f"[menu] Could not configure chat menu button: {e}")

def _consume_restart_reason() -> str:
    reason_file = os.path.join(os.path.dirname(__file__), "restart_reason.txt")
    if not os.path.exists(reason_file):
        return ""
    try:
        with open(reason_file, "r", encoding="utf-8") as f:
            content = " ".join(line.strip("-•* ").strip() for line in f.read().splitlines() if line.strip())
        os.remove(reason_file)
        return content
    except Exception:
        return ""

async def send_restart_notification(bot: Bot):
    reason = _consume_restart_reason()
    now_ist_str = datetime.now(IST).strftime("%I:%M %p IST · %b %d")
    lines = [
        f"<b>{BRAND_NAME} Online 🟢</b>",
        "",
        "<b>Status:</b> Running smoothly",
    ]
    if reason:
        lines.append(f"<b>Note:</b> {html.escape(reason)}")
    lines.append(f"<b>Time:</b> <code>{now_ist_str}</code>")
    msg_text = "\n".join(lines)

    targets = []
    if LOG_CHANNEL_ID:
        targets.append(LOG_CHANNEL_ID)
    if OWNER_ID and str(OWNER_ID) != LOG_CHANNEL_ID:
        targets.append(OWNER_ID)

    for chat_id in targets:
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=msg_text,
                parse_mode=ParseMode.HTML
            )
        except Exception as e:
            print(f"[restart] Could not notify {chat_id}: {e}")

# ==============================================================================
# UI STRINGS & KEYBOARD BUILDERS
# ==============================================================================

WELCOME_CAPTION = (
    "<b>Welcome to Kayi File to Link</b>\n\n"
    "Turn Telegram files into streaming and download links.\n\n"
    "Send a supported video or file to get started.\n\n"
    "✦ Watch videos online\n"
    "✦ Download files easily\n"
    "✦ Share links instantly\n\n"
    "Need help? Use /help for instructions and feature guides.\n\n"
    "<i>Send a file to begin.</i>"
)

def build_welcome_keyboard() -> InlineKeyboardMarkup:
    srv_url = get_server_url()
    first_row = []
    if srv_url.startswith("https://"):
        first_row.append(InlineKeyboardButton(text="Open Mini App 🚀", web_app=types.WebAppInfo(url=srv_url), style="primary"))
    first_row.append(InlineKeyboardButton(text="📁 My Files", callback_data="user:myfiles", style="success"))

    return InlineKeyboardMarkup(inline_keyboard=[
        first_row,
        [
            InlineKeyboardButton(text="📢 Updates", url=COMMUNITY_URL),
            InlineKeyboardButton(text="👨‍💻 Developer", url=DEVELOPER_URL)
        ]
    ])

def build_help_back_keyboard() -> InlineKeyboardMarkup:
    return build_help_subpage_keyboard()

async def send_welcome_screen(bot: Bot, chat_id: int):
    """Sends the cinematic welcome screen using cached Telegram video file_id."""
    markup = build_welcome_keyboard()
    if WELCOME_VIDEO_FILE_ID:
        try:
            await bot.send_video(
                chat_id=chat_id,
                video=WELCOME_VIDEO_FILE_ID,
                caption=WELCOME_CAPTION,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
                supports_streaming=True
            )
            print(f"[welcome] START_CINEMATIC_SUCCESS chat_id={chat_id}")
            return
        except Exception as e:
            print(f"[welcome] START_CINEMATIC_FAILURE chat_id={chat_id} error={type(e).__name__}: {e}")
    else:
        print(f"[welcome] START_CINEMATIC_FAILURE chat_id={chat_id} error=NO_FILE_ID_CONFIGURED")

    try:
        await bot.send_message(
            chat_id=chat_id,
            text=WELCOME_CAPTION,
            parse_mode=ParseMode.HTML,
            reply_markup=markup
        )
        print(f"[welcome] START_TEXT_FALLBACK chat_id={chat_id}")
    except Exception as fb_err:
        print(f"[welcome] START_TEXT_FALLBACK_FAILURE chat_id={chat_id} error={type(fb_err).__name__}: {fb_err}")

# ==============================================================================
# COMMAND HANDLERS
# ==============================================================================

@dp.message(CommandStart())
async def cmd_start(message: types.Message, bot: Bot | None = None, command: CommandObject | None = None):
    if bot is None:
        bot = message.bot
    user_id = message.from_user.id

    # Check for /start help deep-link parameter
    args = ""
    if command and command.args:
        args = command.args.strip()
    elif message.text:
        parts = message.text.strip().split(maxsplit=1)
        if len(parts) > 1:
            args = parts[1].strip()

    if args.lower() == "help":
        await cmd_help(message)
        return

    await send_welcome_screen(bot, user_id)

@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    await message.reply(
        HELP_MAIN_TEXT,
        parse_mode=ParseMode.HTML,
        reply_markup=build_help_main_keyboard()
    )

@dp.message(Command("myfiles"))
@dp.message(Command("mylinks"))
async def cmd_myfiles(message: types.Message):
    user_id = message.from_user.id
    files = await db.get_user_files(user_id, limit=5)
    if not files:
        await message.reply(
            "<i>You don't have any active streaming files right now.\n"
            "Send any video or file to create your first link!</i>",
            parse_mode=ParseMode.HTML
        )
        return

    srv_url = get_server_url()
    lines = [f"<b>Your Active Streaming Files 📂</b>\n<i>Showing {len(files)} recent uploads</i>\n"]
    keyboard_rows = []

    for idx, f in enumerate(files, 1):
        disp_id = f.get("display_id") or str(f["id"])
        name = f["file_name"]
        size_str = format_file_size(f["file_size"])
        category = get_media_category(f["mime_type"], name)
        type_icon = "🎬" if category == "video" else ("🎵" if category == "audio" else ("📄" if category == "pdf" else "📁"))
        watch_url = f"{srv_url}/watch/{disp_id}"
        added_time = format_date_str(f["created_at"])

        lines.append(
            f"<b>{idx}. {html.escape(name)}</b>\n"
            f"• <b>Size:</b> <code>{size_str}</code> | {type_icon} <code>{category.title()}</code>\n"
            f"• <b>Added:</b> <code>{added_time}</code>"
        )
        watch_item_btn = InlineKeyboardButton(text=f"Watch #{idx} 🍿", web_app=types.WebAppInfo(url=watch_url), style="primary") if watch_url.startswith("https://") else InlineKeyboardButton(text=f"Watch #{idx} 🍿", url=watch_url, style="primary")
        keyboard_rows.append([
            watch_item_btn,
            InlineKeyboardButton(text=f"Delete #{idx} 🗑️", callback_data=f"del:ask:{disp_id}", style="danger")
        ])

    keyboard_rows.append([
        InlineKeyboardButton(text="Refresh 🔄", callback_data="user:myfiles")
    ])

    await message.reply(
        "\n\n".join(lines),
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=keyboard_rows),
        link_preview_options=types.LinkPreviewOptions(is_disabled=True)
    )

@dp.message(Command("files"))
async def cmd_files(message: types.Message):
    # Restricted strictly to owner
    if message.from_user.id != OWNER_ID:
        await message.reply("Access restricted to bot owner.")
        return

    page = 1
    parts = message.text.split()
    if len(parts) > 1 and parts[1].isdigit():
        page = max(1, int(parts[1]))

    text, markup = await build_files_catalog(page=page)
    await message.reply(text, parse_mode=ParseMode.HTML, reply_markup=markup)

async def build_files_catalog(page: int = 1) -> tuple[str, InlineKeyboardMarkup]:
    page_size = 5
    files, total = await db.get_active_files(page=page, page_size=page_size)
    total_pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, total_pages)

    lines = [f"<b>System File Catalog [Admin] 🌐</b>\n<i>{total} active files · Page {page} of {total_pages}</i>\n"]
    srv_url = get_server_url()

    if not files:
        lines.append("<i>No active files found.</i>")
    else:
        for f in files:
            disp_id = f.get("display_id") or str(f["id"])
            name = f["file_name"]
            size_fmt = format_file_size(f["file_size"])
            ext = os.path.splitext(name)[1].lower().lstrip(".")
            fmt_label = ext.upper() if ext else "FILE"
            watch_url = f"{srv_url}/watch/{disp_id}"
            lines.append(f"• <b>Ref {disp_id}</b> [{fmt_label} · {size_fmt}]\n  <a href=\"{watch_url}\">{html.escape(name)}</a>")

    nav_row = []
    if page > 1:
        nav_row.append(InlineKeyboardButton(text="◀️ Previous", callback_data=f"show_files_{page - 1}"))
    if page < total_pages:
        nav_row.append(InlineKeyboardButton(text="Next ▶️", callback_data=f"show_files_{page + 1}"))
    nav_row.append(InlineKeyboardButton(text="Refresh 🔄", callback_data=f"show_files_{page}"))

    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=[nav_row])

@dp.message(Command("info"))
@dp.message(Command("file"))
async def cmd_info(message: types.Message):
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        await message.reply(
            "<b>Usage:</b> <code>/info &lt;ID&gt;</code>",
            parse_mode=ParseMode.HTML
        )
        return

    query_id = parts[1].strip()
    await send_file_info_card(message, query_id)

async def send_file_info_card(message: types.Message, query_id: str):
    record = await db.get_file_by_id_or_token(query_id)
    if not record:
        await message.reply(f"❌ <i>No active file found.</i>", parse_mode=ParseMode.HTML)
        return

    disp_id = record.get("display_id") or str(record["id"])
    file_name = record["file_name"]
    file_size = record["file_size"]
    mime_type = record["mime_type"]
    uploaded_str = format_date_str(record["created_at"])

    srv_url = get_server_url()
    dl_url = f"{srv_url}/dl/{disp_id}"
    watch_url = f"{srv_url}/watch/{disp_id}"

    category = get_media_category(mime_type, file_name)
    is_owner = (message.from_user.id == OWNER_ID)

    # Clean file details: No total plays/downloads, no ID for normal users
    card_lines = [
        "<b>File Information ℹ️</b>\n",
        f"• <b>Name:</b> <code>{html.escape(file_name)}</code>",
        f"• <b>Size:</b> <code>{format_file_size(file_size)}</code>",
        f"• <b>Format:</b> <code>{category.title()}</code>",
        f"• <b>MIME:</b> <code>{html.escape(mime_type)}</code>",
        f"• <b>Uploaded:</b> <code>{uploaded_str}</code>"
    ]
    if is_owner:
        card_lines.append(f"• <b>Ref ID:</b> <code>{disp_id}</code>")

    card_lines.extend([
        f"\n<b>Stream URL 👇</b>\n<code>{watch_url}</code>",
        f"\n<b>Download URL 👇</b>\n<code>{dl_url}</code>"
    ])

    info_watch_btn = InlineKeyboardButton(text="Watch in WebApp 🍿", web_app=types.WebAppInfo(url=watch_url), style="primary") if watch_url.startswith("https://") else InlineKeyboardButton(text="Watch Online 🍿", url=watch_url, style="primary")

    markup = InlineKeyboardMarkup(inline_keyboard=[
        [
            info_watch_btn,
            InlineKeyboardButton(text="Fast Download ⚡", url=dl_url, style="success")
        ],
        [
            InlineKeyboardButton(text="Copy Stream 📋", copy_text=CopyTextButton(text=watch_url)),
            InlineKeyboardButton(text="Delete Link 🗑️", callback_data=f"del:ask:{disp_id}", style="danger")
        ]
    ])
    await message.reply("\n".join(card_lines), parse_mode=ParseMode.HTML, reply_markup=markup, link_preview_options=types.LinkPreviewOptions(is_disabled=True))

@dp.message(Command("ping"))
async def cmd_ping(message: types.Message, bot: Bot):
    latency = await measure_gateway_latency(bot)
    uptime_str = get_uptime_string()
    sys_metrics = get_system_load()

    text = (
        "<b>Pong!</b> ⚡\n\n"
        f"• <b>Latency:</b> <code>{latency:.1f} ms</code>\n"
        f"• <b>Uptime:</b> <code>{uptime_str}</code>\n"
        f"• <b>Engine:</b> <code>Active & Healthy</code> 🟢\n"
        f"• <b>RAM Usage:</b> <code>{sys_metrics['proc_mem_mb']:.1f} MB</code>"
    )
    await message.reply(text, parse_mode=ParseMode.HTML)

@dp.message(Command("backup"))
async def cmd_backup(message: types.Message, bot: Bot):
    if message.from_user.id != OWNER_ID:
        await message.reply("Access restricted to bot owner.")
        return
    if not persistence.backup_configured():
        await message.reply(
            "Database backup is disabled. Set DB_BACKUP_ENABLED=true and "
            "DB_BACKUP_CHAT_ID."
        )
        return
    ok = await persistence.backup_database(bot)
    await message.reply(
        "Database snapshot pinned in the backup chat."
        if ok
        else "Snapshot failed or the database exceeds Telegram's 20 MB download limit. "
        "Check the logs."
    )


@dp.message(Command("stats"))
@dp.message(Command("usage"))
async def cmd_stats(message: types.Message, bot: Bot):
    if message.from_user.id != OWNER_ID:
        await message.reply("Access restricted to bot owner.")
        return

    text, markup = await build_stats_view(bot, tab="overview")
    await message.reply(text, parse_mode=ParseMode.HTML, reply_markup=markup)

@dp.message(Command("restart"))
async def cmd_restart(message: types.Message, bot: Bot):
    if message.from_user.id != OWNER_ID:
        await message.reply("Access denied. Owner only.")
        return
    # Extract reason from command args
    reason = ""
    if message.text:
        parts = message.text.strip().split(maxsplit=1)
        if len(parts) > 1:
            reason = parts[1].strip()
    # Write restart reason for notification on next startup
    reason_file = os.path.join(os.path.dirname(__file__), "restart_reason.txt")
    try:
        with open(reason_file, "w", encoding="utf-8") as f:
            if reason:
                f.write(f"Manual restart: {reason}")
            else:
                f.write("Manual restart requested by owner")
    except Exception:
        pass
    await message.reply("<b>Restarting streaming server...</b>", parse_mode=ParseMode.HTML)

    async def _delayed_shutdown():
        # Let the polling loop fetch the next batch, which confirms this update
        # to Telegram; otherwise the /restart update would be redelivered and
        # restart the process again in a loop.
        await asyncio.sleep(5)
        if _shutdown_event is not None:
            _shutdown_event.set()

    asyncio.create_task(_delayed_shutdown())

# ==============================================================================
# CALLBACK QUERY HANDLERS
# ==============================================================================

@dp.callback_query(F.data == "fsub:verify")
async def cb_fsub_verify(callback: types.CallbackQuery, bot: Bot | None = None):
    if bot is None:
        bot = callback.bot
    user_id = callback.from_user.id

    await callback.answer("Checking membership...")

    is_member, status = await check_channel_membership(
        bot=bot,
        user_id=user_id,
        bypass_cache=True
    )

    if is_member:
        # Check if user arrived via /start help deep-link
        pending_param = get_and_clear_pending_start_param(user_id)
        if pending_param == "help":
            try:
                await callback.message.delete()
            except Exception:
                try:
                    await callback.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
            await callback.message.answer(
                HELP_MAIN_TEXT,
                parse_mode=ParseMode.HTML,
                reply_markup=build_help_main_keyboard()
            )
            return

        try:
            await callback.message.delete()
        except Exception:
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass
        await send_welcome_screen(bot, user_id)
    else:
        if status in ("left", "kicked") or (status == "restricted" and not is_member):
            await callback.answer(
                "You haven't joined @KayiBots yet. Please join the channel and tap I've Joined.",
                show_alert=True
            )
        else:
            await callback.answer(
                "Membership check unavailable right now. Please try again shortly.",
                show_alert=True
            )

@dp.callback_query(F.data == "home")
async def cb_home(callback: types.CallbackQuery, bot: Bot | None = None):
    if bot is None:
        bot = callback.bot
    user_id = callback.from_user.id
    if callback.message.video:
        try:
            await callback.message.edit_caption(
                caption=WELCOME_CAPTION,
                parse_mode=ParseMode.HTML,
                reply_markup=build_welcome_keyboard()
            )
            await callback.answer()
            return
        except TelegramBadRequest as e:
            if "message is not modified" in str(e).lower():
                await callback.answer()
                return

    try:
        await callback.message.delete()
    except Exception:
        pass
    await send_welcome_screen(bot, user_id)
    await callback.answer()

@dp.callback_query(F.data.startswith("stats:tab:"))
async def cb_stats_tab(query: types.CallbackQuery, bot: Bot):
    if query.from_user.id != OWNER_ID:
        await query.answer("Access restricted to bot owner.", show_alert=True)
        return
    tab = query.data.split(":")[2]
    text, markup = await build_stats_view(bot, tab=tab)
    try:
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except TelegramBadRequest:
        pass
    await query.answer()

@dp.callback_query(F.data.startswith("stats:refresh:"))
async def cb_stats_refresh(query: types.CallbackQuery, bot: Bot):
    if query.from_user.id != OWNER_ID:
        await query.answer("Access restricted to bot owner.", show_alert=True)
        return
    tab = query.data.split(":")[2]
    text, markup = await build_stats_view(bot, tab=tab)
    try:
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except TelegramBadRequest:
        pass
    await query.answer("Metrics refreshed.")

@dp.callback_query(F.data == "help:main")
async def cb_help_main(query: types.CallbackQuery):
    if query.message.video:
        try:
            await query.message.edit_caption(
                caption=HELP_MAIN_TEXT,
                parse_mode=ParseMode.HTML,
                reply_markup=build_help_main_keyboard()
            )
            await query.answer()
            return
        except TelegramBadRequest:
            pass
    try:
        await query.message.edit_text(HELP_MAIN_TEXT, parse_mode=ParseMode.HTML, reply_markup=build_help_main_keyboard())
    except TelegramBadRequest:
        pass
    await query.answer()

@dp.callback_query(F.data.startswith("help:sec:"))
async def cb_help_section(query: types.CallbackQuery):
    sec_key = query.data.split(":")[2]
    legacy_map = {
        "streaming": "downloads",
        "troubleshoot": "issues",
        "manage": "start"
    }
    resolved_key = legacy_map.get(sec_key, sec_key)
    text = HELP_SECTIONS.get(resolved_key)
    if not text:
        await query.answer("Section not found.", show_alert=True)
        return
    if query.message.video:
        try:
            await query.message.edit_caption(
                caption=text,
                parse_mode=ParseMode.HTML,
                reply_markup=build_help_subpage_keyboard()
            )
            await query.answer()
            return
        except TelegramBadRequest:
            pass
    try:
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=build_help_subpage_keyboard())
    except TelegramBadRequest:
        pass
    await query.answer()

@dp.callback_query(F.data.startswith("help:tab:"))
async def cb_help_tab(query: types.CallbackQuery):
    tab = query.data.split(":")[2]
    text, markup = build_help_view(tab=tab)
    if query.message.video:
        try:
            await query.message.edit_caption(caption=text, parse_mode=ParseMode.HTML, reply_markup=markup)
            await query.answer()
            return
        except TelegramBadRequest:
            pass
    try:
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except TelegramBadRequest:
        pass
    await query.answer()

@dp.callback_query(F.data.startswith("show_files_"))
async def callback_show_files(query: types.CallbackQuery):
    if query.from_user.id != OWNER_ID:
        await query.answer("Access restricted to bot owner.", show_alert=True)
        return
    page = int(query.data.split("_")[2])
    text, markup = await build_files_catalog(page=page)
    try:
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except TelegramBadRequest:
        pass
    await query.answer()

@dp.callback_query(F.data == "user:myfiles")
async def callback_user_myfiles(query: types.CallbackQuery):
    await query.answer()
    await cmd_myfiles(query.message)

@dp.callback_query(F.data.startswith("info_file_"))
async def callback_info_file(query: types.CallbackQuery):
    disp_id = query.data.split("_")[2]
    await query.answer()
    await send_file_info_card(query.message, disp_id)

@dp.callback_query(F.data.startswith("del:ask:"))
async def cb_delete_ask(callback: types.CallbackQuery):
    disp_id = callback.data.split(":")[2]
    record = await db.get_file_by_id_or_token(disp_id)
    if not record:
        await callback.answer("File record not found or already deleted.", show_alert=True)
        return

    # Check permission
    if callback.from_user.id != record["user_id"] and callback.from_user.id != OWNER_ID:
        await callback.answer("⚠️ You can only delete your own uploads.", show_alert=True)
        return

    confirm_markup = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="⚠️ Confirm Delete 🗑️", callback_data=f"del:confirm:{disp_id}", style="danger"),
            InlineKeyboardButton(text="Cancel ↩️", callback_data=f"del:cancel:{disp_id}")
        ]
    ])

    try:
        await callback.message.edit_reply_markup(reply_markup=confirm_markup)
    except TelegramBadRequest:
        pass
    await callback.answer("Confirm deletion?")

@dp.callback_query(F.data.startswith("del:cancel:"))
async def cb_delete_cancel(callback: types.CallbackQuery):
    disp_id = callback.data.split(":")[2]
    record = await db.get_file_by_id_or_token(disp_id)
    if not record:
        await callback.answer("File record not found.", show_alert=True)
        return

    srv_url = get_server_url()
    watch_url = f"{srv_url}/watch/{disp_id}"
    dl_url = f"{srv_url}/dl/{disp_id}"
    original_markup = build_file_markup(watch_url, dl_url, disp_id)

    try:
        await callback.message.edit_reply_markup(reply_markup=original_markup)
    except TelegramBadRequest:
        pass
    await callback.answer("Deletion cancelled.")

@dp.callback_query(F.data.startswith("del:confirm:"))
async def cb_delete_confirm(callback: types.CallbackQuery):
    disp_id = callback.data.split(":")[2]
    record = await db.get_file_by_id_or_token(disp_id)
    if not record:
        await callback.answer("File was already deleted.", show_alert=True)
        try:
            await callback.message.delete()
        except TelegramBadRequest:
            pass
        return

    # Check permission
    if callback.from_user.id != record["user_id"] and callback.from_user.id != OWNER_ID:
        await callback.answer("⚠️ You can only delete your own uploads.", show_alert=True)
        return

    await db.delete_file_by_id_or_token(disp_id)
    try:
        await callback.message.delete()
    except TelegramBadRequest:
        pass
    await callback.answer("🗑️ Streaming link deleted successfully!", show_alert=True)

# ==============================================================================
# MEDIA UPLOAD HANDLER
# ==============================================================================

@dp.message(F.video | F.document | F.audio | F.voice | F.animation)
async def handle_media_file(message: types.Message):
    user_id = message.from_user.id

    # Anti-abuse rate limit
    within_limit = await db.check_rate_limit(user_id, limit=5)
    if not within_limit:
        await message.reply("⏳ <b>Rate Limit:</b> You are sending files too fast. Please wait 1 minute.", parse_mode=ParseMode.HTML)
        return

    # Extract media file info
    media = message.video or message.document or message.audio or message.voice or message.animation
    file_id = media.file_id
    file_unique_id = media.file_unique_id
    file_size = getattr(media, "file_size", 0) or 0
    mime_type = getattr(media, "mime_type", "application/octet-stream") or "application/octet-stream"
    
    file_name = getattr(media, "file_name", None)
    if not file_name:
        if message.video:
            file_name = f"video_{file_unique_id[:8]}.mp4"
        elif message.audio:
            file_name = f"audio_{file_unique_id[:8]}.mp3"
        elif message.voice:
            file_name = f"voice_{file_unique_id[:8]}.ogg"
        elif message.animation:
            file_name = f"animation_{file_unique_id[:8]}.mp4"
        else:
            file_name = f"file_{file_unique_id[:8]}.bin"

    # 1. Deduplication Cache Check: If exact same file was already sent, return existing link!
    cached = await db.find_file_by_unique_id(file_unique_id)
    if cached:
        disp_id = cached.get("display_id") or str(cached["id"])
        srv_url = get_server_url()
        watch_url = f"{srv_url}/watch/{disp_id}"
        dl_url = f"{srv_url}/dl/{disp_id}"
        card_text = build_file_card_text(
            file_name=cached["file_name"],
            file_size=cached["file_size"],
            mime_type=cached["mime_type"],
            watch_url=watch_url,
            dl_url=dl_url,
            is_cached=True
        )
        markup = build_file_markup(watch_url, dl_url, disp_id)
        await message.reply(card_text, parse_mode=ParseMode.HTML, reply_markup=markup, link_preview_options=types.LinkPreviewOptions(is_disabled=True))
        return

    # 2. Forward backup to LOG_CHANNEL_ID if configured
    if LOG_CHANNEL_ID:
        try:
            asyncio.create_task(message.forward(chat_id=int(LOG_CHANNEL_ID)))
        except Exception:
            pass

    # 3. Save new record with sequential date format ID: e.g. 21112026001, 21112026002
    token = secrets.token_urlsafe(12)
    record = await db.save_file_record(
        token=token,
        user_id=user_id,
        file_id=file_id,
        file_unique_id=file_unique_id,
        file_name=file_name,
        file_size=file_size,
        mime_type=mime_type
    )

    disp_id = record["display_id"]
    srv_url = get_server_url()
    dl_url = f"{srv_url}/dl/{disp_id}"
    watch_url = f"{srv_url}/watch/{disp_id}"

    # 4. Build Single Clean Response Card (No ID shown on main card)
    card_text = build_file_card_text(
        file_name=file_name,
        file_size=file_size,
        mime_type=mime_type,
        watch_url=watch_url,
        dl_url=dl_url,
        is_cached=False
    )
    markup = build_file_markup(watch_url, dl_url, disp_id)

    await message.reply(
        card_text,
        parse_mode=ParseMode.HTML,
        reply_markup=markup,
        link_preview_options=types.LinkPreviewOptions(is_disabled=True)
    )

# ==============================================================================
# MAIN ENTRYPOINT
# ==============================================================================

async def main():
    global HTTP_SESSION, _shutdown_event
    if not BOT_TOKEN:
        print("\nERROR: BOT_TOKEN is missing in .env!\n")
        sys.exit(1)

    print(f"Launching {BRAND_NAME} Bot...")

    bot = Bot(token=BOT_TOKEN)

    # Start the HTTP server first so /health can gate the deploy. It stays 503
    # (see APP_INITIALIZED) until the database is restored and initialized, so
    # Render does not promote a replacement that cannot serve links.
    server_runner = await start_server()

    # Render's free filesystem is ephemeral: stream.db is lost on every
    # spin-down, restart, or redeploy. Restore the pinned Telegram snapshot
    # before creating the schema so links survive a restart.
    restore_status = await persistence.restore_with_retries(bot)
    if restore_status == "restored":
        print("[db] Restored database from the Telegram backup snapshot.")
    elif restore_status == "error":
        # Do not start with a fresh database here: the next snapshot would
        # overwrite the only recovery point in Telegram.
        try:
            await bot.session.close()
        finally:
            raise RuntimeError(
                "could not restore the database snapshot after retries; "
                "refusing to start with a fresh database"
            )
    elif restore_status == "missing":
        print("[db] No database snapshot found; starting with a fresh database.")

    await db.init_db()

    # Clean expired records on startup
    cleaned = await db.cleanup_expired_files()
    if cleaned > 0:
        print(f"[db] Cleaned {cleaned} expired files on startup.")

    # Deployment health (`/health`) is separate from the mutation gate. Block
    # new HTTP database mutations before we are reachable, and drain in-flight
    # ones, so nothing can change stream.db while we reconcile the snapshot.
    server_module.set_mutations_enabled(False)
    await server_module.drain_mutations()

    # /health becomes 200 here, so Render switches traffic and stops the old
    # instance (SIGTERM ~60 s later). Wait for its final snapshot, then adopt it
    # before polling starts. HTTP mutations stay disabled until adoption ends.
    server_module.APP_INITIALIZED = True
    if persistence.backup_configured() and config.DB_HANDOFF_SECONDS > 0:
        print(
            f"[db] Handoff: waiting {config.DB_HANDOFF_SECONDS}s for the previous "
            f"instance's final snapshot..."
        )
        await asyncio.sleep(config.DB_HANDOFF_SECONDS)
        handoff = "error"
        for attempt in range(1, 4):
            handoff = await persistence.adopt_latest_snapshot(bot)
            if handoff != "error":
                break
            print(f"[backup] Handoff attempt {attempt}/3 failed; retrying")
            await asyncio.sleep(5)
        if handoff == "restored":
            await db.init_db()
            cleaned = await db.cleanup_expired_files()
            print("[db] Adopted the previous instance's final snapshot.")
        elif handoff == "error":
            # Do NOT continue with an earlier snapshot: the next backup would
            # pin it and delete a newer recovery snapshot. Keep writes and
            # backup publication disabled and stop startup.
            server_module.APP_INITIALIZED = False
            print(
                "[db] Could not reconcile the deploy handoff; stopping startup "
                "without publishing a backup."
            )
            try:
                await server_runner.cleanup()
            except Exception:
                pass
            raise RuntimeError("deploy handoff reconciliation failed")

    server_module.set_mutations_enabled(True)

    # Shared HTTP ClientSession
    HTTP_SESSION = aiohttp.ClientSession()

    await setup_bot_commands(bot)
    await send_restart_notification(bot)
    backup_task = asyncio.create_task(persistence.backup_loop(bot))

    print(f"{BRAND_NAME} Bot active. Serving requests with zero-disk RAM chunk streaming.")

    # Graceful shutdown coordination
    _shutdown_event = asyncio.Event()
    shutdown_event = _shutdown_event

    def _signal_handler():
        print(f"[{BRAND_NAME}] Shutdown signal received")
        shutdown_event.set()

    # Register signal handlers for graceful shutdown
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _signal_handler)
        except NotImplementedError:
            # Windows doesn't support add_signal_handler
            pass

    async def _stop_polling(task):
        """Stop aiogram polling and wait for its internal worker to finish."""
        if task is None or task.done():
            return
        try:
            # Signals start_polling to cancel its internal _polling task. Bound the
            # wait too: aiogram waits on its shutdown signal here, so a stalled
            # shutdown callback must not block cleanup forever. Together these
            # waits fit inside the platform shutdown budget.
            await asyncio.wait_for(dp.stop_polling(), timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
        except Exception:
            pass
        try:
            await asyncio.wait_for(task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            pass
        except Exception:
            pass

    try:
        retry_delay = 2
        polling_task = None

        while not shutdown_event.is_set():
            try:
                print(f"[{BRAND_NAME}] Polling Telegram updates...")
                polling_task = asyncio.create_task(
                    dp.start_polling(
                        bot,
                        allowed_updates=dp.resolve_used_update_types(),
                        handle_signals=False,  # We handle signals ourselves
                        # Sequential handlers keep database writes serialized.
                        # stop_polling() cancels the in-flight handler; its
                        # update is unconfirmed and Telegram redelivers it.
                        # Trade-off: a slow handler delays other users.
                        handle_as_tasks=False,
                    )
                )
                stop_wait = asyncio.create_task(shutdown_event.wait())
                # Wait for either polling to finish or shutdown signal.
                await asyncio.wait(
                    {polling_task, stop_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if shutdown_event.is_set():
                    await _stop_polling(polling_task)
                    break
                if not stop_wait.done():
                    stop_wait.cancel()
                    try:
                        await stop_wait
                    except asyncio.CancelledError:
                        pass
                # Polling task completed on its own.
                if polling_task.done():
                    exc = polling_task.exception()
                    if exc:
                        raise exc
                    break
            except asyncio.CancelledError:
                break
            except Exception as e:
                if shutdown_event.is_set():
                    break
                print(f"[{BRAND_NAME}] Polling hiccup: {e}. Resuming in {retry_delay}s...")
                try:
                    await asyncio.wait_for(shutdown_event.wait(), timeout=retry_delay)
                except asyncio.TimeoutError:
                    pass
                retry_delay = min(int(retry_delay * 1.5) + 1, 30)
    finally:
        print(f"[{BRAND_NAME}] Shutting down...")
        if backup_task and not backup_task.done():
            backup_task.cancel()
            try:
                await backup_task
            except (asyncio.CancelledError, Exception):
                pass
        # Stop accepting updates first. Handlers run sequentially, and
        # stop_polling() cancels the in-flight one; its update is not confirmed
        # and Telegram redelivers it after restart.
        await _stop_polling(polling_task)
        # Block new HTTP database mutations and drain in-flight ones before
        # copying stream.db, then stop accepting HTTP requests entirely.
        server_module.set_mutations_enabled(False)
        await asyncio.sleep(0.5)
        await server_module.drain_mutations()
        try:
            await server_runner.cleanup()
        except Exception:
            pass
        # Best-effort final snapshot so the most recent links survive a restart.
        # Keep this bounded: the platform kills the process after the shutdown
        # deadline configured in render.yaml. No DB mutations can occur now.
        try:
            await asyncio.wait_for(persistence.backup_database(bot), timeout=20)
        except Exception as exc:
            print(f"[backup] Final snapshot skipped: {exc}")
        if HTTP_SESSION and not HTTP_SESSION.closed:
            await HTTP_SESSION.close()
        try:
            await bot.session.close()
        except Exception:
            pass
        print(f"[{BRAND_NAME}] Shutdown complete.")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        print("\nBot shutting down safely...")
