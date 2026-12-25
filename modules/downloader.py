# modules/downloader.py
import os
import shutil
import subprocess
import tempfile
import logging

log = logging.getLogger("ytdl")

# ---- tunables (low-RAM Android device: ~1 GB free RAM, ~1 GB storage) ----
YTDLP_TIMEOUT = 300
YTDLP_SOCKET_TIMEOUT = 30
YTDLP_RETRIES = 3
YTDLP_FRAGMENT_RETRIES = 3
# visionos returns adaptive formats; single-file avoids ffmpeg merge on low RAM.
YTDLP_FORMAT = "b[height<=720]/bv*[height<=720]+ba/b"

# cookies.txt: override with env YTDLP_COOKIES if needed
COOKIES_PATH = os.environ.get("YTDLP_COOKIES", "/srv/yy/cookies.txt")


# ---- helpers ----
def make_tmpdir(prefix="ytdlp-"):
    """Create a per-job temp dir. Called by app.py."""
    base = os.environ.get("YY_TMPDIR") or tempfile.gettempdir()
    os.makedirs(base, exist_ok=True)
    return tempfile.mkdtemp(prefix=prefix, dir=base)


def _cleanup_partials(outdir):
    """Remove .part / .ytdl / .temp leftovers."""
    try:
        for name in os.listdir(outdir):
            if name.endswith((".part", ".ytdl", ".temp")):
                try:
                    os.remove(os.path.join(outdir, name))
                except OSError:
                    pass
    except OSError:
        pass


def _build_cmd(url, outdir, client=None, fmt=None):
    outtmpl = os.path.join(outdir, "%(title).120s-%(id)s.%(ext)s")
    fmt = fmt or YTDLP_FORMAT

    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--no-part",
        "--newline",
        "--progress",
        "--socket-timeout", str(YTDLP_SOCKET_TIMEOUT),
        "--retries", str(YTDLP_RETRIES),
        "--fragment-retries", str(YTDLP_FRAGMENT_RETRIES),
        "--no-warnings",
        "-f", fmt,
        "-o", outtmpl,
    ]

    # cookies.txt (optional). visionos client may ignore cookies, but web/ios use them.
    if os.path.isfile(COOKIES_PATH):
        cmd += ["--cookies", COOKIES_PATH]
    else:
        log.warning("cookies.txt not found at %s — running without cookies", COOKIES_PATH)

    # Client selection: if cookies are present, try cookie-friendly clients first.
    if client:
        if os.path.isfile(COOKIES_PATH) and client == "visionos":
            # web/ios consume cookies; visionos is last as fallback
            args = "youtube:player_client=web,ios,visionos"
        else:
            args = f"youtube:player_client={client}"
        cmd += ["--extractor-args", args]

    cmd.append(url)
    return cmd


def _find_produced(workdir, stdout):
    """Locate the downloaded file from yt-dlp stdout, else newest file in workdir."""
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line and os.path.exists(line) and os.path.isfile(line):
            return line
    try:
        files = [
            os.path.join(workdir, f)
            for f in os.listdir(workdir)
            if os.path.isfile(os.path.join(workdir, f))
            and not f.endswith((".part", ".ytdl", ".temp"))
        ]
        if files:
            return max(files, key=os.path.getmtime)
    except OSError:
        pass
    return None


# ---- public API expected by app.py ----
def download_with_ytdlp(url=None, outdir=None, client=None, tmpdir=None,
                        timeout=YTDLP_TIMEOUT, format=None, **kwargs):
    """
    Download `url` with yt-dlp and return the produced file path.
    Tolerant signature: app.py may pass positional or keyword args.
    """
    log.info("download_with_ytdlp url=%s client=%s kwargs=%s", url, client, kwargs)

    if not url:
        raise ValueError("download_with_ytdlp: url is required")

    workdir = tmpdir or outdir
    if not workdir:
        workdir = make_tmpdir()
    os.makedirs(workdir, exist_ok=True)

    cmd = _build_cmd(url, workdir, client=client, fmt=format)
    log.info("yt-dlp cmd: %s", " ".join(cmd))

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        stderr = e.stderr if isinstance(e.stderr, str) else ""
        stdout = e.stdout if isinstance(e.stdout, str) else ""
        log.error("yt-dlp TIMEOUT after %ss", timeout)
        log.error("stdout tail: %s", stdout[-2000:])
        log.error("stderr tail: %s", stderr[-2000:])
        _cleanup_partials(workdir)
        raise RuntimeError(f"yt-dlp timed out after {timeout}s")

    if proc.returncode != 0:
        log.error("yt-dlp rc=%s stderr tail: %s",
                  proc.returncode, (proc.stderr or "")[-2000:])
        _cleanup_partials(workdir)
        raise RuntimeError((proc.stderr or "yt-dlp failed").strip()[-500:])

    path = _find_produced(workdir, proc.stdout)
    if not path:
        raise RuntimeError("yt-dlp succeeded but produced no file")

    log.info("produced: %s (%d bytes)", path, os.path.getsize(path))
    return path


# Backwards-compat aliases in case app.py references the old names
def _run_ytdlp(url, outdir, client=None, timeout=YTDLP_TIMEOUT):
    """Legacy wrapper — returns (ok: bool, info: str)."""
    try:
        path = download_with_ytdlp(url=url, outdir=outdir, client=client, timeout=timeout)
        return True, path
    except Exception as e:
        return False, str(e)
