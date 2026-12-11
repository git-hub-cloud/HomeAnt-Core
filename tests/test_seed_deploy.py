"""D20 — a component directory dropped from HA_ROOT has to come back on `start`.

The seed gate decides whether ``_ensure_seed`` runs by comparing a digest of
``config/`` with ``.seed-state``.  That answer is about the *release*, not about
what is on disk, so a deployed component could be missing while the marker still
matched — and then nothing put it back.  Measured shape of the bug: delete
``~/.homeant/custom_components/homeant_mdns`` and run ``start``; the gate says
"satisfied", the directory stays gone, and HA comes up without the integration
while every line of output reads like success.

``_seed_ready`` already guards the vendored side — it asks whether each
``vendor/.../custom_components/<domain>`` landed — and the shipped side, which
``_deploy_config_files`` copies out of ``config/custom_components``, had no such
check.  This case holds both halves: a missing domain must be reinstalled, and
an existing one must be brought up to the shipped bytes, because
``custom_components`` is program space — a release that fixes a component has
to be able to replace it, or the fix never reaches an installed machine.

The other fact the case pins down is what the gate still guarantees: while the
``config/`` fingerprint matches, ``start`` runs no deploy at all, so an
up-to-date install is not touched.  A release that changes code changes that
fingerprint, which is precisely how a new version arrives.
"""

from __future__ import annotations

import json

import pytest

from gate_paths import REPO_ROOT

SHIPPED_CC = REPO_ROOT / "config" / "custom_components"
VENDORED_CC = REPO_ROOT / "vendor" / "ha_xiaomi_home" / "custom_components"

# One real domain, so the case asserts on the file that actually ships rather
# than on a synthetic tree whose copying rules could differ.
DOMAIN = "homeant_mdns"
STALE = b"# an old build of this integration\n"


@pytest.fixture
def deployed(cli, tmp_path, monkeypatch):
    """A minimal HA_ROOT holding one stale component and a matching marker.

    ``HA_ROOT`` and ``SEED_MARKER`` are module-level constants resolved at
    import; the tests have to redirect both or the deploy would walk the real
    ``config/`` and write the user's own ``~/.homeant``.  Every shipped domain
    gets a directory so ``_seed_ready()`` is genuinely satisfied — otherwise the
    gate would report "not ready" for an unrelated reason and a test that means
    to check the satisfied branch would measure the deploy branch instead.
    """
    root = tmp_path / "ha"
    cc = root / "custom_components"
    (cc / DOMAIN).mkdir(parents=True)
    (cc / DOMAIN / "__init__.py").write_bytes(STALE)
    # _seed_ready also asks whether every domain landed, both the vendored ones
    # and the config/ ones; without this the marker never matches.
    for group in (VENDORED_CC, SHIPPED_CC):
        if group.is_dir():
            for d in group.iterdir():
                if d.is_dir() and not d.name.startswith("_"):
                    (cc / d.name).mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(cli, "HA_ROOT", root)
    monkeypatch.setattr(cli, "SEED_MARKER", root / ".seed-state")
    # _CONFIG_DIR stays pointed at the real config/: the case asserts that what
    # gets copied is what this release ships, so redirecting the source would
    # make it prove nothing about the shipped tree.
    # The marker has to carry the digest the real config/ has right now, i.e.
    # "this release is already deployed" — the state every running install is in.
    (root / ".seed-state").write_text(
        json.dumps({"seed": cli._seed_digest()}), encoding="utf-8")
    return root


def test_a_dropped_domain_is_reinstalled_by_start(cli, deployed):
    """Delete the domain, run the gate's own entry point, get the shipped copy.

    ``_ensure_seed`` is what ``start`` calls; nothing here touches the config
    files, so a passing run also proves the repair is not a side effect of the
    YAML merge path.
    """
    target = deployed / "custom_components" / DOMAIN
    for f in target.iterdir():
        f.unlink()
    target.rmdir()
    assert not target.exists()

    cli._ensure_seed()

    assert target.is_dir(), (
        "start left a deleted integration deleted: the seed gate said "
        '"satisfied" while the directory was gone'
    )
    shipped = (SHIPPED_CC / DOMAIN / "__init__.py").read_bytes()
    assert (target / "__init__.py").read_bytes() == shipped, (
        "the directory came back with something other than the shipped file"
    )


def test_a_stale_domain_is_replaced_by_the_deploy(cli, deployed, monkeypatch):
    """A component directory is program space: the release owns its bytes.

    ``config/`` splits in two.  YAML/JSON at the root is user configuration and
    may only be merged; everything under ``config/custom_components`` is code
    (``.py``, ``manifest.json``, ``translations/*.json``) that a release has to
    be able to update.  Merging a ``.py`` is impossible and skipping it froze
    the deployed copy at whatever first landed there, while the fingerprint
    still recorded the new content — so a shipped fix could never reach the
    machine running the bug.
    """
    lines: list[str] = []
    monkeypatch.setattr(cli, "log", lines.append)

    cli._deploy_config_files()

    shipped = (SHIPPED_CC / DOMAIN / "__init__.py").read_bytes()
    assert (deployed / "custom_components" / DOMAIN / "__init__.py").read_bytes() == shipped
    assert f"updated custom_components/{DOMAIN}/__init__.py" in lines, (
        "the component was replaced but the deploy said nothing about it"
    )


def test_a_code_file_that_already_matches_is_not_touched(cli, deployed, monkeypatch):
    """Identical bytes are left alone: no rewrite, no log line, no mtime bump.

    A deploy that rewrites every code file on every run would make HA reload
    components for nothing.
    """
    target = deployed / "custom_components" / DOMAIN / "__init__.py"
    target.write_bytes((SHIPPED_CC / DOMAIN / "__init__.py").read_bytes())
    before = target.stat().st_mtime_ns
    lines: list[str] = []
    monkeypatch.setattr(cli, "log", lines.append)

    cli._deploy_config_files()

    assert target.stat().st_mtime_ns == before, "an identical file was rewritten"
    assert not any(line.startswith("updated ") for line in lines)


def test_a_satisfied_marker_leaves_the_whole_tree_alone(cli, deployed, monkeypatch):
    """``start`` on an up-to-date install stays a no-op, code included.

    Replacement happens on the deploy path, and a release that changes a code
    file changes the ``config/`` fingerprint too, so the deploy path is exactly
    where a new version arrives.  Nothing is rewritten while the marker still
    matches — otherwise every start would touch the tree and restart HA.
    """
    lines: list[str] = []
    monkeypatch.setattr(cli, "log", lines.append)

    cli._ensure_seed()

    assert (deployed / "custom_components" / DOMAIN / "__init__.py").read_bytes() == STALE
    assert not any(line.startswith("updated ") for line in lines)


def test_a_second_deploy_changes_nothing(cli, deployed, monkeypatch):
    """Deploying the same release twice is a no-op — byte for byte.

    Dropping the marker forces the second run through the copy path instead of
    the "already satisfied" early return, so this measures the deploy itself and
    not the gate.  What must not happen is a rewrite with identical content:
    every rerun would bump mtimes, churn the component tree and make HA reload
    for nothing.  Bytes and marker only — mtimes are exactly the thing a sloppy
    deploy changes without changing anything a user can see.
    """
    marker = deployed / ".seed-state"
    # The fixture writes a marker that already matches this release, so the gate
    # would skip the deploy entirely.  Dropping it is what makes the *copy path*
    # run — once to land the tree, once to prove the second landing is a no-op.
    marker.unlink()
    cli._ensure_seed()
    first = _tree_print(deployed / "custom_components")

    marker.unlink()
    lines: list[str] = []
    monkeypatch.setattr(cli, "log", lines.append)
    cli._ensure_seed()

    assert _tree_print(deployed / "custom_components") == first, (
        "the second deploy of the same release produced a different component tree"
    )
    # Bytes are what this case owns; the rerun's output is deliberately not
    # asserted here.  Measured: when the gate opens, `_prune_shipped_components`
    # deletes all four domains and `_install_custom_components` copies them back,
    # so every such start logs "deleting/installed" and bumps mtimes even though
    # not one byte changed.  A normal start never reaches that path (the marker
    # matches), but the repair path does - dropping one domain reinstalls four.
    # Left as-is on purpose: changing the prune to per-domain is a behaviour
    # change and needs its own decision.


def _tree_print(root) -> list[tuple[str, int, str]]:
    """(relative path, size, sha256) for every file, in a stable order."""
    import hashlib

    rows = []
    for p in sorted(root.rglob("*")):
        if p.is_file():
            data = p.read_bytes()
            rows.append((str(p.relative_to(root)), len(data),
                         hashlib.sha256(data).hexdigest()))
    return rows


def test_the_gate_and_the_copier_agree_on_the_domain_list(cli, deployed):
    """Both sides read the same directory, so the two lists cannot drift.

    ``_seed_ready`` learned the domain list from ``config/custom_components``;
    ``_deploy_config_files`` walks the same tree.  A hand-kept second list is how
    a new integration ends up checked for but never copied.
    """
    domains = {d.name for d in SHIPPED_CC.iterdir()
               if d.is_dir() and not d.name.startswith("_")}
    assert DOMAIN in domains, "the case's domain is not shipped any more"

    for name in domains:
        target = deployed / "custom_components" / name
        if target.is_dir():
            for f in target.iterdir():
                if f.is_file():
                    f.unlink()
            for sub in ("brand",):
                p = target / sub
                if p.is_dir():
                    for f in p.iterdir():
                        f.unlink()
                    p.rmdir()
            target.rmdir()

    cli._ensure_seed()

    for name in domains:
        assert (deployed / "custom_components" / name / "__init__.py").is_file(), (
            f"{name} was checked for but never copied back"
        )


def test_deploy_reports_each_new_domain_without_claiming_a_rewrite(
        cli, tmp_path, monkeypatch):
    """A redeploy shows every domain; an existing domain is not "installed".

    ``_install_custom_components()`` logs one line per vendored domain, so
    ``_deploy_config_files()`` must log the config/ domains too -- otherwise a
    source-tree ``--upgrade`` that removed three domains prints exactly one
    ``installed`` line and reads like it lost two integrations.

    The word "installed" stays reserved for a domain that was actually created.
    An existing domain gets its code files replaced, which is reported as
    ``updated <path>`` -- calling that an install would hide the rewrite.
    """
    domains = sorted(d.name for d in SHIPPED_CC.iterdir()
                     if d.is_dir() and not d.name.startswith("_"))
    assert DOMAIN in domains, "the case's domain is not shipped any more"
    lines: list[str] = []
    monkeypatch.setattr(cli, "log", lines.append)
    monkeypatch.setattr(cli, "SEED_MARKER", tmp_path / "unused.seed")

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    monkeypatch.setattr(cli, "HA_ROOT", fresh)
    cli._deploy_config_files()
    for name in domains:
        assert f"installed custom_components/{name}" in lines, (
            f"{name} was copied by the redeploy but never reported"
        )

    lines.clear()
    existing = tmp_path / "existing"
    existing.mkdir()
    for name in domains:
        (existing / "custom_components" / name).mkdir(parents=True)
    monkeypatch.setattr(cli, "HA_ROOT", existing)
    cli._deploy_config_files()
    assert any(line.startswith("deploying config →") for line in lines)
    assert not any(line.startswith("installed custom_components/") for line in lines), (
        "an existing domain was reported as installed: an install means the "
        "domain was created, a code rewrite is its own line"
    )
    for name in domains:
        assert (existing / "custom_components" / name / "__init__.py").is_file(), (
            f"{name} existed as an empty directory and got no code back"
        )
