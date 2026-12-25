# app.py
import os, json, time, uuid, threading, logging, subprocess
from pathlib import Path

from flask import Flask, request, jsonify, send_file, render_template

from modules import downloader, servers, uptime, ram, disk, cookies

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

app = Flask(__name__)

# ---- config ----
DOWNLOAD_DIR = Path(os.environ.get("YY_DOWNLOAD_DIR", "/srv/yy/downloads"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
PROBE_TIMEOUT = 60
CLIENTS = ["visionos", "web", "ios", "android", "tv"]

# ---- job store ----
JOBS = {}
JOBS_LOCK = threading.Lock()


def _new_job(url):
    jid = uuid.uuid4().hex[:12]
    job = {
        "id": jid, "url": url, "status": "queued", "running": False,
        "progress": 0, "speed": 0, "eta": None, "size": None,
        "name": None, "path": None, "error": None, "stage": None,
        "created": time.time(),
    }
    with JOBS_LOCK:
        JOBS[jid] = job
    return job


def _update(jid, **kw):
    with JOBS_LOCK:
        if jid in JOBS:
            JOBS[jid].update(kw)


def _get(jid):
    with JOBS_LOCK:
        return dict(JOBS.get(jid) or {})


# ---- probe ----
def _probe(url):
    """Return (usable_clients, formats_count, reason)."""
    usable, fmt_count, reason = [], 0, "ok"
    for c in CLIENTS:
        try:
            cmd = ["yt-dlp", "--no-playlist", "--skip-download", "--dump-json",
                   "--extractor-args", f"youtube:player_client={c}", url]
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=PROBE_TIMEOUT)
            if p.returncode == 0 and p.stdout.strip():
                info = json.loads(p.stdout.splitlines()[0])
                fmts = len(info.get("formats") or [])
                if fmts:
                    usable.append(c)
                    fmt_count = max(fmt_count, fmts)
                    log.info("probe %s: ✓ formats=%d reason=ok", c, fmts)
                else:
                    log.info("probe %s: ✗ no formats", c)
            else:
                log.info("probe %s: ✗ rc=%s reason=%s", c, p.returncode,
                         (p.stderr or "").strip()[-200:])
        except subprocess.TimeoutExpired:
            log.info("probe %s: ✗ timeout", c)
        except Exception as e:
            reason = str(e)
            log.warning("probe %s error: %s", c, e)
    return usable, fmt_count, reason


# ---- worker ----
def _process_download(jid, url):
    _update(jid, status="running", running=True, stage="probing")
    try:
        usable, fmt_count, _ = _probe(url)
        log.info("usable clients: %s", ",".join(usable) or "(none)")
        if not usable:
            raise RuntimeError("no usable clients")

        tmpdir = downloader.make_tmpdir()
        last_err = None
        produced = None
        for i, client in enumerate(usable, 1):
            log.info("attempt %d/%d: client=%s", i, len(usable), client)
            _update(jid, stage=f"downloading ({client})")
            try:
                produced = downloader.download_with_ytdlp(
                    url=url, outdir=tmpdir, client=client,
                )
                log.info("client %s succeeded", client)
                break
            except Exception as e:
                last_err = e
                log.error("client %s failed: %s", client, e)

        if produced is None:
            raise last_err or RuntimeError("all clients failed")

        # produced is a pathlib.Path
        dest = DOWNLOAD_DIR / produced.name
        if dest.exists():
            dest.unlink()
        produced.replace(dest)

        _update(jid, status="done", running=False, progress=100,
                name=dest.name, size=dest.stat().st_size, path=str(dest),
                stage="done")
        log.info("job %s done: %s (%d bytes)", jid, dest.name, dest.stat().st_size)
    except Exception as e:
        log.error("job %s failed", jid, exc_info=True)
        _update(jid, status="error", running=False, error=str(e), stage="error")


def _runner(jid, url):
    try:
        _process_download(jid, url)
    except Exception as e:
        log.exception("runner crashed: %s", e)
        _update(jid, status="error", running=False, error=str(e))


# ---- routes ----
@app.route("/")
def index():
    return render_template("index.html")


@app.route("/download", methods=["POST"])
def download():
    data = request.get_json(silent=True) or request.form
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "url required"}), 400
    job = _new_job(url)
    threading.Thread(target=_runner, args=(job["id"], url),
                     name=f"runner-{job['id'][:6]}", daemon=True).start()
    return jsonify({"id": job["id"], "status": "queued"}), 202


@app.route("/status/<jid>")
def status(jid):
    job = _get(jid)
    if not job:
        return jsonify({"error": "not found"}), 404
    return jsonify(job)


@app.route("/jobs")
def jobs_list():
    with JOBS_LOCK:
        return jsonify(sorted(JOBS.values(), key=lambda j: j["created"], reverse=True))


@app.route("/cancel/<jid>", methods=["POST"])
def cancel(jid):
    job = _get(jid)
    if not job:
        return jsonify({"error": "not found"}), 404
    _update(jid, status="error", error="cancelled", running=False)
    return jsonify({"ok": True})


@app.route("/file/<jid>")
def file_get(jid):
    job = _get(jid)
    if not job or not job.get("path"):
        return jsonify({"error": "not found"}), 404
    p = Path(job["path"])
    if not p.is_file():
        return jsonify({"error": "file gone"}), 404
    return send_file(str(p), as_attachment=True, download_name=p.name)


@app.route("/diagnostics")
def diagnostics():
    return jsonify({
        "server_running": servers.server_running(),
        "uptime": uptime.human(),
        "ram_free_mb": ram.free_mb(),
        "ram_total_mb": ram.total_mb(),
        "disk_free_mb": disk.free_mb(),
        "disk_total_mb": disk.total_mb(),
        "cookies_present": cookies.present(),
        "cookies_valid": cookies.valid(),
        "services": servers.all_services(),
    })


@app.route("/cookies/upload", methods=["POST"])
def upload_cookies():
    f = request.files.get("file")
    if not f:
        return jsonify({"error": "no file"}), 400
    try:
        return jsonify(cookies.save_upload(f))
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/cookies")
def cookies_status():
    return jsonify(cookies.status())


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, threaded=True)
