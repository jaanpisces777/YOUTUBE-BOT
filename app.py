#!/usr/bin/env python3
"""Simple YouTube downloader — Flask backend."""

import logging
import os
import re
import shutil
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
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
)
log = logging.getLogger("ytdl")

# Prefer pytubefix (maintained fork), fall back to pytube
try:
    from pytubefix import YouTube
    BACKEND = "pytubefix"
except ImportError:
    try:
        from pytube import YouTube
        BACKEND = "pytube"
    except ImportError:
        YouTube = None
        BACKEND = None

# Cap concurrent downloads so a few requests can't saturate disk/bandwidth.
MAX_CONCURRENT_DOWNLOADS = int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "3"))
_download_sem = threading.Semaphore(MAX_CONCURRENT_DOWNLOADS)

# Per-download wall-clock timeout (seconds). pytube has no native timeout.
DOWNLOAD_TIMEOUT = int(os.environ.get("DOWNLOAD_TIMEOUT", "300"))

# Reject absurdly large streams (bytes). 0 disables the check.
MAX_DOWNLOAD_BYTES = int(os.environ.get("MAX_DOWNLOAD_BYTES", str(2 * 1024**3)))

# Only accept things that look like YouTube video URLs.
_YT_RE = re.compile(
    r"^(?:https?://)?(?:www\.|m\.)?"
    r"(?:youtube\.com/(?:watch\?v=|shorts/)|youtu\.be/)"
    r"[\w-]{11}(?:[&?].*)?$",
    re.IGNORECASE,
)

# Map extensions to useful MIME types for the download response.
_MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".m4a": "audio/mp4",
    ".webm": "video/webm",
    ".opus": "audio/opus",
}


def sanitize(name: str) -> str:
    """Make a title safe for filenames."""
    keep = "-_.() "
    cleaned = "".join(c for c in name if c.isalnum() or c in keep).strip()
    return cleaned[:120] or "video"


def _pick_stream(yt, mode: str):
    """Return (stream, extension) for the requested mode."""
    if mode == "audio":
        # Prefer m4a/AAC; fall back to any audio-only stream.
        stream = (
            yt.streams.filter(only_audio=True, file_extension="mp4")
            .order_by("abr")
            .desc()
            .first()
        )
        if stream is None:
            stream = (
                yt.streams.filter(only_audio=True)
                .order_by("abr")
                .desc()
                .first()
            )
        if stream is None:
            raise ValueError("No audio stream available")
    else:
        stream = yt.streams.get_highest_resolution()
        if stream is None:
            raise ValueError("No video stream available")

    ext = (stream.subtype or "").lower()
    if not ext:
        # Fall back to deriving from mime type like "audio/mp4".
        mime = (stream.mime_type or "").split("/")
        ext = mime[-1] if len(mime) == 2 else ("m4a" if mode == "audio" else "mp4")
    return stream, ext


def download_video(url: str, mode: str) -> Path:
    """Download to a temp file and return its path."""
    if YouTube is None:
        raise RuntimeError("Neither pytubefix nor pytube is installed")

    yt = YouTube(url)
    stream, ext = _pick_stream(yt, mode)

    size = getattr(stream, "filesize", None)
    if MAX_DOWNLOAD_BYTES and size and size > MAX_DOWNLOAD_BYTES:
        raise ValueError(
            f"Stream too large ({size} bytes > limit {MAX_DOWNLOAD_BYTES})"
        )

    tmpdir = Path(tempfile.mkdtemp(prefix="ytdl_"))
    filename = f"{sanitize(yt.title)}.{ext}"
    path = tmpdir / filename

    # pytube's download() blocks; run it under a watchdog so a stalled
    # connection can't pin a worker forever.
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            stream.download, output_path=str(tmpdir), filename=filename
        )
        try:
            fut.result(timeout=DOWNLOAD_TIMEOUT)
        except FutureTimeout:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise TimeoutError(
                f"Download timed out after {DOWNLOAD_TIMEOUT}s"
            ) from None
        except Exception:
            shutil.rmtree(tmpdir, ignore_errors=True)
            raise

    if not path.exists():
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise RuntimeError("Download completed but file is missing")

    return path


@app.route("/")
def index():
    return send_from_directory(Path(__file__).parent, "index.html")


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

    path = None
    try:
        path = download_video(url, mode)
    except ValueError as e:
        # User-facing (bad stream, too large, etc.)
        if path:
            shutil.rmtree(path.parent, ignore_errors=True)
        return jsonify({"message": str(e)}), 400
    except TimeoutError as e:
        if path:
            shutil.rmtree(path.parent, ignore_errors=True)
        return jsonify({"message": str(e)}), 504
    except Exception:
        log.exception("download failed for %s", url)
        if path:
            shutil.rmtree(path.parent, ignore_errors=True)
        return jsonify({"message": "Download failed"}), 500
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
            "max_concurrent_downloads": MAX_CONCURRENT_DOWNLOADS,
            "download_timeout": DOWNLOAD_TIMEOUT,
        }
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
