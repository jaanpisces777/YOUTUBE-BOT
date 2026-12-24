#!/usr/bin/env python3
"""Multi-module YouTube downloader — Flask entry point."""

import hmac
import logging
import os
import threading
import time
from pathlib import Path

from flask import (
    Flask, after_this_request, jsonify, request, send_file,
    send_from_directory,
)

from modules import clients, cookies as cookies_mod, downloader, jobs
from modules.config import (
    BACKEND, COOKIE_API_TOKEN, MAX_CONCURRENT_DOWNLOADS, MAX_COOKIE_BYTES,
    MAX_DOWNLOAD_BYTES, YT_URL_RE, YTDLP, PYTUBEFIX,
)

app = Flask(__name__)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    force=True,
)
log = logging.getLogger("ytdl")

_download_sem = threading.Semaphore(MAX_CONCURRENT_DOWNLOADS)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _has_ffmpeg() -> bool:
    import shutil
    return shutil.which("ffmpeg") is not None


def _js_runtime() -> str:
    import shutil
    for name in ("node", "nodejs", "qjs", "quickjs", "deno", "bun"):
        p = shutil.which(name)
        if p:
            return p
    return ""


def _process_download(jid: str, url: str, mode: str,
                      cookies_content: str, user_agent: str,
                      visitor_data: str):
    """Runs in a background thread. Updates the job's stages/events."""
    tmpdir = None
    try:
        # 1) validate
        jobs.stage_start(jid, "validate")
        if not url:
            raise ValueError("Missing URL")
        if not YT_URL_RE.match(url):
            raise ValueError("Invalid YouTube URL")
        jobs.stage_done(jid, "validate", "URL is a valid YouTube link")

        # 2) diagnose
        jobs.stage_start(jid, "diagnose")
        cookies_file = None
        if cookies_content:
            try:
                tmpdir = downloader.make_tmpdir()
                ck = tmpdir / "cookies.txt"
                n = cookies_mod.write_cookies(cookies_content, ck)
                cookies_file = ck
                jobs.event(jid, f"using client cookies ({n} rows)", "info")
            except ValueError as e:
                jobs.event(jid, f"client cookies rejected: {e}", "warn")
        if cookies_file is None and cookies_mod.COOKIES_PATH.exists():
            cookies_file = cookies_mod.COOKIES_PATH
            jobs.event(jid, f"using server cookies.txt", "info")

        diag = clients.diagnose(url, cookies_file)
        for r in diag["results"]:
            marker = "✓" if r["usable"] else "✗"
            jobs.event(
                jid,
                f"probe {r['client']}: {marker} formats={r['formats']} "
                f"reason={r['reason']}",
                "info" if r["usable"] else "warn",
            )
        working = diag["summary"]["usable_clients"]
        if working:
            jobs.event(jid, f"usable clients: {', '.join(working)}", "ok")
            jobs.stage_done(jid, "diagnose",
                            f"{len(working)} working client(s): "
                            + ", ".join(working))
        else:
            jobs.event(jid, "no client returned usable formats", "warn")
            jobs.stage_done(jid, "diagnose",
                            "no working client found; will still try")

        # 3) prepare
        jobs.stage_start(jid, "prepare")
        if tmpdir is None:
            tmpdir = downloader.make_tmpdir()
        jobs.stage_done(jid, "prepare", "temp directory ready")

        # 4) download — try clients in order until one works
        jobs.stage_start(jid, "download")
        attempts = working or ["web_safari", "web", "android", "visionos"]
        last_err = None
        produced = None

        for i, client in enumerate(attempts):
            jobs.event(jid, f"attempt {i+1}/{len(attempts)}: client={client}",
                       "info")
            try:
                produced = downloader.download_with_ytdlp(
                    url, mode, tmpdir,
                    client_list=[client],
                    cookies_file=cookies_file,
                    user_agent=user_agent,
                    visitor_data=visitor_data,
                    on_log=lambda m: jobs.event(jid, m, "debug"),
                )
                jobs.event(jid, f"client {client} succeeded", "ok")
                break
            except Exception as e:
                last_err = e
                jobs.event(jid, f"client {client} failed: {e}", "err")
                continue

        if produced is None:
            raise last_err or RuntimeError("all clients failed")

        size = produced.stat().st_size
        jobs.stage_progress(jid, "download", 1.0,
                            f"{size // 1024} KB")
        jobs.stage_done(jid, "download",
                        f"downloaded {size // 1024} KB with client "
                        f"{attempts[attempts.index(produced.name) if False else -1] if False else ''}".strip())

        # 5) finalize
        jobs.stage_start(jid, "finalize")
        jobs.stage_done(jid, "finalize", f"ready: {produced.name}")

        jobs.set_result(jid, produced.name, size, str(produced))
    except Exception as e:
        log.exception("job %s failed", jid)
        jobs.event(jid, f"fatal: {e}", "err")
        # Mark the active stage as failed if we can guess which.
        for stage_name in ("download", "prepare", "diagnose", "validate"):
            # No direct way to query; set_state below is the source of truth.
            pass
        jobs.set_state(jid, "error", error=str(e))
        if tmpdir:
            downloader.cleanup_tmpdir(tmpdir)


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return send_from_directory(Path(__file__).parent, "index.html")


@app.route("/sw.js")
def sw():
    return "", 204


@app.route("/health")
def health():
    info = cookies_mod.inspect()
    return jsonify({
        "status": "ok",
        "backend": BACKEND,
        "yt_dlp": YTDLP or False,
        "pytubefix": PYTUBEFIX,
        "ffmpeg": _has_ffmpeg(),
        "js_runtime": _js_runtime() or False,
        "local_cookies": info["exists"],
        "cookie_rows": info.get("rows", 0),
        "cookie_has_sid": info.get("has_sid", False),
        "cookie_has_sapisid": info.get("has_sapisid", False),
        "cookie_has_login_info": info.get("has_login_info", False),
        "cookie_api_token_required": bool(COOKIE_API_TOKEN),
        "max_concurrent_downloads": MAX_CONCURRENT_DOWNLOADS,
    })


@app.route("/cookies", methods=["POST"])
def receive_cookies():
    if COOKIE_API_TOKEN:
        token = request.headers.get("X-Cookie-Token", "")
        if not hmac.compare_digest(token, COOKIE_API_TOKEN):
            return jsonify({"message": "unauthorized"}), 401
    f = request.files.get("cookies")
    if f is None:
        return jsonify({"message": "missing cookies file"}), 400
    raw = f.read(MAX_COOKIE_BYTES + 1)
    if len(raw) > MAX_COOKIE_BYTES:
        return jsonify({"message": "cookies file too large"}), 400
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return jsonify({"message": "cookies file is not UTF-8"}), 400
    try:
        n = cookies_mod.write_cookies(text)
    except ValueError as e:
        return jsonify({"message": str(e)}), 400
    return jsonify({"ok": True, "count": n,
                    "info": cookies_mod.inspect()})


@app.route("/cookies/delete", methods=["POST"])
def delete_cookies():
    if COOKIE_API_TOKEN:
        token = request.headers.get("X-Cookie-Token", "")
        if not hmac.compare_digest(token, COOKIE_API_TOKEN):
            return jsonify({"message": "unauthorized"}), 401
    removed = cookies_mod.delete_cookies()
    return jsonify({"ok": True, "removed": removed})


@app.route("/diagnose", methods=["POST"])
def diagnose():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"message": "Missing URL"}), 400
    if not YT_URL_RE.match(url):
        return jsonify({"message": "Invalid YouTube URL"}), 400
    if not YTDLP:
        return jsonify({"message": "yt-dlp not available"}), 500
    cookies_file = cookies_mod.COOKIES_PATH if cookies_mod.COOKIES_PATH.exists() else None
    return jsonify(clients.diagnose(url, cookies_file))


@app.route("/start", methods=["POST"])
def start_download():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    mode = (data.get("format") or "video").strip().lower()
    cookies_content = (data.get("cookies") or "").strip()
    user_agent = (data.get("user_agent") or "").strip() or \
                 (request.headers.get("User-Agent") or "").strip()
    visitor_data = (data.get("visitor_data") or "").strip()

    if not url:
        return jsonify({"message": "Missing URL"}), 400
    if not YT_URL_RE.match(url):
        return jsonify({"message": "Invalid YouTube URL"}), 400
    if mode not in ("video", "audio"):
        return jsonify({"message": "format must be 'video' or 'audio'"}), 400
    if not _download_sem.acquire(blocking=False):
        return jsonify({"message": "Too many downloads running, wait"}), 429

    jid = jobs.new_job(url, mode)
    jobs.event(jid, f"job created: mode={mode}", "info")
    jobs.event(jid, f"url: {url}", "info")

    def runner():
        try:
            _process_download(jid, url, mode,
                              cookies_content, user_agent, visitor_data)
        finally:
            _download_sem.release()

    threading.Thread(target=runner, daemon=True).start()
    return jsonify({"job_id": jid})


@app.route("/status/<jid>")
def status(jid):
    snap = jobs.snapshot(jid)
    if not snap:
        return jsonify({"message": "unknown job"}), 404
    return jsonify(snap)


@app.route("/file/<jid>")
def file(jid):
    snap = jobs.snapshot(jid)
    if not snap:
        return jsonify({"message": "unknown job"}), 404
    if snap["state"] != "ready" or not snap["result"]:
        return jsonify({"message": "not ready"}), 409
    path = Path(snap["result"]["path"])
    if not path.exists():
        return jsonify({"message": "file missing"}), 410

    tmpdir = path.parent

    @after_this_request
    def cleanup(response):
        jobs.cleanup(jid)
        downloader.cleanup_tmpdir(tmpdir)
        return response

    return send_file(
        path, as_attachment=True,
        download_name=snap["result"]["filename"],
        mimetype=downloader.mime_for(path),
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
