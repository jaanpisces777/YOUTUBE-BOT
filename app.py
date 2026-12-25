# app.py
import os, json, time, uuid, threading, logging, subprocess, secrets
from pathlib import Path

from flask import Flask, request, jsonify, send_file, render_template

from modules import downloader, servers, uptime, ram, disk, cookies, youtube, registry

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

app = Flask(__name__)

# ---- config ----
DOWNLOAD_DIR = Path(os.environ.get("YY_DOWNLOAD_DIR", "/srv/yy/downloads"))
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
PROBE_TIMEOUT = 60
CLIENTS = ["visionos", "web", "ios", "android", "tv"]

# ---- API key ----
APIKEY_FILE = Path(os.environ.get("YY_APIKEY_FILE", "/srv/yy/apikey.txt"))

def _load_apikey():
    if not APIKEY_FILE.is_file():
        key = secrets.token_urlsafe(32)
        APIKEY_FILE.write_text(key + "\n")
        try: APIKEY_FILE.chmod(0o600)
        except OSError: pass
        log.info("generated API key -> %s", APIKEY_FILE)
        return key
    return APIKEY_FILE.read_text().strip().splitlines()[0]

API_KEY = _load_apikey()

def _require_key():
    k = request.headers.get("X-API-Key") or request.args.get("api_key")
    if not k or not secrets.compare_digest(k, API_KEY):
        return jsonify({"error": "unauthorized"}), 401
    return None

# ---- module registry ----
registry.register("youtube", {
    "matches": youtube.is_youtube,
    "probe": youtube.probe,
    "download": lambda url, outdir, **kw: (
        youtube.download_playlist(url, outdir, **kw)
        if youtube.is_playlist(url)
        else youtube.download_video(url, outdir, **kw)
    ),
})

# ---- job store ----
JOBS = {}
JOBS_LOCK = threading.Lock()

def _new_job(url):
    jid = uuid.uuid4().hex[:12]
    job = {
        "id": jid, "url": url, "status": "queued", "running": False,
        "progress": 0, "speed": 0, "eta": None, "size": None,
        "name": None, "path": None, "files": [], "count": 0,
        "error": None, "stage": None, "module": None,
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


# ---- worker ----
def _process_download(jid, url):
    _update(jid, status="running", running=True, stage="routing")
    try:
        name, mod = registry.find(url)
        if not mod:
            raise RuntimeError(f"no module matches url: {url}")
        log.info("job %s -> module=%s", jid, name)
        _update(jid, module=name, stage=f"probing ({name})")

        probe = mod["probe"](url)
        if not probe.get("ok"):
            raise RuntimeError(f"probe failed: {probe.get('reason')}")
        _update(jid, name=probe.get("title"))

        tmpdir = downloader.make_tmpdir()
        _update(jid, stage=f"downloading ({name})")

        def cb(d):
            upd = {}
            if d.get("percent") is not None: upd["progress"] = d["percent"]
            if d.get("speed")   is not None: upd["speed"]    = d["speed"]
            if d.get("eta")     is not None: upd["eta"]      = d["eta"]
            if d.get("size")    is not None: upd["size"]     = d["size"]
            if upd: _update(jid, **upd)

        result = mod["download"](url, tmpdir, job_id=jid, progress_cb=cb)

        paths = result if isinstance(result, list) else [result]
        moved = []
        for p in paths:
            p = Path(p)
            dest = DOWNLOAD_DIR / p.name
            if dest.exists(): dest.unlink()
            p.replace(dest)
            moved.append(dest)

        primary = moved[0]
        _update(jid, status="done", running=False, progress=100,
                name=primary.name, size=primary.stat().st_size,
                path=str(primary), files=[str(m) for m in moved],
                count=len(moved), stage="done")
        log.info("job %s done: %d file(s), first=%s", jid, len(moved), primary.name)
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
    if not job: return jsonify({"error": "not found"}), 404
    return jsonify(job)

@app.route("/jobs")
def jobs_list():
    with JOBS_LOCK:
        return jsonify(sorted(JOBS.values(), key=lambda j: j["created"], reverse=True))

@app.route("/cancel/<jid>", methods=["POST"])
def cancel(jid):
    if not _get(jid): return jsonify({"error": "not found"}), 404
    _update(jid, status="error", error="cancelled", running=False)
    return jsonify({"ok": True})

@app.route("/pause/<jid>", methods=["POST"])
def pause_job(jid):
    downloader.pause(jid); return jsonify({"ok": True})

@app.route("/resume/<jid>", methods=["POST"])
def resume_job(jid):
    downloader.resume(jid); return jsonify({"ok": True})

@app.route("/file/<jid>")
def file_get(jid):
    job = _get(jid)
    if not job or not job.get("path"): return jsonify({"error": "not found"}), 404
    p = Path(job["path"])
    if not p.is_file(): return jsonify({"error": "file gone"}), 404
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
        "modules": registry.names(),
        "api_key": API_KEY,
        "api_key_file": str(APIKEY_FILE),
    })

@app.route("/cookies/upload", methods=["POST"])
def upload_cookies():
    f = request.files.get("file")
    if not f: return jsonify({"error": "no file"}), 400
    try: return jsonify(cookies.save_upload(f))
    except Exception as e: return jsonify({"error": str(e)}), 500

@app.route("/cookies")
def cookies_status():
    return jsonify(cookies.status())


# ---- API-key protected ----
@app.route("/api/download", methods=["POST"])
def api_download():
    err = _require_key()
    if err: return err
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url: return jsonify({"error": "url required"}), 400
    job = _new_job(url)
    threading.Thread(target=_runner, args=(job["id"], url), daemon=True).start()
    return jsonify({"id": job["id"], "status": "queued",
                    "status_url": f"/api/status/{job['id']}",
                    "file_url": f"/api/file/{job['id']}"}), 202

@app.route("/api/status/<jid>")
def api_status(jid):
    err = _require_key()
    if err: return err
    job = _get(jid)
    if not job: return jsonify({"error": "not found"}), 404
    return jsonify(job)

@app.route("/api/file/<jid>")
def api_file(jid):
    err = _require_key()
    if err: return err
    job = _get(jid)
    if not job or not job.get("path"): return jsonify({"error": "not found"}), 404
    p = Path(job["path"])
    if not p.is_file(): return jsonify({"error": "file gone"}), 404
    return send_file(str(p), as_attachment=True, download_name=p.name)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, threaded=True)
