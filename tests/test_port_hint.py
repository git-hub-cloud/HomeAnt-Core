"""One shape for "this port is not yours": sentence, then the command.

The message used to end in prose — "stop it and re-run", or "stop that one" —
with no command anywhere, and in one place it printed `run: homeant start`
directly under a `homeant start` that had just failed.  A hint that repeats the
command that failed is not a hint.

The contract now, in all three scripts:

    [install] port 8123 (Home Assistant HTTP) is already in use by PID 126412
              (python) - stop it and re-run. HomeAnt will not take a port it
              does not own.
    [install]       run: Stop-Process -Id 126412

The command sits on its own indented line: a command inside a sentence gets
wrapped by the console and the half that survives is the half nobody needs.
"""

from __future__ import annotations

import pytest

from gate_cli import cli
from gate_paths import REPO_ROOT


@pytest.fixture(scope="module")
def ps1() -> str:
    return (REPO_ROOT / "scripts" / "install.ps1").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def sh() -> str:
    return (REPO_ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")


# ── homeant.py: the sentence and the command ────────────────────────────────

def test_the_sentence_names_the_pid_and_the_process(monkeypatch):
    h = cli()
    monkeypatch.setattr(h, "_port_owner", lambda port: (126412, "python"))
    sentence, fix = h._port_conflict(8123)
    assert "PID 126412 (python)" in sentence
    assert "HomeAnt will not take a port it does not own" in sentence
    assert fix == ("Stop-Process -Id 126412" if h.IS_WIN else "kill 126412")


def test_the_command_matches_the_platform(monkeypatch):
    h = cli()
    monkeypatch.setattr(h, "_port_owner", lambda port: (126412, "python"))
    monkeypatch.setattr(h, "IS_WIN", True)
    assert h._port_conflict(8123)[1] == "Stop-Process -Id 126412"
    monkeypatch.setattr(h, "IS_WIN", False)
    assert h._port_conflict(8123)[1] == "kill 126412"


def test_an_unknown_owner_gets_the_probe_not_a_guess(monkeypatch):
    """No pid means no kill command: naming a pid we do not have is worse than
    naming the command that finds it."""
    h = cli()
    monkeypatch.setattr(h, "_port_owner", lambda port: None)
    monkeypatch.setattr(h, "IS_WIN", True)
    sentence, fix = h._port_conflict(8123)
    assert "another program" in sentence
    assert fix == "netstat -ano | findstr :8123"
    monkeypatch.setattr(h, "IS_WIN", False)
    assert h._port_conflict(8123)[1] == "lsof -iTCP:8123 -sTCP:LISTEN"


def test_both_start_paths_print_the_command_under_the_verdict():
    """Two fail sites — the service-mode one and the --foreground one — and both
    have to end with the same pair, not one with a bare sentence."""
    text = (REPO_ROOT / "scripts" / "homeant.py").read_text(encoding="utf-8")
    assert text.count("_port_conflict(PORT)") == 2
    assert text.count("log_run(fix)") >= 2
    assert "_cmd(\"start\"))" not in text.split("if port_in_use(PORT):")[1][:200], (
        "the retry that just failed is back under the port verdict"
    )


def test_the_process_name_reads_the_same_on_both_sides(monkeypatch):
    """install.ps1 gets "python" from Get-Process; psutil hands back
    "python.exe".  The same failure should not be two different sentences."""
    h = cli()

    class _P:
        def __init__(self, _pid):
            pass

        def name(self):
            return "python.exe"

    import types

    fake = types.SimpleNamespace(Process=_P)
    monkeypatch.setitem(__import__("sys").modules, "psutil", fake)
    monkeypatch.setattr(h, "_listener_pids", lambda port: {4242})
    assert h._port_owner(8123) == (4242, "python")


# ── install.ps1: the same pair, via _fatal ──────────────────────────────────

def test_ps1_fatal_takes_a_command_line(ps1):
    body = ps1[ps1.index("function _fatal($m, $hint)"):]
    body = body[: body.index("\n}\n")]
    assert 'if ($hint) { _info "      run: $hint" }' in body, (
        "the hint is gone, or it no longer starts with six spaces and 'run:'"
    )


def test_ps1_port_refusal_passes_the_stop_command(ps1):
    line = next(
        l for l in ps1.splitlines()
        if "_fatal \"port " in l and "does not own" in l
    )
    assert '"Stop-Process -Id $owner"' in line, (
        "the port refusal prints the sentence without saying what to run"
    )


# ── install.sh: the same pair, via _fatal ───────────────────────────────────

def test_sh_fatal_takes_a_command_line(sh):
    body = sh[sh.index("_fatal() {"):]
    body = body[: body.index("\n}\n")]
    assert 'if [ -n "${2:-}" ]; then info "      run: $2"; fi' in body
    assert "&&" not in body, (
        "a false test under set -e would exit here with the wrong status"
    )


def test_sh_port_refusal_passes_pid_or_probe(sh):
    body = sh[sh.index("preflight() {"):]
    body = body[: body.index("\n}\n")]
    assert 'fix="kill $out"' in body, "the pid the probe found is not used"
    assert 'fix="lsof -iTCP:$port -sTCP:LISTEN"' in body, (
        "no fallback for a probe that could only answer 'unknown'"
    )
    assert '"$fix"' in body, "the refusal does not pass the command on"
