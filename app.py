#!/usr/bin/env python3
"""Simple YouTube downloader — Flask backend, yt-dlp first."""

import hmac
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

from flask import (
    Flask,
    after_this_request,
    jsonify,
    request,
    send_file,
    send_from_directory,
)

app = Flask(__name__)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    force=True,
)
log = logging.getLogger("ytdl")

YTDLP = shutil.which("yt-dlp")
try:
    from pytubefix import YouTube
    PYTUBEFIX = True
except ImportError:
    YouTube = None
    PYTUBEFIX = False

if YTDLP:
    BACKEND = "yt-dlp"
elif PYTUBEFIX:
    BACKEND = "pytubefix"
else:
    BACKEND = None

MAX_CONCURRENT_DOWNLOADS = int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "2"))
_download_sem = threading.Semaphore(MAX_CONCURRENT_DOWNLOADS)

DOWNLOAD_TIMEOUT = int(os.environ.get("DOWNLOAD_TIMEOUT", "300"))
MAX_DOWNLOAD_BYTES = int(os.environ.get("MAX_DOWNLOAD_BYTES", str(2 * 1024**3)))
MAX_COOKIE_BYTES = int(os.environ.get("MAX_COOKIE_BYTES", str(256 * 1024)))

COOKIE_API_TOKEN = os.environ.get("COOKIE_API_TOKEN", "")

_YT_RE = re.compile(
    r"^(?:https?://)?(?:www\.|m\.)?"
    r"(?:youtube\.com/(?:watch\?v=|shorts/)|youtu\.be/)"
    r"[\w-]{11}(?:[&?].*)?$",
    re.IGNORECASE,
)

_MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".m4a": "audio/mp4",
    ".webm": "video/webm",
    ".opus": "audio/opus",
}

_UA_OK_RE = re.compile(r"^[\x20-\x7e]{20,512}$")

_ALLOWED_COOKIE_DOMAINS = (
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "google.com", "accounts.google.com", "googleapis.com",
)

# Client order used for the default download path (proven to return usable
# formats most often). The /diagnose endpoint probes each client separately.
CLIENT_ORDER_DOWNLOAD = "web_safari,web,android,visionos"
CLIENT_ORDER_PROBE = "web_safari,web,mweb,android,ios,tv,android_vr,visionos"


def sanitize(name) -> str:
    if not isinstance(name, str):
        return "video"
    keep = "-_.() "
    cleaned = "".join(c for c in name if c.isalnum() or c in keep).strip()
    return cleaned[:120] or "video"


def _has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def _js_runtime() -> str:
    for name in ("node", "nodejs", "qjs", "quickjs", "deno", "bun"):
        path = shutil.which(name)
        if path:
            return path
    return ""


def _valid_ua(ua: str) -> bool:
    return bool(ua and _UA_OK_RE.match(ua))


# --------------------------------------------------------------------------
# Cookies
# --------------------------------------------------------------------------

def _parse_netscape_cookies(text: str):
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

    allowed = []
    n = 0
    for l in data:
        parts = l.split("\t")
        if len(parts) < 7:
            continue
        domain = parts[0].lstrip(".").lower()
        if any(domain == d or domain.endswith("." + d)
               for d in _ALLOWED_COOKIE_DOMAINS):
            allowed.append(l)
            n += 1
    if n == 0:
        raise ValueError("no youtube/google cookies found in file")
    return header_ok, allowed


def _write_cookies_file(text: str, dest: Path) -> int:
    _h, rows = _parse_netscape_cookies(text)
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


def _inspect_local_cookies() -> dict:
    """Return a dict describing the local cookies.txt if present."""
    p = Path(__file__).parent / "cookies.txt"
    if not p.exists():
        return {"exists": False, "rows": 0,
                "has_sid": False, "has_sapisid": False, "has_login_info": False}
    try:
        text = p.read_text(encoding="utf-8")
        _h, rows = _parse_netscape_cookies(text)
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


# --------------------------------------------------------------------------
# yt-dlp download
# --------------------------------------------------------------------------

def _ytdlp_download(
    url: str,
    mode: str,
    tmpdir: Path,
    cookies_content: str = "",
    user_agent: str = "",
    visitor_data: str = "",
) -> Path:
    if mode == "audio":
        fmt = "bestaudio[ext=m4a]/bestaudio/best"
    else:
        fmt = (
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "best[vcodec!=none][acodec!=none]/"
            "best"
        )

    out_template = str(tmpdir / "%(title).120B [%(id)s].%(ext)s")

    cmd = [
        YTDLP,
        "--no-playlist",
        "--no-color",
        "--newline",
        "--retries", "5",
        "--fragment-retries", "5",
        "--socket-timeout", "30",
        "-f", fmt,
        "-o", out_template,
        "--restrict-filenames",
        "--no-part",
        "--extractor-args",
        f"youtube:player_client={CLIENT_ORDER_DOWNLOAD}",
        url,
    ]

    if _valid_ua(user_agent):
        cmd += ["--user-agent", user_agent]

    if visitor_data and re.match(r"^[A-Za-z0-9_\-%.=]{10,512}$", visitor_data):
        cmd += ["--extractor-args",
                f"youtube:visitor_data={visitor_data}"]

    if cookies_content:
        try:
            tmp_cookies = tmpdir / "cookies.txt"
            n = _write_cookies_file(cookies_content, tmp_cookies)
            cmd += ["--cookies", str(tmp_cookies)]
            log.info("yt-dlp: using client cookies (%d rows)", n)
        except ValueError as e:
            log.warning("client cookies rejected: %s", e)
    else:
        local = Path(__file__).parent / "cookies.txt"
        if local.exists():
            cmd += ["--cookies", str(local)]
            log.info("yt-dlp: using local cookies.txt")

    log.info("yt-dlp: %s", " ".join(cmd))
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=DOWNLOAD_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"yt-dlp timed out after {DOWNLOAD_TIMEOUT}s")

    for line in (proc.stdout or "").splitlines():
        log.info("yt-dlp> %s", line)
    stderr_text = proc.stderr or ""
    for line in stderr_text.splitlines():
        log.warning("yt-dlp! %s", line)

    if proc.returncode != 0:
        tail = stderr_text.strip().splitlines()
        msg = tail[-1] if tail else f"yt-dlp exited {proc.returncode}"
        if "SABR-only" in stderr_text:
            msg = ("YouTube is serving SABR-only streams to this session. "
                   "Use /diagnose to see which clients still work, or "
                   "refresh cookies with the extension.")
        elif "n challenge solving failed" in stderr_text:
            msg = ("yt-dlp needs a JavaScript runtime for the n-sig challenge. "
                   "Install node (or quickjs) on the server and restart.")
        elif "GVS PO Token" in stderr_text:
            msg = ("YouTube requires a PO token for this client. "
                   "Refresh cookies with the extension.")
        elif "DRM protected" in stderr_text:
            msg = "YouTube is serving DRM-protected formats to this client."
        raise RuntimeError(f"yt-dlp failed: {msg[:300]}")

    produced = sorted(
        (p for p in tmpdir.iterdir()
         if p.is_file() and p.name != "cookies.txt"),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if not produced:
        raise RuntimeError("yt-dlp produced no file")

    path = produced[0]
    if MAX_DOWNLOAD_BYTES and path.stat().st_size > MAX_DOWNLOAD_BYTES:
        raise ValueError(f"File too large ({path.stat().st_size} bytes > limit)")
    return path


# --------------------------------------------------------------------------
# pytubefix fallback
# --------------------------------------------------------------------------

CLIENT_ORDER_FALLBACK = [
    c.strip()
    for c in os.environ.get("YT_CLIENTS", "ANDROID_VR,IOS,ANDROID,WEB").split(",")
    if c.strip()
]


def _make_youtube(url: str):
    if YouTube is None:
        raise RuntimeError("Neither yt-dlp nor pytubefix is available")
    last_err = None
    for client in CLIENT_ORDER_FALLBACK:
        try:
            yt = YouTube(url, client=client)
            _ = yt.title
            log.info("pytubefix client %s OK", client)
            return yt
        except EOFError:
            log.warning("client %s wants interactive PO token; skipping", client)
            continue
        except TypeError:
            return YouTube(url)
        except Exception as e:
            log.warning("client %s failed: %s", client, e)
            last_err = e
            continue
    raise last_err or RuntimeError("All pytubefix clients failed")


def _pick_stream(yt, mode: str):
    if mode == "audio":
        stream = (
            yt.streams.filter(only_audio=True, file_extension="mp4")
            .order_by("abr").desc().first()
        ) or yt.streams.filter(only_audio=True).order_by("abr").desc().first()
        if stream is None:
            raise ValueError("No audio stream available")
    else:
        stream = (
            yt.streams.filter(progressive=True, file_extension="mp4")
            .order_by("resolution").desc().first()
        )
        if stream is None:
            raise ValueError("No progressive video stream available")
    return stream


def _pytubefix_download(url: str, mode: str, tmpdir: Path) -> Path:
    yt = _make_youtube(url)
    log.info("resolved %s -> %r", url, getattr(yt, "title", "<no title>"))
    stream = _pick_stream(yt, mode)
    ext = (stream.subtype or "").lower() or ("m4a" if mode == "audio" else "mp4")
    filename = f"{sanitize(yt.title)}.{ext}"
    log.info("pytubefix: itag=%s ext=%s res=%s",
             stream.itag, ext, getattr(stream, "resolution", "?"))
    stream.download(output_path=str(tmpdir), filename=filename)
    path = tmpdir / filename
    if not path.exists():
        raise RuntimeError("pytubefix produced no file")
    return path


def download_video(
    url: str,
    mode: str,
    cookies_content: str = "",
    user_agent: str = "",
    visitor_data: str = "",
) -> Path:
    tmpdir = Path(tempfile.mkdtemp(prefix="ytdl_"))
    try:
        if YTDLP:
            return _ytdlp_download(url, mode, tmpdir,
                                   cookies_content=cookies_content,
                                   user_agent=user_agent,
                                   visitor_data=visitor_data)
        if PYTUBEFIX:
            return _pytubefix_download(url, mode, tmpdir)
        raise RuntimeError("No downloader available (install yt-dlp)")
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise


# --------------------------------------------------------------------------
# Diagnose: probe each client separately
# --------------------------------------------------------------------------

def _probe_client(url: str, client: str, cookies_file) -> dict:
    cmd = [
        YTDLP, "--no-playlist", "--no-color",
        "--skip-download", "--print", "formats_table",
        "-F",
        "--extractor-args", f"youtube:player_client={client}",
    ]
    if cookies_file:
        cmd += ["--cookies", str(cookies_file)]
    cmd.append(url)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        return {"client": client, "ok": False, "error": "timeout",
                "formats": 0, "usable": False}

    stdout = p.stdout or ""
    stderr = p.stderr or ""
    usable = p.returncode == 0 and bool(
        re.search(r"^\d+\s+(mp4|webm|m4a)", stdout, re.M)
    )
    reason = "ok"
    if "SABR-only" in stderr:
        reason = "SABR-only"
    elif "DRM" in stderr:
        reason = "DRM"
    elif "PO Token" in stderr:
        reason = "PO Token required"
    elif "n challenge" in stderr:
        reason = "n-sig failed (no JS runtime)"
    elif p.returncode != 0:
        reason = (stderr.strip().splitlines() or [f"exit {p.returncode}"])[-1][:200]

    formats = 0
    for line in stdout.splitlines():
        if re.match(r"^\d+\s+", line):
            formats += 1

    return {
        "client": client,
        "ok": usable,
        "formats": formats,
        "usable": usable,
        "reason": reason,
    }


@app.route("/diagnose", methods=["POST"])
def diagnose():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"message": "Missing URL"}), 400
    if not _YT_RE.match(url):
        return jsonify({"message": "Invalid YouTube URL"}), 400
    if not YTDLP:
        return jsonify({"message": "yt-dlp not available"}), 500

    local = Path(__file__).parent / "cookies.txt"
    cookies_file = local if local.exists() else None

    clients = [c.strip() for c in CLIENT_ORDER_PROBE.split(",") if c.strip()]
    results = []
    for client in clients:
        results.append(_probe_client(url, client, cookies_file))

    return jsonify({
        "url": url,
        "cookies_used": bool(cookies_file),
        "results": results,
        "summary": {
            "usable_clients": [r["client"] for r in results if r["usable"]],
            "all_failed": all(not r["usable"] for r in results),
        },
    })


@app.route("/cookies", methods=["POST"])
def receive_cookies():
    if COOKIE_API_TOKEN:
        token = request.headers.get("X-Cookie-Token", "")
        if not hmac.compare_digest(token, COOKIE_API_TOKEN):
            return jsonify({"message": "unauthorized"}), 401

    f = request.files.get("cookies")
    if f is None:
        return jsonify({"message": "missing cookies file"}), 400

    raw = f.read(MAX_COOKIE_BYTES + 1)
    if len(raw) > MAX_COOKIE_BYTES:
        return jsonify({"message": "cookies file too large"}), 400
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return jsonify({"message": "cookies file is not UTF-8"}), 400

    dest = Path(__file__).parent / "cookies.txt"
    try:
        n = _write_cookies_file(text, dest)
    except ValueError as e:
        return jsonify({"message": str(e)}), 400

    log.info("received cookies from extension: %d rows", n)
    info = _inspect_local_cookies()
    return jsonify({"ok": True, "count": n, "path": str(dest),
                    "info": info})


@app.route("/cookies/delete", methods=["POST"])
def delete_cookies():
    if COOKIE_API_TOKEN:
        token = request.headers.get("X-Cookie-Token", "")
        if not hmac.compare_digest(token, COOKIE_API_TOKEN):
            return jsonify({"message": "unauthorized"}), 401
    dest = Path(__file__).parent / "cookies.txt"
    existed = dest.exists()
    try:
        dest.unlink()
    except OSError:
        pass
    return jsonify({"ok": True, "removed": existed})


@app.route("/")
def index():
    return send_from_directory(Path(__file__).parent, "index.html")


@app.route("/sw.js")
def sw():
    return "", 204


@app.route("/download", methods=["POST"])
def download():
    if request.content_type and request.content_type.startswith("multipart/form-data"):
        url = (request.form.get("url") or "").strip()
        mode = (request.form.get("format") or "video").strip().lower()
        cookies_content = ""
        user_agent = (request.headers.get("User-Agent") or "").strip()
        visitor_data = (request.form.get("visitor_data") or "").strip()
        f = request.files.get("cookies")
        if f is not None:
            raw = f.read(MAX_COOKIE_BYTES + 1)
            if len(raw) > MAX_COOKIE_BYTES:
                return jsonify({"message": "cookies file too large"}), 400
            try:
                cookies_content = raw.decode("utf-8")
            except UnicodeDecodeError:
                return jsonify({"message": "cookies file is not UTF-8"}), 400
    else:
        data = request.get_json(silent=True) or {}
        url = (data.get("url") or "").strip()
        mode = (data.get("format") or "video").strip().lower()
        cookies_content = (data.get("cookies") or "").strip()
        user_agent = (data.get("user_agent") or "").strip() or \
                     (request.headers.get("User-Agent") or "").strip()
        visitor_data = (data.get("visitor_data") or "").strip()

    if not url:
        return jsonify({"message": "Missing URL"}), 400
    if not _YT_RE.match(url):
        return jsonify({"message": "Invalid YouTube URL"}), 400
    if mode not in ("video", "audio"):
        return jsonify({"message": "format must be 'video' or 'audio'"}), 400

    if not _download_sem.acquire(blocking=False):
        return jsonify(
            {"message": "Too many concurrent downloads, try again shortly"}
        ), 429

    try:
        path = download_video(
            url, mode,
            cookies_content=cookies_content,
            user_agent=user_agent,
            visitor_data=visitor_data,
        )
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    except TimeoutError as e:
        return jsonify({"message": str(e)}), 504
    except Exception as e:
        log.exception("download failed for %s", url)
        first = str(e).splitlines()[0] if str(e) else ""
        detail = f"{type(e).__name__}: {first}".strip(": ").strip()
        return jsonify({"message": detail or "Download failed"}), 500
    finally:
        _download_sem.release()

    tmpdir = path.parent

    @after_this_request
    def cleanup(response):
        shutil.rmtree(tmpdir, ignore_errors=True)
        return response

    mimetype = _MIME_BY_EXT.get(path.suffix.lower(), "application/octet-stream")
    return send_file(
        path,
        as_attachment=True,
        download_name=path.name,
        mimetype=mimetype,
    )


@app.route("/health")
def health():
    info = _inspect_local_cookies()
    return jsonify(
        {
            "status": "ok",
            "backend": BACKEND,
            "yt_dlp": YTDLP or False,
            "pytubefix": PYTUBEFIX,
            "ffmpeg": _has_ffmpeg(),
            "js_runtime": _js_runtime() or False,
            "local_cookies": info["exists"],
            "cookie_rows": info.get("rows", 0),
            "cookie_has_sid": info.get("has_sid", False),
            "cookie_has_sapisid": info.get("has_sapisid", False),
            "cookie_has_login_info": info.get("has_login_info", False),
            "cookie_api_token_required": bool(COOKIE_API_TOKEN),
            "max_concurrent_downloads": MAX_CONCURRENT_DOWNLOADS,
            "download_timeout": DOWNLOAD_TIMEOUT,
        }
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
