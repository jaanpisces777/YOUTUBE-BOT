# modules/downloader.py
import os, subprocess, tempfile, logging, threading, time
from pathlib import Path

log = logging.getLogger("ytdl")

YTDLP_TIMEOUT = 300
YTDLP_SOCKET_TIMEOUT = 30
YTDLP_RETRIES = 3
YTDLP_FRAGMENT_RETRIES = 3
YTDLP_FORMAT = "b[height<=720]/bv*[height<=720]+ba/b"

try:
    from . import cookies as _cookies
    COOKIES_PATH = _cookies.path()
except Exception:
    COOKIES_PATH = os.environ.get("YTDLP_COOKIES", "/srv/yy/cookies.txt")

_PAUSED = {}
_PAUSED_LOCK = threading.Lock()


# ---- pause / resume ----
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


# ---- helpers ----
def make_tmpdir(prefix="ytdlp-"):
    base = os.environ.get("YY_TMPDIR") or tempfile.gettempdir()
    os.makedirs(base, exist_ok=True)
    return tempfile.mkdtemp(prefix=prefix, dir=base)


def _cleanup_partials(outdir):
    try:
        for name in os.listdir(outdir):
            if name.endswith((".part", ".ytdl", ".temp")):
                try: os.remove(os.path.join(outdir, name))
                except OSError: pass
    except OSError:
        pass


def _build_cmd(url, outdir, client=None, fmt=None):
    outtmpl = os.path.join(outdir, "%(title).120s-%(id)s.%(ext)s")
    cmd = [
        "yt-dlp", "--no-playlist", "--no-part", "--newline", "--progress",
        "--socket-timeout", str(YTDLP_SOCKET_TIMEOUT),
        "--retries", str(YTDLP_RETRIES),
        "--fragment-retries", str(YTDLP_FRAGMENT_RETRIES),
        "--no-warnings", "-f", fmt or YTDLP_FORMAT, "-o", outtmpl,
    ]
    if os.path.isfile(COOKIES_PATH):
        cmd += ["--cookies", COOKIES_PATH]
    else:
        log.warning("cookies.txt not found at %s", COOKIES_PATH)
    if client:
        if os.path.isfile(COOKIES_PATH) and client == "visionos":
            args = "youtube:player_client=web,ios,visionos"
        else:
            args = f"youtube:player_client={client}"
        cmd += ["--extractor-args", args]
    cmd.append(url)
    return cmd


def _find_produced(workdir, stdout):
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line and os.path.isfile(line):
            return line
    try:
        files = [os.path.join(workdir, f) for f in os.listdir(workdir)
                 if os.path.isfile(os.path.join(workdir, f))
                 and not f.endswith((".part", ".ytdl", ".temp"))]
        if files:
            return max(files, key=os.path.getmtime)
    except OSError:
        pass
    return None


def _parse_size(s):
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
    try:
        parts = [int(x) for x in s.split(":")]
        if len(parts) == 2: return parts[0]*60 + parts[1]
        if len(parts) == 3: return parts[0]*3600 + parts[1]*60 + parts[2]
    except Exception:
        pass
    return None


# ---- main downloader (streaming) ----
def download_with_ytdlp(url=None, outdir=None, client=None, tmpdir=None,
                        timeout=YTDLP_TIMEOUT, format=None, job_id=None,
                        progress_cb=None, **kwargs):
    """
    Stream yt-dlp progress line-by-line.
    progress_cb(dict) receives {percent, speed, eta, size} when provided.
    Returns pathlib.Path to the produced file.
    """
    if not url:
        raise ValueError("download_with_ytdlp: url is required")
    workdir = tmpdir or outdir or make_tmpdir()
    os.makedirs(workdir, exist_ok=True)
    cmd = _build_cmd(url, workdir, client=client, fmt=format)
    log.info("yt-dlp cmd: %s", " ".join(cmd))

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    last = {"percent": 0, "speed": 0, "eta": None, "size": None}
    deadline = time.time() + timeout if timeout else None
    try:
        for line in proc.stdout:
            line = line.rstrip("\n")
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

            if job_id:
                while is_paused(job_id):
                    time.sleep(0.25)

            if deadline and time.time() > deadline:
                proc.kill()
                raise RuntimeError(f"yt-dlp timed out after {timeout}s")
    finally:
        try: proc.stdout.close()
        except Exception: pass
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


# ---- Pytube fallback ----
def download_with_pytubefix(url, outdir, on_progress=None):
    """Fallback downloader using pytubefix. Returns Path."""
    from pytubefix import YouTube
    from pytubefix.cli import on_progress as _op
    yt = YouTube(url, on_progress_callback=on_progress or _op)
    stream = (yt.streams.filter(progressive=True, file_extension="mp4")
                 .order_by("resolution").desc().first())
    if not stream:
        stream = yt.streams.get_highest_resolution()
    if not stream:
        raise RuntimeError("pytubefix: no downloadable stream")
    os.makedirs(outdir, exist_ok=True)
    path = stream.download(output_path=outdir)
    return Path(path)


# ---- legacy wrapper ----
def _run_ytdlp(url, outdir, client=None, timeout=YTDLP_TIMEOUT):
    try:
        return True, str(download_with_ytdlp(url=url, outdir=outdir, client=client, timeout=timeout))
    except Exception as e:
        return False, str(e)
