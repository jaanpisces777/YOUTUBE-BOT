import os, logging
log = logging.getLogger("cookies")

COOKIES_PATH = os.environ.get("YTDLP_COOKIES", "/srv/yy/cookies.txt")

def path():
    return COOKIES_PATH

def present():
    return os.path.isfile(COOKIES_PATH)

def valid():
    if not present():
        return False
    try:
        with open(COOKIES_PATH, "r", errors="ignore") as f:
            return f.readline().strip().startswith("# Netscape HTTP Cookie File")
    except OSError:
        return False

def size_bytes():
    try:
        return os.path.getsize(COOKIES_PATH)
    except OSError:
        return 0

def status():
    return {"present": present(), "valid": valid(),
            "path": COOKIES_PATH, "size_bytes": size_bytes()}

def save_upload(file_storage):
    if not file_storage:
        raise ValueError("no file")
    tmp = COOKIES_PATH + ".tmp"
    file_storage.save(tmp)
    os.replace(tmp, COOKIES_PATH)
    return status()

def delete():
    try:
        os.remove(COOKIES_PATH); return True
    except OSError:
        return False
