"""?`status --json` — the machine-readable twin of `status`.

Why it exists: an agent installing HomeAnt must answer two questions without
parsing prose — "is anything broken" and "is a person needed".  The human
`status` answers both, but in sentences whose wording is load-bearing for
people (`FAIL  hass: …`) and useless to a parser; changing a sentence to make a
regex happier is not a trade worth making.

So the two views share *predicates*, not text: every value below comes from the
call the human line already trusts (`port_in_use`, `_ha_instance`,
`_service_kind`, …).  What is pinned here is the contract an agent depends on:

  * `ok` is false only for a `fail` check — a `warn` never flips it, because
    "the home is intentionally stopped" is a state, not breakage, and an agent
    that disagrees will restart a service the user wanted down;
  * `dlna` is optional and can never make `ok` false;
  * `needs_human[]` is `{id, why, run, expect}` — a command to hand over, not
    advice to rewrite;
  * `--json` prints one document and nothing else, banner included.

Every external call is monkeypatched: these tests start nothing, open no socket,
and never touch the real ``~/.homeant``.
"""

from __future__ import annotations

import json
import types

REQUIRED_TOP_KEYS = {
    "schema", "ok", "version", "home", "tree", "port", "service", "hass",
    "broker", "mcp", "oauth", "dlna", "checks", "needs_human",
}


def _quiet(monkeypatch, cli, tmp_path, *, hass_running=False, listening=False,
           owner=None, mqtt_pid=None, configured=True, refusal=None, seed=True,
           default_speaker=None):
    """A home in a known state, with nothing real behind it."""
    monkeypatch.setattr(cli, "HA_ROOT", tmp_path)
    monkeypatch.setattr(cli, "_home_tilde", lambda p: str(p))
    monkeypatch.setattr(cli, "XIAOMI_FLOW_FILE", tmp_path / "flow.json")
    monkeypatch.setattr(cli, "_seed_present", lambda: seed)
    monkeypatch.setattr(cli, "_ownership_problem", lambda: None)
    monkeypatch.setattr(cli, "port_in_use", lambda port: listening)
    monkeypatch.setattr(cli, "_port_listening", lambda port: listening)
    monkeypatch.setattr(cli, "_ha_instance", lambda: 4242 if hass_running else None)
    monkeypatch.setattr(cli, "_hass_via_service", lambda: hass_running)
    monkeypatch.setattr(cli, "_listener_pids", lambda port: {owner} if owner else set())
    monkeypatch.setattr(cli, "_service_kind", lambda: "service")
    monkeypatch.setattr(cli, "_autostart_state", lambda: True)
    monkeypatch.setattr(cli, "_win_service_installed", lambda: True)
    monkeypatch.setattr(cli, "_win_service_state",
                        lambda: "running" if hass_running else "stopped")
    monkeypatch.setattr(cli, "_mqtt_conf", lambda: {"port": 1883, "listen": "0.0.0.0"})
    monkeypatch.setattr(cli, "_mqtt_gate", lambda: None)
    monkeypatch.setattr(cli, "_mqtt_pid", lambda: mqtt_pid)
    monkeypatch.setattr(cli, "_mqtt_accepts", lambda *a, **k: False)
    monkeypatch.setattr(cli, "_xiaomi_already_configured", lambda: configured)
    monkeypatch.setattr(cli, "_xiaomi_flow_state", lambda: "authorizing")
    monkeypatch.setattr(cli, "_mcp_diag", lambda: (True, "token valid"))
    monkeypatch.setattr(cli, "_cached_mcp_token", lambda: "tok")
    monkeypatch.setattr(cli, "_dlna_default_speaker",
                        lambda tok, url: default_speaker or "")
    monkeypatch.setattr(cli, "_privilege_refusal_reason", lambda: refusal)
    monkeypatch.setattr(cli, "_local_version", lambda: "0.1.6")


def test_the_document_carries_the_whole_contract(cli, monkeypatch, tmp_path):
    _quiet(monkeypatch, cli, tmp_path)
    doc, rc = cli._status_snapshot()

    assert REQUIRED_TOP_KEYS <= set(doc)
    assert doc["schema"] == cli.STATUS_SCHEMA
    assert isinstance(doc["checks"], list) and doc["checks"], "no checks reported"
    for c in doc["checks"]:
        assert set(c) == {"name", "level", "detail"}
        assert c["level"] in ("ok", "warn", "fail")
    assert doc["ok"] is True
    assert rc == 0


def test_a_stopped_home_is_ok_and_not_a_failure(cli, monkeypatch, tmp_path):
    """`hass: not running` is a state. An agent must not read it as breakage."""
    _quiet(monkeypatch, cli, tmp_path, hass_running=False, listening=False)
    doc, rc = cli._status_snapshot()

    hass = next(c for c in doc["checks"] if c["name"] == "hass")
    assert hass["level"] == "warn"
    assert doc["ok"] is True, "a stopped home must not fail the document"
    assert rc == 0


def test_a_stranger_on_the_port_is_a_failure_with_the_pid(cli, monkeypatch, tmp_path):
    _quiet(monkeypatch, cli, tmp_path, listening=True, owner=138200)
    doc, rc = cli._status_snapshot()

    hass = next(c for c in doc["checks"] if c["name"] == "hass")
    assert hass["level"] == "fail"
    assert "138200" in hass["detail"]
    assert doc["hass"]["port_owner"] == 138200
    assert doc["ok"] is False
    assert rc == 1


def test_a_missing_speaker_never_fails_the_document(cli, monkeypatch, tmp_path):
    """DLNA is optional: serving does not depend on a renderer."""
    _quiet(monkeypatch, cli, tmp_path, hass_running=True, listening=True,
           default_speaker=None)
    doc, rc = cli._status_snapshot()

    assert doc["dlna"]["optional"] is True
    assert doc["dlna"]["default_speaker"] is None
    assert all(c["level"] != "fail" for c in doc["checks"])
    assert doc["ok"] is True and rc == 0


def test_a_missing_seed_is_a_failure(cli, monkeypatch, tmp_path):
    _quiet(monkeypatch, cli, tmp_path, seed=False)
    doc, rc = cli._status_snapshot()

    conf = next(c for c in doc["checks"] if c["name"] == "configuration")
    assert conf["level"] == "fail"
    assert doc["ok"] is False and rc == 1


def test_elevation_becomes_a_handover_command_not_advice(cli, monkeypatch, tmp_path):
    """`needs_human` must carry a runnable command, or an agent has to improvise."""
    _quiet(monkeypatch, cli, tmp_path,
           refusal="the service is set to start on demand — this needs an administrator prompt")
    doc, _rc = cli._status_snapshot()

    entry = next(e for e in doc["needs_human"] if e["id"] == "elevation")
    assert "administrator" in entry["why"]
    assert "RunAs" in entry["run"], "the handover must be a command, not a description"
    assert entry["expect"]


def test_unfinished_oauth_asks_for_a_person_not_for_a_reinstall(cli, monkeypatch, tmp_path):
    _quiet(monkeypatch, cli, tmp_path, configured=False)
    (tmp_path / "flow.json").write_text("{}", encoding="utf-8")   # a parked login
    doc, rc = cli._status_snapshot()

    entry = next(e for e in doc["needs_human"] if e["id"] == "xiaomi_oauth")
    assert entry["open"].startswith("http://")
    assert doc["oauth"]["xiaomi_home"] == "authorizing"
    # Waiting on a login is not breakage: reinstalling would lose the flow.
    assert doc["ok"] is True and rc == 0


def test_no_handover_when_nothing_is_pending(cli, monkeypatch, tmp_path):
    _quiet(monkeypatch, cli, tmp_path, hass_running=True, listening=True,
           default_speaker="media_player.xiao_ai_yin_xiang_3294")
    doc, _rc = cli._status_snapshot()

    assert doc["needs_human"] == []


def test_json_mode_prints_one_document_and_no_banner(cli, monkeypatch, tmp_path, capsys):
    """The banner is the first thing a parser would choke on."""
    _quiet(monkeypatch, cli, tmp_path)

    rc = cli.cmd_status(types.SimpleNamespace(json=True))

    out = capsys.readouterr().out
    assert out.lstrip().startswith("{"), f"not a bare document: {out[:60]!r}"
    assert "HomeAnt — Control home" not in out, "the banner leaked into --json"
    assert rc == 0
    assert json.loads(out)["ok"] is True


def test_the_human_path_still_prints_its_lines(cli, monkeypatch, tmp_path, capsys):
    """`--json` must be additive: the sentences people read stay untouched."""
    _quiet(monkeypatch, cli, tmp_path)

    cli.cmd_status(types.SimpleNamespace())      # no `.json` attribute at all

    out = capsys.readouterr().out
    assert "hass:" in out, out
    assert not out.lstrip().startswith("{"), "the human path printed JSON"
