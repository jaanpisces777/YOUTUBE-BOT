import re
import subprocess

from .config import PROBE_CLIENTS, YTDLP


def probe_client(url: str, client: str, cookies_file=None) -> dict:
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
    low = stderr.lower()

    formats = sum(1 for line in stdout.splitlines() if re.match(r"^\d+\s+", line))

    usable = False
    reason = "ok"

    # Warnings take precedence over format presence: if yt-dlp says the
    # formats will 403 / are DRM / are SABR-only, mark not usable even if
    # the format list printed.
    if "sabr" in low:
        reason = "SABR-only"
    elif "drm" in low:
        reason = "DRM"
    elif "po token" in low:
        reason = "PO Token required (will 403)"
    elif "n challenge" in low or "n-sig" in low:
        reason = "n-sig failed (no JS runtime)"
    elif "requested format is not available" in low:
        reason = "format not available"
    elif formats > 0 and p.returncode == 0:
        usable = True
        reason = "ok"
    elif p.returncode != 0:
        tail = stderr.strip().splitlines()
        reason = tail[-1][:200] if tail else f"exit {p.returncode}"
    elif formats == 0:
        reason = "no formats returned"

    return {"client": client, "usable": usable, "formats": formats,
            "reason": reason}


def diagnose(url: str, cookies_file=None) -> dict:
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
    return list(diagnose_result["summary"]["usable_clients"])
