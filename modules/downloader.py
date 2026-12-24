import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .config import (
    DOWNLOAD_CLIENTS, DOWNLOAD_TIMEOUT, MAX_DOWNLOAD_BYTES,
    MIME_BY_EXT, UA_OK_RE, YTDLP,
)


def sanitize(name) -> str:
    if not isinstance(name, str):
        return "video"
    keep = "-_.() "
    cleaned = "".join(c for c in name if c.isalnum() or c in keep).strip()
    return cleaned[:120] or "video"


def _ytdlp_cmd(url, mode, tmpdir, client_list, cookies_file,
               user_agent="", visitor_data="") -> list:
    out_template = str(tmpdir / "%(title).120B [%(id)s].%(ext)s")

    cmd = [
        YTDLP, "--no-playlist", "--no-color", "--newline",
        "--retries", "5", "--fragment-retries", "5", "--socket-timeout", "30",
    ]
    if mode == "audio":
        # Audio-only: request best audio stream explicitly.
        cmd += ["-f", "bestaudio/best"]
    # Video mode: no -f — yt-dlp uses its default "best" selector, which
    # handles mp4, webm, and HLS (m3u8) formats automatically. This is
    # what makes visionos work, since it returns HLS streams that don't
    # match an ext=mp4 selector.
    cmd += [
        "-o", out_template,
        "--restrict-filenames", "--no-part",
        "--extractor-args", f"youtube:player_client={client_list}",
        url,
    ]
    if user_agent and UA_OK_RE.match(user_agent):
        cmd += ["--user-agent", user_agent]
    if visitor_data and re.match(r"^[A-Za-z0-9_\-%.=]{10,512}$", visitor_data):
        cmd += ["--extractor-args", f"youtube:visitor_data={visitor_data}"]
    if cookies_file:
        cmd += ["--cookies", str(cookies_file)]
    return cmd


def _interpret_failure(stderr: str, returncode: int) -> str:
    tail = stderr.strip().splitlines()
    msg = tail[-1] if tail else f"yt-dlp exited {returncode}"
    if "SABR-only" in stderr:
        return ("YouTube is serving SABR-only streams. Try another client, "
                "add cookies, or retry later.")
    if "n challenge" in stderr:
        return ("yt-dlp needs a JavaScript runtime (node/quickjs) to solve "
                "the n-sig challenge.")
    if "GVS PO Token" in stderr:
        return "YouTube requires a PO token for this client. Add cookies."
    if "DRM" in stderr:
        return "YouTube is serving DRM-protected formats to this client."
    return msg[:300]


def download_with_ytdlp(url, mode, tmpdir, client_list=None,
                        cookies_file=None, user_agent="", visitor_data="",
                        on_log=None):
    """Run yt-dlp once with the given clients. Returns the produced Path."""
    clients = client_list or DOWNLOAD_CLIENTS
    cmd = _ytdlp_cmd(url, mode, tmpdir, ",".join(clients),
                     cookies_file, user_agent, visitor_data)
    if on_log:
        on_log(f"yt-dlp: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=DOWNLOAD_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"yt-dlp timed out after {DOWNLOAD_TIMEOUT}s")

    for line in (proc.stdout or "").splitlines():
        if on_log:
            on_log(f"yt-dlp> {line}")
    stderr = proc.stderr or ""
    for line in stderr.splitlines():
        if on_log:
            on_log(f"yt-dlp! {line}")

    if proc.returncode != 0:
        raise RuntimeError(_interpret_failure(stderr, proc.returncode))

    produced = sorted(
        (p for p in tmpdir.iterdir()
         if p.is_file() and p.name != "cookies.txt"),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if not produced:
        raise RuntimeError("yt-dlp produced no file")

    path = produced[0]
    if MAX_DOWNLOAD_BYTES and path.stat().st_size > MAX_DOWNLOAD_BYTES:
        raise ValueError(f"File too large ({path.stat().st_size} bytes > limit)")
    return path


def make_tmpdir() -> Path:
    return Path(tempfile.mkdtemp(prefix="ytdl_"))


def cleanup_tmpdir(path: Path):
    shutil.rmtree(path, ignore_errors=True)


def mime_for(path: Path) -> str:
    return MIME_BY_EXT.get(path.suffix.lower(), "application/octet-stream")
