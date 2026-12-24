#!/usr/bin/env python3
"""Simple YouTube downloader — Flask backend."""

import os
import tempfile
from pathlib import Path

from flask import Flask, jsonify, request, send_file, send_from_directory

app = Flask(__name__)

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


def download_video(url: str, mode: str) -> Path:
    """Download to a temp file and return its path."""
    if YouTube is None:
        raise RuntimeError("Neither pytubefix nor pytube is installed")

    yt = YouTube(url)
    tmpdir = Path(tempfile.mkdtemp(prefix="ytdl_"))

    if mode == "audio":
        stream = yt.streams.filter(only_audio=True).order_by("abr").desc().first()
        if not stream:
            raise ValueError("No audio stream available")
        filename = f"{sanitize(yt.title)}.m4a"
    else:
        stream = yt.streams.get_highest_resolution()
        if not stream:
            raise ValueError("No video stream available")
        filename = f"{sanitize(yt.title)}.mp4"

    path = tmpdir / filename
    stream.download(output_path=str(tmpdir), filename=filename)
    return path


def sanitize(name: str) -> str:
    """Make a title safe for filenames."""
    keep = "-_.() "
    return "".join(c for c in name if c.isalnum() or c in keep).strip()[:120] or "video"


@app.route("/")
def index():
    return send_from_directory(Path(__file__).parent, "index.html")


@app.route("/download", methods=["POST"])
def download():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    mode = data.get("format", "video")

    if not url:
        return jsonify({"message": "Missing URL"}), 400

    try:
        path = download_video(url, mode)
        return send_file(
            path,
            as_attachment=True,
            download_name=path.name,
            mimetype="application/octet-stream",
        )
    except Exception as e:
        return jsonify({"message": str(e)}), 500


@app.route("/health")
def health():
    return jsonify({"status": "ok", "backend": BACKEND})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"Starting on http://localhost:{port} (backend: {BACKEND})")
    app.run(host="0.0.0.0", port=port, debug=False)
