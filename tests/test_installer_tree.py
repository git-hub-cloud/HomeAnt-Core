"""D22 — `--upgrade` inside a source tree redeploys that tree.

`--upgrade` originally meant "replace the tree you are standing in with the
published zip", so a source tree — the developer's own work — was refused.  But
the tree is also the *only* target the mode accepts, and a source tree is never
stamped (the packager stamps a copy), so every `--upgrade` run in a tree landed
on "installer is not stamped with a version" instead of on anything useful.

The resolution: the mode's meaning is "make the deployment match the tree you
are standing in".  A stamped tree fetches that version; an unstamped one has
nothing to fetch, so it redeploys in place — stop, invalidate the seed marker,
start.

Who removes what, and why it moved
----------------------------------
Removing the shipped domains and copying them back is `start`'s job now
(``homeant.py``: ``_ensure_seed`` → ``_prune_shipped_components``), not the
installer's.  The installer used to delete first and call start afterwards, so
a start that refused *left custom_components empty*: on Windows the privilege
gate fires for an unregistered service without an elevated prompt, and it fires
before ``_ensure_seed`` ever runs.  Measured shape of that incident: four
domains gone, ``.seed-state`` gone, hass not running, and an install that
looked like it had done something.

The installer keeps exactly one write — dropping ``.seed-state`` — because that
is what makes "re-run the install" mean "redeploy" rather than "nothing to do".
Deleting a marker cannot damage a deployment; a refused start leaves the tree
intact and the next successful start deploys.

What is pinned here, in **both** files (they are meant to be the same installer
in two languages, and they have drifted before):

* the refusal is gone — a stale copy carrying it would refuse again;
* the redeploy call sits *inside* the version guard, ahead of the generic
  "not stamped" message, and the generic message is still reachable;
* neither installer removes a domain directory or the whole
  ``custom_components``; both only invalidate the marker, in both paths;
* inside the redeploy the order is stop -> invalidate -> start;
* in ``homeant.py`` the prune runs after every gate in ``cmd_start`` (the
  ``_ensure_seed`` call site is past the privilege gate) and before the copy,
  so a refused start cannot empty the directory;
* the prune targets the domains this tree ships, never the whole directory — a
  hand-installed integration living there must survive.
"""

from __future__ import annotations

import json

from gate_paths import REPO_ROOT

INSTALL_SH = REPO_ROOT / "scripts" / "install.sh"
INSTALL_PS1 = REPO_ROOT / "scripts" / "install.ps1"
HOMEANT_PY = REPO_ROOT / "scripts" / "homeant.py"

GENERIC = "installer is not stamped with a version"


def _sh() -> str:
    return INSTALL_SH.read_text(encoding="utf-8")


def _ps1() -> str:
    return INSTALL_PS1.read_text(encoding="utf-8")


def _py() -> str:
    return HOMEANT_PY.read_text(encoding="utf-8")


def _sh_fn_body(text: str, name: str) -> str:
    """Body of a POSIX shell function, delimited by a column-0 closing brace."""
    start = text.index(f"{name}() {{")
    return text[start:text.index("\n}\n", start)]


def _ps1_fn_body(text: str, name: str) -> str:
    """Body of a PowerShell function, same delimiter — nested braces are indented."""
    start = text.index(f"function {name}")
    return text[start:text.index("\n}\n", start)]


def test_neither_installer_refuses_upgrade_in_a_source_tree():
    """The old refusal is exactly the bug: it named a mode that could not work."""
    sh, ps1 = _sh(), _ps1()
    for name, text in (("install.sh", sh), ("install.ps1", ps1)):
        assert "cannot run in a source tree" not in text, f"{name} still refuses"
        assert "no version to upgrade to in a source tree" not in text, f"{name} still refuses"


def test_the_redeploy_call_sits_inside_the_version_guard():
    """Ordering is the guard's whole value: the branch only runs unstamped."""
    sh, ps1 = _sh(), _ps1()

    sh_guard = sh.index('if ! printf \'%s\\n\' "$HOMEANT_VERSION"')
    sh_call = sh.index("\n        _redeploy_source_tree\n")
    sh_generic = sh.index(f'err "{GENERIC}"')
    assert sh_guard < sh_call < sh_generic, (
        "install.sh: the redeploy branch is not between the guard and the generic message"
    )

    ps1_guard = ps1.index("if ($HOMEANT_VERSION -notmatch")
    ps1_call = ps1.index("\n            _RedeploySourceTree $here\n")
    ps1_generic = ps1.index(f'throw "{GENERIC}"')
    assert ps1_guard < ps1_call < ps1_generic, (
        "install.ps1: the redeploy branch is not between the guard and the generic message"
    )


def test_the_installers_only_invalidate_the_seed():
    """One write, in both paths, in both languages — and no domain removal.

    The deletion lives in ``start`` now.  A copy of it here would run *before*
    start's gates again, which is the incident this file exists to prevent.
    """
    sh, ps1 = _sh(), _ps1()

    def calls(text: str, name: str) -> list[str]:
        """Bare call lines (any indentation), not the definition or a mention."""
        return [line.strip() for line in text.splitlines()
                if line.strip() == name]

    assert "_invalidate_seed() {" in sh, "install.sh: marker drop is gone"
    assert calls(sh, "_invalidate_seed"), (
        "install.sh: nothing calls the marker drop"
    )
    assert "_invalidate_seed" in _sh_fn_body(sh, "_redeploy_source_tree"), (
        "install.sh: the source-tree redeploy no longer invalidates the seed"
    )

    assert "function _InvalidateSeed" in ps1, "install.ps1: marker drop is gone"
    assert calls(ps1, "_InvalidateSeed"), (
        "install.ps1: nothing calls the marker drop"
    )
    assert "_InvalidateSeed" in _ps1_fn_body(ps1, "_RedeploySourceTree"), (
        "install.ps1: the source-tree redeploy no longer invalidates the seed"
    )

    # No domain deletion anywhere in either installer.
    for name, text in (("install.sh", sh), ("install.ps1", ps1)):
        assert "deleting custom_components/" not in text, (
            f"{name}: still removes a deployed domain — that step belongs to start"
        )
        assert "seeded_domains" not in text


def test_redeploy_stops_then_invalidates_then_starts():
    """`start` is idempotent — with hass running it finds nothing to redeploy."""
    sh, ps1 = _sh(), _ps1()

    sh_body = _sh_fn_body(sh, "_redeploy_source_tree")
    assert sh_body.index("./homeant stop") < sh_body.index("_invalidate_seed") < \
        sh_body.index("./homeant start"), "install.sh: redeploy order is not stop -> invalidate -> start"

    ps1_body = _ps1_fn_body(ps1, "_RedeploySourceTree")
    assert ps1_body.index(".\\homeant stop") < ps1_body.index("_InvalidateSeed") < \
        ps1_body.index(".\\homeant start"), "install.ps1: redeploy order is not stop -> invalidate -> start"


def test_the_prune_runs_after_every_gate_in_start():
    """The incident, as an ordering: deletion must not precede the privilege gate.

    ``start`` refuses on Windows for a prompt that cannot register the service
    or turn its autostart on, and that refusal sits ahead of ``_ensure_seed``.
    Static ordering is the cheap proof that no deploy step can run before it.
    """
    py = _py()
    gate = py.index("if _privilege_refusal():")
    deploy = py.index("\n    _ensure_seed()\n")
    assert gate < deploy, (
        "homeant.py: _ensure_seed runs before the privilege gate — a refused "
        "start would again be the one that deleted the domains"
    )


def test_the_prune_sits_inside_the_deploy_and_before_the_copy():
    """Delete-then-copy in one function: no failed step can strand the directory."""
    py = _py()
    body = py[py.index("def _ensure_seed() -> None:"):py.index("\n# ── version check", py.index("def _ensure_seed"))]
    assert "_prune_shipped_components()" in body, "_ensure_seed no longer prunes"
    assert body.index("_prune_shipped_components()") < body.index("_deploy_config_files()"), (
        "the prune must run before the copy, or the old files survive"
    )
    assert body.index("_prune_shipped_components()") < body.index("_install_custom_components()")


def test_a_refused_start_is_reported_once_not_twice():
    """`homeant start` already printed the diagnosis; the installer adds nothing.

    Measured complaint: the FAIL line, its `run:` hint, and then a second line
    from the installer saying the same thing in other words - first in red, then
    in a different red.  The child's status is the whole report, so both helpers
    must print nothing at all.
    """
    sh, ps1 = _sh(), _ps1()

    assert "_start_refused() {" in sh, "install.sh: no refusal helper"
    assert "_start_refused $?" in _sh_fn_body(sh, "_redeploy_source_tree"), (
        "install.sh: the redeploy path still fatal()s with its own diagnosis"
    )
    # A failed `stop` has no child to print its diagnosis, so _fatal stays there;
    # it is the start line that must not speak twice.
    assert '_fatal "start' not in _sh_fn_body(sh, "_redeploy_source_tree"), (
        "install.sh: a second line came back into the start step"
    )
    sh_helper = _sh_fn_body(sh, "_start_refused")
    assert "info " not in sh_helper and "err " not in sh_helper, (
        "install.sh: _start_refused prints — it must only exit"
    )

    assert "function _start_refused" in ps1, "install.ps1: no refusal helper"
    assert "_start_refused" in _ps1_fn_body(ps1, "_RedeploySourceTree"), (
        "install.ps1: the redeploy path still fatal()s with its own diagnosis"
    )
    assert "_fatal" not in _ps1_fn_body(ps1, "_RedeploySourceTree").split("_start_refused")[-1], (
        "install.ps1: a second line came back into the start step"
    )

    body = ps1[ps1.index("function _start_refused"):]
    body = body[:body.index("\n}\n")]
    assert "_info" not in body and "_err" not in body, (
        "install.ps1: _start_refused prints — it must only exit"
    )
    assert "exit $rc" in body, "_start_refused lost the status it exists to pass on"


def test_the_privilege_gate_runs_before_the_installer_hand_over():
    """`start` must not stop a healthy home on its way to a refusal.

    Measured chain: unprivileged `start` → sees 0.1.5 → hands over to the
    installer → installer stops hass → its `start` hits the same gate → refusal.
    The verdict was available in the first second; everything after it was
    damage.
    """
    py = _py()
    start = py.index("def cmd_start")
    body = py[start:py.index("\ndef ", start + 10)]
    gate = body.index("_privilege_refusal()")
    handover = body.index("_run_installer(")
    assert gate < handover, (
        "the privilege gate sits after the installer hand-over: a refused start "
        "stops a running home first"
    )
    assert "def _privilege_refusal" in py, "the gate is gone from its helper"

    # Both Windows refusals live in the helper.  This machine registers the
    # service but leaves it demanded-only, so the second shape is the one that
    # actually fires here - moving only the first would have fixed nothing.
    helper = py[py.index("def _privilege_refusal"):py.index("def cmd_start")]
    assert "set to start on demand" in helper, (
        "the demanded-only refusal still sits after the hand-over"
    )

    # And the late block must no longer refuse — it is the repair only, or the
    # same verdict would be produced twice.
    late = py[py.index("_win_service_set_start(True)"):]
    late = py[py.rindex("if svc == \"service\" and _is_admin()",
                        py.index("def cmd_start"), py.index("_win_service_set_start(True)")):
               py.index("_win_service_set_start(True)")]
    assert "not _is_admin()" not in late, (
        "the late block still refuses unprivileged — that verdict belongs to the helper"
    )


def test_the_installer_keeps_the_plain_console_red():
    """A deliberate trade-off, pinned so nobody re-opens it by accident.

    homeant's FAIL lines are ANSI 31 (palette index 1, whatever RGB the scheme
    gives it); `-ForegroundColor Red` goes through the legacy ConsoleColor
    attribute path, so the two can differ by a shade. Matching them exactly
    costs a VT probe and, on 5.1, an Add-Type P/Invoke block in the middle of an
    installer - more machinery than a two-line colour difference is worth.
    """
    ps1 = _ps1()
    err_line = next(line for line in ps1.splitlines()
                    if line.strip().startswith("function _err("))
    assert "-ForegroundColor Red" in err_line, (
        "_err left the console palette - only take that on with a stated reason"
    )
    assert "[31m" not in err_line and "$Esc" not in ps1, (
        "the ANSI plumbing is back; the console red was the accepted answer"
    )
    assert "DllImport" not in ps1, "a P/Invoke block does not belong in a colour line"


def test_prune_removes_exactly_the_domains_this_tree_ships(cli, tmp_path, monkeypatch):
    """Static text cannot prove the scan — run the real function.

    A throwaway HA_ROOT holding every shipped domain plus one a user installed
    by hand: the shipped ones go, the hand-installed one stays, and the key
    snapshot survives (a redeploy must not lose the record of which script keys
    this release owns).
    """
    root = tmp_path / "ha"
    cc = root / "custom_components"
    cc.mkdir(parents=True)
    shipped = tuple(cli._shipped_component_domains())
    assert shipped, "the tree ships no domains — the scan found nothing"
    for domain in (*shipped, "hand_installed"):
        (cc / domain).mkdir()
        (cc / domain / "keep.txt").write_text("x", encoding="utf-8")
    marker = root / ".seed-state"
    marker.write_text(json.dumps({"seed": "x"}), encoding="utf-8")
    snapshot = root / ".seed-keys.json"
    snapshot.write_text('{"scripts.yaml": ["old_script"]}', encoding="utf-8")

    monkeypatch.setattr(cli, "HA_ROOT", root)
    cli._prune_shipped_components()

    left = sorted(p.name for p in cc.iterdir())
    assert left == ["hand_installed"], f"wrong domain set left behind: {left}"
    assert snapshot.read_text(encoding="utf-8") == '{"scripts.yaml": ["old_script"]}', (
        "the prune deleted the key snapshot — the next start would keep a script "
        "this release removed"
    )
    # The prune is the deletion half only; dropping the marker is the installer's
    # one write, so this function must leave it alone.
    assert marker.exists(), "the prune touched the seed marker"


def test_an_admin_prompt_is_never_refused(cli, monkeypatch):
    """Elevated, every Windows refusal becomes a repair to run - not an answer.

    The gate exists because an unprivileged prompt cannot write HKLM.  With the
    right, all three shapes are fixable *by* this start, so refusing would be
    the one thing it must not do.
    """
    monkeypatch.setattr(cli, "_service_kind", lambda: "service")
    monkeypatch.setattr(cli, "_is_admin", lambda: True)
    monkeypatch.setattr(cli, "_service_registered", lambda: False)
    monkeypatch.setattr(cli, "_win_service_installed", lambda: False)
    assert cli._privilege_refusal() is False


def test_fatal_reports_in_the_shape_of_the_caller():
    """One red line when this script is the process; a throw inside iex.

    Two incident logs are pinned here.  The first: `powershell -File` printed
    the message and PowerShell wrapped it in

        At <script>:55 char: 32
        + function _fatal($m) { _err $m; throw $m }
        + CategoryInfo    : OperationStopped: (...), RuntimeException

    (the "At ..." header is localized on a non-English host, but the shape is
    the same).

    The second, after the file-only test was in place: the *online* hand-over
    runs `powershell -Command "& ([scriptblock]::Create($s))"`, where
    `$PSCommandPath` is empty - so it took the throw branch and printed
    "Exception: Line 87 | throw "start refused (exit 1)"".
    """
    ps1 = _ps1()

    # $OwnProcess must count both child shapes, and only those.
    own = ps1[ps1.index("$OwnProcess = "):ps1.index("function _fatal")]
    assert "$PSCommandPath" in own, "the -File shape is no longer recognised"
    assert "'-Command'" in own, (
        "the -Command shape (the online hand-over) is no longer recognised — "
        "that is the branch that printed the exception block"
    )

    # Start at the real definition: the comment above quotes the old body.
    start = ps1.index("function _fatal($m, $hint) {\n")
    body = ps1[start:ps1.index("\n}\n", start)]
    assert "_OwnProcess" in body or "$OwnProcess" in body, (
        "_fatal no longer distinguishes its own process from irm | iex"
    )
    exit_branch = body[body.index("OwnProcess"):]
    assert "exit 1" in exit_branch, "our own process must exit, not throw"
    assert "throw $Stopped" in body, "the iex path lost its sentinel"
    assert "throw $m" not in body, (
        "the raw message is thrown again — that is the exception block the trap "
        "exists to keep off the screen"
    )
    assert body.index("exit 1") < body.index("throw $Stopped"), (
        "exit must sit inside the $OwnProcess branch, ahead of the sentinel"
    )

    refused = ps1[ps1.index("function _start_refused"):]
    refused = refused[:refused.index("\n}\n")]
    assert "OwnProcess" in refused and "exit $rc" in refused, (
        "_start_refused lost the same two-shape exit"
    )
    assert "throw $Stopped" in refused, (
        "_start_refused must throw the swallowed sentinel, not a message"
    )


def test_the_throw_is_swallowed_by_a_script_level_trap():
    """The third incident: the documented `irm ... | iex` one-liner.

    Pasted into your own window there is neither `-File` nor `-Command` on the
    command line, so `$OwnProcess` is false and the throw branch runs.  The red
    line had already said everything, and PowerShell then printed

        Exception:
        Line |
          86 |      throw $m
             |      ~~~~~~~~
             | <the same message again>

    A script-level trap owns that throw: `return` ends the script, prints
    nothing, and leaves the caller's prompt (and the red line) alive.  Only our
    sentinel may be swallowed - `break` keeps PowerShell's normal reporting for
    anything unexpected, so a real bug cannot hide here.
    """
    ps1 = _ps1()
    trap = ps1[ps1.index("$Stopped = "):ps1.index("function _fatal")]
    assert "$Stopped =" in trap, "no sentinel: the trap cannot tell its own throw"
    assert "trap {" in trap, "no script-level trap"
    assert "return" in trap, "the trap must end the script quietly"
    assert "break" in trap, (
        "unexpected errors must still have a way to reach PowerShell's reporting"
    )
    assert 'HOMEANT_DEBUG' in trap, (
        "the block is now unreachable — there must be one variable that brings "
        "it back for whoever is debugging"
    )
    assert trap.index("$Stopped") < trap.index("HOMEANT_DEBUG"), (
        "the sentinel check has to come first: _fatal already printed the line"
    )


def test_an_unexpected_error_is_one_red_line_too():
    """Same contract as the Python entry points: a crash prints the sentence,
    not the stack — `[install] FAIL: <what happened>`, then the exit code."""
    ps1 = _ps1()
    trap = ps1[ps1.index("$Stopped = "):ps1.index("function _fatal")]
    body = trap[trap.index("HOMEANT_DEBUG"):]
    assert '_err "FAIL: $_"' in body, (
        "an uncaught throw is rendered as a block again, with nothing in phrase"
    )
    assert "exit 1" in body, "our own process must still leave a non-zero code"


def test_a_stale_service_registration_is_refused_not_reported_as_a_pywin32_error(cli, monkeypatch):
    """The third Windows refusal: registered, but pointing somewhere else.

    Incident log: a plain `start` answered
    ``FAIL: cannot open the service manager — (5, 'OpenSCManager', ...)`` i.e.
    pywin32's access-denied error,
    because the gate let it through and `_win_service_ensure` then tried to
    repoint the registration with SC_MANAGER_CREATE_SERVICE.
    """
    def reg(name):
        return {"Start": "2", "ImagePath": '"C:\\somewhere\\else.exe"'}.get(name)

    monkeypatch.setattr(cli, "_service_kind", lambda: "service")
    monkeypatch.setattr(cli, "_is_admin", lambda: False)
    monkeypatch.setattr(cli, "_service_registered", lambda: True)
    monkeypatch.setattr(cli, "_win_service_installed", lambda: True)
    monkeypatch.setattr(cli, "_win_reg_value", reg)
    monkeypatch.setattr(cli, "_win_service_bin_path", lambda: '"C:\\tree\\python.exe" "x.py"')
    monkeypatch.setattr(cli, "_win_service_home_ok", lambda: True)
    # Refusing must never reach the SCM - that call is the bug being pinned.
    monkeypatch.setattr(cli, "_win_service_ensure",
                        lambda: pytest.fail("the gate let a stale registration through"))

    assert cli._privilege_refusal() is True, "a stale registration was not refused"


def test_a_matching_registration_is_not_refused(cli, monkeypatch):
    """The gate must stay silent on a healthy host, or every start fails."""
    same = '"C:\\tree\\python.exe" "x.py"'
    monkeypatch.setattr(cli, "_service_kind", lambda: "service")
    monkeypatch.setattr(cli, "_is_admin", lambda: False)
    monkeypatch.setattr(cli, "_service_registered", lambda: True)
    monkeypatch.setattr(cli, "_win_service_installed", lambda: True)
    monkeypatch.setattr(cli, "_win_reg_value",
                        lambda name: {"Start": "2", "ImagePath": same}.get(name))
    monkeypatch.setattr(cli, "_win_service_bin_path", lambda: same)
    monkeypatch.setattr(cli, "_win_service_home_ok", lambda: True)

    assert cli._privilege_refusal() is False




def test_the_launcher_is_not_replaced_when_the_bytes_match():
    """The cheap step: an upgrade that did not touch the launcher copies nothing.

    The launcher starts the CLI with subprocess.call and therefore stays mapped
    for the whole run - and Windows refuses to overwrite a mapped image.  Most
    upgrades therefore must never reach the copy at all.
    """
    ps1 = _ps1()
    assert "Get-FileHash -LiteralPath $launcherDst" in ps1, (
        "install.ps1: the launcher copy no longer compares hashes first")
    assert "if ($needCopy) {" in ps1, (
        "install.ps1: the copy is unconditional again")


def test_a_locked_launcher_is_renamed_aside_instead_of_failing_the_install():
    """A running launcher locks its own image; renaming it is the way through.

    Windows rejects the overwrite but allows renaming a running image, so the
    install renames it to homeant.exe.old and copies into the freed name.  The
    running process keeps the old file until it exits, and the next install
    deletes it.
    """
    ps1 = _ps1()
    assert "homeant.exe.old" in ps1, (
        "install.ps1: the rename-aside target is gone - a locked launcher now fails the install")
    assert "[System.IO.File]::Move($launcherDst, $staleOld)" in ps1, (
        "install.ps1: the rename-aside step is gone")
    assert "Remove-Item -LiteralPath $staleOld" in ps1, (
        "install.ps1: homeant.exe.old is never cleaned up")


def test_the_rename_uses_the_two_argument_move():
    """File.Move(src, dst, overwrite) is .NET Core only.

    install.ps1 also runs under Windows PowerShell 5.1 (.NET Framework), where
    the three-argument overload raises MethodException - measured, not guessed:
    the rename step failed with "Cannot find an overload for Move and the
    argument count: 3" on a real install while `--foreground` held the exe.
    """
    import re
    ps1 = _ps1()
    for call in re.findall(r"\[System\.IO\.File\]::Move\(([^)]*)\)", ps1):
        assert call.count(",") == 1, (
            f"install.ps1: File.Move takes a third argument ({call.strip()}) - "
            "that overload does not exist on .NET Framework")
