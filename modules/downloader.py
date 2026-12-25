import os, subprocess, tempfile, logging, threading, time
from pathlib import Path

log = logging.getLogger("ytdl")
_PAUSED = {}          # jid -> threading.Event (set = paused)
_PAUSED_LOCK = threading.Lock()


def pause(jid):
    with _PAUSED_LOCK:
        ev = _PAUSED.get(jid) or threading.Event()
        ev.set(); _PAUSED[jid] = ev


def resume(jid):
    with _PAUSED_LOCK:
        ev = _PAUSED.get(jid)
        if ev: ev.clear()


def is_paused(jid):
    with _PAUSED_LOCK:
        ev = _PAUSED.get(jid)
        return bool(ev and ev.is_set())


def download_with_ytdlp(url=None, outdir=None, client=None, tmpdir=None,
                        timeout=YTDLP_TIMEOUT, format=None, job_id=None,
                        progress_cb=None, **kwargs):
    """
    Stream yt-dlp progress line-by-line. Calls progress_cb(dict) with
    {percent, speed, eta, size, name} when provided. Returns Path.
    """
    if not url:
        raise ValueError("download_with_ytdlp: url is required")
    workdir = tmpdir or outdir or make_tmpdir()
    os.makedirs(workdir, exist_ok=True)
    cmd = _build_cmd(url, workdir, client=client, fmt=format)
    log.info("yt-dlp cmd: %s", " ".join(cmd))

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    last = {"percent": 0, "speed": 0, "eta": None, "size": None, "name": None}
    deadline = time.time() + timeout if timeout else None
    try:
        for line in proc.stdout:
            line = line.rstrip("\n")
            # yt-dlp --progress lines look like:
            # [download]  42.3% of 123.45MiB at 1.23MiB/s ETA 00:12
            if "[download]" in line and "%" in line:
                parts = line.split()
                for i, tok in enumerate(parts):
                    if tok.endswith("%"):
                        try: last["percent"] = float(tok[:-1])
                        except ValueError: pass
                    if tok == "at" and i + 1 < len(parts):
                        last["speed"] = _parse_size(parts[i+1])
                    if tok == "ETA" and i + 1 < len(parts):
                        last["eta"] = _parse_eta(parts[i+1])
                    if tok == "of" and i + 1 < len(parts):
                        last["size"] = _parse_size(parts[i+1])
                if progress_cb:
                    try: progress_cb(dict(last))
                    except Exception: pass

            # pause gate: block reading more output until resumed
            if job_id:
                while is_paused(job_id):
                    time.sleep(0.25)

            if deadline and time.time() > deadline:
                proc.kill()
                raise RuntimeError(f"yt-dlp timed out after {timeout}s")
    finally:
        proc.stdout.close()
        rc = proc.wait()

    if rc != 0:
        _cleanup_partials(workdir)
        raise RuntimeError(f"yt-dlp exited rc={rc}")

    path = _find_produced(workdir, "")
    if not path:
        raise RuntimeError("yt-dlp succeeded but produced no file")
    p = Path(path)
    log.info("produced: %s (%d bytes)", p, p.stat().st_size)
    return p


def _parse_size(s):
    """'123.45MiB' -> bytes (approx)."""
    s = s.strip().replace(",", "")
    units = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3,
             "KB": 1000, "MB": 1000**2, "GB": 1000**3}
    for u in sorted(units, key=len, reverse=True):
        if s.endswith(u):
            try: return float(s[:-len(u)]) * units[u]
            except ValueError: return 0
    try: return float(s)
    except ValueError: return 0


def _parse_eta(s):
    """'00:12' or '12:34:56' -> seconds."""
    try:
        parts = [int(x) for x in s.split(":")]
        if len(parts) == 2: return parts[0]*60 + parts[1]
        if len(parts) == 3: return parts[0]*3600 + parts[1]*60 + parts[2]
    except Exception:
        pass
    return None
