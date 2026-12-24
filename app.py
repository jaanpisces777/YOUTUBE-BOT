def _ytdlp_download(url: str, mode: str, tmpdir: Path) -> Path:
    """Download with yt-dlp into tmpdir. Returns path of the produced file."""
    if mode == "audio":
        # Best audio-only. Let yt-dlp pick the container.
        fmt = "bestaudio/best"
    else:
        # Permissive: let yt-dlp use whatever that client actually offers.
        # Prefers non-HLS (progressive mp4) first, but accepts HLS if that's
        # all YouTube serves (e.g. visionos/iOS clients).
        fmt = (
            "best[ext=mp4][vcodec!=none][acodec!=none]/"
            "best[vcodec!=none][acodec!=none]/"
            "best"
        )

    out_template = str(tmpdir / "%(title).120B [%(id)s].%(ext)s")

    cmd = [
        YTDLP,
        "--no-playlist",
        "--no-warnings",
        "--no-color",
        "--newline",
        "-f", fmt,
        "-o", out_template,
        "--restrict-filenames",
        "--no-part",
        # Prefer clients that return direct progressive mp4 first, then iOS,
        # then fall back to whatever (including visionos HLS) if needed.
        "--extractor-args",
        "youtube:player_client=web_safari,ios,android,web,visionos",
        url,
    ]

    log.info("yt-dlp: %s", " ".join(cmd))
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=DOWNLOAD_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"yt-dlp timed out after {DOWNLOAD_TIMEOUT}s")

    for line in (proc.stdout or "").splitlines():
        log.info("yt-dlp> %s", line)
    for line in (proc.stderr or "").splitlines():
        log.warning("yt-dlp! %s", line)

    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = tail[-1] if tail else f"yt-dlp exited {proc.returncode}"
        raise RuntimeError(f"yt-dlp failed: {msg[:300]}")

    produced = sorted(
        (p for p in tmpdir.iterdir() if p.is_file()),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    if not produced:
        raise RuntimeError("yt-dlp produced no file")

    path = produced[0]
    if MAX_DOWNLOAD_BYTES and path.stat().st_size > MAX_DOWNLOAD_BYTES:
        raise ValueError(f"File too large ({path.stat().st_size} bytes > limit)")
    return path
