"""Console entry point: `homeant` as a native .exe instead of a .cmd batch.

Why this exists
---------------
`homeant.cmd` works, but cmd.exe owns every Ctrl+C that lands while a batch is
running, and it answers with "Terminate batch job (Y/N)?" — a prompt no child process
can suppress, because it is the *parent* asking.  A pip console script is a
native launcher, so the console event goes straight to Python, whose own
handler (scripts/homeant.py: _on_signal) does the graceful stop.

The launcher does *not* exec into python.  On Windows os.execv is emulated as
"start a new process, terminate this one", so the pid would change, the shell
would read the launcher's exit code (always 0) instead of hass's verdict, and
the console group would be orphaned mid-flight.  Instead it stays alive, eats
its own Ctrl+C, waits for the child and passes the child's exit code through —
one extra process, and the numbers stay honest.
"""

from __future__ import annotations

import signal
import subprocess
import sys
from pathlib import Path


def _repo_root() -> Path:
    """The checkout this launcher was installed from (editable install).

    Walking up beats a hard-coded path: it survives the repository being moved
    or cloned elsewhere, and it fails loudly instead of running a stale copy
    when the layout changes.
    """
    here = Path(__file__).resolve()
    for base in here.parents:
        if (base / "scripts" / "homeant.py").is_file():
            return base
    raise SystemExit(
        "[homeant] cannot locate scripts/homeant.py above "
        f"{here} — reinstall the launcher from the repository root"
    )


def _swallow(signum, _frame) -> None:
    """Absorb the console event; the child is the one that acts on it."""
    _ = signum


def main() -> None:
    script = _repo_root() / "scripts" / "homeant.py"
    for name in ("SIGINT", "SIGBREAK", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is not None:
            try:
                signal.signal(sig, _swallow)
            except (OSError, ValueError, RuntimeError):
                pass
    try:
        rc = subprocess.call([sys.executable, str(script), *sys.argv[1:]])
    except KeyboardInterrupt:      # Windows may still raise before the handler
        rc = 130
    except OSError as exc:
        # One line, and not a traceback: this launcher exists to be invisible,
        # so the only failure it can own is "the interpreter would not start".
        sys.stderr.write(f"[homeant] FAIL: cannot start the CLI — {exc}\n")
        rc = 1
    sys.exit(rc)