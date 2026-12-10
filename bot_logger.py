"""
bot_logger.py — writes bot output to a dated log file on the desktop.

Usage:
  import bot_logger
  bot_logger.setup("monitor")      # call once at startup; prints the log path
  bot_logger.write_line("text")    # for Rich console output that bypasses stdout
"""

import sys
import re
import datetime
from pathlib import Path

DESKTOP = Path.home() / "Desktop"
_log_file = None


class _Tee:
    """Tees every write to both the original stream and the log file (the log
    copy without the terminal's colour codes)."""
    def __init__(self, orig, log_file):
        self._orig = orig
        self._log = log_file

    def write(self, s):
        self._orig.write(s)
        try:
            self._log.write(_ANSI_RE.sub('', s))
            self._log.flush()
        except Exception:
            pass

    def flush(self):
        self._orig.flush()
        try:
            self._log.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._orig, name)


_ANSI_RE = re.compile(r'\x1b\[[0-9;]*m')
_RICH_TAG_RE = re.compile(r'\[/?[a-zA-Z0-9_ #"\'=.,:;!@$%^&*()\[\]+\-/\\|`~]*\]')

def _strip_markup(text: str) -> str:
    text = _ANSI_RE.sub('', text)
    text = _RICH_TAG_RE.sub('', text)
    return text


def setup(prefix: str = "lazada_bot") -> Path:
    """
    Open a dated log file on the desktop and tee stdout to it.
    Returns the log file path.
    """
    global _log_file
    if _log_file is not None:
        # Already logging (e.g. monitor.py imported the buyers): keep one log
        # file and one tee, so every line is written once.
        return Path(_log_file.name)
    today = datetime.date.today().strftime("%Y-%m-%d")
    path = DESKTOP / f"{prefix}_{today}.log"
    _log_file = open(path, "a", encoding="utf-8", errors="replace")
    _log_file.write(f"\n{'='*60}\n")
    _log_file.write(f"  Session started: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
    _log_file.write(f"{'='*60}\n\n")
    _log_file.flush()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")   # emoji / Chinese text can't crash a print
        except Exception:
            pass
    sys.stdout = _Tee(sys.stdout, _log_file)
    sys.stderr = _Tee(sys.stderr, _log_file)   # crash details land in the log too
    print(f"[log] Saving output to: {path}", flush=True)
    return path


def write_line(text: str):
    """Write a plain-text line directly to the log file (use for Rich console output).
    Skipped while stdout is teed: Rich prints through sys.stdout, so the line is
    already in the log (writing it here too doubled every buyer log line)."""
    if isinstance(sys.stdout, _Tee):
        return
    if _log_file:
        try:
            _log_file.write(_strip_markup(text) + "\n")
            _log_file.flush()
        except Exception:
            pass
