# modules/downloader.py — add this alongside _run_ytdlp and make_tmpdir

import os
import shutil
import subprocess
import logging
import tempfile

log = logging.getLogger("ytdl")

YTDLP_TIMEOUT = 300
YTDLP_SOCKET_TIMEOUT = 30
YTDLP_RETRIES = 3
YTDLP_FRAGMENT_RETRIES = 3
# visionos client returns adaptive formats; single-file avoids ffmpeg merge on low RAM.
YTDLP_FORMAT = "b[height<=720]/bv*[height<=720]+ba/b"


def make_tmpdir(prefix="ytdlp-"):
    base = os.environ.get("YY_TMPDIR") or tempfile.gettempdir()
    os.makedirs(base, exist_ok=True)
    return tempfile.mkdtemp(prefix=prefix, dir=base)


def download_with_ytdlp(url=None, outdir=None, client=None, tmpdir=None,
                        timeout=YTDLP_TIMEOUT, format=None, **kwargs):
    """
    Download `url` with yt-dlp and return the produced file path.
    Signature is tolerant: app.py may pass positional or keyword args.
    """
    log.info("download_with_ytdlp url=%s client=%s kwargs=%s", url, client, kwargs)

    if not url:
        raise ValueError("download_with_ytdlp: url is required")

    workdir = tmpdir or outdir
    if not workdir:
        workdir = make_tmpdir()
    os.makedirs(workdir, exist_ok=True)

    outtmpl = os.path.join(workdir, "%(title).120s-%(id)s.%(ext)s")
    fmt = format or YTDLP_FORMAT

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
    if client:
        cmd += ["--extractor-args", f"youtube:player_client={client}"]
    cmd.append(url)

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
        log.error("yt-dlp rc=%s stderr tail: %s", proc.returncode, (proc.stderr or "")[-2000:])
        _cleanup_partials(workdir)
        raise RuntimeError((proc.stderr or "yt-dlp failed").strip()[-500:])

    # Find the produced file — yt-dlp prints the final path on the last non-empty line
    path = None
    for line in reversed((proc.stdout or "").splitlines()):
        line = line.strip()
        if line and os.path.exists(line):
            path = line
            break
    if not path:
        # fallback: newest file in workdir
        files = [os.path.join(workdir, f) for f in os.listdir(workdir)]
        files = [f for f in files if os.path.isfile(f) and not f.endswith((".part", ".ytdl"))]
        if files:
            path = max(files, key=os.path.getmtime)
    if not path:
        raise RuntimeError("yt-dlp succeeded but produced no file")

    log.info("produced: %s (%d bytes)", path, os.path.getsize(path))
    return path


def _cleanup_partials(outdir):
    try:
        for name in os.listdir(outdir):
            if name.endswith((".part", ".ytdl", ".temp")):
                try:
                    os.remove(os.path.join(outdir, name))
                except OSError:
                    pass
    except OSError:
        pass
