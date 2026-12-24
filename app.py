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
    force=True,
)
log = logging.getLogger("ytdl")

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

# Mux adaptive (video-only) + audio with ffmpeg when no progressive stream.
MUX_WITH_FFMPEG = os.environ.get("MUX_WITH_FFMPEG", "1") != "0"

# Client order for pytubefix. ANDROID_VR and IOS currently work without a
# PO token on most videos; WEB frequently 403s on stream download.
CLIENT_ORDER = [
    c.strip()
    for c in os.environ.get("YT_CLIENTS", "ANDROID_VR,IOS,ANDROID,WEB").split(",")
    if c.strip()
]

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


def _make_youtube(url: str):
    """Return a YouTube object using the first client that resolves metadata."""
    if YouTube is None:
        raise RuntimeError("Neither pytubefix nor pytube is installed")

    last_err = None
    for client in CLIENT_ORDER:
        try:
            yt = YouTube(url, client=client)
            # Force metadata resolution so we can fall through to the next
            # client immediately if this one prompts for input / fails.
            _ = yt.title
            log.info("client %s OK", client)
            return yt
        except EOFError:
            log.warning("client %s wants interactive PO token; skipping", client)
            continue
        except TypeError:
            # This pytubefix version doesn't accept client= kwarg.
            log.warning("client kwarg unsupported; falling back to default")
            return YouTube(url)
        except Exception as e:
            log.warning("client %s failed: %s", client, e)
            last_err = e
            continue

    raise last_err or RuntimeError("All clients failed to resolve metadata")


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
    stream = (
        yt.streams.filter(progressive=True, file_extension="mp4")
        .order_by("resolution").desc().first()
    )
    if stream is not None:
        return stream, True

    stream = (
        yt.streams.filter(adaptive=True, only_video=True)
        .order_by("resolution").desc().first()
    )
    if stream is not None:
        return stream, False

    stream = yt.streams.filter(only_video=True).order_by("resolution").desc().first()
    if stream is not None:
        return stream, False

    try:
        available = [(s.itag, s.mime_type, s.resolution, s.type) for s in yt.streams]
    except Exception:
        available = "<error listing streams>"
    log.warning("no video stream for %r; available=%s",
                getattr(yt, "watch_url", "?"), available)
    return None, False


def _ext_for(stream, default: str) -> str:
    ext = (getattr(stream, "subtype", "") or "").lower()
    if ext:
        return ext
    mime = (getattr(stream, "mime_type", "") or "").split("/")
    return mime[-1] if len(mime) == 2 else default


def _download_stream(stream, tmpdir: Path, filename: str, timeout: int) -> Path:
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
    yt = _make_youtube(url)
    log.info("resolved %s -> %r (client=%s)",
             url, getattr(yt, "title", "<no title>"),
             getattr(yt, "client", "?"))

    tmpdir = Path(tempfile.mkdtemp(prefix="ytdl_"))
    try:
        if mode == "audio":
            stream = _pick_audio_stream(yt)
            if stream is None:
                raise ValueError("No audio stream available")

            size = getattr(stream, "filesize", None)
            if MAX_DOWNLOAD_BYTES and size and size > MAX_DOWNLOAD_BYTES:
                raise ValueError(f"Stream too large ({size} bytes > limit)")

            ext = _ext_for(stream, "m4a")
            filename = f"{sanitize(yt.title)}.{ext}"
            log.info("audio: itag=%s ext=%s abr=%s",
                     stream.itag, ext, getattr(stream, "abr", "?"))
            return _download_stream(stream, tmpdir, filename, DOWNLOAD_TIMEOUT)

        stream, progressive = _pick_video_stream(yt)
        if stream is None:
            raise ValueError("No video stream available")

        # If we can't mux audio, prefer a progressive stream (which has
        # audio built in) over a high-res silent adaptive one.
        if not progressive and MUX_WITH_FFMPEG and not _has_ffmpeg():
            alt = (
                yt.streams.filter(progressive=True, file_extension="mp4")
                .order_by("resolution").desc().first()
            )
            if alt is not None:
                log.warning(
                    "ffmpeg unavailable; switching from adaptive itag=%s (%s) "
                    "to progressive itag=%s (%s) so the file has audio",
                    stream.itag, getattr(stream, "resolution", "?"),
                    alt.itag, getattr(alt, "resolution", "?"),
                )
                stream, progressive = alt, True
            else:
                log.warning(
                    "ffmpeg unavailable and no progressive stream; "
                    "returning video-only file"
                )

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
        for p in (video_path, audio_path):
            try:
                p.unlink()
            except OSError:
                pass
        return muxed_path

    except Exception:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise


@app.route("/")
def index():
    return send_from_directory(Path(__file__).parent, "index.html")


@app.route("/sw.js")
def sw():
    """No service worker in this app; silence the 404 spam."""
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
            "ffmpeg": _has_ffmpeg(),
            "mux_with_ffmpeg": MUX_WITH_FFMPEG,
            "clients": CLIENT_ORDER,
            "max_concurrent_downloads": MAX_CONCURRENT_DOWNLOADS,
            "download_timeout": DOWNLOAD_TIMEOUT,
        }
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
