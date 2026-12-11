"""One colour vocabulary across the scripts, and one place that spells it.

Python has no standard name for SGR 31 — ``\033[31m`` is the ECMA-48 number, not
a symbol the stdlib exports — so each script used to write its own bytes:
``"31"`` in homeant's log(), a full escape in dist-pack, ``"0;31"`` in
install.sh.  All of them rendered red, and no two of them agreed on the text.
That is the failure these cases are about: the numbers drift, the requirement
("a refusal looks like a refusal") does not.

They are self-contained on purpose — homeant.py is shipped and also loaded by
path from tests, where a sibling import would not resolve — so the guarantee is
vocabulary, not a shared module.
"""

from __future__ import annotations

import re

import pytest

from gate_cli import cli
from gate_paths import REPO_ROOT

RED, GREEN, YELLOW, RESET = "\033[31m", "\033[32m", "\033[33m", "\033[0m"


@pytest.fixture(scope="module")
def packer():
    from gate_cli import load_by_path

    return load_by_path("dist_pack", REPO_ROOT / "scripts" / "dist-pack.py")


@pytest.fixture(scope="module")
def wheels():
    from gate_cli import load_by_path

    return load_by_path("check_wheels", REPO_ROOT / "scripts" / "check-wheels.py")


@pytest.mark.parametrize("module_name", ["homeant", "packer", "wheels"])
def test_every_script_names_the_same_four_colours(module_name, packer, wheels):
    module = {"homeant": cli(), "packer": packer, "wheels": wheels}[module_name]
    assert (module.RED, module.GREEN, module.YELLOW, module.RESET) == (
        RED, GREEN, YELLOW, RESET
    )


@pytest.mark.parametrize("module_name", ["homeant", "packer", "wheels"])
def test_every_script_paints_the_same_way(module_name, packer, wheels):
    module = {"homeant": cli(), "packer": packer, "wheels": wheels}[module_name]
    assert module.paint("x", RED, True) == f"{RED}x{RESET}"
    assert module.paint("x", RED, False) == "x"
    # No code, no colour: a plain line must not end in a stray RESET.
    assert module.paint("x", "", True) == "x"


def test_homeant_still_paints_fail_red_and_warn_yellow(monkeypatch, capsys):
    """The two severity markers are the reason log() derives the colour at all."""
    h = cli()
    monkeypatch.setattr(h, "_COLOR", True)
    h.log("FAIL  something broke")
    h.log("WARN  something odd")
    h.log("plain line")
    out = capsys.readouterr().out
    assert f"{h.RED}[homeant] FAIL  something broke{h.RESET}" in out
    assert f"{h.YELLOW}[homeant] WARN  something odd{h.RESET}" in out
    assert "[homeant] plain line\n" in out


def test_homeant_paints_plain_when_colour_is_off(monkeypatch, capsys):
    h = cli()
    monkeypatch.setattr(h, "_COLOR", False)
    h.log("FAIL  something broke")
    assert capsys.readouterr().out == "[homeant] FAIL  something broke\n"


def test_the_state_line_uses_the_same_names(monkeypatch, capsys):
    h = cli()
    monkeypatch.setattr(h, "_COLOR", True)
    for label, code in (("SUCCESS", h.GREEN), ("PENDING", h.YELLOW), ("FAIL", h.RED)):
        h.log_state(label, "x")
        assert capsys.readouterr().out == f"{code}[homeant] {label}: x{h.RESET}\n"


def test_only_the_definitions_spell_the_escape():
    """One place per file: a literal \\033 outside the four constants is how the
    numbers drifted apart in the first place."""
    for name in ("homeant.py", "dist-pack.py", "check-wheels.py"):
        text = (REPO_ROOT / "scripts" / name).read_text(encoding="utf-8")
        body = re.sub(
            r'^(RED|GREEN|YELLOW|RESET) = "\\033\[\d+m"\n', "", text, flags=re.MULTILINE
        )
        assert "\\033" not in body.replace("\\\\033", ""), name


def test_the_shell_installer_emits_the_same_pair():
    """install.sh is the one non-Python place that paints; it must not use the
    "0;31" compound, or the same red arrives as a different byte string."""
    text = (REPO_ROOT / "scripts" / "install.sh").read_text(encoding="utf-8")
    assert "printf '\\033[31m'" in text
    assert "printf '\\033[0m'" in text
    assert "0;31" not in text
