"""Pre-push gate end to end: a dead entry must never reach the renderer.

The gate is deliberately dumb: it asks ``_probe`` about the entry the cursor is
on, and if the answer is "dead" it walks past it exactly as if that track had
just ended.  Nothing is remembered, nothing is persisted, and the round still
covers ``start .. start-1`` — which is what these cases pin down.

The probe itself is faked here (no network), and the same fake renderer and fake
HA shell as the ring playback test are reused, so what is exercised is the real
``play`` / ``_append_and_play`` / ``_push_alive`` code path.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from urllib.parse import urlparse

from test_dlna import _load_dlna
from test_dlna_ring_playback import (
    _Hass,
    _Clock,
    _Speaker,
    _make_wav,
    _wav_seconds,
)


async def _setup(monkeypatch, tmp_path: Path, dead: set[str]):
    """Boot the component with three WAVs and a probe that rejects ``dead``."""
    mod = _load_dlna(monkeypatch)
    globals_ = mod.QueueState.observe.__globals__
    for name, value in {
        "_route_source_ip": lambda: "127.0.0.1",
        "async_sign_path": lambda hass, path, ttl, **kw: path,
    }.items():
        monkeypatch.setitem(globals_, name, value)

    async def fake_probe(hass, url):
        return Path(url).stem in dead

    monkeypatch.setitem(globals_, "_probe", fake_probe)

    clock = _Clock()
    speaker = _Speaker("media_player.gate", clock)
    hass = _Hass(speaker)

    paths = {}
    for name in ("a", "b", "c"):
        path = tmp_path / f"{name}.wav"
        _make_wav(path, 0.6)
        paths[name] = path

    async def play_media(call):
        url = call.data["media_content_id"]
        token = urlparse(url).path.rsplit("/", 1)[-1]
        path = Path(mod.decode_path(token))
        speaker.play(path.stem, _wav_seconds(path), clock.time())
        return None

    async def media_stop(call):
        speaker.stop()
        return None

    async def noop(call):
        return None

    hass.services.handlers[("media_player", "play_media")] = play_media
    hass.services.handlers[("media_player", "media_stop")] = media_stop
    hass.services.handlers[("homeassistant", "update_entity")] = noop
    assert await mod.async_setup(hass, {}) is True
    return mod, hass, speaker, paths


def test_dead_entry_is_skipped_before_the_push(monkeypatch, tmp_path):
    """b is dead: the round becomes a -> c -> a's lap, and b never gets pushed."""

    async def run():
        _mod, hass, speaker, p = await _setup(monkeypatch, tmp_path, {"b"})
        result = await hass.services.async_call(
            "homeant_dlna", "play",
            {"path": f"{p['a']}|{p['b']}|{p['c']}",
             "speaker": speaker.entity_id},
        )
        return result, speaker

    result, speaker = asyncio.run(run())
    assert result["status"] == "ok", result
    # b was rejected by the gate, so the first push is a and b is absent
    assert speaker.pushes == ["a"]


def test_head_entry_dead_starts_on_the_next_one(monkeypatch, tmp_path):
    """A dead first track must not cost FAIL_GRACE: start on the second one."""

    async def run():
        _mod, hass, speaker, p = await _setup(monkeypatch, tmp_path, {"a"})
        result = await hass.services.async_call(
            "homeant_dlna", "play",
            {"path": f"{p['a']}|{p['b']}",
             "speaker": speaker.entity_id},
        )
        return result, speaker

    result, speaker = asyncio.run(run())
    assert result["status"] == "ok", result
    assert speaker.pushes == ["b"]


def test_whole_round_dead_reports_an_error_and_pushes_nothing(monkeypatch, tmp_path):
    async def run():
        _mod, hass, speaker, p = await _setup(monkeypatch, tmp_path, {"a", "b", "c"})
        result = await hass.services.async_call(
            "homeant_dlna", "play",
            {"path": f"{p['a']}|{p['b']}|{p['c']}",
             "speaker": speaker.entity_id},
        )
        return result, speaker

    result, speaker = asyncio.run(run())
    assert result["status"] == "error", result
    assert "预检全部被拒" in result["message"], result["message"]
    assert speaker.pushes == []
