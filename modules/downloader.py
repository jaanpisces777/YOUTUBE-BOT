import os
import tempfile

def make_tmpdir(prefix="ytdlp-"):
    """
    Create a per-job temp directory inside the module's working area.
    Replaces the old helper that was lost when _run_ytdlp was rewritten.
    """
    base = os.environ.get("YY_TMPDIR") or tempfile.gettempdir()
    os.makedirs(base, exist_ok=True)
    return tempfile.mkdtemp(prefix=prefix, dir=base)
