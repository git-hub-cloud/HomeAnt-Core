"""pause / next / replay against the fake renderer.

The three actions the firmware has had all along (``dlna.control`` pause / next
/ replay) and Core did not.  What is pinned down here is only their contract
against the ring, because the ring rules themselves are covered by
``test_dlna_ring_playback``:

  * ``next`` steps exactly one track inside the round and pushes it;
  * ``next`` on the last track ends the round instead of reopening it;
  * ``pause`` reaches the renderer once, keeps the queue and leaves ``resume``
    able to continue (``status == ok``, not ``no_queue``);
  * a second ``pause`` is a no-op (``already_paused``) and does not touch the
    speaker again;
  * ``replay`` rewinds to the round head even after the round finished;
  * every DLNA action has an MCP-visible script whose alias and target service
    match the component's own constants -- a service no script reaches is a
    service an agent cannot call.

No Home Assistant and no network: same harness as the ring test.
"""

from __future__ import annotations

import asyncio
import types

import pytest

from test_dlna import _load_dlna
from test_dlna_ring_playback import (
    _Clock,
    _Hass,
    _make_wav,
    _Speaker,
    _wav_seconds,
)


def _prepare(monkeypatch, tmp_path):
    """Set the component up with a fake renderer that tears its stream down on pause.

    Returns ``(mod, hass, speaker, wavs)``.  ``media_pause`` drops ``playing``
    the way the S12 does (measured 2026-12-04: a pause tears the stream down),
    which is also what makes a second ``pause`` deterministic: the poll loop
    sees ``idle`` and never flips the queue back to ``playing``.
    """
    mod = _load_dlna(monkeypatch)
    globals_ = mod.QueueState.observe.__globals__
    for name, value in {
        "POLL_INTERVAL": 0.05,
        "TAIL_POLL_INTERVAL": 0.02,
        "END_MARGIN": 0.05,
        "_route_source_ip": lambda: "127.0.0.1",
        "async_sign_path": lambda hass, path, ttl, **kw: path,
    }.items():
        monkeypatch.setitem(globals_, name, value)

    clock = _Clock()
    speaker = _Speaker("media_player.ring", clock)
    speaker.pauses = 0
    hass = _Hass(speaker)

    wavs = {}
    for name in ("a1", "a2", "b1", "b2", "b3"):
        path = tmp_path / f"{name}.wav"
        _make_wav(path, 3.0)      # long enough that nothing wraps during a test
        wavs[name] = path

    from urllib.parse import urlparse
    from pathlib import Path

    async def play_media(call):
        url = call.data["media_content_id"]
        token = urlparse(url).path.rsplit("/", 1)[-1]
        path = Path(mod.decode_path(token))
        speaker.play(path.stem, _wav_seconds(path), clock.time())
        return None

    async def media_stop(call):
        speaker.stop()
        return None

    async def media_pause(call):
        speaker.pauses += 1
        speaker.playing = None      # the renderer drops the stream on pause
        return None

    async def noop(call):
        return None

    hass.services.handlers[("media_player", "play_media")] = play_media
    hass.services.handlers[("media_player", "media_stop")] = media_stop
    hass.services.handlers[("media_player", "media_pause")] = media_pause
    hass.services.handlers[("homeassistant", "update_entity")] = noop

    return mod, hass, speaker, wavs


def _call_sequence(mod, hass, speaker, wavs, actions):
    async def run():
        assert await mod.async_setup(hass, {}) is True
        results = []
        for kind, value in actions:
            if kind == "play":
                urls = "|".join(str(wavs[n]) for n in value)
                results.append(await hass.services.async_call(
                    "homeant_dlna", "play",
                    {"path": urls, "speaker": speaker.entity_id},
                ))
                await asyncio.sleep(0.1)
            else:
                results.append(await hass.services.async_call(
                    "homeant_dlna", value, {},
                ))
        poll = hass.tasks[-1] if hass.tasks else None
        if poll is not None:
            poll.cancel()
            with pytest.raises(asyncio.CancelledError):
                await poll
        return results

    return asyncio.run(run())


def test_next_steps_one_track_inside_the_round(monkeypatch, tmp_path):
    mod, hass, speaker, wavs = _prepare(monkeypatch, tmp_path)
    # Two batches: the round opens at b1, then next walks b2 (not a reopen).
    results = _call_sequence(
        mod, hass, speaker, wavs,
        [
            ("play", ["a1", "a2"]),
            ("play", ["b1", "b2", "b3"]),
            ("service", "next"),
        ],
    )
    assert results[-1]["status"] == "ok", results[-1]
    assert speaker.pushes[-1] == "b2", speaker.pushes
    assert results[-1]["message"] == "已跳到下一首。"


def test_next_on_the_last_track_ends_the_round(monkeypatch, tmp_path):
    mod, hass, speaker, wavs = _prepare(monkeypatch, tmp_path)
    # A one-track round: the very first ``next`` would land back on the head, so
    # it must end the round instead of reopening it.
    results = _call_sequence(
        mod, hass, speaker, wavs,
        [
            ("play", ["b1"]),
            ("service", "next"),
        ],
    )
    assert results[-1]["status"] == "round_finished", results[-1]
    assert speaker.stops >= 1, "round end must reach the renderer"


def test_pause_is_idempotent_and_resume_continues(monkeypatch, tmp_path):
    mod, hass, speaker, wavs = _prepare(monkeypatch, tmp_path)
    results = _call_sequence(
        mod, hass, speaker, wavs,
        [
            ("play", ["a1", "a2"]),
            ("service", "pause"),
            ("service", "pause"),
            ("service", "resume"),
        ],
    )
    paused1, paused2, resumed = results[-3], results[-2], results[-1]
    assert paused1["status"] == "ok", paused1
    # Second pause: no-op, and the renderer must not be poked again.
    assert paused2["status"] == "already_paused", paused2
    assert speaker.pauses == 1, "a second pause must not reach the renderer"
    # The queue survived: resume must not answer "no_queue".
    assert resumed["status"] != "no_queue", resumed
    assert resumed["status"] in ("ok", "playing"), resumed


def test_pause_after_the_round_finished_asks_for_a_replay(monkeypatch, tmp_path):
    mod, hass, speaker, wavs = _prepare(monkeypatch, tmp_path)
    results = _call_sequence(
        mod, hass, speaker, wavs,
        [
            ("play", ["b1"]),        # one-track round
            ("service", "next"),     # ends the round, queue kept
            ("service", "pause"),
        ],
    )
    assert results[-1]["status"] == "round_finished", results[-1]
    assert speaker.pauses == 0, "a finished round has nothing to pause"


def test_next_from_a_paused_queue_starts_the_next_track(monkeypatch, tmp_path):
    mod, hass, speaker, wavs = _prepare(monkeypatch, tmp_path)
    results = _call_sequence(
        mod, hass, speaker, wavs,
        [
            ("play", ["a1", "a2"]),
            ("service", "pause"),
            ("service", "next"),
        ],
    )
    assert results[-1]["status"] == "ok", results[-1]
    assert speaker.pushes[-1] == "a2", speaker.pushes


def test_replay_rewinds_to_the_round_head(monkeypatch, tmp_path):
    mod, hass, speaker, wavs = _prepare(monkeypatch, tmp_path)
    results = _call_sequence(
        mod, hass, speaker, wavs,
        [
            ("play", ["a1", "a2"]),
            ("play", ["b1", "b2"]),
            ("service", "next"),
            ("service", "replay"),
        ],
    )
    assert results[-1]["status"] == "ok", results[-1]
    assert speaker.pushes[-1] == "b1", speaker.pushes


def test_pause_on_an_idle_renderer_reports_already_paused(monkeypatch, tmp_path):
    """HA drops PAUSE from the feature set the moment the renderer is idle.

    Asking a quiet speaker to pause must read as "already paused", not as an
    error: the queue and the position are already saved, which is all pause
    promises.
    """
    import contextlib

    mod, hass, speaker, wavs = _prepare(monkeypatch, tmp_path)

    async def raising(call):
        raise mod.ServiceNotSupported("PAUSE is not advertised while idle")

    async def run():
        assert await mod.async_setup(hass, {}) is True
        urls = "|".join(str(wavs[n]) for n in ("a1", "a2"))
        await hass.services.async_call(
            "homeant_dlna", "play", {"path": urls, "speaker": speaker.entity_id})
        await asyncio.sleep(0.1)
        speaker.playing = None       # the renderer went quiet by itself
        hass.services.handlers[("media_player", "media_pause")] = raising
        paused = await hass.services.async_call("homeant_dlna", "pause", {})
        resumed = await hass.services.async_call("homeant_dlna", "resume", {})
        for task in hass.tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        return paused, resumed

    paused, resumed = asyncio.run(run())
    assert paused["status"] == "already_paused", paused
    assert resumed["status"] != "no_queue", resumed


def test_pause_failure_keeps_the_track_live(monkeypatch, tmp_path):
    """If the renderer really refuses, the queue must not pretend to be paused."""
    import contextlib

    mod, hass, speaker, wavs = _prepare(monkeypatch, tmp_path)

    async def raising(call):
        raise mod.ServiceNotSupported("renderer rejects PAUSE")

    async def run():
        assert await mod.async_setup(hass, {}) is True
        urls = "|".join(str(wavs[n]) for n in ("a1", "a2"))
        await hass.services.async_call(
            "homeant_dlna", "play", {"path": urls, "speaker": speaker.entity_id})
        await asyncio.sleep(0.1)
        hass.services.handlers[("media_player", "media_pause")] = raising
        paused = await hass.services.async_call("homeant_dlna", "pause", {})
        resumed = await hass.services.async_call("homeant_dlna", "resume", {})
        for task in hass.tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        return paused, resumed

    paused, resumed = asyncio.run(run())
    assert paused["status"] == "error", paused
    # Bookkeeping rolled back: the queue still believes this track is live.
    assert resumed["status"] == "playing", resumed


def test_every_dlna_action_has_an_mcp_script(monkeypatch, tmp_path):
    """Each service must be reachable through a script, or an agent cannot call it.

    The alias is the cross-environment contract: HA turns an exposed script into
    an MCP tool named after it, so a missing script silently removes the action
    from the agent's tool list while the service still works in dev tools.
    """
    import yaml
    from gate_paths import REPO_ROOT

    mod = _load_dlna(monkeypatch)
    scripts = yaml.safe_load(
        (REPO_ROOT / "config" / "scripts.yaml").read_text(encoding="utf-8")
    )
    expected = {
        "play": mod.PLAY_SCRIPT_ALIAS,
        "resume": mod.RESUME_SCRIPT_ALIAS,
        "pause": mod.PAUSE_SCRIPT_ALIAS,
        "next": mod.NEXT_SCRIPT_ALIAS,
        "replay": mod.REPLAY_SCRIPT_ALIAS,
        "stop": mod.STOP_SCRIPT_ALIAS,
        "clear": mod.CLEAR_SCRIPT_ALIAS,
    }
    by_alias = {body.get("alias"): (key, body) for key, body in scripts.items()
                if isinstance(body, dict)}
    for service, alias in expected.items():
        assert alias in by_alias, f"no script exposes {service} as {alias}"
        _key, body = by_alias[alias]
        calls = [step.get("service") for step in body.get("sequence", [])
                 if isinstance(step, dict)]
        assert f"homeant_dlna.{service}" in calls, (alias, calls)
    # select has no service of its own: it writes the input_text directly.
    assert mod.SELECT_SCRIPT_ALIAS in by_alias

    # Every alias must also be in the expose list, or MCP still cannot see it.
    # Constants are listed explicitly: the alias strings are not uniform
    # ("HomeAntDLNA…" vs the older "HomeAntDLNClear"), so deriving one from the
    # other would test the spelling rather than the wiring.
    src = (REPO_ROOT / "config" / "custom_components" / "homeant_dlna"
           / "__init__.py").read_text(encoding="utf-8")
    expose = src.split("def _expose_scripts", 1)[1].split(
        "async_expose_entity(hass", 1)[0]
    for const in (
        "PLAY_SCRIPT_ALIAS", "SELECT_SCRIPT_ALIAS", "RESUME_SCRIPT_ALIAS",
        "PAUSE_SCRIPT_ALIAS", "NEXT_SCRIPT_ALIAS", "REPLAY_SCRIPT_ALIAS",
        "STOP_SCRIPT_ALIAS", "CLEAR_SCRIPT_ALIAS",
    ):
        assert const in expose, f"{const} is not exposed to the assistant"


# ── resume seek-back (firmware parity, dlna_player.c:1301-1330) ────────────

class _ResumeSpeaker(_Speaker):
    """A renderer whose Play can leave the stream frozen at the seek position.

    ``freeze_on_seek`` reproduces the 2026-12-11 failure: Seek is answered and
    RelTime never moves again.  Without it, a seek just repositions the clock,
    which is what a healthy renderer does.
    """

    def __init__(self, entity_id, clock) -> None:
        super().__init__(entity_id, clock)
        self.seeks: list[float] = []
        self.freeze_on_seek = False
        self.frozen: float | None = None

    def play(self, url, duration, now) -> None:
        super().play(url, duration, now)
        self.frozen = None

    def seek(self, target: float, now: float) -> None:
        self.seeks.append(target)
        if self.playing is None:
            return
        url, _start, duration = self.playing
        self.playing = (url, now - target, duration)
        if self.freeze_on_seek:
            self.frozen = target

    def snapshot(self):
        state = super().snapshot()
        if self.frozen is not None:
            state.attributes["media_position"] = self.frozen
        return state


def _prepare_resume(monkeypatch, tmp_path, freeze_on_seek: bool):
    """Set up a queue that was stopped externally at ~2.4 s of a 3 s track."""
    mod = _load_dlna(monkeypatch)
    globals_ = mod.QueueState.observe.__globals__
    for name, value in {
        "POLL_INTERVAL": 0.05,
        "TAIL_POLL_INTERVAL": 0.02,
        "END_MARGIN": 0.05,
        "RESUME_SEEK_MIN": 2.0,
        "RESUME_SEEKABLE_TIMEOUT": 1.5,
        "RESUME_ADVANCE_WATCH": 1.5,
        "RESUME_ADVANCE_MIN": 0.2,
        "_route_source_ip": lambda: "127.0.0.1",
        "async_sign_path": lambda hass, path, ttl, **kw: path,
    }.items():
        monkeypatch.setitem(globals_, name, value)

    clock = _Clock()
    speaker = _ResumeSpeaker("media_player.ring", clock)
    speaker.freeze_on_seek = freeze_on_seek
    hass = _Hass(speaker)

    path = tmp_path / "a1.wav"
    _make_wav(path, 3.0)

    from pathlib import Path
    from urllib.parse import urlparse

    async def play_media(call):
        token = urlparse(call.data["media_content_id"]).path.rsplit("/", 1)[-1]
        target = Path(mod.decode_path(token))
        speaker.play(target.stem, _wav_seconds(target), clock.time())

    async def media_seek(call):
        speaker.seek(float(call.data["seek_position"]), clock.time())

    async def noop(call):
        return None

    hass.services.handlers[("media_player", "play_media")] = play_media
    hass.services.handlers[("media_player", "media_seek")] = media_seek
    hass.services.handlers[("media_player", "media_stop")] = noop
    hass.services.handlers[("homeassistant", "update_entity")] = noop

    return mod, hass, speaker, path


def test_resume_rebuilds_the_session_then_seeks_back(monkeypatch, tmp_path):
    """Resume must not just Play: it rebuilds the URI and seeks once seekable."""
    import contextlib

    mod, hass, speaker, path = _prepare_resume(monkeypatch, tmp_path, False)

    async def run():
        assert await mod.async_setup(hass, {}) is True
        await hass.services.async_call(
            "homeant_dlna", "play",
            {"path": str(path), "speaker": speaker.entity_id})
        await asyncio.sleep(2.4)          # ~2.4 s into a 3 s track
        speaker.stop()                    # the S12 went quiet by itself
        await asyncio.sleep(0.2)
        pushes_before = len(speaker.pushes)
        resumed = await hass.services.async_call("homeant_dlna", "resume", {})
        for task in hass.tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        return pushes_before, resumed

    pushes_before, resumed = asyncio.run(run())
    assert resumed["status"] == "ok", resumed
    assert "续播" in resumed["message"], resumed
    # Session rebuilt from the same URI before the seek (firmware: soap_set_uri).
    assert len(speaker.pushes) == pushes_before + 1, speaker.pushes
    assert speaker.pushes[-1] == "a1", speaker.pushes
    assert len(speaker.seeks) == 1, speaker.seeks
    assert speaker.seeks[0] >= 2.0, speaker.seeks


def test_resume_falls_back_to_head_when_reltime_stays_frozen(monkeypatch, tmp_path):
    """A seek the renderer accepts without moving RelTime must not silence it."""
    import contextlib

    mod, hass, speaker, path = _prepare_resume(monkeypatch, tmp_path, True)

    async def run():
        assert await mod.async_setup(hass, {}) is True
        await hass.services.async_call(
            "homeant_dlna", "play",
            {"path": str(path), "speaker": speaker.entity_id})
        await asyncio.sleep(2.4)
        speaker.stop()
        await asyncio.sleep(0.2)
        resumed = await hass.services.async_call("homeant_dlna", "resume", {})
        for task in hass.tasks:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        return resumed

    resumed = asyncio.run(run())
    assert resumed["status"] == "ok", resumed
    assert "开头" in resumed["message"], resumed
    # The fallback is a fresh push from the head, which clears the freeze.
    assert speaker.pushes[-1] == "a1", speaker.pushes
    assert speaker.frozen is None, "fallback push must restart the stream"


# ── shutdown hook ──────────────────────────────────────────────────────────

def test_shutdown_stops_the_speaker(monkeypatch, tmp_path):
    """A DLNA push outlives its controller, so Core must stop it on the way out.

    Measured 2026-12-11: with the whole Core down the S12 was still PLAYING and
    looping the same URL, because the renderer fetches the stream itself and
    never reports STOPPED for a single URI.
    """
    mod, hass, speaker, wavs = _prepare(monkeypatch, tmp_path)
    listeners: dict[str, object] = {}
    hass.bus = types.SimpleNamespace(
        async_listen_once=lambda event, handler: listeners.setdefault(event, handler)
    )

    async def run():
        assert await mod.async_setup(hass, {}) is True
        urls = "|".join(str(wavs[n]) for n in ("a1", "a2"))
        await hass.services.async_call(
            "homeant_dlna", "play",
            {"path": urls, "speaker": speaker.entity_id})
        await asyncio.sleep(0.3)          # let the poll learn the duration
        assert speaker.playing is not None
        handler = listeners[mod.EVENT_HOMEASSISTANT_STOP]
        await handler(None)
        return speaker.playing

    playing = asyncio.run(run())
    assert playing is None, "shutdown must send Stop to the renderer"
    assert speaker.stops >= 1, speaker.stops
