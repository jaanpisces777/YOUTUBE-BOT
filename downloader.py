#!/usr/bin/env python3
"""YouTube Video Downloader using PyTube with JSON input."""

import json
import sys
from pathlib import Path

from pytube import YouTube
from pytube.exceptions import PytubeError


def download_video(video_url, output_path=".", resolution=None, audio_only=False):
    """Download a YouTube video based on parameters."""
    try:
        Path(output_path).mkdir(parents=True, exist_ok=True)

        yt = YouTube(video_url)
        print(f"📺 Title:    {yt.title}")
        print(f"👤 Author:   {yt.author}")
        print(f"⏱️  Length:   {yt.length}s")

        if audio_only:
            stream = yt.streams.filter(only_audio=True).first()
            if not stream:
                raise ValueError("No audio stream available")
        elif resolution:
            stream = yt.streams.filter(
                progressive=True, file_extension="mp4", resolution=resolution
            ).first()
            if not stream:
                print(f"⚠️  {resolution} unavailable, using best available")
                stream = yt.streams.get_highest_resolution()
        else:
            stream = yt.streams.get_highest_resolution()

        print(f"⬇️  Downloading: {stream}")
        file_path = stream.download(output_path=output_path)
        print(f"✅ Saved to: {file_path}")

        return {"status": "success", "file": file_path, "title": yt.title}

    except PytubeError as e:
        return {"status": "error", "message": f"PyTube error: {e}"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def process_json_input(json_input):
    """Process JSON input for downloading videos."""
    data = json.loads(json_input) if isinstance(json_input, str) else json_input

    videos = data.get("videos") or [data]
    results = []

    for video in videos:
        url = video.get("url")
        if not url:
            results.append({"status": "error", "message": "Missing URL"})
            continue

        results.append(download_video(
            video_url=url,
            output_path=video.get("output_path", "."),
            resolution=video.get("resolution"),
            audio_only=video.get("audio_only", False),
        ))

    return results


def main():
    # Read JSON from CLI arg, file, or stdin
    if len(sys.argv) > 1:
        arg = sys.argv[1]
        json_input = Path(arg).read_text() if Path(arg).is_file() else arg
    else:
        json_input = sys.stdin.read()

    results = process_json_input(json_input)
    print("\n📄 Results:")
    print(json.dumps(results, indent=2))

    # Non-zero exit if any failed
    sys.exit(0 if all(r["status"] == "success" for r in results) else 1)


if __name__ == "__main__":
    main()
