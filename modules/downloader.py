import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .config import (
    BASE_DIR, DOWNLOAD_CLIENTS, DOWNLOAD_TIMEOUT, MAX_DOWNLOAD_BYTES,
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
        cmd += ["-f", "bestaudio/best"]
    # Video mode: no -f — yt-dlp's default "best" selector picks mp4, webm
    # or HLS (m3u8) formats automatically. This is what makes visionos work.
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
    low = stderr.lower()
    if "sabr-only" in low:
        return ("YouTube is serving SABR-only streams. "
                "Add cookies.txt to unlock higher-quality formats.")
    if "n challenge" in low:
        return ("yt-dlp needs a JavaScript runtime (node/quickjs) to solve "
                "the n-sig challenge. Install node on the server: "
                "pkg install nodejs  (or apt-get install -y nodejs)")
    if "gvs po token" in low or "po token" in low:
        return ("YouTube requires a PO token for this client. "
                "Add cookies.txt (UI upload or browser extension) to authenticate.")
    if "drm" in low:
        return "YouTube is serving DRM-protected formats to this client."
    if "403" in msg and "forbidden" in low:
        return ("Download 403 Forbidden — YouTube CDN rejected the stream URL. "
                "Add cookies.txt to authenticate, or try another client.")
    return msg[:300]


def _run_ytdlp(cmd, timeout, on_log):
    if on_log:
        on_log(f"yt-dlp: {' '.join(cmd)}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"yt-dlp timed out after {timeout}s")

    for line in (proc.stdout or "").splitlines():
        if on_log:
            on_log(f"yt-dlp> {line}")
    stderr = proc.stderr or ""
    for line in stderr.splitlines():
        if on_log:
            on_log(f"yt-dlp! {line}")

    return proc, stderr


def download_with_ytdlp(url, mode, tmpdir, client_list=None,
                        cookies_file=None, user_agent="", visitor_data="",
                        on_log=None):
    """Run yt-dlp once with the given clients. Returns the produced Path."""
    clients = client_list or DOWNLOAD_CLIENTS
    cmd = _ytdlp_cmd(url, mode, tmpdir, ",".join(clients),
                     cookies_file, user_agent, visitor_data)
    proc, stderr = _run_ytdlp(cmd, DOWNLOAD_TIMEOUT, on_log)

    if proc.returncode != 0:
        low = stderr.lower()
        has_cookies = bool(cookies_file)

        if "403" in low and "forbidden" in low and not has_cookies:
            # This is the most common failure right now. Tell the user
            # exactly what to do rather than just "403 Forbidden".
            upload_target = str(BASE_DIR / "cookies.txt")
            extra = []
            if not shutil.which("node") and not shutil.which("quickjs"):
                extra.append("also install node: pkg install nodejs")
            if not shutil.which("ffmpeg"):
                extra.append("install ffmpeg for HLS mux: pkg install ffmpeg")
            hint = ""
            if extra:
                hint = " (" + "; ".join(extra) + ")"
            raise RuntimeError(
                f"Download 403 Forbidden — YouTube requires authentication. "
                f"Steps: 1) export cookies.txt from a logged-in YouTube session "
                f"with the 'Get cookies.txt LOCALLY' browser extension; "
                f"2) upload it in the UI file picker, or POST to /cookies, "
                f"or scp it to {upload_target}. "
                f"After that, retry Download.{hint}"
            )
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
