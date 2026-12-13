"""The packer must not let a foreign uv rewrite ``uv.lock``.

uv writes the lock in its own dialect.  Between 0.12 and 0.13 it started
normalising registry URLs with a trailing slash, so a pack run under 0.12
rewrote 156 lines of a lock that was perfectly consistent, ``uv lock --check``
kept answering "needs to be updated" no matter how many times it was run, and
the clean-tree gate refused the next pack over a diff nobody wrote.

So the version is a precondition, like a clean tree: `verify_uv_version` reads
the pin out of pyproject.toml and refuses anything else.  These cases pin the
refusal, not the download.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from gate_cli import load_by_path
from gate_paths import REPO_ROOT


@pytest.fixture(scope="module")
def packer():
    return load_by_path("dist_pack", REPO_ROOT / "scripts" / "dist-pack.py")


def _fake_uv(tmp_path: Path) -> Path:
    """A path that exists; ``subprocess.run`` is stubbed, so it is never exec'd."""
    fake = tmp_path / "uv.exe"
    fake.write_bytes(b"MZ")
    return fake


def test_the_pin_is_read_from_pyproject(packer):
    pin = packer.pinned_uv_version(REPO_ROOT)
    assert pin and pin.count(".") == 2, f"pyproject.toml has no uv==X.Y.Z pin ({pin})"


def test_a_missing_uv_is_not_a_refusal(packer):
    """Without uv the shipped lock is still valid install input - only a warning."""
    assert packer.verify_uv_version(REPO_ROOT, None).startswith("skipped")


def test_the_pinned_version_is_accepted(packer, tmp_path, monkeypatch):
    pin = packer.pinned_uv_version(REPO_ROOT)

    def fake_run(cmd, **kwargs):
        return type("R", (), {"stdout": f"uv {pin} (deadbeef 2026-10-26)", "returncode": 0})()

    monkeypatch.setattr(packer.subprocess, "run", fake_run)
    assert packer.verify_uv_version(REPO_ROOT, _fake_uv(tmp_path)) == pin


def test_a_foreign_version_stops_the_run_before_it_can_rewrite_the_lock(
        packer, tmp_path, monkeypatch):
    pin = packer.pinned_uv_version(REPO_ROOT)
    other = "0.12.23"

    def fake_run(cmd, **kwargs):
        return type("R", (), {"stdout": f"uv {other} (abc 2026-10-03)", "returncode": 0})()

    monkeypatch.setattr(packer.subprocess, "run", fake_run)
    with pytest.raises(SystemExit) as exc:
        packer.verify_uv_version(REPO_ROOT, _fake_uv(tmp_path))
    message = str(exc.value)
    assert other in message and pin in message
    assert "uv.lock" in message, "the message does not say what the mismatch costs"


def test_the_gate_runs_before_the_lock_step(packer):
    """Order matters: verifying after `ensure_lock` would be a post-mortem."""
    source = (REPO_ROOT / "scripts" / "dist-pack.py").read_text(encoding="utf-8")
    body = source[source.index("    # 3. make uv.lock agree"):]
    assert body.index("verify_uv_version(") < body.index("ensure_lock(")
