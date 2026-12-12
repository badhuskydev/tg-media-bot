"""Telegram bot handlers for download processing."""

import asyncio
import re
import time
import uuid
from typing import Optional

from aiogram import Bot, types
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter

from ..config import get_settings
from ..downloaders import GalleryDlDownloader, YtDlpDownloader
from ..downloaders.gallerydl import (
    is_no_video_error,
    is_tiktok_photo_error,
    is_tiktok_photo_url,
    is_x_post_url,
)
from ..downloaders.ytdlp import DownloadResult, friendly_error, render_progress_bar
from ..queue import get_queue_manager
from ..services.cleanup import get_cleanup_service
from ..services.media_cache import get_media_cache
from ..services.minimal_store import get_minimal_store
from ..services.user_cookies import get_user_cookie_store
from ..services.uploader import (
    UploaderService,
    cache_entry_from_message,
    cache_entry_from_messages,
    with_flood_retry,
)
from ..types.download import DownloadStatus, MediaFormat
from ..utils.logger import get_logger

logger = get_logger()

# How often the upload heartbeat refreshes the status message (seconds).
_UPLOAD_HEARTBEAT_INTERVAL = 3.0


class DownloadState:
    """User state for download operations."""

    # Per-user format preference
    preferred_format: MediaFormat = MediaFormat.AUTO

    # Track current task being processed
    current_task_id: Optional[str] = None


class BotHandlers:
    """Handlers for bot commands and messages."""

    def __init__(self, bot: Bot):
        self.bot = bot
        self.settings = get_settings()
        self.queue = get_queue_manager()
        self.cleanup = get_cleanup_service()
        self.cache = get_media_cache()
        self.minimal_store = get_minimal_store()
        self.downloader = YtDlpDownloader()
        self.gallery = GalleryDlDownloader()
        self.user_cookies = get_user_cookie_store()
        self.uploader = UploaderService(bot)
        self._user_states: dict[int, DownloadState] = {}
        # task_id -> the background asyncio.Task running the download, so /cancel
        # can actually stop in-flight work (not just flip a status flag).
        self._running_tasks: dict[str, asyncio.Task] = {}
        # short token -> URL, for the inline quality picker (callback_data is
        # capped at 64 bytes, so the URL can't ride along in it).
        self._pending: dict[str, str] = {}
        # Lazily fetched and cached; used to detect @mentions of the bot.
        self._bot_username: Optional[str] = None
        # chat_id -> monotonic time until which Telegram has us flood-limited.
        # Progress/heartbeat edits are skipped until then so they don't eat
        # into the per-chat budget the upload itself needs.
        self._edit_blocked_until: dict[int, float] = {}

    def stash_url(self, url: str) -> str:
        """Store a URL for the quality picker and return a short token."""
        if len(self._pending) > 500:  # crude bound; tokens are short-lived
            self._pending.clear()
        token = uuid.uuid4().hex[:10]
        self._pending[token] = url
        return token

    async def on_quality_choice(self, callback) -> None:
        """Handle an inline quality-picker button press."""
        from .quality import is_valid_choice, quality_params

        data = callback.data or ""
        parts = data.split(":")  # q:<token>:<choice>
        token = parts[1] if len(parts) > 1 else ""
        choice = parts[2] if len(parts) > 2 else ""
        url = self._pending.pop(token, None)

        if not url or not is_valid_choice(choice):
            await callback.answer("This picker has expired — send the link again.", show_alert=True)
            return

        await callback.answer()
        preferred_format, max_height = quality_params(choice)
        label = f"{max_height}p" if max_height else preferred_format.value
        try:
            await callback.message.edit_text(f"✅ Selected: {label}")
        except TelegramAPIError:
            pass
        picker_msg = callback.message
        thread_id = picker_msg.message_thread_id if picker_msg.is_topic_message else None
        await self.enqueue_download(
            chat_id=picker_msg.chat.id,
            user_id=callback.from_user.id,
            url=url,
            preferred_format=preferred_format,
            max_height=max_height,
            message_thread_id=thread_id,
        )

    def get_user_state(self, user_id: int) -> DownloadState:
        """Get or create user state."""
        if user_id not in self._user_states:
            self._user_states[user_id] = DownloadState()
        return self._user_states[user_id]

    def extract_urls(self, text: str) -> list[str]:
        """Extract URLs from text."""
        if not text:
            return []

        url_pattern = r"https?://[^\s<>\[\]{}\"|]+"
        urls = re.findall(url_pattern, text)
        return [u.rstrip(".,;:!?") for u in urls if len(u) < 2048]

    async def process_download(self, message: types.Message, url: str):
        """Process a download request from a plain URL message."""
        user_state = self.get_user_state(message.from_user.id)
        thread_id = message.message_thread_id if message.is_topic_message else None
        await self.enqueue_download(
            chat_id=message.chat.id,
            user_id=message.from_user.id,
            url=url,
            preferred_format=user_state.preferred_format,
            message_thread_id=thread_id,
        )

    async def enqueue_download(
        self,
        chat_id: int,
        user_id: int,
        url: str,
        preferred_format: MediaFormat,
        max_height: Optional[int] = None,
        message_thread_id: Optional[int] = None,
    ):
        """Validate, queue, acknowledge, and spawn a background download.

        Shared by the plain-URL path and the inline quality picker.
        ``message_thread_id`` keeps every reply in the forum topic the
        request came from — without it Telegram posts to "General".
        """
        logger.info("Download request received", user_id=user_id, url=url[:80])

        if not self.downloader.validate_url(url):
            await self.bot.send_message(
                chat_id, "❌ Invalid URL. Please provide a valid media URL.",
                message_thread_id=message_thread_id,
            )
            return

        platform = self.downloader.detect_platform(url)

        task, error = await self.queue.add_task(
            user_id=user_id,
            url=url,
            preferred_format=preferred_format,
            max_height=max_height,
        )
        if not task:
            await self.bot.send_message(chat_id, f"❌ {error}", message_thread_id=message_thread_id)
            return

        task.platform = platform

        minimal = self.minimal_store.contains(chat_id)
        status_msg_id: Optional[int] = None
        if not minimal:
            quality = f"{max_height}p" if max_height else preferred_format.value
            status_msg = await self.bot.send_message(
                chat_id,
                f"⏳ Queued download...\n"
                f"Platform: {platform}\n"
                f"Task ID: `{task.task_id}`\n"
                f"Quality: {quality}",
                parse_mode="Markdown",
                message_thread_id=message_thread_id,
            )
            status_msg_id = status_msg.message_id

        logger.download_started(user_id, url, platform, task.task_id)

        # Process download in background; keep a handle so /cancel can stop it.
        bg = asyncio.create_task(
            self._process_download_task(task, chat_id, status_msg_id, message_thread_id)
        )
        self._running_tasks[task.task_id] = bg
        bg.add_done_callback(
            lambda _t, tid=task.task_id: self._running_tasks.pop(tid, None)
        )

    def cancel_download(self, task_id: str, user_id: int) -> bool:
        """Cancel a queued/running download.

        Marks the task cancelled (ownership-checked by the queue) and, if it's
        already running, cancels its background task so the yt-dlp subprocess is
        killed instead of finishing and uploading anyway.
        """
        if not self.queue.cancel_task(task_id, user_id):
            return False
        bg = self._running_tasks.get(task_id)
        if bg and not bg.done():
            bg.cancel()
        return True

    async def _process_download_task(
        self, task, chat_id: int, status_msg_id: Optional[int],
        message_thread_id: Optional[int] = None,
    ):
        """Background task to process a download.

        In minimal mode ``status_msg_id`` is None: routine progress/status
        edits are skipped so only the finished post appears, but failures are
        still reported (as a new message, since there's no status message to
        edit).
        """
        user_id = task.user_id
        user_state = self.get_user_state(user_id)

        # Create temp directory
        temp_dir = self.settings.temp_dir / task.task_id
        temp_dir.mkdir(parents=True, exist_ok=True)

        slot_acquired = False
        cookies = None  # the user's own cookies (/cookies), copied for this run
        try:
            # Instant re-send if we've already uploaded this URL+format.
            cached = self.cache.get(task.url, task.preferred_format.value)
            if cached:
                try:
                    msg = await self.uploader.send_cached(
                        chat_id, cached, source_url=task.url, platform=task.platform,
                        message_thread_id=message_thread_id,
                    )
                    if msg:
                        if status_msg_id is not None:
                            await self._update_status_message(
                                chat_id, status_msg_id,
                                f"✅ Sent (from cache).\nTask: `{task.task_id}`",
                                final=True,
                            )
                        self.queue.update_task_status(task.task_id, DownloadStatus.COMPLETED)
                        logger.info("Served from cache", task_id=task.task_id, url=task.url[:80])
                        return
                except Exception as e:
                    # Stale file_id (rare) — drop it and download fresh.
                    logger.info(f"Cached file_id unusable, re-downloading: {e}")
                    self.cache.evict(task.url, task.preferred_format.value)

            # Wait for a global download slot (enforces MAX_PARALLEL_DOWNLOADS).
            if self.queue.slots_busy() and status_msg_id is not None:
                await self._update_status_message(
                    chat_id, status_msg_id,
                    f"⏳ Waiting for a free download slot...\nTask: `{task.task_id}`"
                )
            await self.queue.acquire_slot()
            slot_acquired = True

            # The user may have cancelled while we waited for a slot.
            if task.status == DownloadStatus.CANCELLED:
                return

            # Update status
            task.status = DownloadStatus.DOWNLOADING
            if status_msg_id is not None:
                await self._update_status_message(
                    chat_id, status_msg_id,
                    f"📥 Downloading...\nTask: `{task.task_id}`"
                )

            # Live progress (edits the same status message, throttled in the
            # downloader). Works the same in DMs and groups. No-op in minimal
            # mode, where there's no status message to update.
            async def on_progress(info):
                if status_msg_id is None:
                    return
                if info.get("stage") == "process":
                    await self._update_status_message(
                        chat_id, status_msg_id,
                        f"🔄 Processing (merging/encoding)…\nTask: `{task.task_id}`"
                    )
                    return
                bar = render_progress_bar(info["percent"])
                meta = " · ".join(
                    p for p in (info["speed"], f"ETA {info['eta']}" if info["eta"] else "") if p
                )
                text = f"📥 Downloading...\n`{bar}` {info['percent_str']}".rstrip()
                if meta:
                    text += f"\n{meta}"
                text += f"\nTask: `{task.task_id}`"
                await self._update_status_message(chat_id, status_msg_id, text)

            # The requesting user's own cookies (/cookies), if they stored
            # any, replace COOKIES_FILE for this download. A copy goes into the
            # temp dir, since the tools write refreshed cookies back to it.
            cookies = self.user_cookies.check_out(user_id, temp_dir)

            # Download (yt-dlp, falling back to gallery-dl for image posts)
            result = await self._download(
                task, temp_dir, on_progress,
                cookies_file=str(cookies.path) if cookies else None,
            )
            used_user_cookies = cookies is not None
            if cookies is not None:
                self.user_cookies.check_in(cookies)
                cookies = None

            if not result.success:
                await self._notify_error(
                    chat_id, status_msg_id,
                    f"❌ Download failed\n\n{friendly_error(result.error)}",
                    message_thread_id,
                )
                self.queue.update_task_status(
                    task.task_id,
                    DownloadStatus.FAILED,
                    error_message=result.error,
                )
                logger.download_failed(user_id, task.url, task.platform, task.task_id, result.error)
                return

            # Update with result
            task.output_path = result.output_path
            task.file_size = result.file_size
            task.status = DownloadStatus.PROCESSING

            # Upload. The Bot API exposes no upload-progress callback, so run a
            # heartbeat that shows elapsed time + size while it's in flight.
            # Skipped in minimal mode: no status message to update.
            hb = (
                asyncio.create_task(
                    self._upload_heartbeat(chat_id, status_msg_id, task.task_id, result.file_size)
                )
                if status_msg_id is not None
                else None
            )
            platform = result.platform or task.platform
            entry = None
            try:
                if result.files:
                    gallery = await self.uploader.upload_gallery(
                        chat_id=chat_id,
                        files=result.files,
                        source_url=task.url,
                        platform=platform,
                        author=result.author,
                        author_url=result.author_url,
                        message_thread_id=message_thread_id,
                    )
                    upload_result = gallery.messages[0] if gallery.messages else None
                    if gallery.complete:
                        entry = cache_entry_from_messages(gallery.messages)
                    elif upload_result:
                        # Some albums went out, some didn't: say so, and don't
                        # cache a partial post.
                        await self._notify_error(
                            chat_id, None,
                            "⚠️ Some items from this post couldn't be uploaded.",
                            message_thread_id,
                        )
                else:
                    upload_result = await self.uploader.upload_media(
                        chat_id=chat_id,
                        file_path=result.output_path,
                        media_format=task.preferred_format,
                        title=result.title,
                        performer=result.performer,
                        duration=result.duration,
                        thumbnail_path=result.thumbnail_path,
                        source_url=task.url,
                        platform=platform,
                        author=result.author,
                        author_url=result.author_url,
                        source_has_audio=result.source_has_audio,
                        message_thread_id=message_thread_id,
                    )
                    if upload_result:
                        entry = cache_entry_from_message(upload_result)
                        if entry is not None:
                            entry["title"] = entry.get("title") or result.title or ""
                            if result.performer and not entry.get("performer"):
                                entry["performer"] = result.performer
                            if result.duration and not entry.get("duration"):
                                entry["duration"] = int(result.duration)
            finally:
                if hb is not None:
                    hb.cancel()

            if upload_result:
                if status_msg_id is not None:
                    await self._update_status_message(
                        chat_id, status_msg_id,
                        f"✅ Done!\n"
                        f"{result.output_path.name}\n"
                        f"Size: {result.file_size / (1024*1024):.1f}MB",
                        final=True,
                    )
                self.queue.update_task_status(
                    task.task_id,
                    DownloadStatus.COMPLETED,
                    str(result.output_path),
                    result.file_size,
                )
                # Cache the file_id(s) so repeat requests are resent instantly.
                # Not when the user's own cookies were used: the post may be
                # private or login-only, and the cache would resend it to
                # anyone who sends the same link.
                if entry is not None and used_user_cookies:
                    logger.info("Not caching: downloaded with the user's own cookies",
                                task_id=task.task_id)
                elif entry is not None:
                    # So a resend from cache gets the same caption.
                    entry["author"] = result.author
                    entry["author_url"] = result.author_url
                    entry["platform"] = platform
                    self.cache.put(task.url, task.preferred_format.value, entry)
                logger.download_completed(
                    user_id, task.url, task.platform,
                    task.task_id, result.file_size,
                    task.duration or 0,
                )
            else:
                size_mb = result.file_size / (1024 * 1024)
                limit_mb = self.settings.upload_limit_mb
                error_msg = (
                    f"❌ Upload failed.\n"
                    f"File: {result.output_path.name}\n"
                    f"Size: {size_mb:.1f}MB\n\n"
                )
                if size_mb > limit_mb:
                    error_msg += f"This exceeds the {limit_mb}MB upload limit.\n"
                    if limit_mb == 50:
                        error_msg += "Run the bundled Local Bot API Server to raise it to 2GB."
                else:
                    error_msg += "Telegram rejected the file."
                await self._notify_error(chat_id, status_msg_id, error_msg, message_thread_id)
                self.queue.update_task_status(
                    task.task_id,
                    DownloadStatus.FAILED,
                    error_message=f"Upload failed ({size_mb:.1f}MB)",
                )

        except asyncio.CancelledError:
            # /cancel: the download subprocess is killed downstream. Report and
            # re-raise so the cancellation isn't swallowed.
            self.queue.update_task_status(task.task_id, DownloadStatus.CANCELLED)
            await self._notify_error(
                chat_id, status_msg_id, f"🚫 Cancelled.\nTask: `{task.task_id}`",
                message_thread_id,
            )
            raise

        except Exception as e:
            logger.error(f"Download task error: {e}", task_id=task.task_id)
            self.queue.update_task_status(
                task.task_id,
                DownloadStatus.FAILED,
                error_message=str(e),
            )
            await self._notify_error(
                chat_id, status_msg_id, f"❌ Error: {str(e)[:500]}", message_thread_id
            )

        finally:
            # Cancelled or crashed mid-download: still keep refreshed cookies.
            if cookies is not None:
                self.user_cookies.check_in(cookies)
            # Release the global slot if we took one, then clean up temp files.
            if slot_acquired:
                self.queue.release_slot()
            success, count = self.cleanup.cleanup_task_dir(temp_dir)
            logger.cleanup_completed(task.task_id, success, count)

    async def _download(self, task, temp_dir, on_progress, cookies_file=None) -> DownloadResult:
        """Download with yt-dlp, using gallery-dl for what yt-dlp can't do:

        - TikTok photo posts (``/photo/`` links) go straight to gallery-dl;
          yt-dlp has no extractor for them.
        - If yt-dlp reports the post has no video (an image post), or a TikTok
          short link turns out to be a photo post, fall back to gallery-dl.
        - X posts: yt-dlp only fetches the videos, so a post mixing videos and
          photos would lose its photos. A metadata-only gallery-dl listing runs
          alongside the download; if the post has photos, gallery-dl fetches
          the whole post instead. Skipped for /audio and /formats requests,
          since gallery-dl can't honor a format or quality choice.

        If a fallback fails (or gallery-dl isn't installed), the yt-dlp
        result is returned; gallery-dl's own error is only logged.

        ``cookies_file`` (the requesting user's own cookies, if any) goes to
        both yt-dlp and gallery-dl in place of COOKIES_FILE.
        """
        if is_tiktok_photo_url(task.url):
            logger.info("TikTok photo post — using gallery-dl", task_id=task.task_id)
            return await self.gallery.download(task.url, temp_dir, cookies_file=cookies_file)

        photo_check = None
        if (is_x_post_url(task.url)
                and task.preferred_format != MediaFormat.AUDIO
                and not task.max_height):
            photo_check = asyncio.create_task(
                self.gallery.has_photos(task.url, cookies_file=cookies_file))

        try:
            result = await self.downloader.download(
                url=task.url,
                output_dir=temp_dir,
                preferred_format=task.preferred_format,
                progress_callback=on_progress,
                max_height=task.max_height,
                cookies_file=cookies_file,
            )

            if result.success:
                if photo_check is None or not await photo_check:
                    return result
                logger.info("X post mixes videos and photos — using gallery-dl",
                            task_id=task.task_id)
                gallery = await self.gallery.download(task.url, temp_dir, cookies_file=cookies_file)
                if gallery.success:
                    return gallery
                logger.info(f"gallery-dl failed, sending videos only: {gallery.error}",
                            task_id=task.task_id)
                return result

            if not (is_no_video_error(result.error)
                    or is_tiktok_photo_error(task.url, result.error)):
                return result
        finally:
            if photo_check is not None and not photo_check.done():
                photo_check.cancel()

        logger.info("No video in post — trying gallery-dl", task_id=task.task_id)
        gallery = await self.gallery.download(task.url, temp_dir, cookies_file=cookies_file)
        if gallery.success:
            return gallery
        logger.info(f"gallery-dl fallback failed: {gallery.error}", task_id=task.task_id)
        return result

    async def _upload_heartbeat(self, chat_id, status_msg_id, task_id, size_bytes):
        """Edit the status message with elapsed time + size while uploading.

        The Bot API gives no upload-progress callback, so this is a liveness
        indicator (not a real %). Cancelled by the caller when the upload ends.
        """
        size_mb = size_bytes / (1024 * 1024)
        start = time.monotonic()
        while True:
            elapsed = int(time.monotonic() - start)
            suffix = f" {elapsed}s" if elapsed else ""
            await self._update_status_message(
                chat_id, status_msg_id,
                f"📤 Uploading…{suffix} · {size_mb:.0f} MB\nTask: `{task_id}`"
            )
            await asyncio.sleep(_UPLOAD_HEARTBEAT_INTERVAL)

    async def _update_status_message(
        self, chat_id: int, message_id: int, text: str, final: bool = False,
    ):
        """Edit status message.

        Routine progress edits are dropped while the chat is flood-limited.
        ``final`` edits (result/error) instead wait out flood control, since
        losing them would leave the status stuck on a stale progress line.
        """
        if not final and time.monotonic() < self._edit_blocked_until.get(chat_id, 0.0):
            return

        async def edit(parse_mode: Optional[str]):
            await self.bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode=parse_mode,
            )

        try:
            try:
                if final:
                    await with_flood_retry(lambda: edit("Markdown"))
                else:
                    await edit("Markdown")
            except TelegramBadRequest as e:
                # Raw error text (e.g. a path full of underscores) can be
                # invalid Markdown; resend it as plain text instead.
                if "can't parse entities" not in str(e).lower():
                    raise
                await edit(None)
        except TelegramRetryAfter as e:
            self._edit_blocked_until[chat_id] = time.monotonic() + e.retry_after
            logger.debug(f"Status edit flood-limited for {e.retry_after}s")
        except TelegramAPIError as e:
            logger.debug(f"Status edit failed: {type(e).__name__}: {e}")

    async def _notify_error(
        self, chat_id: int, status_msg_id: Optional[int], text: str,
        message_thread_id: Optional[int] = None,
    ):
        """Report a failure: edit the status message if one exists, else send
        a new one. Failures are surfaced even in minimal mode, where there's
        no status message to reuse."""
        if status_msg_id is not None:
            await self._update_status_message(chat_id, status_msg_id, text, final=True)
            return

        async def send(parse_mode: Optional[str]):
            await self.bot.send_message(
                chat_id, text, parse_mode=parse_mode, message_thread_id=message_thread_id
            )

        try:
            try:
                await with_flood_retry(lambda: send("Markdown"))
            except TelegramBadRequest as e:
                if "can't parse entities" not in str(e).lower():
                    raise
                await send(None)
        except TelegramAPIError:
            pass

    async def _get_bot_username(self) -> str:
        """Fetch and cache the bot's @username, for detecting mentions."""
        if self._bot_username is None:
            me = await self.bot.get_me()
            self._bot_username = me.username or ""
        return self._bot_username

    async def _is_addressed(self, message: types.Message) -> bool:
        """Whether the bot was called out directly: a reply to one of its own
        messages, or an @mention — as opposed to ordinary group chatter."""
        reply = message.reply_to_message
        if reply is not None and reply.from_user is not None and reply.from_user.id == self.bot.id:
            return True

        if not message.entities or not message.text:
            return False
        username = await self._get_bot_username()
        if not username:
            return False
        mention = f"@{username}".lower()
        return any(
            e.type == "mention" and message.text[e.offset:e.offset + e.length].lower() == mention
            for e in message.entities
        )

    async def handle_message(self, message: types.Message):
        """Handle regular messages with URLs."""
        urls = self.extract_urls(message.text)
        if urls:
            for url in urls[:3]:  # Limit to 3 URLs per message
                await self.process_download(message, url)
            return

        # No URL: in a group, only nudge back if directly addressed (reply or
        # @mention) — otherwise stay silent so ordinary chatter isn't spammed.
        # DMs are always meant for the bot, so always nudge there.
        if message.chat.type != "private" and not await self._is_addressed(message):
            return

        await message.answer(
            "👋 Send me a URL to download media.\n"
            "Use /help for available commands."
        )

    async def handle_format_command(self, message: types.Message):
        """Handle /formats command to show available formats."""
        urls = self.extract_urls(message.text)
        if not urls:
            await message.answer("Please provide a URL with /formats.\nExample: /formats https://youtube.com/watch?v=...")
            return

        url = urls[0]
        status_msg = await message.answer("🔍 Fetching available formats...")

        formats = await self.downloader.get_formats(url)

        if not formats:
            await self.bot.edit_message_text(
                chat_id=message.chat.id,
                message_id=status_msg.message_id,
                text="❌ Could not fetch formats. The video may not be available.",
            )
            return

        output = self.downloader.format_formats_list(formats)
        await self.bot.edit_message_text(
            chat_id=message.chat.id,
            message_id=status_msg.message_id,
            text=f"```\n{output}\n```",
            parse_mode="Markdown",
        )


_handlers: Optional["BotHandlers"] = None


def get_handlers(bot: Bot) -> BotHandlers:
    """Return the shared handlers instance.

    Must be a singleton: per-user state (e.g. the /audio vs /video format
    preference in ``_user_states``) has to survive across messages. Creating a
    new instance per message would reset every preference before the next
    message arrives.
    """
    global _handlers
    if _handlers is None:
        _handlers = BotHandlers(bot)
    return _handlers
