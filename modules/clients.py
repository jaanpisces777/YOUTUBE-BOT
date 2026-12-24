import re
import subprocess

from .config import PROBE_CLIENTS, YTDLP


def probe_client(url: str, client: str, cookies_file=None) -> dict:
    """Run yt-dlp -F with a single client and report whether it returned
    usable formats."""
    cmd = [
        YTDLP, "--no-playlist", "--no-color",
        "--skip-download", "-F",
        "--extractor-args", f"youtube:player_client={client}",
    ]
    if cookies_file:
        cmd += ["--cookies", str(cookies_file)]
    cmd.append(url)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        return {"client": client, "usable": False, "formats": 0,
                "reason": "timeout"}

    stdout = p.stdout or ""
    stderr = p.stderr or ""
    usable = p.returncode == 0 and bool(
        re.search(r"^\d+\s+(mp4|webm|m4a)", stdout, re.M)
    )
    reason = "ok"
    if "SABR-only" in stderr:
        reason = "SABR-only"
    elif "DRM" in stderr:
        reason = "DRM"
    elif "PO Token" in stderr:
        reason = "PO Token required"
    elif "n challenge" in stderr:
        reason = "n-sig failed (no JS runtime)"
    elif p.returncode != 0:
        reason = (stderr.strip().splitlines() or [f"exit {p.returncode}"])[-1][:200]

    formats = sum(1 for line in stdout.splitlines() if re.match(r"^\d+\s+", line))
    return {"client": client, "usable": usable, "formats": formats,
            "reason": reason}


def diagnose(url: str, cookies_file=None) -> dict:
    """Probe every client. Return per-client results and a summary."""
    results = [probe_client(url, c, cookies_file) for c in PROBE_CLIENTS]
    usable = [r["client"] for r in results if r["usable"]]
    return {
        "url": url,
        "cookies_used": bool(cookies_file),
        "results": results,
        "summary": {
            "usable_clients": usable,
            "all_failed": len(usable) == 0,
        },
    }


def pick_working_clients(diagnose_result: dict) -> list:
    """Return the usable clients in order, or [] if none work."""
    return list(diagnose_result["summary"]["usable_clients"])
