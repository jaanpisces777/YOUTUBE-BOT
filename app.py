#!/usr/bin/env python3
"""Simple YouTube downloader — Flask backend."""

import logging
import os
import re
import shutil
import subprocess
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

MAX_CONCURRENT_DOWNLOADS = int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "3"))
_download_sem = threading.Semaphore(MAX_CONCURRENT_DOWNLOADS)

DOWNLOAD_TIMEOUT = int(os.environ.get("DOWNLOAD_TIMEOUT", "300"))
MAX_DOWNLOAD_BYTES = int(os.environ.get("MAX_DOWNLOAD_BYTES", str(2 * 1024**3)))

# Whether to mux adaptive video+audio with ffmpeg when no progressive
# stream is available. Requires ffmpeg on PATH. Set to "0" to disable
# (in which case adaptive downloads come back video-only).
MUX_WITH_FFMPEG = os.environ.get("MUX_WITH_FFMPEG", "1") != "0"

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


def sanitize(name: str) -> str:
    """Make a title safe for filenames."""
    keep = "-_.() "
    cleaned = "".join(c for c in name if c.isalnum() or c in keep).strip()
    return cleaned[:120] or "video"


def _has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def _pick_audio_stream(yt):
    stream = (
        yt.streams.filter(only_audio=True, file_extension="mp4")
        .order_by("abr").desc().first()
    )
    if stream is None:
        stream = yt.streams.filter(only_audio=True).order_by("abr").desc().first()
    return stream


def _pick_video_stream(yt):
    """Return (stream, is_progressive)."""
    # 1) Progressive (video+audio in one file) — preferred, no muxing needed.
    stream = (
        yt.streams.filter(progressive=True, file_extension="mp4")
        .order_by("resolution").desc().first()
    )
    if stream is not None:
        return stream, True

    # 2) Adaptive (video-only) — highest resolution, needs muxing for audio.
    stream = (
        yt.streams.filter(adaptive=True, only_video=True)
        .order_by("resolution").desc().first()
    )
    if stream is not None:
        return stream, False

    # 3) Anything with video.
    stream = yt.streams.filter(only_video=True).order_by("resolution").desc().first()
    if stream is not None:
        return stream, False

    available = [(s.itag, s.mime_type, s.resolution, s.type) for s in yt.streams]
    log.warning("no video stream for %r; available=%s", yt.watch_url, available)
    return None, False


def _ext_for(stream, default: str) -> str:
    ext = (getattr(stream, "subtype", "") or "").lower()
    if ext:
        return ext
    mime = (getattr(stream, "mime_type", "") or "").split("/")
    return mime[-1] if len(mime) == 2 else default


def _download_stream(stream, tmpdir: Path, filename: str, timeout: int) -> Path:
    """Download one stream with a wall-clock timeout."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(stream.download, output_path=str(tmpdir), filename=filename)
        try:
            fut.result(timeout=timeout)
        except FutureTimeout:
            raise TimeoutError(f"Download timed out after {timeout}s") from None
    path = tmpdir / filename
    if not path.exists():
        raise RuntimeError("Download completed but file is missing")
    return path


def _mux(video_path: Path, audio_path: Path, out_path: Path) -> None:
    """Combine video-only + audio-only into one file with ffmpeg."""
    cmd = [
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", str(video_path),
        "-i", str(audio_path),
        "-c", "copy",
        "-map", "0:v:0",
        "-map", "1:a:0",
        str(out_path),
    ]
    log.info("muxing with ffmpeg: %s", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr.strip()[:300]}")
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError("ffmpeg produced no output")


def download_video(url: str, mode: str) -> Path:
    """Download to a temp file and return its path."""
    if YouTube is None:
        raise RuntimeError("Neither pytubefix nor pytube is installed")

    yt = YouTube(url)
    log.info("resolved %s -> %r", url, getattr(yt, "title", "<no title>"))

    tmpdir = Path(tempfile.mkdtemp(prefix="ytdl_"))
    try:
        if mode == "audio":
            stream = _pick_audio_stream(yt)
            if stream is None:
                available = [(s.itag, s.mime_type, s.type) for s in yt.streams]
                log.warning("no audio stream; available=%s", available)
                raise ValueError("No audio stream available")

            size = getattr(stream, "filesize", None)
            if MAX_DOWNLOAD_BYTES and size and size > MAX_DOWNLOAD_BYTES:
                raise ValueError(f"Stream too large ({size} bytes > limit)")

            ext = _ext_for(stream, "m4a")
            filename = f"{sanitize(yt.title)}.{ext}"
            log.info("audio: itag=%s ext=%s abr=%s",
                     stream.itag, ext, getattr(stream, "abr", "?"))
            return _download_stream(stream, tmpdir, filename, DOWNLOAD_TIMEOUT)

        # video mode
        stream, progressive = _pick_video_stream(yt)
        if stream is None:
            raise ValueError("No video stream available")

        size = getattr(stream, "filesize", None)
        if MAX_DOWNLOAD_BYTES and size and size > MAX_DOWNLOAD_BYTES:
            raise ValueError(f"Stream too large ({size} bytes > limit)")

        ext = _ext_for(stream, "mp4")
        filename = f"{sanitize(yt.title)}.{ext}"
        log.info("video: itag=%s ext=%s res=%s progressive=%s",
                 stream.itag, ext, getattr(stream, "resolution", "?"), progressive)

        video_path = _download_stream(stream, tmpdir, filename, DOWNLOAD_TIMEOUT)

        if progressive:
            return video_path

        # Adaptive (video-only). Try to mux in audio.
        if not MUX_WITH_FFMPEG:
            log.warning("adaptive stream downloaded without audio (muxing disabled)")
            return video_path
        if not _has_ffmpeg():
            log.warning("ffmpeg not on PATH; returning video-only file")
            return video_path

        audio_stream = _pick_audio_stream(yt)
        if audio_stream is None:
            log.warning("no audio stream to mux; returning video-only file")
            return video_path

        audio_ext = _ext_for(audio_stream, "m4a")
        audio_path = _download_stream(
            audio_stream, tmpdir, f"audio.{audio_ext}", DOWNLOAD_TIMEOUT
        )
        muxed_path = tmpdir / f"{sanitize(yt.title)}.mp4"
        _mux(video_path, audio_path, muxed_path)
        # Clean up intermediates; keep only the muxed file.
        try:
            video_path.unlink()
        except OSError:
            pass
        try:
            audio_path.unlink()
        except OSError:
            pass
        return muxed_path

    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise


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
        return jsonify({"message": str(e)}), 400
    except TimeoutError as e:
        return jsonify({"message": str(e)}), 504
    except Exception:
        log.exception("download failed for %s", url)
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
            "ffmpeg": _has_ffmpeg(),
            "mux_with_ffmpeg": MUX_WITH_FFMPEG,
            "max_concurrent_downloads": MAX_CONCURRENT_DOWNLOADS,
            "download_timeout": DOWNLOAD_TIMEOUT,
        }
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
