import os
import re
import time
import math
from flask import Flask, request, jsonify, send_file, render_template
from pytube import YouTube, Playlist

app = Flask(__name__)

VIDEO_REGEX = r'(.*)youtube.com/(.*)[&|?]v=(?P<video>[^&]*)(.*)'
PLAYLIST_REGEX = r'(.*)youtube.com/(.*)[&|?]list=(?P<playlist>[^&]*)(.*)'

DOWNLOAD_DIR = "downloads"
os.makedirs(DOWNLOAD_DIR, exist_ok=True)


def humanbytes(size):
    if not size:
        return ""
    power = 2**10
    n = 0
    labels = {0: ' ', 1: 'Ki', 2: 'Mi', 3: 'Gi', 4: 'Ti'}
    while size > power:
        size /= power
        n += 1
    return str(round(size, 2)) + " " + labels[n] + 'B'


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/info", methods=["POST"])
def video_info():
    data = request.get_json()
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    try:
        yt = YouTube(url)
        streams = {
            "title": yt.title,
            "author": yt.author,
            "thumbnail": yt.thumbnail_url,
            "channel_url": f"https://www.youtube.com/channel/{yt.channel_id}",
            "length": yt.length,
            "qualities": []
        }

        hd = yt.streams.get_highest_resolution()
        low = yt.streams.get_by_resolution("360p")
        audio = yt.streams.filter(only_audio=True).first()

        if hd:
            streams["qualities"].append({
                "label": f"Video {hd.resolution}",
                "type": "video",
                "resolution": hd.resolution,
                "size": humanbytes(hd.filesize),
                "itag": hd.itag
            })
        if low and (not hd or low.itag != hd.itag):
            streams["qualities"].append({
                "label": f"Video {low.resolution}",
                "type": "video",
                "resolution": low.resolution,
                "size": humanbytes(low.filesize),
                "itag": low.itag
            })
        if audio:
            streams["qualities"].append({
                "label": "Audio only",
                "type": "audio",
                "size": humanbytes(audio.filesize),
                "itag": audio.itag
            })

        return jsonify(streams)
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/download", methods=["POST"])
def download():
    data = request.get_json()
    url = data.get("url", "").strip()
    itag = data.get("itag")

    if not url or not itag:
        return jsonify({"error": "URL and itag required"}), 400

    try:
        yt = YouTube(url)
        stream = yt.streams.get_by_itag(int(itag))
        if not stream:
            return jsonify({"error": "Stream not available"}), 404

        filename = stream.download(output_path=DOWNLOAD_DIR)
        return jsonify({
            "file": os.path.basename(filename),
            "path": filename
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/playlist", methods=["POST"])
def playlist():
    data = request.get_json()
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400

    try:
        pl = Playlist(url)
        videos = []
        for v in pl.videos:
            hd = v.streams.get_highest_resolution()
            videos.append({
                "title": v.title,
                "author": v.author,
                "thumbnail": v.thumbnail_url,
                "url": v.watch_url,
                "size": humanbytes(hd.filesize) if hd else "unknown"
            })
        return jsonify({"title": pl.title, "videos": videos})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/file/<path:filename>")
def get_file(filename):
    path = os.path.join(DOWNLOAD_DIR, filename)
    if not os.path.exists(path):
        return jsonify({"error": "File not found"}), 404
    return send_file(path, as_attachment=True)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
