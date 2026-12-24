#!/usr/bin/env python3
"""Simple YouTube downloader — Flask backend, yt-dlp first."""

import json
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

# Preferred: yt-dlp (maintained, handles PO tokens / cipher / anti-bot).
YTDLP = shutil.which("yt-dlp")
# Fallback: pytubefix. Kept only as a last resort.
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


def sanitize(name) -> str:
    if not isinstance(name, str):
        return "video"
    keep = "-_.() "
    cleaned = "".join(c for c in name if c.isalnum() or c in keep).strip()
    return cleaned[:120] or "video"


def _has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def _js_runtime() -> str:
    """Return which JS runtime yt-dlp can use, if any."""
    for name in ("node", "nodejs", "qjs", "quickjs", "deno", "bun"):
        path = shutil.which(name)
        if path:
            return path
    return ""


# --------------------------------------------------------------------------
# yt-dlp path
# --------------------------------------------------------------------------

def _ytdlp_download(url: str, mode: str, tmpdir: Path) -> Path:
    """Download with yt-dlp into tmpdir. Returns path of the produced file."""
    if mode == "audio":
        fmt = "bestaudio[ext=m4a]/bestaudio/best"
    else:
        fmt = (
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "best[vcodec!=none][acodec!=none]/"
            "best"
        )

    out_template = str(tmpdir / "%(title).120B [%(id)s].%(ext)s")

    # Client selection. Current state of YouTube's anti-download measures
    # (as of late 2026, observed from this device):
    #   - tv:         DRM experiment → all formats DRM-protected, unusable
    #   - android_vr: requires GVS PO token → 403 without it
    #   - ios:        SABR-only experiment → no stream URLs
    #   - web_safari: usually returns usable progressive/adaptive formats
    #   - web:        works when JS runtime can solve n-sig
    #   - android:    sometimes works, sometimes SABR-gated
    #   - visionos:   HLS-only fallback
    client_list = "web_safari,web,android,visionos"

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
        f"youtube:player_client={client_list}",
        url,
    ]

    cookies_file = Path(__file__).parent / "cookies.txt"
    if cookies_file.exists():
        cmd += ["--cookies", str(cookies_file)]
        log.info("yt-dlp: using cookies.txt")

    log.info("yt-dlp: %s", " ".join(cmd))
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=DOWNLOAD_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"yt-dlp timed out after {DOWNLOAD_TIMEOUT}s")

    for line in (proc.stdout or "").splitlines():
        log.info("yt-dlp> %s", line)
    stderr_text = proc.stderr or ""
    for line in stderr_text.splitlines():
        log.warning("yt-dlp! %s", line)

    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = tail[-1] if tail else f"yt-dlp exited {proc.returncode}"
        # Add actionable hints for the known failure modes
        if "SABR-only" in stderr_text:
            msg = ("YouTube is serving SABR-only streams to this session. "
                   "Add cookies.txt for authenticated access, or retry later.")
        elif "n challenge solving failed" in stderr_text:
            msg = ("yt-dlp needs a JavaScript runtime to solve the n-sig "
                   "challenge. Install node (or quickjs) and restart.")
        elif "GVS PO Token" in stderr_text and "cookies" not in " ".join(cmd):
            msg = ("YouTube requires a PO token for this client. "
                   "Add cookies.txt for authenticated access.")
        elif "DRM protected" in stderr_text:
            msg = ("YouTube is serving DRM-protected formats to this client. "
                   "Add cookies.txt, or retry later.")
        raise RuntimeError(f"yt-dlp failed: {msg[:300]}")

    produced = sorted(
        (p for p in tmpdir.iterdir() if p.is_file()),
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
# pytubefix fallback (only used if yt-dlp is not installed)
# --------------------------------------------------------------------------

CLIENT_ORDER = [
    c.strip()
    for c in os.environ.get("YT_CLIENTS", "ANDROID_VR,IOS,ANDROID,WEB").split(",")
    if c.strip()
]


def _make_youtube(url: str):
    if YouTube is None:
        raise RuntimeError("Neither yt-dlp nor pytubefix is available")
    last_err = None
    for client in CLIENT_ORDER:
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
            raise ValueError(
                "No progressive video stream available "
                "(adaptive requires ffmpeg muxing; install yt-dlp instead)"
            )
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


# --------------------------------------------------------------------------
# Unified download
# --------------------------------------------------------------------------

def download_video(url: str, mode: str) -> Path:
    tmpdir = Path(tempfile.mkdtemp(prefix="ytdl_"))
    try:
        if YTDLP:
            return _ytdlp_download(url, mode, tmpdir)
        if PYTUBEFIX:
            return _pytubefix_download(url, mode, tmpdir)
        raise RuntimeError("No downloader available (install yt-dlp)")
    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise


@app.route("/")
def index():
    return send_from_directory(Path(__file__).parent, "index.html")


@app.route("/sw.js")
def sw():
    return "", 204


@app.route("/download", methods=["POST"])
def download():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    mode = (data.get("format") or "video").strip().lower()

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
        path = download_video(url, mode)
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
    return jsonify(
        {
            "status": "ok",
            "backend": BACKEND,
            "yt_dlp": YTDLP or False,
            "pytubefix": PYTUBEFIX,
            "ffmpeg": _has_ffmpeg(),
            "js_runtime": _js_runtime() or False,
            "cookies": (Path(__file__).parent / "cookies.txt").exists(),
            "max_concurrent_downloads": MAX_CONCURRENT_DOWNLOADS,
            "download_timeout": DOWNLOAD_TIMEOUT,
        }
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
