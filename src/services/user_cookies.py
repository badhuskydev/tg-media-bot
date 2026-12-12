"""Per-user cookie files (/cookies).

Each user can store a Netscape-format cookies.txt, used for their own
downloads instead of the global COOKIES_FILE. Files live in USER_COOKIES_DIR
as ``<telegram_user_id>.txt`` with mode 600. Nothing here ever logs or returns
cookie values; ``status`` only reports domains and counts.

For a download, ``check_out`` copies the user's file into the task's temp dir
(yt-dlp and gallery-dl write refreshed cookies back to the file they were
given), and ``check_in`` copies the refreshed copy back afterwards, unless the
user replaced or deleted their file in the meantime.
"""

import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..config import get_settings
from ..utils.logger import get_logger

logger = get_logger()

# Largest cookies.txt accepted. Real exports are a few KB to a few hundred KB.
MAX_COOKIE_FILE_BYTES = 1024 * 1024

_NETSCAPE_HEADERS = ("# netscape http cookie file", "# http cookie file")
_HTTPONLY_PREFIX = "#HttpOnly_"

# /cookies <site> <cookie string>: short site name -> cookie domains.
SITE_DOMAINS: Dict[str, Tuple[str, ...]] = {
    "reddit": (".reddit.com",),
    "instagram": (".instagram.com",),
    "x": (".x.com", ".twitter.com"),
    "twitter": (".x.com", ".twitter.com"),
    "tiktok": (".tiktok.com",),
    "youtube": (".youtube.com",),
    "bluesky": (".bsky.app",),
}

# Expiry written for cookies pasted as a Cookie header (which carries none).
_PASTED_COOKIE_TTL = 365 * 24 * 3600

_HEADER = "# Netscape HTTP Cookie File\n"


class CookieFormatError(ValueError):
    """The uploaded/pasted cookies aren't in a usable format."""


def _is_cookie_line(line: str) -> bool:
    """A Netscape cookie line: 7 tab-separated fields, with a domain, a
    TRUE/FALSE flag pair, a numeric expiry, and a name."""
    fields = line.split("\t")
    if len(fields) != 7:
        return False
    domain, subdomains, _path, secure, expiry, name, _value = fields
    return (
        bool(domain)
        and subdomains.upper() in ("TRUE", "FALSE")
        and secure.upper() in ("TRUE", "FALSE")
        and expiry.lstrip("-").isdigit()
        and bool(name)
    )


def _cookie_lines(text: str) -> List[str]:
    """The cookie lines of a cookies.txt (``#HttpOnly_`` lines included)."""
    out = []
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if line.startswith(_HTTPONLY_PREFIX):
            out.append(line)
        elif line.strip() and not line.lstrip().startswith("#"):
            out.append(line)
    return out


def validate_netscape(data: bytes) -> str:
    """Return the file as text if it's a Netscape cookies.txt, else raise
    CookieFormatError. Every non-comment line must be a cookie line, and the
    file must have the Netscape header or at least one cookie."""
    if len(data) > MAX_COOKIE_FILE_BYTES:
        raise CookieFormatError("file is too large to be a cookies.txt")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise CookieFormatError("file isn't text")

    lines = _cookie_lines(text)
    bad = [l for l in lines if not _is_cookie_line(l.removeprefix(_HTTPONLY_PREFIX))]
    if bad:
        raise CookieFormatError(
            "not a Netscape cookies.txt (expected 7 tab-separated fields per cookie)")
    if not lines:
        has_header = any(
            l.strip().lower().startswith(_NETSCAPE_HEADERS) for l in text.splitlines()[:5])
        raise CookieFormatError(
            "the file has no cookies in it" if has_header
            else "not a Netscape cookies.txt")
    return text


def _line_domain(line: str) -> str:
    return line.removeprefix(_HTTPONLY_PREFIX).split("\t", 1)[0].strip().lstrip(".").lower()


def cookie_domains(text: str) -> Dict[str, int]:
    """{domain: cookie count} for a cookies.txt, without any values."""
    counts: Dict[str, int] = {}
    for line in _cookie_lines(text):
        d = _line_domain(line)
        if d:
            counts[d] = counts.get(d, 0) + 1
    return dict(sorted(counts.items()))


def parse_cookie_header(header: str) -> List[Tuple[str, str]]:
    """Parse a browser Cookie header ("a=1; b=2") into (name, value) pairs.
    Raises CookieFormatError if it doesn't parse."""
    pairs = []
    for part in (header or "").strip().split(";"):
        part = part.strip()
        if not part:
            continue
        name, sep, value = part.partition("=")
        name, value = name.strip(), value.strip()
        if not sep or not name or any(c in name for c in " \t\r\n,\"="):
            # Never echo the input back: it's a secret.
            raise CookieFormatError("expected name=value pairs separated by semicolons")
        if any(c in value for c in "\t\r\n"):
            raise CookieFormatError("cookie values can't contain tabs or line breaks")
        pairs.append((name, value))
    if not pairs:
        raise CookieFormatError("no name=value pairs found")
    return pairs


def _matches_domain(line_domain: str, domains: Tuple[str, ...]) -> bool:
    for d in domains:
        d = d.lstrip(".").lower()
        if line_domain == d or line_domain.endswith("." + d):
            return True
    return False


def merge_header_cookies(existing: str, domains: Tuple[str, ...],
                         pairs: List[Tuple[str, str]], now: Optional[float] = None) -> str:
    """A cookies.txt with ``existing``'s cookies for other domains kept, its
    cookies for ``domains`` (and their subdomains) dropped, and ``pairs``
    written for each of ``domains`` (path /, secure, 1-year expiry)."""
    kept = [l for l in _cookie_lines(existing or "")
            if not _matches_domain(_line_domain(l), domains)]
    expiry = int((now if now is not None else time.time()) + _PASTED_COOKIE_TTL)
    new = [
        "\t".join((d, "TRUE", "/", "TRUE", str(expiry), name, value))
        for d in domains for name, value in pairs
    ]
    return _HEADER + "".join(l + "\n" for l in kept + new)


def _write_private(path: Path, data: bytes) -> None:
    """Atomically write ``data`` to ``path`` with mode 600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@dataclass
class CookieCheckout:
    """A user's cookie file copied into a task's temp dir for one run."""
    user_id: int
    path: Path          # the temp copy handed to yt-dlp / gallery-dl
    original: bytes     # the user's file as it was when copied


class UserCookieStore:
    def __init__(self, directory: str):
        self.directory = Path(directory) if directory else None

    @property
    def enabled(self) -> bool:
        return self.directory is not None

    def path_for(self, user_id: int) -> Path:
        if self.directory is None:
            raise RuntimeError("USER_COOKIES_DIR is not set")
        return self.directory / f"{int(user_id)}.txt"

    def has(self, user_id: int) -> bool:
        return self.enabled and self.path_for(user_id).is_file()

    def read(self, user_id: int) -> str:
        if not self.has(user_id):
            return ""
        return self.path_for(user_id).read_text(encoding="utf-8", errors="replace")

    def save(self, user_id: int, data: bytes) -> Dict[str, int]:
        """Validate and store an uploaded cookies.txt. Returns its domains."""
        text = validate_netscape(data)
        _write_private(self.path_for(user_id), text.encode("utf-8"))
        logger.info("Stored user cookies", user_id=user_id)
        return cookie_domains(text)

    def save_header(self, user_id: int, site: str, header: str) -> Dict[str, int]:
        """Merge a pasted Cookie header for ``site`` into the user's file."""
        domains = SITE_DOMAINS.get((site or "").lower())
        if domains is None:
            raise CookieFormatError(f"unknown site {site!r}")
        pairs = parse_cookie_header(header)
        text = merge_header_cookies(self.read(user_id), domains, pairs)
        _write_private(self.path_for(user_id), text.encode("utf-8"))
        logger.info("Stored pasted user cookies", user_id=user_id, site=site.lower())
        return cookie_domains(text)

    def delete(self, user_id: int) -> bool:
        if not self.has(user_id):
            return False
        self.path_for(user_id).unlink()
        logger.info("Deleted user cookies", user_id=user_id)
        return True

    def status(self, user_id: int) -> Optional[Dict[str, int]]:
        """{domain: count} for the user's file, or None if they have none."""
        if not self.has(user_id):
            return None
        return cookie_domains(self.read(user_id))

    def check_out(self, user_id: int, temp_dir: Path) -> Optional[CookieCheckout]:
        """Copy the user's cookie file into ``temp_dir`` for one download.
        None if they have no file. The copy sits in a subdirectory so it can't
        be mistaken for a downloaded file."""
        if not self.has(user_id):
            return None
        try:
            original = self.path_for(user_id).read_bytes()
            copy = Path(temp_dir) / ".cookies" / "cookies.txt"
            _write_private(copy, original)
        except OSError as e:
            logger.warning(f"Could not use user cookies, falling back: {e}", user_id=user_id)
            return None
        return CookieCheckout(user_id=user_id, path=copy, original=original)

    def check_in(self, checkout: CookieCheckout) -> bool:
        """Copy refreshed cookies back to the user's file, then delete the
        temp copy. The copy-back is skipped if the copy is unchanged or no
        longer a valid cookies.txt, or if the user replaced or deleted their
        file during the download. True if written."""
        try:
            return self._copy_back(checkout)
        finally:
            try:
                checkout.path.unlink()
                checkout.path.parent.rmdir()
            except OSError:
                pass

    def _copy_back(self, checkout: CookieCheckout) -> bool:
        try:
            refreshed = checkout.path.read_bytes()
        except OSError:
            return False
        if refreshed == checkout.original:
            return False
        try:
            validate_netscape(refreshed)
        except CookieFormatError:
            logger.warning("Refreshed cookie file is malformed; not saved",
                           user_id=checkout.user_id)
            return False
        target = self.path_for(checkout.user_id)
        try:
            if not target.is_file() or target.read_bytes() != checkout.original:
                return False  # deleted or replaced meanwhile: theirs wins
            _write_private(target, refreshed)
        except OSError as e:
            logger.warning(f"Could not save refreshed cookies: {e}", user_id=checkout.user_id)
            return False
        return True


_store: Optional[UserCookieStore] = None


def get_user_cookie_store() -> UserCookieStore:
    global _store
    if _store is None:
        _store = UserCookieStore(get_settings().user_cookies_dir)
    return _store
