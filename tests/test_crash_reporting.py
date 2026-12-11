"""An unexpected failure prints one line, not a stack.

Three entry points, three languages' worth of the same contract: when something
the author did not foresee breaks, the person reading the terminal gets

    [homeant] FAIL: RuntimeError: boom
          re-run with HOMEANT_DEBUG=1 to see the traceback

and the traceback itself is one environment variable away.  A traceback in its
place is not information for the person running `homeant start` — it is thirty
frames between them and the sentence that says what to do.

SystemExit is deliberately *not* caught: every existing refusal already printed
its own verdict and chose its own exit code, and re-reporting it would double
every diagnosis in this codebase.
"""

from __future__ import annotations

import pytest

from gate_cli import cli, load_by_path
from gate_paths import REPO_ROOT


@pytest.fixture(scope="module")
def packer():
    return load_by_path("dist_pack", REPO_ROOT / "scripts" / "dist-pack.py")


@pytest.fixture(scope="module")
def wheels():
    return load_by_path("check_wheels", REPO_ROOT / "scripts" / "check-wheels.py")


def _boom(*_a, **_k):
    raise RuntimeError("boom")


def test_homeant_turns_a_crash_into_one_red_line(monkeypatch, capsys):
    h = cli()
    monkeypatch.setattr(h, "_COLOR", True)
    monkeypatch.delenv("HOMEANT_DEBUG", raising=False)
    assert h.run_cli(_boom) == 1
    out = capsys.readouterr().out
    red_line = f"{h.RED}[homeant] FAIL: RuntimeError: boom{h.RESET}"
    assert red_line in out
    assert "HOMEANT_DEBUG=1" in out
    assert "Traceback" not in out


def test_homeant_shows_the_traceback_when_asked(monkeypatch, capsys):
    h = cli()
    monkeypatch.setenv("HOMEANT_DEBUG", "1")
    h.run_cli(_boom)
    captured = capsys.readouterr()
    assert "Traceback" in captured.err or "Traceback" in captured.out


def test_homeant_debug_zero_means_off(monkeypatch, capsys):
    h = cli()
    monkeypatch.setenv("HOMEANT_DEBUG", "0")
    h.run_cli(_boom)
    captured = capsys.readouterr()
    assert "Traceback" not in captured.out + captured.err


def test_homeant_passes_a_normal_exit_through():
    h = cli()
    assert h.run_cli(lambda: 7) == 7


def test_homeant_does_not_swallow_systemexit():
    """Sixty call sites already printed a verdict; a second line would repeat it."""
    h = cli()

    def bail():
        raise SystemExit(3)

    with pytest.raises(SystemExit) as err:
        h.run_cli(bail)
    assert err.value.code == 3


def test_homeant_ctrl_c_is_still_a_quiet_cancel(monkeypatch, capsys):
    h = cli()

    def interrupt():
        raise KeyboardInterrupt

    assert h.run_cli(interrupt) == 130
    assert "[cancelled]" in capsys.readouterr().err


def test_dist_pack_turns_a_crash_into_one_red_line(packer, monkeypatch, capsys):
    monkeypatch.delenv("HOMEANT_DEBUG", raising=False)
    monkeypatch.setattr(packer, "_COLOR", True)
    with pytest.raises(SystemExit) as err:
        packer.run_pack(_boom)
    message = str(err.value)
    assert message == f"{packer.RED}ERROR: RuntimeError: boom{packer.RESET}"


def test_dist_pack_shows_the_traceback_when_asked(packer, monkeypatch, capsys):
    monkeypatch.setenv("HOMEANT_DEBUG", "1")
    with pytest.raises(SystemExit):
        packer.run_pack(_boom)
    assert "Traceback" in capsys.readouterr().err


def test_check_wheels_turns_a_crash_into_one_red_line(wheels, monkeypatch, capsys):
    monkeypatch.delenv("HOMEANT_DEBUG", raising=False)
    assert wheels.run_report(_boom) == 1
    err = capsys.readouterr().err
    assert "RuntimeError: boom" in err
    assert "Traceback" not in err


def test_all_three_share_the_debug_variable(monkeypatch):
    """One switch, spelled the same in three files — the alternative is three
    ways to ask for the same traceback, which is how they drift."""
    for path in ("homeant.py", "dist-pack.py", "check-wheels.py"):
        text = (REPO_ROOT / "scripts" / path).read_text(encoding="utf-8")
        assert 'os.environ.get("HOMEANT_DEBUG", "").strip()' in text, path
