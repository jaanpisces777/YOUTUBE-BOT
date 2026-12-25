# modules/youtube.py
import os, re, json, logging, subprocess
from pathlib import Path
from . import downloader

log = logging.getLogger("youtube")

YT_URL_RE = re.compile(
    r"(https?://)?(www\.)?"
    r"(youtube\.com/(watch\?v=|shorts/|live/|embed/)|youtu\.be/)"
    r"([A-Za-z0-9_-]{11})"
)

def is_youtube(url):
    return bool(YT_URL_RE.search(url or ""))

def video_id(url):
    m = YT_URL_RE.search(url or "")
    return m.group(5) if m else None

def is_playlist(url):
    return "list=" in (url or "") and "watch?v=" not in (url or "") \
           or "/playlist?" in (url or "")

def probe(url, client="visionos", timeout=60):
    """Return {ok, formats, title, duration, reason} for one URL."""
    cmd = ["yt-dlp", "--no-playlist", "--skip-download", "--dump-json",
           "--extractor-args", f"youtube:player_client={client}", url]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if p.returncode != 0 or not p.stdout.strip():
            return {"ok": False, "reason": (p.stderr or "").strip()[-200:]}
        info = json.loads(p.stdout.splitlines()[0])
        return {
            "ok": True,
            "formats": len(info.get("formats") or []),
            "title": info.get("title"),
            "duration": info.get("duration"),
            "uploader": info.get("uploader"),
            "reason": "ok",
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "timeout"}
    except Exception as e:
        return {"ok": False, "reason": str(e)}

def download_video(url, outdir, client="visionos", job_id=None,
                   progress_cb=None, fmt=None):
    """Single video. Returns Path."""
    return downloader.download_with_ytdlp(
        url=url, outdir=outdir, client=client,
        job_id=job_id, progress_cb=progress_cb, format=fmt,
    )

def download_playlist(url, outdir, client="visionos", job_id=None,
                      progress_cb=None, limit=None):
    """Playlist -> list of Paths. Streams per-item progress."""
    os.makedirs(outdir, exist_ok=True)
    outtmpl = os.path.join(outdir, "%(playlist_index)03d-%(title).100s-%(id)s.%(ext)s")
    cmd = [
        "yt-dlp", "--yes-playlist", "--newline", "--progress",
        "--socket-timeout", str(downloader.YTDLP_SOCKET_TIMEOUT),
        "--retries", str(downloader.YTDLP_RETRIES),
        "--fragment-retries", str(downloader.YTDLP_FRAGMENT_RETRIES),
        "--no-warnings", "-f", fmt or downloader.YTDLP_FORMAT, "-o", outtmpl,
    ]
    if os.path.isfile(downloader.COOKIES_PATH):
        cmd += ["--cookies", downloader.COOKIES_PATH]
    if client:
        args = ("youtube:player_client=web,ios,visionos"
                if os.path.isfile(downloader.COOKIES_PATH) and client == "visionos"
                else f"youtube:player_client={client}")
        cmd += ["--extractor-args", args]
    if limit:
        cmd += ["--playlist-end", str(int(limit))]
    cmd.append(url)

    log.info("playlist cmd: %s", " ".join(cmd))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    try:
        for line in proc.stdout:
            line = line.rstrip("\n")
            if progress_cb and ("[download]" in line or "[download] Destination" in line):
                if "Destination:" in line:
                    progress_cb({"item": line.split("Destination:", 1)[1].strip(),
                                 "percent": 0})
                elif "%" in line:
                    toks = line.split()
                    pct = next((float(t[:-1]) for t in toks if t.endswith("%")), None)
                    if pct is not None:
                        progress_cb({"percent": pct})
            if job_id:
                while downloader.is_paused(job_id):
                    import time; time.sleep(0.25)
    finally:
        try: proc.stdout.close()
        except Exception: pass
        rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"playlist yt-dlp rc={rc}")
    files = sorted(Path(outdir).glob("*"))
    files = [f for f in files if f.is_file()
             and not f.name.endswith((".part", ".ytdl", ".temp"))]
    return files
