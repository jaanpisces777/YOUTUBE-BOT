import os
import re
import shutil
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

YTDLP = shutil.which("yt-dlp")
try:
    from pytubefix import YouTube  # noqa: F401
    PYTUBEFIX = True
except ImportError:
    YouTube = None
    PYTUBEFIX = False

if YTDLP:
    BACKEND = "yt-dlp"
elif PYTUBEFIX:
    BACKEND = "pytubefix"
else:
    BACKEND = None

MAX_CONCURRENT_DOWNLOADS = int(os.environ.get("MAX_CONCURRENT_DOWNLOADS", "2"))
DOWNLOAD_TIMEOUT = int(os.environ.get("DOWNLOAD_TIMEOUT", "300"))
MAX_DOWNLOAD_BYTES = int(os.environ.get("MAX_DOWNLOAD_BYTES", str(2 * 1024**3)))
MAX_COOKIE_BYTES = int(os.environ.get("MAX_COOKIE_BYTES", str(256 * 1024)))
COOKIE_API_TOKEN = os.environ.get("COOKIE_API_TOKEN", "")

YT_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.|m\.)?"
    r"(?:youtube\.com/(?:watch\?v=|shorts/)|youtu\.be/)"
    r"[\w-]{11}(?:[&?].*)?$",
    re.IGNORECASE,
)

UA_OK_RE = re.compile(r"^[\x20-\x7e]{20,512}$")

MIME_BY_EXT = {
    ".mp4": "video/mp4",
    ".m4a": "audio/mp4",
    ".webm": "video/webm",
    ".opus": "audio/opus",
}

# Client attempts in order for the probe and the default download path.
# tv is currently DRM-protected on many videos; android_vr needs a PO token;
# ios is SABR-only. web_safari and web work most often when node is installed.
DOWNLOAD_CLIENTS = ["web_safari", "web", "android", "visionos"]
PROBE_CLIENTS = ["web_safari", "web", "mweb", "android", "ios", "tv",
                 "android_vr", "visionos"]
