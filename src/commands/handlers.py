"""Command handlers for bot commands."""

from pathlib import Path
from typing import Optional

from aiogram import Bot, types
from aiogram.fsm.context import FSMContext

from ..queue import get_queue_manager
from ..services.uploader import UploaderService
from ..types.download import MediaFormat
from ..utils.logger import get_logger

logger = get_logger()


# Supported platforms list
SUPPORTED_PLATFORMS = [
    "YouTube",
    "SoundCloud",
    "Vimeo",
    "TikTok",
    "Twitter/X",
    "Instagram",
    "Reddit",
    "Twitch",
    "And 1000+ more via yt-dlp",
]


COOKIES_HELP = """🍪 Use your own cookies, for posts that need you to be logged in.

Upload: send a Netscape-format cookies.txt with /cookies as its caption, or reply to this message with the file. A browser extension such as "Get cookies.txt LOCALLY" can export one.

Paste: copy one site's Cookie request header from your browser's developer tools (Network tab) and send
/cookies <site> <cookie string>
Sites: reddit, instagram, x, tiktok, youtube, bluesky
Pasting replaces your cookies for that site and keeps the rest.

/cookies status - which sites your cookies cover
/cookies delete - remove your cookies

Your cookies are only used for your own downloads, and those downloads aren't cached for anyone else. Messages carrying cookies are deleted as soon as they're read."""

_COOKIES_DELETE_WORDS = ("delete", "remove", "clear")


async def _delete_message(message: types.Message) -> bool:
    """Best-effort delete (the bot may lack the right in a group)."""
    try:
        await message.delete()
        return True
    except Exception as e:
        logger.info(f"Could not delete message: {e}")
        return False


async def _read_document(bot: Bot, document: types.Document) -> bytes:
    """Download a document the user sent.

    With a local Bot API server (TELEGRAM_LOCAL), getFile returns a path on
    the server's disk instead of a download URL; that volume has to be
    mounted into the bot container at the same path. The server's copy is
    deleted after reading so the cookies don't stay on its disk.
    """
    from ..services.user_cookies import MAX_COOKIE_FILE_BYTES, CookieFormatError

    if document.file_size and document.file_size > MAX_COOKIE_FILE_BYTES:
        raise CookieFormatError("file is too large to be a cookies.txt")
    file = await bot.get_file(document.file_id)
    path = file.file_path or ""
    if path.startswith("/"):
        local = Path(path)
        if not local.is_file():
            raise FileNotFoundError(
                "the local Bot API server's files aren't visible to the bot "
                "(mount its data volume into the bot container)")
        data = local.read_bytes()
        try:
            local.unlink()
        except OSError as e:
            logger.info(f"Could not remove the API server's copy of the file: {e}")
        return data
    buf = await bot.download_file(path)
    return buf.read()


def is_cookies_prompt(message: Optional[types.Message]) -> bool:
    """A message a cookies.txt reply should be read against: the user's own
    /cookies command, or one of the bot's 🍪 replies to it."""
    if message is None:
        return False
    text = message.text or message.caption or ""
    if text.startswith("/cookies"):
        return True
    return bool(message.from_user and message.from_user.is_bot and "🍪" in text)


def _domains_summary(domains: dict, limit: int = 25) -> str:
    names = [f"{d} ({n})" for d, n in domains.items()]
    more = len(names) - limit
    text = ", ".join(names[:limit])
    return text + (f", and {more} more" if more > 0 else "")


class CommandHandlers:
    """Handlers for bot commands."""

    HELP_TEXT = """
<b>Media Downloader Bot</b>

Send me any media URL and I'll download and send it back to you.

<b>Commands:</b>

/start - Start the bot
/help - Show this help
/audio - Switch to audio-only mode (MP3)
/video - Switch to video download mode
/formats &lt;url&gt; - Pick a download quality (buttons)
/cancel &lt;task_id&gt; - Cancel a download
/status - Show your active downloads
/minimal on|off - Toggle minimal UI (default on: no status messages, just the post)
/topic lock|unlock|status - Restrict the bot to one forum topic in this group
/cookies - Use your own cookies for login-only posts (private chat only)

<b>Supported Platforms:</b>
"""

    def __init__(self, bot: Bot):
        self.bot = bot
        self.queue = get_queue_manager()
        self.uploader = UploaderService(bot)

    async def cmd_start(self, message: types.Message):
        """Handle /start command."""
        await message.answer(
            "👋 Welcome to Media Downloader Bot!\n\n"
            "Send me a URL to download media.\n"
            "Use /help for all commands.",
            parse_mode="HTML",
        )

    async def cmd_help(self, message: types.Message):
        """Handle /help command."""
        platforms_text = "\n".join(f"• {p}" for p in SUPPORTED_PLATFORMS)
        await message.answer(
            self.HELP_TEXT + platforms_text,
            parse_mode="HTML",
        )

    async def cmd_audio(self, message: types.Message):
        """Handle /audio command - set audio-only mode."""
        from ..bot.handlers import get_handlers, DownloadState

        user_id = message.from_user.id
        handlers = get_handlers(self.bot)
        user_state = handlers.get_user_state(user_id)
        user_state.preferred_format = MediaFormat.AUDIO

        await message.answer("🎵 Audio-only mode enabled. Downloads will be converted to MP3.")

    async def cmd_video(self, message: types.Message):
        """Handle /video command - set video mode."""
        from ..bot.handlers import get_handlers

        user_id = message.from_user.id
        handlers = get_handlers(self.bot)
        user_state = handlers.get_user_state(user_id)
        user_state.preferred_format = MediaFormat.VIDEO

        await message.answer("🎬 Video mode enabled. Downloads will include video when available.")

    async def cmd_cancel(self, message: types.Message):
        """Handle /cancel command."""
        user_id = message.from_user.id
        args = message.text.split()[1:] if len(message.text.split()) > 1 else []

        if not args:
            await message.answer(
                "Usage: /cancel &lt;task_id&gt;\n\n"
                "Use /status to see active task IDs."
            )
            return

        task_id = args[0]
        from ..bot.handlers import get_handlers
        success = get_handlers(self.bot).cancel_download(task_id, user_id)

        if success:
            await message.answer(f"✅ Task {task_id} cancelled.")
        else:
            await message.answer(
                f"❌ Could not cancel task {task_id}.\n"
                "Make sure the task is yours and still active."
            )

    async def cmd_status(self, message: types.Message):
        """Handle /status command."""
        user_id = message.from_user.id
        summary = self.queue.get_status_summary(user_id)

        await message.answer(f"📊 Your Downloads:\n\n{summary}")

    async def cmd_minimal(self, message: types.Message):
        """Handle /minimal command - toggle minimal UI mode for this chat.

        Minimal mode is on by default: downloads produce no queued/progress/
        "Done!" status messages — just the finished post. ``/minimal off``
        brings the status messages back. Failures are always reported.
        """
        from ..services.minimal_store import get_minimal_store

        store = get_minimal_store()
        chat_id = message.chat.id
        args = message.text.split()[1:] if len(message.text.split()) > 1 else []

        if not args:
            enabled = store.contains(chat_id)
            await message.answer(
                f"Minimal UI mode is currently {'ON' if enabled else 'OFF'} for this chat.\n"
                "Usage: /minimal on|off"
            )
            return

        choice = args[0].lower()
        if choice not in ("on", "off"):
            await message.answer("Usage: /minimal on|off")
            return

        store.set(chat_id, choice == "on")
        if choice == "on":
            await message.answer(
                "🤫 Minimal UI mode enabled. Downloads will be sent with no "
                "status messages — just the finished post."
            )
        else:
            await message.answer("✅ Minimal UI mode disabled. Progress and status messages restored.")

    async def cmd_topic(self, message: types.Message):
        """Handle /topic — restrict the bot to one forum topic in this group.

        /topic lock, sent from inside the desired topic, confines the bot to
        that topic in this chat; every other topic (including "General") is
        then ignored. /topic unlock lifts it. /topic itself is always
        reachable regardless of the current lock, so a chat can't get stuck.
        """
        from ..services.topic_lock import get_topic_lock_store

        chat = message.chat
        if chat.type not in ("group", "supergroup"):
            await message.answer("Topic locking only applies to group chats with forum topics enabled.")
            return

        store = get_topic_lock_store()
        args = message.text.split()[1:] if len(message.text.split()) > 1 else []
        action = args[0].lower() if args else "status"

        if action == "lock":
            if not message.is_topic_message:
                await message.answer(
                    "Send /topic lock from inside the topic you want the bot restricted to "
                    "(this was sent outside a topic, e.g. in \"General\")."
                )
                return
            store.set(chat.id, message.message_thread_id)
            await message.answer(
                f"🔒 Bot restricted to this topic (id {message.message_thread_id}) in this group.\n"
                "Other topics, including General, are now ignored. /topic unlock to undo."
            )
        elif action == "unlock":
            store.clear(chat.id)
            await message.answer("🔓 Topic restriction removed — the bot now responds in every topic here.")
        elif action == "status":
            locked = store.get(chat.id)
            if locked is None:
                await message.answer("No topic restriction set for this group.")
            else:
                await message.answer(f"🔒 Restricted to topic id {locked}.")
        else:
            await message.answer("Usage: /topic lock|unlock|status")

    async def cmd_formats(self, message: types.Message):
        """Handle /formats — show an inline quality picker for a URL."""
        from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
        from ..bot.handlers import get_handlers
        from ..bot.quality import QUALITY_CHOICES

        # Get URL from message text
        parts = message.text.split(maxsplit=1)
        if len(parts) < 2:
            await message.answer(
                "Usage: /formats &lt;url&gt;\n\n"
                "Example: /formats https://youtube.com/watch?v=..."
            )
            return

        url = parts[1].strip()
        handlers = get_handlers(self.bot)

        if not handlers.downloader.validate_url(url):
            await message.answer("❌ Invalid URL.")
            return

        token = handlers.stash_url(url)
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"q:{token}:{value}")]
            for label, value in QUALITY_CHOICES
        ])
        await message.answer("🎚️ Choose a quality:", reply_markup=keyboard)

    async def cmd_cookies(self, message: types.Message):
        """Handle /cookies — store, check, or delete the user's own cookies.

        Private chat only. A cookies.txt arrives as a document captioned
        /cookies, or as a reply to /cookies (or to the bot's 🍪 reply);
        ``/cookies <site> <cookie string>`` merges a pasted Cookie header.
        Any message carrying cookies is deleted once read.
        """
        from ..services.user_cookies import (
            SITE_DOMAINS, CookieFormatError, get_user_cookie_store,
        )

        text = message.text or message.caption or ""
        args = text.split(maxsplit=2)[1:]
        sub = args[0].lower() if args else ""
        document = message.document

        if message.chat.type != "private":
            deleted = await _delete_message(message)
            await message.answer(
                "🍪 /cookies only works in a private chat with me."
                + (" I removed your message so your cookies aren't shared here."
                   if deleted else
                   " I couldn't remove your message here, so please delete it "
                   "yourself if it contains cookies.")
            )
            return

        store = get_user_cookie_store()
        if not store.enabled:
            if document or len(args) >= 2:
                await _delete_message(message)
            await message.answer(
                "🍪 Per-user cookies aren't enabled on this bot (USER_COOKIES_DIR isn't set).")
            return

        user_id = message.from_user.id

        if document is not None:
            try:
                data = await _read_document(self.bot, document)
                domains = store.save(user_id, data)
            except CookieFormatError as e:
                await _delete_message(message)
                await message.answer(
                    f"❌ That isn't a usable cookies file: {e}.\n\n{COOKIES_HELP}")
                return
            except Exception as e:
                logger.error(f"Could not read uploaded cookies: {e}", user_id=user_id)
                await _delete_message(message)
                await message.answer(f"❌ Couldn't read that file: {e}")
                return
            await _delete_message(message)
            await message.answer(
                f"✅ Cookies saved and your message deleted.\n"
                f"They cover: {_domains_summary(domains)}")
            return

        if not sub:
            await message.answer(COOKIES_HELP)
            return

        if sub == "status":
            domains = store.status(user_id)
            if domains is None:
                await message.answer(
                    "🍪 You have no cookies stored. Downloads use the bot's shared cookies, "
                    "if any. Send /cookies for how to add yours.")
            elif not domains:
                await message.answer("🍪 You have a cookie file stored, but it has no cookies in it.")
            else:
                await message.answer(
                    f"🍪 Your cookies cover: {_domains_summary(domains)}\n"
                    "They're used for your downloads instead of the bot's shared cookies.")
            return

        if sub in _COOKIES_DELETE_WORDS:
            if store.delete(user_id):
                await message.answer("🗑️ Your cookies are deleted.")
            else:
                await message.answer("🍪 You have no cookies stored.")
            return

        # /cookies <site> <cookie string>: the message carries secrets, so it
        # goes before anything else, even when it can't be used.
        await _delete_message(message)
        if sub not in SITE_DOMAINS:
            await message.answer(
                f"❌ Unknown site \"{args[0][:30]}\". Your message was deleted.\n\n{COOKIES_HELP}")
            return
        if len(args) < 2:
            await message.answer(
                f"❌ No cookie string after \"{sub}\". Your message was deleted.\n\n{COOKIES_HELP}")
            return
        try:
            store.save_header(user_id, sub, args[1])
        except CookieFormatError as e:
            await message.answer(
                f"❌ Couldn't read that cookie string: {e}. Your message was deleted."
                f"\n\n{COOKIES_HELP}")
            return
        sites = ", ".join(d.lstrip(".") for d in SITE_DOMAINS[sub])
        await message.answer(
            f"✅ Cookies for {sites} saved and your message deleted.\n"
            "/cookies status shows everything you have stored.")
