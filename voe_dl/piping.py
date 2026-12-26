import os
import sys
from io import StringIO

_TRUTHY = ("1", "true", "yes", "on")


def _piping_disabled():
    return os.environ.get("VOE_DL_NO_PIPE", "").strip().lower() in _TRUTHY


# When stdout is piped, buffer all print() output and only emit the
# resolved download link at the end (ported from upstream PR #52 by @Czer0xx).
# Set VOE_DL_NO_PIPE=1 (or use --no-pipe) to download normally when piped.
PIPED = not sys.stdout.isatty() and not _piping_disabled()
if PIPED:
    sys.stdout_real = sys.stdout
    sys.stdout = StringIO()
else:
    sys.stdout_real = None


def disable_piping():
    """Restore the original stdout and turn off link-only piped mode."""
    global PIPED
    if PIPED and sys.stdout_real is not None:
        sys.stdout = sys.stdout_real
    sys.stdout_real = None
    PIPED = False


def flush_piped_link(url):
    """Restore the real stdout and write only the resolved link, for piped usage."""
    if PIPED and sys.stdout_real is not None:
        sys.stdout = sys.stdout_real
    sys.stdout.write(url + "\n")
    sys.stdout.flush()
