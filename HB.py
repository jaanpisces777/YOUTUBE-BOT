"""
YouTube Downloader - All-in-one Flask server using yt-dlp.

Install:
    pip install flask yt-dlp

Run:
    python server.py
    # or in production:
    FLASK_ENV=production gunicorn -w 2 -b 0.0.0.0:5000 server:app
"""

import os
import re
import time
import threading
import logging
from pathlib import Path
from functools import wraps

from flask import Flask, request, jsonify, send_file, render_template_string, abort
import yt_dlp


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024  # 1 MB max request body (JSON only)

BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)

# Seconds before a file is eligible for cleanup
FILE_MAX_AGE = int(os.environ.get("FILE_MAX_AGE", 3600))  # 1 hour
CLEANUP_INTERVAL = int(os.environ.get("CLEANUP_INTERVAL", 600))  # 10 min

# Simple in-memory rate limiter: {ip: [timestamps]}
RATE_LIMIT_MAX = int(os.environ.get("RATE_LIMIT_MAX", 20))       # requests
RATE_LIMIT_WINDOW = int(os.environ.get("RATE_LIMIT_WINDOW", 60))  # seconds
_rate_bucket: dict[str, list[float]] = {}
_rate_lock = threading.Lock()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("ytdl")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def humanbytes(size: int | float | None) -> str:
    if not size:
        return "—"
    power = 1024
    n = 0
    labels = {0: "", 1: "Ki", 2: "Mi", 3: "Gi", 4: "Ti"}
    size = float(size)
    while size >= power and n < 4:
        size /= power
        n += 1
    return f"{size:.2f} {labels[n]}B"


def is_safe_path(base: Path, target: Path) -> bool:
    """Return True only if `target` is inside `base` (no traversal)."""
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def rate_limit(fn):
    """Per-IP rate limiter decorator."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        ip = request.headers.get("X-Forwarded-For", request.remote_addr) or "unknown"
        ip = ip.split(",")[0].strip()
        now = time.time()
        with _rate_lock:
            bucket = _rate_bucket.setdefault(ip, [])
            bucket[:] = [t for t in bucket if now - t < RATE_LIMIT_WINDOW]
            if len(bucket) >= RATE_LIMIT_MAX:
                retry = int(RATE_LIMIT_WINDOW - (now - bucket[0])) + 1
                resp = jsonify({"error": "Rate limit exceeded. Try again later."})
                resp.status_code = 429
                resp.headers["Retry-After"] = str(retry)
                return resp
            bucket.append(now)
        return fn(*args, **kwargs)
    return wrapper


def cleanup_worker():
    """Delete files older than FILE_MAX_AGE on a background thread."""
    while True:
        try:
            cutoff = time.time() - FILE_MAX_AGE
            removed = 0
            for f in DOWNLOAD_DIR.iterdir():
                if f.is_file() and f.stat().st_mtime < cutoff:
                    try:
                        f.unlink()
                        removed += 1
                    except OSError as e:
                        log.warning("Could not delete %s: %s", f, e)
            if removed:
                log.info("Cleanup removed %d old file(s)", removed)
        except Exception as e:
            log.exception("Cleanup error: %s", e)
        time.sleep(CLEANUP_INTERVAL)


def ydl_opts(extra: dict | None = None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "retries": 3,
        "socket_timeout": 30,
        "geo_bypass": True,
    }
    if extra:
        opts.update(extra)
    return opts


def validate_youtube_url(url: str) -> bool:
    if not url or len(url) > 2048:
        return False
    pattern = re.compile(
        r"^https?://(www\.|m\.|music\.)?"
        r"(youtube\.com/(watch\?v=|shorts/|embed/|live/|playlist\?list=)|youtu\.be/)",
        re.IGNORECASE,
    )
    return bool(pattern.match(url))


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #

@app.route("/")
def index():
    return render_template_string(INDEX_HTML)


@app.route("/api/info", methods=["POST"])
@rate_limit
def video_info():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400
    if not validate_youtube_url(url):
        return jsonify({"error": "Unsupported URL"}), 400

    try:
        with yt_dlp.YoutubeDL(ydl_opts({"skip_download": True})) as ydl:
            info = ydl.extract_info(url, download=False)

        qualities = []
        seen = set()

        # Progressive (audio+video) streams — preferred for simple download
        for f in info.get("formats", []):
            if f.get("vcodec") == "none" and f.get("acodec") != "none":
                # audio-only
                abr = f.get("abr") or 0
                key = ("audio", int(abr))
                if key in seen:
                    continue
                seen.add(key)
                qualities.append({
                    "label": f"Audio {abr:.0f} kbps",
                    "type": "audio",
                    "format_id": f["format_id"],
                    "ext": f.get("ext", "m4a"),
                    "size": humanbytes(f.get("filesize") or f.get("filesize_approx")),
                })
            elif f.get("vcodec") != "none" and f.get("acodec") != "none":
                # muxed
                height = f.get("height") or 0
                key = ("video", height, f.get("ext"))
                if key in seen:
                    continue
                seen.add(key)
                qualities.append({
                    "label": f"Video {height}p ({f.get('ext', 'mp4')})",
                    "type": "video",
                    "format_id": f["format_id"],
                    "ext": f.get("ext", "mp4"),
                    "size": humanbytes(f.get("filesize") or f.get("filesize_approx")),
                })

        # Sort: video qualities descending by label, audio last
        def sort_key(q):
            if q["type"] == "audio":
                return (1, 0)
            m = re.search(r"(\d+)p", q["label"])
            return (0, -int(m.group(1)) if m else 0)

        qualities.sort(key=sort_key)

        return jsonify({
            "title": info.get("title"),
            "author": info.get("uploader"),
            "thumbnail": info.get("thumbnail"),
            "channel_url": info.get("uploader_url"),
            "length": info.get("duration"),
            "view_count": info.get("view_count"),
            "qualities": qualities,
        })
    except yt_dlp.utils.DownloadError as e:
        log.warning("info failed for %s: %s", url, e)
        return jsonify({"error": f"Could not fetch video: {str(e)[:200]}"}), 400
    except Exception as e:
        log.exception("Unexpected error in /api/info")
        return jsonify({"error": "Internal error"}), 500


@app.route("/api/download", methods=["POST"])
@rate_limit
def download():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    fmt = data.get("format_id")

    if not url:
        return jsonify({"error": "URL required"}), 400
    if not validate_youtube_url(url):
        return jsonify({"error": "Unsupported URL"}), 400

    # Safety: only allow format_id characters
    if fmt is not None and not re.fullmatch(r"[A-Za-z0-9_+\-]{1,64}", str(fmt)):
        return jsonify({"error": "Invalid format_id"}), 400

    outtmpl = str(DOWNLOAD_DIR / "%(title).120s [%(id)s].%(ext)s")
    opts = ydl_opts({
        "format": fmt or "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "outtmpl": outtmpl,
        "merge_output_format": "mp4",
        "restrictfilenames": True,
        "no_color": True,
    })

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            filename = ydl.prepare_filename(info)
            # yt-dlp may change extension after merging
            merged = Path(filename)
            if not merged.exists():
                candidates = list(DOWNLOAD_DIR.glob(f"{merged.stem}.*"))
                if candidates:
                    merged = candidates[0]

        if not merged.exists():
            return jsonify({"error": "Download failed"}), 500

        return jsonify({
            "file": merged.name,
            "size": humanbytes(merged.stat().st_size),
        })
    except yt_dlp.utils.DownloadError as e:
        log.warning("download failed for %s: %s", url, e)
        return jsonify({"error": f"Download failed: {str(e)[:200]}"}), 400
    except Exception:
        log.exception("Unexpected error in /api/download")
        return jsonify({"error": "Internal error"}), 500


@app.route("/api/playlist", methods=["POST"])
@rate_limit
def playlist():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "No URL provided"}), 400
    if not validate_youtube_url(url) or "list=" not in url:
        return jsonify({"error": "Not a playlist URL"}), 400

    try:
        opts = ydl_opts({
            "extract_flat": True,
            "skip_download": True,
            "noplaylist": False,
        })
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)

        entries = info.get("entries") or []
        videos = []
        for i, e in enumerate(entries):
            if i >= 100:  # cap to prevent abuse
                break
            if not e:
                continue
            vid = e.get("id")
            videos.append({
                "title": e.get("title") or "Unknown",
                "author": e.get("uploader") or e.get("channel") or "Unknown",
                "thumbnail": e.get("thumbnail") or (
                    f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg" if vid else None
                ),
                "url": f"https://www.youtube.com/watch?v={vid}" if vid else None,
                "duration": e.get("duration"),
            })

        return jsonify({
            "title": info.get("title") or "Playlist",
            "count": len(videos),
            "videos": videos,
        })
    except yt_dlp.utils.DownloadError as e:
        log.warning("playlist failed for %s: %s", url, e)
        return jsonify({"error": f"Could not fetch playlist: {str(e)[:200]}"}), 400
    except Exception:
        log.exception("Unexpected error in /api/playlist")
        return jsonify({"error": "Internal error"}), 500


@app.route("/api/file/<path:filename>")
def get_file(filename):
    target = (DOWNLOAD_DIR / filename).resolve()
    if not is_safe_path(DOWNLOAD_DIR, target):
        abort(403)
    if not target.is_file():
        return jsonify({"error": "File not found"}), 404
    return send_file(target, as_attachment=True)


@app.route("/healthz")
def healthz():
    return jsonify({"status": "ok", "downloads": len(list(DOWNLOAD_DIR.iterdir()))})


# --------------------------------------------------------------------------- #
# Frontend (single-file)
# --------------------------------------------------------------------------- #

INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>YouTube Downloader</title>
<style>
  :root { color-scheme: light dark; }
  body { font-family: system-ui, -apple-system, sans-serif; max-width: 820px;
         margin: 2rem auto; padding: 0 1rem; line-height: 1.5; }
  h1 { margin-bottom: .25rem; }
  .row { display: flex; gap: .5rem; }
  input[type=text] { flex: 1; padding: .65rem; font-size: 1rem;
                     border: 1px solid #8884; border-radius: 8px; }
  button { padding: .65rem 1.2rem; font-size: 1rem; cursor: pointer;
           border: none; border-radius: 8px; background: #2563eb; color: white; }
  button:hover { background: #1d4ed8; }
  button:disabled { opacity: .5; cursor: not-allowed; }
  .card { border: 1px solid #8884; border-radius: 10px; padding: 1rem;
          margin-top: 1rem; }
  .quality { display: flex; justify-content: space-between; align-items: center;
             padding: .6rem; border: 1px solid #8884; border-radius: 8px;
             margin: .4rem 0; }
  .meta { color: #888; font-size: .9rem; }
  .thumb { max-width: 240px; border-radius: 8px; }
  .error { color: #dc2626; }
  .spinner { display: inline-block; width: 1rem; height: 1rem;
             border: 2px solid #fff4; border-top-color: #fff;
             border-radius: 50%; animation: spin .7s linear infinite;
             vertical-align: middle; margin-right: .4rem; }
  @keyframes spin { to { transform: rotate(360deg); } }
</style>
</head>
<body>
<h1>YouTube Downloader</h1>
<p class="meta">Paste a video or playlist URL below.</p>

<div class="row">
  <input id="url" type="text" placeholder="https://www.youtube.com/watch?v=..." />
  <button id="fetchBtn" onclick="fetchInfo()">Fetch</button>
</div>

<div id="result"></div>

<script>
const $ = (id) => document.getElementById(id);

async function post(url, body) {
  const r = await fetch(url, {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body),
  });
  const data = await r.json().catch(() => ({error: "Bad response"}));
  if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
  return data;
}

async function fetchInfo() {
  const url = $("url").value.trim();
  const btn = $("fetchBtn");
  const out = $("result");
  out.innerHTML = "";
  if (!url) return;

  btn.disabled = true; btn.textContent = "Loading…";
  try {
    if (url.includes("list=")) {
      const data = await post("/api/playlist", {url});
      renderPlaylist(data);
    } else {
      const data = await post("/api/info", {url});
      renderVideo(data, url);
    }
  } catch (e) {
    out.innerHTML = `<div class="card error">${escapeHtml(e.message)}</div>`;
  } finally {
    btn.disabled = false; btn.textContent = "Fetch";
  }
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, c => ({
    "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
  }[c]));
}

function fmtDuration(s) {
  if (!s) return "";
  const h = Math.floor(s/3600), m = Math.floor((s%3600)/60), sec = s%60;
  return [h, m, sec].filter((v,i)=> i>0 || v>0).map(v=>String(v).padStart(2,"0")).join(":");
}

function renderVideo(data, url) {
  const out = $("result");
  out.innerHTML = `
    <div class="card">
      ${data.thumbnail ? `<img class="thumb" src="${escapeHtml(data.thumbnail)}" />` : ""}
      <h2>${escapeHtml(data.title || "Unknown")}</h2>
      <p class="meta">${escapeHtml(data.author || "")}
        ${data.length ? " · " + fmtDuration(data.length) : ""}
        ${data.view_count ? " · " + data.view_count.toLocaleString() + " views" : ""}
      </p>
      <h3>Available formats</h3>
      ${data.qualities.length === 0 ? '<p class="meta">No formats found.</p>' :
        data.qualities.map(q => `
        <div class="quality">
          <span>${escapeHtml(q.label)} <span class="meta">(${escapeHtml(q.size)})</span></span>
          <button onclick="download('${escapeHtml(url)}','${escapeHtml(q.format_id)}',this)">Download</button>
        </div>`).join("")}
    </div>`;
}

function renderPlaylist(data) {
  const out = $("result");
  out.innerHTML = `
    <div class="card">
      <h2>${escapeHtml(data.title)}</h2>
      <p class="meta">${data.count} videos</p>
      ${data.videos.map(v => `
        <div class="quality">
          <span>${escapeHtml(v.title)} <span class="meta">— ${escapeHtml(v.author || "")}</span></span>
          <button onclick="openVideo('${escapeHtml(v.url || "")}')">Open</button>
        </div>`).join("")}
    </div>`;
}

function openVideo(url) {
  if (!url) return;
  $("url").value = url;
  fetchInfo();
}

async function download(url, formatId, btn) {
  const orig = btn.textContent;
  btn.disabled = true;
  btn.innerHTML = '<span class="spinner"></span>Downloading';
  try {
    const data = await post("/api/download", {url, format_id: formatId});
    // Trigger browser download
    const a = document.createElement("a");
    a.href = `/api/file/${encodeURIComponent(data.file)}`;
    a.download = data.file;
    document.body.appendChild(a);
    a.click();
    a.remove();
    btn.textContent = "✓ Done";
    setTimeout(() => { btn.disabled = false; btn.textContent = orig; }, 1500);
  } catch (e) {
    alert("Download failed: " + e.message);
    btn.disabled = false; btn.textContent = orig;
  }
}

// Enter key submits
$("url").addEventListener("keydown", e => {
  if (e.key === "Enter") fetchInfo();
});
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# Startup
# --------------------------------------------------------------------------- #

def start_background_tasks():
    t = threading.Thread(target=cleanup_worker, daemon=True)
    t.start()
    log.info("Cleanup worker started (files older than %ds removed every %ds)",
             FILE_MAX_AGE, CLEANUP_INTERVAL)


start_background_tasks()


if __name__ == "__main__":
    debug = os.environ.get("FLASK_ENV") == "development"
    port = int(os.environ.get("PORT", 5000))
    log.info("Starting server on 0.0.0.0:%d (debug=%s)", port, debug)
    app.run(host="0.0.0.0", port=port, debug=debug)
