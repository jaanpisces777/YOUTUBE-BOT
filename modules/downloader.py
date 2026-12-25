# modules/downloader.py
import os
import shutil
import subprocess
import tempfile
import logging
from pathlib import Path   # <-- add

...

    log.info("produced: %s (%d bytes)", path, os.path.getsize(path))
    return Path(path)        # <-- was: return path
