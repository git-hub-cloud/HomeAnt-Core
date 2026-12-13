"""`guide.md` is a contract, so it is tested like one.

An agent reads exactly what is written: every promise in this file either names
a command that exists or a field `status --json` really reports.  Three things
are pinned here:

  * it stays English-only - one contract, one copy. A Chinese twin would drift,
    and the human-facing Chinese lives in README.zh-CN.md;
  * it carries the four sentences an agent cannot infer: install online (never
    clone), ask `status --json`, do not treat `warn` as breakage, and report
    back with that document;
  * it ships: the packager's INCLUDE_PATHS lists it, so an agent that already
    installed can re-read it from the tree.
"""

from __future__ import annotations

import re

from gate_paths import REPO_ROOT

GUIDE_MD = REPO_ROOT / "guide.md"


def _text() -> str:
    return GUIDE_MD.read_text(encoding="utf-8")


def test_the_contract_exists_at_the_root():
    assert GUIDE_MD.is_file(), "guide.md is missing from the repository root"


def test_it_is_english_only():
    """One contract, one language: a second copy would have to be kept in step."""
    cjk = [c for c in _text() if "\u4e00" <= c <= "\u9fff"]
    assert not cjk, f"guide.md carries CJK characters: {''.join(cjk[:20])}"


def test_the_hard_rules_cover_what_an_agent_cannot_infer():
    text = _text()
    lowered = text.lower()
    assert "never clone" in lowered, "the no-clone rule is what keeps install working"
    assert "installed online" in lowered or "install online only" in lowered
    assert "status --json" in text
    assert "never copy, move, or rename" in lowered, "the launcher lock is not obvious"


def test_it_names_the_real_install_commands():
    text = _text()
    assert "https://dl.homeant.cn/core/install.ps1" in text
    assert "https://dl.homeant.cn/core/install.sh" in text
    assert "irm " in text and "curl -fsSL" in text, "one pasteable command per platform"


def test_it_ends_with_the_report_back_line():
    """The receiving agent is handed one sentence; that sentence is in here."""
    assert "Report back with the output of" in _text()


def test_warn_is_described_as_a_state_not_a_fault():
    text = _text()
    assert "not** failures" in text or "not failures" in text
    assert "warn" in text and "ok: true" in text


def test_it_documents_the_fields_an_agent_branches_on():
    text = _text()
    for field in ("`ok`", "`needs_human`", "`checks[]`", "`schema`"):
        assert field in text, f"guide.md does not mention {field}"


def test_dlna_is_documented_as_optional():
    text = _text()
    assert "optional" in text.lower()
    assert "never makes" in text or "never make" in text


def test_the_packager_ships_it_inside_the_zip_and_beside_the_installers():
    """Two copies, on purpose, for two readers.

    Inside the zip: an agent on an already-installed machine re-reads the
    contract from the tree.  In dist/: /core/guide.md serves an agent that has
    installed nothing yet.  Both are cut from the same file at pack time.
    """
    pack = (REPO_ROOT / "scripts" / "dist-pack.py").read_text(encoding="utf-8")
    block = pack[pack.index("INCLUDE_PATHS"):]
    block = block[:block.index("]")]
    names = re.findall(r'"([^"]+)"', block)
    assert "guide.md" in names, "an installed tree lost the contract it points agents at"
    assert "README.md" in names
    assert "guide.zh-CN.md" not in names, "a second contract would drift"

    assert "def copy_guide_doc(" in pack, "nothing writes guide.md into dist/"
    assert 'print("Upload dist/* to server")' in pack, (
        "the upload instruction still itemises files instead of naming dist/")

def test_it_pins_the_install_directory_and_the_launcher_path():
    """An agent has no shell history: `homeant` on PATH does not exist.

    The installer targets the working directory, so the contract has to change
    into one first - otherwise the tree lands wherever the agent happened to be
    - and it has to name the launcher by path afterwards.
    """
    text = _text()
    assert "cd $HOME" in text, "the Windows command does not pin the target directory"
    assert "cd ~" in text, "the shell command does not pin the target directory"
    assert "homeant\\homeant.exe" in text, "the launcher is not named by path"
    assert "tree" in text, "guide.md does not explain the `tree` field"


def test_it_forbids_searching_the_disk_for_the_tree():
    assert "do not\nsearch the disk" in _text() or "do not search the disk" in _text()






def test_the_readme_points_at_it():
    """The file only works if a human can find the URL to hand over."""
    for name in ("README.md", "README.zh-CN.md"):
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        assert "https://dl.homeant.cn/core/guide.md" in text, (
            f"{name} does not link the agent contract")
        assert "core/AGENT.md" not in text, f"{name} still links the old name"
