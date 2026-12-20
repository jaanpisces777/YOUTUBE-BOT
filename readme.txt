yt-downloader/
├── index.html          ← web UI
├── app.py              ← backend (Flask)
├── requirements.txt    ← dependencies
├── .gitignore
└── README.md



# 🎬 YouTube Downloader

Simple web UI + Flask backend to download YouTube videos.

## Quick Start

```bash
# 1. Create venv
python3 -m venv .venv
source .venv/bin/activate    # macOS/Linux
# .venv\Scripts\activate     # Windows

# 2. Install
pip install -r requirements.txt

# 3. Run
python app.py
