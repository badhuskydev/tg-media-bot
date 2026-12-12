"""Tests for per-user cookies (/cookies): validation, storage, the command,
and how downloads use them (no network, no Telegram)."""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.handlers import BotHandlers
from src.bot.router import _is_cookies_upload_reply
from src.commands.handlers import COOKIES_HELP, CommandHandlers, is_cookies_prompt
from src.downloaders import gallerydl, ytdlp
from src.downloaders.gallerydl import GalleryDlDownloader
from src.downloaders.ytdlp import DownloadResult, YtDlpDownloader
from src.services import user_cookies as uc
from src.services.media_cache import MediaCache
from src.services.user_cookies import (
    CookieFormatError,
    UserCookieStore,
    cookie_domains,
    merge_header_cookies,
    parse_cookie_header,
    validate_netscape,
)
from src.types.download import DownloadTask

GOOD = (
    "# Netscape HTTP Cookie File\n"
    "# comment\n"
    ".reddit.com\tTRUE\t/\tTRUE\t1999999999\treddit_session\tSECRET1\n"
    "#HttpOnly_.x.com\tTRUE\t/\tTRUE\t1999999999\tauth_token\tSECRET2\n"
    "www.reddit.com\tFALSE\t/\tFALSE\t0\tcsv\t2\n"
).encode()

SECRET_VALUES = ("SECRET1", "SECRET2", "abc123")


class TestValidate:
    def test_accepts_netscape_file(self):
        assert validate_netscape(GOOD).startswith("# Netscape")

    def test_accepts_cookie_lines_without_header(self):
        validate_netscape(b".a.com\tTRUE\t/\tFALSE\t0\tn\tv\n")

    def test_accepts_crlf_and_bom(self):
        validate_netscape(b"\xef\xbb\xbf" + GOOD.replace(b"\n", b"\r\n"))

    @pytest.mark.parametrize("data", [
        b'{"cookies": []}',                                   # JSON export
        b"<html><body>hi</body></html>",
        b"reddit_session=abc; other=1",                       # a Cookie header
        b".a.com TRUE / FALSE 0 n v\n",                       # spaces, not tabs
        GOOD + b"garbage line\n",                             # one bad line
        b"# Netscape HTTP Cookie File\n",                     # header only
        b"",
        b"\xff\xfe\x00bin",                                   # not text
        b".a.com\tMAYBE\t/\tFALSE\t0\tn\tv\n",                # bad flag
        b".a.com\tTRUE\t/\tFALSE\tsoon\tn\tv\n",              # bad expiry
    ])
    def test_rejects(self, data):
        with pytest.raises(CookieFormatError):
            validate_netscape(data)

    def test_rejects_oversized(self, monkeypatch):
        monkeypatch.setattr(uc, "MAX_COOKIE_FILE_BYTES", 10)
        with pytest.raises(CookieFormatError, match="too large"):
            validate_netscape(GOOD)

    def test_domains_without_values(self):
        assert cookie_domains(GOOD.decode()) == {"reddit.com": 1, "www.reddit.com": 1, "x.com": 1}


class TestCookieHeader:
    def test_parse(self):
        assert parse_cookie_header(" a=1; b = x=y ;; c=") == [("a", "1"), ("b", "x=y"), ("c", "")]

    @pytest.mark.parametrize("header", ["", "   ", "novalue", "=1", "a b=1", "a=1\tb"])
    def test_rejects(self, header):
        with pytest.raises(CookieFormatError):
            parse_cookie_header(header)

    def test_merge_replaces_site_keeps_others(self):
        out = merge_header_cookies(
            GOOD.decode(), (".reddit.com",), [("reddit_session", "NEW")], now=1_000_000)
        lines = [l for l in out.splitlines() if l and not l.startswith("# ")]
        assert out.startswith("# Netscape HTTP Cookie File\n")
        # Both old reddit lines (domain + subdomain) replaced; x.com kept.
        assert not any("SECRET1" in l or "www.reddit.com" in l for l in lines)
        assert any("SECRET2" in l for l in lines)
        assert ".reddit.com\tTRUE\t/\tTRUE\t" + str(1_000_000 + 365 * 24 * 3600) \
            + "\treddit_session\tNEW" in lines
        validate_netscape(out.encode())

    def test_x_writes_both_domains(self):
        out = merge_header_cookies("", uc.SITE_DOMAINS["x"], [("ct0", "1")])
        assert set(cookie_domains(out)) == {"x.com", "twitter.com"}


@pytest.fixture
def store(tmp_path):
    return UserCookieStore(str(tmp_path / "cookies"))


class TestStore:
    def test_disabled_without_dir(self):
        s = UserCookieStore("")
        assert not s.enabled and not s.has(1) and s.status(1) is None

    def test_save_status_delete(self, store):
        assert store.status(42) is None
        store.save(42, GOOD)
        path = store.path_for(42)
        assert path.name == "42.txt" and path.read_bytes() == GOOD
        assert store.status(42) == cookie_domains(GOOD.decode())
        assert store.delete(42) and not path.exists()
        assert not store.delete(42)

    @pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
    def test_mode_600(self, store):
        store.save(42, GOOD)
        assert (store.path_for(42).stat().st_mode & 0o777) == 0o600

    def test_invalid_upload_not_stored(self, store):
        with pytest.raises(CookieFormatError):
            store.save(42, b"<html>")
        assert not store.has(42)

    def test_save_header_merges(self, store):
        store.save(42, GOOD)
        store.save_header(42, "Reddit", "reddit_session=abc123")
        text = store.read(42)
        assert "abc123" in text and "SECRET2" in text and "SECRET1" not in text

    def test_save_header_unknown_site(self, store):
        with pytest.raises(CookieFormatError, match="unknown site"):
            store.save_header(42, "myspace", "a=1")
        assert not store.has(42)


class TestCheckoutCheckin:
    REFRESHED = GOOD.replace(b"SECRET1", b"ROTATED")

    def test_no_file_no_checkout(self, store, tmp_path):
        assert store.check_out(42, tmp_path / "task") is None

    def test_copy_in_subdir(self, store, tmp_path):
        store.save(42, GOOD)
        co = store.check_out(42, tmp_path / "task")
        assert co.path.parent == tmp_path / "task" / ".cookies"
        assert co.path.read_bytes() == GOOD

    def test_refreshed_cookies_copied_back(self, store, tmp_path):
        store.save(42, GOOD)
        co = store.check_out(42, tmp_path / "task")
        co.path.write_bytes(self.REFRESHED)  # what yt-dlp does on exit
        assert store.check_in(co)
        assert store.path_for(42).read_bytes() == self.REFRESHED

    def test_unchanged_not_written(self, store, tmp_path):
        store.save(42, GOOD)
        co = store.check_out(42, tmp_path / "task")
        assert not store.check_in(co)

    def test_deleted_meanwhile_not_resurrected(self, store, tmp_path):
        store.save(42, GOOD)
        co = store.check_out(42, tmp_path / "task")
        co.path.write_bytes(self.REFRESHED)
        store.delete(42)
        assert not store.check_in(co) and not store.has(42)

    def test_replaced_meanwhile_kept(self, store, tmp_path):
        store.save(42, GOOD)
        co = store.check_out(42, tmp_path / "task")
        co.path.write_bytes(self.REFRESHED)
        newer = b".new.com\tTRUE\t/\tFALSE\t0\tn\tv\n"
        store.save(42, newer)
        assert not store.check_in(co)
        assert store.path_for(42).read_bytes() == newer

    def test_malformed_refresh_not_written(self, store, tmp_path):
        store.save(42, GOOD)
        co = store.check_out(42, tmp_path / "task")
        co.path.write_bytes(b"truncated garbage")
        assert not store.check_in(co)
        assert store.path_for(42).read_bytes() == GOOD


class TestDownloaderCookies:
    async def test_ytdlp_override_only_during_download(self, monkeypatch):
        d = YtDlpDownloader()
        d.settings = SimpleNamespace(cookies_file="", use_browser_cookies=False)
        seen = []

        async def fake_download(*_a, **_kw):
            seen.append(d._cookie_args())
            return DownloadResult(success=True)

        monkeypatch.setattr(d, "_download", fake_download)
        await d.download("https://x.com/a/status/1", Path("."), cookies_file="/t/c.txt")
        assert seen == [["--cookies", "/t/c.txt"]]
        assert d._cookie_args() == []  # not leaked past the download

    def test_ytdlp_user_file_wins_over_global(self, tmp_path):
        d = YtDlpDownloader()
        g = tmp_path / "global.txt"
        g.write_text("x")
        d.settings = SimpleNamespace(cookies_file=str(g), use_browser_cookies=True,
                                     browser_name="firefox")
        token = ytdlp._COOKIES_OVERRIDE.set("/t/user.txt")
        try:
            assert d._cookie_args() == ["--cookies", "/t/user.txt"]
        finally:
            ytdlp._COOKIES_OVERRIDE.reset(token)
        assert d._cookie_args() == ["--cookies", str(g)]

    def test_gallerydl_uses_user_file(self, tmp_path):
        g = GalleryDlDownloader()
        g.settings = SimpleNamespace(cookies_file="", download_timeout=30)
        user = tmp_path / "user.txt"
        user.write_text("x")
        cmd = g._build_command(["gallery-dl"], "https://x", tmp_path, str(user))
        assert cmd[cmd.index("--cookies") + 1] == str(user)

    async def test_gallerydl_listing_never_writes_cookies(self, monkeypatch, tmp_path):
        monkeypatch.setattr(gallerydl, "_gallery_dl_command", lambda: ["gallery-dl"])
        g = GalleryDlDownloader()
        g.settings = SimpleNamespace(cookies_file="", download_timeout=30)
        user = tmp_path / "user.txt"
        user.write_text("x")
        calls = []

        class P:
            returncode = 0

            async def communicate(self):
                return b"[]", b""

        async def fake_exec(*cmd, **_kw):
            calls.append(list(cmd))
            return P()

        monkeypatch.setattr(gallerydl.asyncio, "create_subprocess_exec", fake_exec)
        await g.list_media("https://x.com/a/status/1", str(user))
        cmd = calls[0]
        assert cmd[cmd.index("--cookies") + 1] == str(user)
        assert "extractor.cookies-update=false" in cmd


# --- /cookies command -------------------------------------------------------

def _msg(text=None, chat_type="private", document=None, caption=None, reply_to=None):
    return SimpleNamespace(
        text=text, caption=caption, document=document, reply_to_message=reply_to,
        chat=SimpleNamespace(id=7, type=chat_type),
        from_user=SimpleNamespace(id=42, is_bot=False),
        answer=AsyncMock(), delete=AsyncMock(),
    )


def _replies(m):
    return [c.args[0] for c in m.answer.await_args_list]


@pytest.fixture
def cmd(store, monkeypatch):
    monkeypatch.setattr(uc, "_store", store)
    bot = MagicMock()
    bot.get_file = AsyncMock()
    bot.download_file = AsyncMock()
    return CommandHandlers(bot)


def _no_secrets(m):
    for r in _replies(m):
        for s in SECRET_VALUES:
            assert s not in r


class TestCookiesCommand:
    async def test_group_refused_and_deleted(self, cmd, store):
        m = _msg("/cookies reddit reddit_session=abc123", chat_type="supergroup")
        await cmd.cmd_cookies(m)
        m.delete.assert_awaited_once()
        assert "only works in a private chat" in _replies(m)[0]
        assert not store.has(42)

    async def test_group_delete_failure_says_so(self, cmd):
        m = _msg("/cookies", chat_type="group")
        m.delete = AsyncMock(side_effect=RuntimeError("not enough rights"))
        await cmd.cmd_cookies(m)
        assert "delete it yourself" in _replies(m)[0]

    async def test_bare_command_shows_help(self, cmd):
        m = _msg("/cookies")
        await cmd.cmd_cookies(m)
        assert _replies(m) == [COOKIES_HELP]
        m.delete.assert_not_awaited()

    async def test_disabled(self, cmd, monkeypatch):
        monkeypatch.setattr(uc, "_store", UserCookieStore(""))
        m = _msg("/cookies x ct0=abc123")
        await cmd.cmd_cookies(m)
        m.delete.assert_awaited_once()
        assert "aren't enabled" in _replies(m)[0]

    async def test_status_lists_domains_not_values(self, cmd, store):
        m = _msg("/cookies status")
        await cmd.cmd_cookies(m)
        assert "no cookies stored" in _replies(m)[0]

        store.save(42, GOOD)
        m = _msg("/cookies status")
        await cmd.cmd_cookies(m)
        assert "reddit.com (1)" in _replies(m)[0] and "x.com (1)" in _replies(m)[0]
        _no_secrets(m)

    async def test_delete(self, cmd, store):
        store.save(42, GOOD)
        m = _msg("/cookies delete")
        await cmd.cmd_cookies(m)
        assert not store.has(42) and "deleted" in _replies(m)[0]

    async def test_paste_saved_and_deleted(self, cmd, store):
        m = _msg("/cookies instagram sessionid=abc123; csrftoken=zz")
        await cmd.cmd_cookies(m)
        m.delete.assert_awaited_once()
        assert store.status(42) == {"instagram.com": 2}
        assert "instagram.com" in _replies(m)[0]
        _no_secrets(m)

    @pytest.mark.parametrize("text,expect", [
        ("/cookies myspace a=abc123", "Unknown site"),
        ("/cookies reddit", "No cookie string"),
        ("/cookies reddit abc123", "Couldn't read that cookie string"),
    ])
    async def test_paste_errors_delete_and_explain(self, cmd, store, text, expect):
        m = _msg(text)
        await cmd.cmd_cookies(m)
        m.delete.assert_awaited_once()
        reply = _replies(m)[0]
        assert expect in reply and COOKIES_HELP in reply
        assert not store.has(42)
        _no_secrets(m)

    async def test_upload_via_caption(self, cmd, store):
        cmd.bot.get_file.return_value = SimpleNamespace(file_path="documents/file_1.txt")
        cmd.bot.download_file.return_value = SimpleNamespace(read=lambda: GOOD)
        m = _msg(caption="/cookies", document=SimpleNamespace(file_id="F", file_size=len(GOOD)))
        await cmd.cmd_cookies(m)
        assert store.path_for(42).read_bytes() == GOOD
        m.delete.assert_awaited_once()
        assert "saved" in _replies(m)[0]
        _no_secrets(m)

    async def test_upload_rejected(self, cmd, store):
        cmd.bot.get_file.return_value = SimpleNamespace(file_path="documents/file_1.txt")
        cmd.bot.download_file.return_value = SimpleNamespace(read=lambda: b'{"json": 1}')
        m = _msg(document=SimpleNamespace(file_id="F", file_size=11))
        await cmd.cmd_cookies(m)
        assert not store.has(42)
        m.delete.assert_awaited_once()
        assert "isn't a usable cookies file" in _replies(m)[0]

    async def test_upload_too_big_not_downloaded(self, cmd, store):
        m = _msg(caption="/cookies", document=SimpleNamespace(file_id="F", file_size=10**8))
        await cmd.cmd_cookies(m)
        cmd.bot.get_file.assert_not_awaited()
        assert not store.has(42)

    async def test_upload_local_api_server_path(self, cmd, store, tmp_path):
        """TELEGRAM_LOCAL: getFile gives a server-disk path; read it, then
        remove the server's copy."""
        served = tmp_path / "bot-api" / "documents" / "file_3.txt"
        served.parent.mkdir(parents=True)
        served.write_bytes(GOOD)
        posix = "/" + served.as_posix().lstrip("/")
        cmd.bot.get_file.return_value = SimpleNamespace(file_path=posix)
        import src.commands.handlers as ch
        real_path = ch.Path
        ch.Path = lambda p: served if p == posix else real_path(p)
        try:
            await cmd.cmd_cookies(_msg(caption="/cookies",
                                       document=SimpleNamespace(file_id="F", file_size=len(GOOD))))
        finally:
            ch.Path = real_path
        assert store.path_for(42).read_bytes() == GOOD
        assert not served.exists()
        cmd.bot.download_file.assert_not_awaited()

    async def test_upload_local_api_server_not_mounted(self, cmd, store):
        cmd.bot.get_file.return_value = SimpleNamespace(
            file_path="/var/lib/telegram-bot-api/nope/documents/file_9.txt")
        m = _msg(caption="/cookies", document=SimpleNamespace(file_id="F", file_size=10))
        await cmd.cmd_cookies(m)
        assert "mount its data volume" in _replies(m)[0]
        m.delete.assert_awaited_once()


class TestReplyDetection:
    def test_prompts(self):
        bot_reply = SimpleNamespace(text=COOKIES_HELP, caption=None,
                                    from_user=SimpleNamespace(is_bot=True))
        own = SimpleNamespace(text="/cookies", caption=None,
                              from_user=SimpleNamespace(is_bot=False))
        other = SimpleNamespace(text="hello 🍪", caption=None,
                                from_user=SimpleNamespace(is_bot=False))
        assert is_cookies_prompt(bot_reply) and is_cookies_prompt(own)
        assert not is_cookies_prompt(other) and not is_cookies_prompt(None)

    def test_router_filter_needs_a_document(self):
        own = SimpleNamespace(text="/cookies", caption=None,
                              from_user=SimpleNamespace(is_bot=False))
        assert _is_cookies_upload_reply(SimpleNamespace(document=object(), reply_to_message=own))
        assert not _is_cookies_upload_reply(SimpleNamespace(document=None, reply_to_message=own))
        assert not _is_cookies_upload_reply(SimpleNamespace(document=object(), reply_to_message=None))


# --- the download pipeline -------------------------------------------------

class TestDownloadPipeline:
    URL = "https://www.instagram.com/p/abc/"

    @pytest.fixture
    def handlers(self, tmp_path, store):
        bot = MagicMock()
        bot.send_message = AsyncMock()
        h = BotHandlers(bot=bot)
        h.settings = SimpleNamespace(temp_dir=tmp_path / "tasks", upload_limit_mb=50)
        h.cache = MediaCache("")
        h.user_cookies = store
        h.queue = MagicMock(slots_busy=MagicMock(return_value=False), acquire_slot=AsyncMock())
        video = tmp_path / "v.mp4"
        video.write_bytes(b"v")
        self.seen = {}

        async def fake_download(task, temp_dir, on_progress, cookies_file=None):
            self.seen["cookies_file"] = cookies_file
            if cookies_file:
                self.seen["contents"] = Path(cookies_file).read_bytes()
                # yt-dlp rotates a cookie on exit
                Path(cookies_file).write_bytes(GOOD.replace(b"SECRET1", b"ROTATED"))
            return DownloadResult(success=True, output_path=video, file_size=1, platform="instagram")

        h._download = fake_download
        h.uploader = MagicMock(upload_media=AsyncMock(return_value=SimpleNamespace(
            video=SimpleNamespace(file_id="V", width=1, height=1, duration=1),
            audio=None, animation=None, document=None, photo=None)))
        return h

    async def _run(self, h):
        task = DownloadTask(task_id="t1", user_id=42, url=self.URL)
        await h._process_download_task(task, chat_id=7, status_msg_id=None)

    async def test_user_cookies_used_refreshed_and_not_cached(self, handlers, store):
        store.save(42, GOOD)
        await self._run(handlers)

        path = Path(self.seen["cookies_file"])
        assert path.name == "cookies.txt" and path.parent.name == ".cookies"
        assert self.seen["contents"] == GOOD
        assert b"ROTATED" in store.path_for(42).read_bytes()   # copied back
        assert not path.exists()                                # temp copy cleaned up
        assert handlers.cache.get(self.URL, "auto") is None     # never cached

    async def test_without_user_cookies_global_and_cached(self, handlers):
        await self._run(handlers)
        assert self.seen["cookies_file"] is None
        assert handlers.cache.get(self.URL, "auto")["file_id"] == "V"

    async def test_refreshed_cookies_kept_when_upload_fails(self, handlers, store):
        store.save(42, GOOD)
        handlers.uploader.upload_media = AsyncMock(side_effect=RuntimeError("boom"))
        await self._run(handlers)
        assert b"ROTATED" in store.path_for(42).read_bytes()
