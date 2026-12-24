import hmac

# Shared secret so a random page can't overwrite your cookies.txt. Set the
# same value in the extension's popup if you want to require it.
COOKIE_API_TOKEN = os.environ.get("COOKIE_API_TOKEN", "")

# Only allow cookies for YouTube/Google domains — never accept a file that
# would have cookies for other sites (defense against a hijacked extension
# sending unrelated cookies).
_ALLOWED_COOKIE_DOMAINS = (
    "youtube.com", ".youtube.com", "www.youtube.com",
    "google.com", ".google.com", "accounts.google.com",
    "m.youtube.com", "music.youtube.com",
)


def _validate_netscape_cookies(text: str) -> int:
    """Return number of valid cookie lines, or raise ValueError."""
    if not text:
        raise ValueError("empty cookies")
    lines = text.splitlines()
    header_ok = any(l.startswith("# Netscape HTTP Cookie File") for l in lines[:8])
    data_lines = [l for l in lines if l and not l.startswith("#") and l.count("\t") >= 6]
    if not data_lines:
        raise ValueError("no cookie data lines found")
    if not header_ok and len(data_lines) < 1:
        raise ValueError("not Netscape format")

    allowed = 0
    for l in data_lines:
        parts = l.split("\t")
        if len(parts) < 7:
            continue
        domain = parts[0].lstrip(".").lower()
        if any(domain == d.lstrip(".") or domain.endswith("." + d.lstrip("."))
               for d in _ALLOWED_COOKIE_DOMAINS):
            allowed += 1
    if allowed == 0:
        raise ValueError("no youtube/google cookies found in file")
    return allowed


@app.route("/cookies", methods=["POST"])
def receive_cookies():
    if COOKIE_API_TOKEN:
        token = request.headers.get("X-Cookie-Token", "")
        if not hmac.compare_digest(token, COOKIE_API_TOKEN):
            return jsonify({"message": "unauthorized"}), 401

    f = request.files.get("cookies")
    if f is None:
        return jsonify({"message": "missing cookies file"}), 400

    raw = f.read(MAX_COOKIE_BYTES + 1)
    if len(raw) > MAX_COOKIE_BYTES:
        return jsonify({"message": "cookies file too large"}), 400
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return jsonify({"message": "cookies file is not UTF-8"}), 400

    try:
        count = _validate_netscape_cookies(text)
    except ValueError as e:
        return jsonify({"message": str(e)}), 400

    dest = Path(__file__).parent / "cookies.txt"
    tmp = dest.with_suffix(".txt.tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        tmp.chmod(0o600)
    except OSError:
        pass
    tmp.replace(dest)

    log.info("received %d cookie lines from extension", count)
    return jsonify({"ok": True, "count": count, "path": str(dest)})
