import os
import re
from pathlib import Path

from .config import BASE_DIR, MAX_COOKIE_BYTES

_ALLOWED_COOKIE_DOMAINS = (
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "google.com", "accounts.google.com", "googleapis.com",
)

COOKIES_PATH = BASE_DIR / "cookies.txt"


def parse_netscape(text: str):
    """Return (header_ok, allowed_rows). Raises ValueError on malformed input."""
    if not text:
        raise ValueError("empty cookies")
    if len(text.encode("utf-8")) > MAX_COOKIE_BYTES:
        raise ValueError(f"cookies too large (>{MAX_COOKIE_BYTES} bytes)")

    lines = text.splitlines()
    header_ok = any(
        l.startswith("# Netscape HTTP Cookie File") or
        l.startswith("# HTTP Cookie File")
        for l in lines[:8]
    )
    data = [l for l in lines
            if l and not l.startswith("#") and l.count("\t") >= 6]
    if not data:
        raise ValueError("no cookie rows found (expected tab-separated Netscape rows)")

    rows = []
    for l in data:
        parts = l.split("\t")
        if len(parts) < 7:
            continue
        domain = parts[0].lstrip(".").lower()
        if any(domain == d or domain.endswith("." + d)
               for d in _ALLOWED_COOKIE_DOMAINS):
            rows.append(l)
    if not rows:
        raise ValueError("no youtube/google cookies found in file")
    return header_ok, rows


def write_cookies(text: str, dest: Path = COOKIES_PATH) -> int:
    _h, rows = parse_netscape(text)
    out = (
        "# Netscape HTTP Cookie File\n"
        "# Written by yt-dlp downloader\n"
        "# https://curl.se/docs/http-cookies.html\n\n"
        + "\n".join(rows) + "\n"
    )
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_text(out, encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(dest)
    return len(rows)


def delete_cookies(dest: Path = COOKIES_PATH) -> bool:
    if dest.exists():
        try:
            dest.unlink()
            return True
        except OSError:
            pass
    return False


def inspect() -> dict:
    if not COOKIES_PATH.exists():
        return {"exists": False, "rows": 0,
                "has_sid": False, "has_sapisid": False, "has_login_info": False}
    try:
        text = COOKIES_PATH.read_text(encoding="utf-8")
        _h, rows = parse_netscape(text)
    except Exception as e:
        return {"exists": True, "rows": 0, "error": str(e),
                "has_sid": False, "has_sapisid": False, "has_login_info": False}
    joined = "\n".join(rows)
    return {
        "exists": True,
        "rows": len(rows),
        "has_sid": bool(re.search(r"\tSID\t", joined)),
        "has_sapisid": bool(re.search(r"\tSAPISID\t", joined)),
        "has_login_info": bool(re.search(r"\tLOGIN_INFO\t", joined)),
    }
