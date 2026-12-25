# modules/downloader.py  (patch the _run_ytdlp function and its caller)

import os
import subprocess
import logging

log = logging.getLogger("ytdl")

# Tune for a low-RAM device (992 MB free, 1 GB storage free)
YTDLP_TIMEOUT = 300  # keep your existing value if different
YTDLP_SOCKET_TIMEOUT = 30
YTDLP_RETRIES = 3
YTDLP_FRAGMENT_RETRIES = 3
# Single-file format avoids ffmpeg merge on a RAM-starved phone.
# Drop the height cap or switch to "bv*+ba/b" if you need higher quality and have ffmpeg + RAM.
YTDLP_FORMAT = "b[height<=720]/bv*[height<=720]+ba/b"


def _run_ytdlp(url, outdir, timeout=YTDLP_TIMEOUT):
    """
    Run yt-dlp with fast-fail network options and a capped format.
    Returns (ok: bool, info: str).
    """
    outtmpl = os.path.join(outdir, "%(title).120s-%(id)s.%(ext)s")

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
        "-f", YTDLP_FORMAT,
        "-o", outtmpl,
        url,
    ]

    log.info("yt-dlp cmd: %s", " ".join(cmd))

    proc = None
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        # THIS is the important part: log what yt-dlp was actually doing.
        stderr = (e.stderr or "") if isinstance(e.stderr, str) else ""
        stdout = (e.stdout or "") if isinstance(e.stdout, str) else ""
        log.error("yt-dlp TIMEOUT after %ss", timeout)
        log.error("yt-dlp stdout (tail): %s", stdout[-2000:])
        log.error("yt-dlp stderr (tail): %s", stderr[-2000:])
        _cleanup_partials(outdir)
        return False, f"yt-dlp timed out after {timeout}s"

    if proc.returncode != 0:
        log.error("yt-dlp failed rc=%s", proc.returncode)
        log.error("yt-dlp stderr (tail): %s", (proc.stderr or "")[-2000:])
        _cleanup_partials(outdir)
        return False, (proc.stderr or "yt-dlp failed").strip()[-500:]

    log.info("yt-dlp ok")
    return True, (proc.stdout or "").strip()[-500:]


def _cleanup_partials(outdir):
    """Remove .part / .ytdl leftovers so the next job starts clean."""
    try:
        for name in os.listdir(outdir):
            if name.endswith((".part", ".ytdl", ".temp")):
                try:
                    os.remove(os.path.join(outdir, name))
                except OSError:
                    pass
    except OSError:
        pass
