"""Ring playback end to end: real 0.6 s WAVs, the real poll loop, a fake speaker.

What this pins down is the one behaviour the unit cases can only model: a
second push must not drop the first one, and a round is a full lap of the ring
from the newest batch head, so 2 + 3 plays

    B1  B2  B3  A1  A2   then stop

Everything below the speaker is the component's own code — ``play`` twice, the
``media_player.play_media`` pushes, ``_poll_loop``, ``secs_left``, wrap
detection and the end-of-round stop.  Only the HA shell (states, services,
tasks) and the renderer are fake, and the renderer reports a position from the
wall clock against a real audio file's real duration, so the state machine is
fed the same sparse readings a Xiaomi renderer gives it.

No Home Assistant is started and no network is touched: the signed URL a local
path turns into is answered by the fake renderer, which decodes the same token
the component encoded.
"""

from __future__ import annotations

import asyncio
import types
import wave
from pathlib import Path
from urllib.parse import urlparse

from test_dlna import _load_dlna


def _make_wav(path: Path, seconds: float) -> None:
    """A silent mono WAV of a known length (8 kHz keeps the files tiny)."""
    rate = 8000
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"\x00\x00" * int(rate * seconds))


def _wav_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as handle:
        return handle.getnframes() / float(handle.getframerate())


class _State:
    def __init__(self, state: str, attributes: dict) -> None:
        self.state = state
        self.attributes = attributes


class _States:
    def __init__(self, speaker) -> None:
        self._speaker = speaker

    def get(self, entity_id: str):
        if entity_id != self._speaker.entity_id:
            return None
        return self._speaker.snapshot()


class _Services:
    def __init__(self) -> None:
        self.handlers: dict[tuple[str, str], object] = {}

    def async_register(self, domain, name, handler, supports_response=False):
        self.handlers[(domain, name)] = handler

    async def async_call(self, domain, service, data, blocking=True,
                         return_response=False):
        handler = self.handlers.get((domain, service))
        if handler is None:          # homeassistant.update_entity and friends
            return None
        call = types.SimpleNamespace(data=dict(data))
        if supports_response(handler):
            return await handler(call)
        return await handler(call)


def supports_response(handler) -> bool:
    return handler.__name__ in {"play", "resume", "stop", "clear"}


class _Speaker:
    """A renderer that plays one URL at a time, positioned by the wall clock."""

    def __init__(self, entity_id: str, clock) -> None:
        self.entity_id = entity_id
        self._clock = clock
        self.playing: tuple[str, float, float] | None = None   # url, start, dur
        self.pushes: list[str] = []
        self.stops = 0

    def play(self, url: str, duration: float, now: float) -> None:
        self.pushes.append(url)
        self.playing = (url, now, duration)

    def stop(self) -> None:
        self.stops += 1
        self.playing = None

    def snapshot(self):
        if self.playing is None:
            return _State("idle", {
                "media_duration": None, "media_position": None,
                "media_position_updated_at": None,
            })
        _url, start, duration = self.playing
        now = self._clock.time()
        # The renderer loops a finished track instead of reporting idle -- the
        # exact behaviour the queue's wraparound rules exist for.
        position = (now - start) % duration
        return _State("playing", {
            "media_duration": duration,
            "media_position": position,
            "media_position_updated_at": self._clock.datetime(now),
        })


class _Clock:
    def time(self) -> float:
        import time
        return time.time()

    def datetime(self, epoch: float):
        from datetime import datetime, timezone
        return datetime.fromtimestamp(epoch, timezone.utc)


class _Hass:
    def __init__(self, speaker) -> None:
        self.speaker = speaker
        self.states = _States(speaker)
        self.services = _Services()
        self.http = types.SimpleNamespace(register_view=lambda view: None)
        self.config = types.SimpleNamespace(
            api=types.SimpleNamespace(local_ip="127.0.0.1", port=8123)
        )
        self.bus = types.SimpleNamespace(async_listen_once=lambda *a: None)
        self.data: dict = {}
        self.tasks: list[asyncio.Task] = []

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    def async_create_task(self, coro):
        task = asyncio.get_running_loop().create_task(coro)
        self.tasks.append(task)
        return task


async def _run_ring(monkeypatch, tmp_path: Path):
    mod = _load_dlna(monkeypatch)

    # ``_load_dlna`` returns a *copy* of the exec namespace, so module globals
    # have to be patched through the dict the functions actually read.
    globals_ = mod.QueueState.observe.__globals__
    for name, value in {
        # Keep the run short: the loop's cadence is a constant, the audio is not.
        "POLL_INTERVAL": 0.05,
        "TAIL_POLL_INTERVAL": 0.02,
        # The end-of-track window is a fraction of a real song; at 0.6 s of
        # audio it would swallow the whole track and hide the ordering.
        "END_MARGIN": 0.05,
        # The speaker is "this machine"; the signed path just carries the file.
        "_route_source_ip": lambda: "127.0.0.1",
        "async_sign_path": lambda hass, path, ttl, **kw: path,
    }.items():
        monkeypatch.setitem(globals_, name, value)

    clock = _Clock()
    speaker = _Speaker("media_player.ring", clock)
    hass = _Hass(speaker)

    wavs = {}
    for name in ("a1", "a2", "b1", "b2", "b3"):
        path = tmp_path / f"{name}.wav"
        _make_wav(path, 0.6)
        wavs[name] = path

    async def play_media(call):
        data = call.data
        url = data["media_content_id"]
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

    # Batch A: two tracks.  Batch B: three more, pushed while A1 plays.
    first = await hass.services.async_call(
        "homeant_dlna", "play",
        {"path": f"{wavs['a1']}|{wavs['a2']}", "speaker": speaker.entity_id},
    )
    assert first["status"] == "ok", first
    await asyncio.sleep(0.15)          # A1 is under way
    second = await hass.services.async_call(
        "homeant_dlna", "play",
        {"path": f"{wavs['b1']}|{wavs['b2']}|{wavs['b3']}",
         "speaker": speaker.entity_id},
    )
    assert second["status"] == "ok", second
    assert "队列共 5 首" in second["message"], second["message"]

    poll = hass.tasks[-1]
    await asyncio.wait_for(poll, timeout=40)

    return hass, speaker, first, second


def test_ring_plays_the_new_batch_then_laps_back_and_stops(monkeypatch, tmp_path):
    hass, speaker, _first, _second = asyncio.run(_run_ring(monkeypatch, tmp_path))
    # a1 is the first push, made before batch B arrived.  From the moment B is
    # pushed the round is one lap of the ring: B1 B2 B3, wrap, A1 A2, stop.
    assert speaker.pushes == ["a1", "b1", "b2", "b3", "a1", "a2"]


def test_ring_keeps_the_queue_for_a_replay_after_the_round(monkeypatch, tmp_path):
    hass, speaker, _first, _second = asyncio.run(_run_ring(monkeypatch, tmp_path))

    async def replay():
        return await hass.services.async_call("homeant_dlna", "resume", {})

    result = asyncio.run(replay())
    assert result["status"] == "ok", result
    assert "本批第一首" in result["message"], result["message"]
    # the kept queue rewound to the batch head, not to the very first track
    assert speaker.pushes[-1] == "b1"


def test_ring_clear_drops_the_queue_so_resume_reports_no_queue(monkeypatch, tmp_path):
    hass, speaker, _first, _second = asyncio.run(_run_ring(monkeypatch, tmp_path))

    async def clear_then_resume():
        cleared = await hass.services.async_call("homeant_dlna", "clear", {})
        resumed = await hass.services.async_call("homeant_dlna", "resume", {})
        return cleared, resumed

    cleared, resumed = asyncio.run(clear_then_resume())
    assert cleared["status"] == "ok"
    assert resumed["status"] == "no_queue"


def test_ring_stop_keeps_the_queue_so_resume_can_continue(monkeypatch, tmp_path):
    """``stop`` is the firmware's stop: the speaker is stopped, the ring stays.

    The distinction is the whole point of splitting the old ``cancel`` in two —
    a stop that silently dropped the queue was indistinguishable from clear.
    """
    hass, speaker, _first, _second = asyncio.run(_run_ring(monkeypatch, tmp_path))
    stops_before = speaker.stops

    async def stop_then_resume():
        stopped = await hass.services.async_call("homeant_dlna", "stop", {})
        resumed = await hass.services.async_call("homeant_dlna", "resume", {})
        return stopped, resumed

    stopped, resumed = asyncio.run(stop_then_resume())
    assert stopped["status"] == "ok", stopped
    assert "队列保留" in stopped["message"], stopped["message"]
    assert speaker.stops == stops_before + 1, "stop did not reach the renderer"
    # the queue survived: resume continues instead of reporting no_queue
    assert resumed["status"] in ("ok", "playing"), resumed
