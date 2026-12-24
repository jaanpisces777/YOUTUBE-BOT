"""In-memory job store for progress tracking."""

import threading
import time
import uuid

_LOCK = threading.Lock()
_JOBS = {}

# Lifecycle of a job:
#   state: queued | diagnosing | downloading | ready | error
#   stages: list of {name, label, status, progress, detail}
#     status: pending | active | done | failed | skipped
#   events: list of {ts, level, msg}

_STAGE_DEFS = [
    ("validate",  "Validating URL"),
    ("diagnose",  "Diagnosing clients"),
    ("prepare",   "Preparing download"),
    ("download",  "Downloading from YouTube"),
    ("finalize",  "Finalizing file"),
]


def new_job(url: str, mode: str) -> str:
    jid = uuid.uuid4().hex[:12]
    now = time.time()
    with _LOCK:
        _JOBS[jid] = {
            "id": jid,
            "url": url,
            "mode": mode,
            "state": "queued",
            "created": now,
            "updated": now,
            "error": None,
            "stages": [
                {"name": n, "label": lbl, "status": "pending",
                 "progress": 0.0, "detail": ""}
                for (n, lbl) in _STAGE_DEFS
            ],
            "events": [],
            "result": None,  # filled by caller: {filename, size, path}
        }
    return jid


def _touch(j: dict):
    j["updated"] = time.time()


def event(jid: str, msg: str, level: str = "info"):
    with _LOCK:
        j = _JOBS.get(jid)
        if not j:
            return
        j["events"].append({
            "ts": time.strftime("%H:%M:%S"),
            "level": level,
            "msg": msg[:1000],
        })
        if len(j["events"]) > 300:
            j["events"] = j["events"][-300:]
        _touch(j)


def stage_start(jid: str, name: str, detail: str = ""):
    with _LOCK:
        j = _JOBS.get(jid)
        if not j:
            return
        for s in j["stages"]:
            if s["name"] == name:
                s["status"] = "active"
                s["detail"] = detail
                s["progress"] = 0.0
                break
        _touch(j)


def stage_progress(jid: str, name: str, progress: float, detail: str = ""):
    with _LOCK:
        j = _JOBS.get(jid)
        if not j:
            return
        for s in j["stages"]:
            if s["name"] == name:
                s["progress"] = max(0.0, min(1.0, float(progress)))
                if detail:
                    s["detail"] = detail
                break
        _touch(j)


def stage_done(jid: str, name: str, detail: str = ""):
    with _LOCK:
        j = _JOBS.get(jid)
        if not j:
            return
        for s in j["stages"]:
            if s["name"] == name:
                s["status"] = "done"
                s["progress"] = 1.0
                if detail:
                    s["detail"] = detail
                break
        _touch(j)


def stage_fail(jid: str, name: str, detail: str = ""):
    with _LOCK:
        j = _JOBS.get(jid)
        if not j:
            return
        for s in j["stages"]:
            if s["name"] == name:
                s["status"] = "failed"
                if detail:
                    s["detail"] = detail
                break
        _touch(j)


def stage_skip(jid: str, name: str, detail: str = ""):
    with _LOCK:
        j = _JOBS.get(jid)
        if not j:
            return
        for s in j["stages"]:
            if s["name"] == name:
                s["status"] = "skipped"
                if detail:
                    s["detail"] = detail
                break
        _touch(j)


def set_state(jid: str, state: str, error: str = None):
    with _LOCK:
        j = _JOBS.get(jid)
        if not j:
            return
        j["state"] = state
        if error is not None:
            j["error"] = error
        _touch(j)


def set_result(jid: str, filename: str, size: int, path: str):
    with _LOCK:
        j = _JOBS.get(jid)
        if not j:
            return
        j["result"] = {"filename": filename, "size": size, "path": path}
        j["state"] = "ready"
        _touch(j)


def snapshot(jid: str):
    with _LOCK:
        j = _JOBS.get(jid)
        if not j:
            return None
        # Return a copy to avoid races with mutating from the route handler.
        return {
            "id": j["id"],
            "url": j["url"],
            "mode": j["mode"],
            "state": j["state"],
            "error": j["error"],
            "created": j["created"],
            "updated": j["updated"],
            "stages": [dict(s) for s in j["stages"]],
            "events": list(j["events"][-200:]),
            "result": dict(j["result"]) if j["result"] else None,
        }


def cleanup(jid: str):
    with _LOCK:
        _JOBS.pop(jid, None)
