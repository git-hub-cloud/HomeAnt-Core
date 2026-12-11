"""HomeAnt DLNA speaker bridge.

Gives an MCP client a single tool — "play audio on the default speaker" — that
accepts an http(s) URL or a local absolute path (file or directory), with no
file copying and no per-user configuration.

How the file reaches the speaker: we register our own view under
``/api/homeant_dlna/``.  The path is carried as one base64url segment (drive
letters / spaces / CJK all survive byte-for-byte), and the view is gated by
HA's own signed-URL mechanism: ``async_sign_path`` issues a long-lived JWT over
the encoded path, and ``HomeAssistantView.requires_auth`` makes HA reject
anything
without a valid signature.  The signature is the only credential — exactly like
``/media/`` — so the speaker, which cannot send an Authorization header, can
still fetch the file.

Two gates protect the file read:
  1. signature (no authSig -> 401, one changed byte -> 401);
  2. audio-extension allowlist (a signed path to win.ini is still refused).

The "which files" decision (directory traversal, sequential/random ordering,
multi-source splitting) lives here, not in the agent and not in the speaker:
an MCP tool's schema is static script fields (helpers/llm.py::ActionTool), so
the agent only ever passes one path string, and AVTransport only ever receives
one URI at a time.  That one string may carry a whole playlist ('|' or newline
separated); the queue holds the list, the speaker sees track 1 first.

Configuration (configuration.yaml) — optional:
    homeant_dlna:
      default_dirs:            # used only when the caller gives no path
        - /home/user/Music
      speaker: media_player.x  # explicit; else input_select/input_text pair
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from ipaddress import ip_address
import logging
import mimetypes
from pathlib import Path
import random
import re
import socket
import time
from typing import Any
from urllib.parse import urlparse

from aiohttp import web
import voluptuous as vol

from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.const import EVENT_HOMEASSISTANT_START, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceNotFound, ServiceNotSupported
from homeassistant.helpers import entity_registry as er

_LOGGER = logging.getLogger(__name__)

DOMAIN = "homeant_dlna"

# Audio only.  A signed path to win.ini must still be refused, and a DLNA audio
# renderer gains nothing from serving video or an executable .svg.  Stricter
# than HA's MEDIA_MIME_TYPES (audio/video/image) on purpose.
AUDIO_EXTS: frozenset[str] = frozenset(
    {
        ".mp3", ".m4a", ".m4b", ".aac", ".flac", ".wav", ".wma", ".ogg",
        ".oga", ".opus", ".aiff", ".aif", ".alac", ".mp2", ".mpga", ".ape",
    }
)

# Signed URL lifetime.  HA's async_sign_path has NO "never expires" mode: its
# expiration argument is a required timedelta and it unconditionally writes an
# "exp" claim (components/http/auth.py:51-93).  So this is a ten-year expiry,
# not a waiver -- and it only ever bounds a *local file* URL (http(s) sources
# are passed through unsigned).
#
# The real ceiling is not this value: the signing secret is a per-process
# secrets.token_hex() held in hass.data, so every HA restart invalidates all
# previously issued URLs regardless of "exp".  Ten years therefore buys exactly
# one thing: a URL signed before a long uptime does not expire mid-queue.
SIGN_TTL = timedelta(days=3650)

# Script aliases — stable across machines; alias -> entity_id slug is fixed by
# scripts.yaml, same mechanism homeant_voice uses to expose its scripts.
#
# Names follow the firmware's dlna.control action set one-for-one:
#   play / resume / stop / clear / pause / next / replay.  "stop" keeps the ring
#   so it can be resumed; "clear" is the only action that wipes it.  Naming the
#   wipe action "stop" (as an earlier version did) hides that difference from
#   every caller.  All seven have an MCP-visible script (see scripts.yaml and
#   _expose_scripts) -- a service no script reaches is a service an agent
#   cannot call.
PLAY_SCRIPT_ALIAS = "HomeAntDLNAPlay"
SELECT_SCRIPT_ALIAS = "HomeAntDLNASelect"
RESUME_SCRIPT_ALIAS = "HomeAntDLNAResume"
STOP_SCRIPT_ALIAS = "HomeAntDLNAStop"
CLEAR_SCRIPT_ALIAS = "HomeAntDLNClear"
PAUSE_SCRIPT_ALIAS = "HomeAntDLNAPause"
NEXT_SCRIPT_ALIAS = "HomeAntDLNANext"
REPLAY_SCRIPT_ALIAS = "HomeAntDLNAReplay"
ASSISTANT = "conversation"

# ── sequential playback (D27) ──────────────────────────────────────────────
# The Xiaomi renderer never emits STOPPED for a local-HTTP single track and
# just loops it, so "which track ended" is decided here from polled position,
# not from a device event.  All of this lives in memory (hass.data); a restart
# drops the queue and stops.  Nothing here expires on a wall clock: a URL's
# usability is decided by what the renderer reports, the same way the firmware
# does it (no per-entry TTL).
#
# Capacity follows the firmware ring (dlna_point.h:22-23): 32 entries, and at
# most 16 URLs per call.  A call never replaces the queue -- it appends.
QUEUE_MAX = 32
BATCH_MAX = 16
POLL_INTERVAL = 2.0            # seconds between AVTransport position polls
TAIL_WATCH = 3.0               # remaining time that switches to the tail poll
TAIL_POLL_INTERVAL = 0.5       # faster poll right before the track ends
END_MARGIN = 0.5               # remaining time below this => track is over
FAIL_GRACE = 6.0               # duration still 0 after this => bad URL, skip
WRAP_DROP = 5.0                # position fell by > this => track wrapped
RESUME_SEEK_MIN = 2.0          # don't seek below this; replay from head instead
# Resume seek-back.  Firmware parity (dlna_player.c:1301-1330): the S12's Play
# over a session it has torn down only flips the state back to PLAYING and
# leaves RelTime frozen (measured 2026-12-04: two Plays, rel stuck at 00:00:05
# for 9 s).  Resume therefore rebuilds the session from the same URI and seeks
# back once the renderer reports a parsed duration -- a Seek sent before that
# is answered 200 and does nothing (measured 2026-12-04).
RESUME_SEEKABLE_TIMEOUT = 8.0  # renderer must report a real duration by then
RESUME_ADVANCE_WATCH = 4.0     # after the seek, how long to watch RelTime
RESUME_ADVANCE_MIN = 1.5       # forward seconds that prove the seek landed
# Pre-push probe.  Firmware parity (dlna_player.c:239-256): a dead URL is not
# rejected by the renderer -- it answers 200 to SetAVTransportURI and then never
# pulls a byte, so the only signal is "duration stayed 0", i.e. FAIL_GRACE of
# silence with the previous track looping.  One HEAD before the push turns that
# into ~40 ms.  The probe is a GATE ONLY: it decides whether to push, never
# marks an entry dead and never persists anything (Core keeps no failed flags).
PROBE_TIMEOUT = 3.0
# ⛔ No "stalled position" heuristic: the renderer reports position sparsely
# (measured 0->1 then unchanged for ~6s), so a stall counter would end tracks
# early.  Track end is decided only by a real wrap (position drops) or by a
# bad URL (duration stayed 0 past FAIL_GRACE).
#
# Silence needle.  Firmware parity (dlna_player.c:645-676): when the last URI
# never played, Stop alone does NOT silence the Xiaomi renderer -- it keeps
# retrying the dead URL, stays PLAYING and keeps its indicator lit.  Pushing a
# real, playable silent file first and stopping afterwards does break it out:
# SetAVTransportURI(needle) -> 1.5 s -> Stop -> 0.3 s -> Stop.
MUTE_PATH = "/api/homeant_dlna/mute.wav"
MUTE_SECONDS = 1.0             # long enough for the renderer to accept it
MUTE_RATE = 8000               # 8 kHz mono 16-bit: ~16 kB, silence either way
MUTE_SETTLE = 1.5              # firmware measured this as enough to land
MUTE_RETRY = 0.3               # second Stop: insurance against a long transition

# Player states that mean "not currently rendering" (case-insensitive).
IDLE_STATES: frozenset[str] = frozenset(
    {"idle", "off", "paused", "unavailable", "unknown", "none", ""}
)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Optional("default_dirs", default=list): [str],
                vol.Optional("speaker", default=""): str,
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


# ── pure helpers (no HA object needed; unit-testable in isolation) ─────────

def encode_path(path: str) -> str:
    """base64url of the UTF-8 path, without padding — one safe URL segment."""
    return base64.urlsafe_b64encode(path.encode("utf-8")).decode("ascii").rstrip("=")


def decode_path(token: str) -> str | None:
    """Inverse of encode_path; None on anything malformed.

    Re-encode-and-compare rejects non-canonical tokens (stray '=', chars
    outside the base64url alphabet) so one path has exactly one token.
    """
    if not token or re.fullmatch(r"[A-Za-z0-9_-]+", token) is None:
        return None
    try:
        padded = token + "=" * (-len(token) % 4)
        path = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    return path if encode_path(path) == token else None


def is_audio(path: str) -> bool:
    """True when the path has an audio extension we are willing to serve."""
    return Path(path).suffix.lower() in AUDIO_EXTS


def is_loopback_url(url: str) -> bool:
    """True for http(s) URLs pointing back at this machine.

    A DLNA renderer fetches the URL itself, so 127.0.0.1/localhost would
    resolve to *the speaker*, not HomeAnt.  Refuse at the tool edge.
    """
    host = (urlparse(url).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1", "[::1]"} or host.startswith("127.")


def looks_like_media_url(url: str) -> bool:
    """True when the *path* of a URL ends in an audio extension.

    Used for redirect targets only: ``302 -> music.163.com/404`` is not media,
    so that track will never play however many times it is pushed.
    """
    return Path(urlparse(url).path).suffix.lower() in AUDIO_EXTS


@lru_cache(maxsize=1)
def mute_wav_bytes() -> bytes:
    """The silence needle: one second of 8 kHz mono 16-bit PCM, in memory.

    Never written to disk.  A file would only buy Range handling from
    ``web.FileResponse``, and :class:`DlnaMuteView` answers a single range
    itself -- so there is nothing to create, nothing to clean up, and nothing
    that can go missing on a fresh install.
    """
    import io
    import wave

    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(MUTE_RATE)
        out.writeframes(b"\x00\x00" * int(MUTE_RATE * MUTE_SECONDS))
    return buf.getvalue()


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """One HTTP byte range -> (start, end), or None meaning "answer 200".

    DLNA renderers open audio with ``Range: bytes=0-`` and some reject a plain
    200, which is the only reason a memory-served file needs this at all.
    Only the single-range form is honoured: bytes=start-end, bytes=start- and
    bytes=-suffix.  Anything else (multi-range, unparsable, out of bounds) falls
    back to the whole body, which every renderer still understands.
    """
    if not header:
        return None
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if match is None:
        return None
    first, last = match.group(1), match.group(2)
    if not first and not last:
        return None
    if not first:                      # bytes=-N : the last N bytes
        length = int(last)
        if length <= 0:
            return None
        start, end = max(0, size - length), size - 1
    else:
        start = int(first)
        end = int(last) if last else size - 1
    if start >= size or start > end:
        return None
    return start, min(end, size - 1)


def wav_headers(size: int, span: tuple[int, int] | None = None) -> dict[str, str]:
    """Response headers for a WAV body, adding Content-Range for a partial one."""
    headers = {"Content-Type": "audio/wav", "Accept-Ranges": "bytes"}
    if span is not None:
        headers["Content-Range"] = f"bytes {span[0]}-{span[1]}/{size}"
    return headers


def needs_mute(queue: "QueueState | None") -> bool:
    """True when a plain Stop cannot be trusted to silence this renderer.

    ``live_dur`` is the largest duration ever seen for the entry currently on
    the speaker.  Zero means the renderer accepted a URI and never played a
    byte of it -- a dead link, or one that died after the push -- which is
    exactly the state where the Xiaomi renderer answers Stop but keeps
    retrying, staying PLAYING with its indicator lit.  A track that did play
    (live_dur > 0) stops with a bare Stop; no point paying 1.8 s for the needle.
    """
    return queue is not None and queue.live_dur <= 0


def probe_verdict(status: int, location: str | None) -> bool | None:
    """Classify one HEAD reply: True = dead, False = pushable, None = unknown.

    Same rule as the firmware (dlna_player.c:247-252): the target has to BE
    media.  2xx -> pushable; 3xx -> pushable only when the target looks like
    media (do not follow it, the renderer will); 4xx -> dead; 5xx and no answer
    -> unknown, so the caller pushes and lets the renderer decide.
    """
    if 200 <= status < 300:
        return False
    if 300 <= status < 400:
        return not (location and looks_like_media_url(location))
    if 400 <= status < 500:
        return True
    return None


async def _probe(hass: HomeAssistant, url: str) -> bool | None:
    """HEAD one source right before pushing it: True = dead, None = push anyway.

    Only http(s) sources are probed.  A local path is served by HA itself under
    a signature we just minted, so it is always 2xx and probing it would cost a
    round trip for nothing.  Every failure mode (no HA session, timeout, TLS,
    DNS) returns None -- the gate must never be able to block playback.
    """
    if not url.startswith(("http://", "https://")):
        return None
    try:
        from aiohttp import ClientTimeout
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        session = async_get_clientsession(hass)
        resp = await session.head(
            url,
            timeout=ClientTimeout(total=PROBE_TIMEOUT),
            allow_redirects=False,
        )
    except Exception as err:  # noqa: BLE001 - unknown means "push it"
        _LOGGER.debug("DLNA preflight: %s did not answer (%s)", url, err)
        return None
    try:
        verdict = probe_verdict(resp.status, resp.headers.get("Location"))
    finally:
        resp.release()
    if verdict:
        _LOGGER.warning(
            "DLNA preflight: %s -> HTTP %s/dead, skipping before the push",
            url, resp.status,
        )
    return verdict


ROUTE_PROBE_IP = "223.5.5.5"


def _route_source_ip() -> str | None:
    """IPv4 address the OS would use toward the default route.

    ``hass.config.api.local_ip`` cannot be trusted here.  HA picks the
    "default" adapter from the mDNS multicast egress, and on a Windows host
    with Hyper-V that egress is the Default Switch (172.28.224.1).  That
    adapter then becomes the only enabled one, the real LAN adapter is left
    out, and ``async_get_source_ip()`` falls back to the virtual address — so
    every URL handed to the speaker is unroutable.  Probe the unicast default
    route instead; 223.5.5.5 is the same target homeant_mdns already uses.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setblocking(False)
    try:
        sock.connect((ROUTE_PROBE_IP, 53))
        candidate = sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()
    try:
        addr = ip_address(candidate)
    except ValueError:
        return None
    if addr.is_loopback or addr.is_link_local or addr.is_unspecified:
        return None
    return candidate


def local_host(fallback: str) -> str:
    """Host the speaker can actually reach, else the caller's fallback."""
    return _route_source_ip() or fallback


def _dir_files(directory: Path) -> list[Path]:
    """Sorted audio files directly inside a directory (no recursion)."""
    return sorted(
        (p for p in directory.iterdir() if p.is_file() and is_audio(p.name)),
        key=lambda p: p.name,
    )


# A multi-source argument arrives as one string, because an MCP tool's schema
# is a static script field (helpers/llm.py::ActionTool) — there is no array
# field to exploit.  '|' and a newline are the two separators that can never
# appear in a legal Windows path or an unencoded http(s) URL, so splitting on
# them is unambiguous.  One source keeps the old single-source behaviour
# byte-for-byte.
SOURCE_SPLIT = re.compile(r"[|\r\n]+")


def split_sources(raw: str) -> list[str]:
    """Split a multi-source argument into its non-empty, stripped parts."""
    return [p.strip() for p in SOURCE_SPLIT.split(raw or "") if p.strip()]


def resolve_sources(
    raw: str,
    default_dirs: list[str],
    mode: str = "sequential",
) -> list[str]:
    """Resolve the tool's path argument to an ordered list of audio URLs.

    A single source is a one-element list; a directory expands to *all* its
    audio files (name-sorted for ``sequential``, shuffled for ``random``).
    ``http(s)`` passes through unchanged.  A multi-source argument (``|`` or
    newline separated) concatenates each part's expansion in the order given,
    so the agent can hand over a whole playlist in one call; parts that
    resolve to nothing are dropped silently.  Empty means "play music" with no
    target: scan ``default_dirs`` in order and expand the first directory
    containing audio.  The caller feeds the whole list to the queue.
    """
    parts = split_sources(raw)
    if len(parts) > 1:
        urls: list[str] = []
        for part in parts:
            # Each part resolves on its own: a bad URL must not swallow the
            # rest, and a directory in the middle keeps its own expansion.
            urls.extend(resolve_sources(part, [], mode))
        return urls

    if not parts:
        for d in default_dirs:
            p = Path(d).expanduser()
            if p.is_dir():
                found = resolve_sources(str(p), [], mode)
                if found:
                    return found
        return []

    raw = parts[0]
    path = Path(raw).expanduser()
    if path.is_file():
        return [str(path)]
    if not path.is_dir():
        scheme = urlparse(raw).scheme
        return [raw] if scheme in {"http", "https"} else []

    files = _dir_files(path)
    if not files:
        return []
    if mode == "random":
        random.shuffle(files)
    return [str(f) for f in files]


# ── sequential queue state machine (pure; no HA object) ───────────────────

def secs_left(snap: dict[str, Any], now: float) -> float | None:
    """Wall-clock seconds left in the current track, or None when unknown.

    ``media_position`` on its own is stale: measured, HA refreshes it only
    about every 10s, so ``duration - position`` alone can place the end of a
    track anywhere inside a 10s window.  Pairing the reading with the moment
    HA captured it (``media_position_updated_at``) turns that into an
    absolute end time — the elapsed-since-capture term keeps decaying in real
    time even while the cached position sits still.

    ``now`` is a wall-clock epoch (``time.time()``), not ``monotonic()``,
    because the anchor is an absolute timestamp.
    """
    dur = snap.get("duration")
    pos = snap.get("position")
    upd = snap.get("updated_at")
    if not isinstance(dur, (int, float)) or dur <= 0:
        return None
    if not isinstance(pos, (int, float)):
        return None
    if not isinstance(upd, datetime):
        return None
    if upd.tzinfo is None:
        upd = upd.replace(tzinfo=timezone.utc)
    age = max(0.0, now - upd.timestamp())
    return float(dur) - float(pos) - age


@dataclass
class QueueState:
    """In-memory sequential playlist for one speaker.

    ``urls`` are the audio URLs in play order (already validated).  The state
    machine is fed player snapshots via :meth:`observe`, which returns one of
    the action strings below; all HA I/O stays in the caller.  Keeping this
    pure makes every branch unit-testable without HA or a speaker.
    """

    urls: list[str]
    speaker: str
    idx: int = 0
    phase: str = "playing"          # playing | idle
    last_pos: float | None = None   # last polled position (for wrap detection)
    pushed_at: float = 0.0          # monotonic time the current URL was pushed
    paused_pos: float | None = None  # position captured when it went idle
    live_dur: float = 0.0           # largest duration seen for the current entry
    rstart: int = 0                 # where this round started (a batch's head)
    played: int = 1                 # tracks already started in this round
    finished: bool = False          # round over; the queue is kept for replay

    # actions returned by observe()
    NONE = "none"       # keep polling, nothing to do
    NEXT = "next"       # current track ended -> advance and push
    STOP = "stop"       # round over -> media_stop, keep the queue
    IDLE = "idle"       # playback stopped externally -> remember for resume

    @property
    def current(self) -> str:
        return self.urls[self.idx]

    @property
    def is_last(self) -> bool:
        """True when the current track is the last one of this round.

        A round is ``start .. start-1``: the cursor walks the ring from the
        batch head and stops on the entry just before it, so "last" means "the
        next ``advance()`` would land back on ``rstart``".  Phrased as a
        position rather than a counter (``played >= len(urls)``) because an
        append that evicts the oldest entry shifts every index: the counter and
        the cursor would then disagree about where the round ends.
        """
        if not self.urls:
            return True
        return (self.idx + 1) % len(self.urls) == self.rstart

    def append(self, urls: list[str]) -> tuple[int, list[str]]:
        """Append a batch; return (index of its first track, evicted URLs).

        Firmware parity (``dlna_queue.c:260`` append never refuses;
        ``dlna_queue.c:139-161`` a full ring drops the OLDEST entry): the batch
        is always accepted, and past ``QUEUE_MAX`` the oldest entries go, not
        the new ones.  The cursor keeps pointing at the same track -- an
        eviction in front of it only shifts the index.

        Returns ``(head, evicted)``.  When eviction reaches into the batch
        itself (only possible for a batch larger than the whole ring), ``head``
        clamps to 0, which is still correct: everything before the first
        surviving entry was evicted too.
        """
        head = len(self.urls)
        self.urls.extend(urls)
        overflow = len(self.urls) - QUEUE_MAX
        if overflow <= 0:
            return head, []
        evicted = self.urls[:overflow]
        del self.urls[:overflow]
        self.idx = max(0, self.idx - overflow)
        # The round head shifted with the entries in front of it; leaving it
        # behind would make is_last compare against an index that now points at
        # a different track.
        self.rstart = max(0, self.rstart - overflow)
        return max(0, head - overflow), evicted

    def play_batch(self, head: int) -> None:
        """Start a new round at the first track of the batch just appended.

        The firmware's autoplay does the same on the cursor
        (``dlna_player.c:580-592``: ``rd = rstart = first entry of the batch``):
        earlier entries are skipped, so a second caller pushes onto the list
        instead of wiping it.

        Deliberate difference from the firmware: that round ends when the
        cursor reaches the append cursor, i.e. after B1..B3.  Here the round is
        the *whole ring walked once* from this head, so it continues into the
        older entries and stops on the one just before the head.
        """
        self.idx = 0 if not self.urls else max(0, min(head, len(self.urls) - 1))
        self.rstart = self.idx
        self.played = 1
        self.finished = False

    def rewind(self, now: float) -> None:
        """Replay the kept queue from this round's own start (firmware: rd=rstart)."""
        self.idx = self.rstart if self.urls else 0
        self.played = 1
        self.finished = False
        self.mark_pushed(now)

    def mark_pushed(self, now: float) -> None:
        """Call right after pushing ``current`` (initial or next/resume)."""
        self.pushed_at = now
        self.last_pos = None
        self.phase = "playing"
        self.paused_pos = None
        self.live_dur = 0.0

    def observe(
        self, snap: dict[str, Any], now: float, left: float | None = None
    ) -> str:
        """Feed a player snapshot; return the single action to take.

        ``snap`` keys: ``state`` (str), ``position`` (float|None),
        ``duration`` (float|None).  ``left`` is the wall-clock seconds
        remaining (:func:`secs_left`), when it can be computed.  Order of
        checks matters: idle first so a stopped renderer is never mistaken for
        a wrapped track; then a failed URL (duration==0); then the wall-clock
        end; then a real position wrap.
        """
        state = str(snap.get("state") or "").strip().lower()

        if self.phase == "idle":
            # No idle deadline: the queue lives until clear or the next play.
            # While idle a spontaneous play (agent resume, app, button) just
            # becomes the new "now" baseline; no track transition.
            if state not in IDLE_STATES:
                self.mark_pushed(now)
            return self.NONE

        if state in IDLE_STATES:
            # External/HA stop: remember where we were so resume can seek there.
            self.phase = "idle"
            self.paused_pos = self.last_pos
            return self.IDLE

        duration = snap.get("duration")
        dur = float(duration) if isinstance(duration, (int, float)) else 0.0
        if dur > 0:
            # A real duration is the proof the renderer actually opened the
            # stream; the needle decision below keys on never having seen one.
            self.live_dur = max(self.live_dur, dur)
        # A signed/expired or copyright-blocked URL: renderer fetched once,
        # state says playing, but duration never becomes real.  Skip it.
        if dur <= 0 and now - self.pushed_at >= FAIL_GRACE:
            return self.NEXT if not self.is_last else self.STOP

        # Wall-clock end: the renderer loops a finished track instead of
        # reporting idle, so stopping a fraction *before* it wraps is the only
        # way to avoid a second of the next loop being audible.  Only trusted
        # while actually playing (a paused position keeps its reading but the
        # clock runs on, which would fake an end) and only when duration is
        # real -- local files have reported a wrong duration, and there the
        # wrap rule below still catches the end.
        if left is not None and left <= END_MARGIN:
            return self.NEXT if not self.is_last else self.STOP

        position = snap.get("position")
        pos = float(position) if isinstance(position, (int, float)) else None
        if pos is not None:
            if self.last_pos is not None and pos + WRAP_DROP < self.last_pos:
                # Real wrap to the beginning => this track finished.
                return self.NEXT if not self.is_last else self.STOP
            self.last_pos = pos
        return self.NONE

    def resume_target(self) -> float | None:
        """Where to seek on resume; None means replay from the head.

        Too-small positions (or a fresh push with no reading yet) aren't worth
        a seek — a head replay reaches that point faster and is more robust.
        """
        pos = self.paused_pos
        if isinstance(pos, (int, float)) and float(pos) >= RESUME_SEEK_MIN:
            return float(pos)
        return None

    def advance(self, now: float) -> bool:
        """Move to the next track of this round; False when the round is over.

        The round is one full lap: past the end of the list the cursor wraps to
        index 0 and keeps going until every entry has been played exactly once.
        """
        if self.is_last:
            return False
        self.idx = (self.idx + 1) % len(self.urls)
        self.played += 1
        self.mark_pushed(now)
        return True


# ── view ───────────────────────────────────────────────────────────────────

class DlnaFileView(HomeAssistantView):
    """Serve one signed audio file to a DLNA renderer."""

    url = "/api/homeant_dlna/file/{token}"
    name = "api:homeant_dlna:file"
    requires_auth = True  # HA validates authSig before calling get()

    async def get(self, request: web.Request, token: str) -> web.StreamResponse:
        path = decode_path(token)
        if path is None or not is_audio(path):
            raise web.HTTPNotFound()
        file = Path(path)
        if not file.is_file():
            raise web.HTTPNotFound()
        mime = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        return web.FileResponse(file, headers={"Content-Type": mime})


# ── view ───────────────────────────────────────────────────────────────────

class DlnaMuteView(HomeAssistantView):
    """Serve the silence needle from memory, Range-aware.

    Signed with the same mechanism as the file view, so a renderer (which
    cannot send an Authorization header) can still fetch it.  Nothing is ever
    written to disk: the body is regenerated once and cached.
    """

    url = MUTE_PATH
    name = "api:homeant_dlna:mute"
    requires_auth = True  # HA validates authSig before calling get()

    async def get(self, request: web.Request) -> web.StreamResponse:
        body = mute_wav_bytes()
        span = parse_range(request.headers.get("Range"), len(body))
        if span is None:
            return web.Response(body=body, headers=wav_headers(len(body)))
        start, end = span
        return web.Response(
            body=body[start:end + 1],
            status=206,
            headers=wav_headers(len(body), span),
        )


# ── setup ──────────────────────────────────────────────────────────────────

async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Set up the DLNA bridge: view, services, script exposure."""
    conf = config.get(DOMAIN) or {}
    default_dirs: list[str] = list(conf.get("default_dirs") or [])
    configured_speaker: str = conf.get("speaker") or ""

    hass.http.register_view(DlnaFileView())
    hass.http.register_view(DlnaMuteView())

    def _speaker() -> str:
        if configured_speaker:
            return configured_speaker
        for entity_id in (
            "input_select.homeant_dlna_speaker",
            "input_text.homeant_dlna_speaker",
        ):
            st = hass.states.get(entity_id)
            if st and st.state not in ("unset", "unknown", "unavailable", "none", ""):
                return st.state
        return ""

    def _signed_url(path: str) -> str:
        """Absolute URL for one of our own views, carrying HA's signature."""
        signed = async_sign_path(hass, path, SIGN_TTL, use_content_user=True)
        api = hass.config.api
        base = local_host(api.local_ip if api else "127.0.0.1")
        port = api.port if api else 8123
        return f"http://{base}:{port}{signed}"

    def _media_id(chosen: str) -> str:
        if chosen.startswith(("http://", "https://")):
            return chosen
        return _signed_url(f"/api/homeant_dlna/file/{encode_path(chosen)}")

    async def play(call) -> dict[str, str]:
        raw = (call.data.get("path") or "").strip()
        mode = (call.data.get("mode") or "sequential").strip()
        if mode not in ("sequential", "random"):
            mode = "sequential"
        # Path resolution stats/iterates the filesystem, so it runs in the
        # executor: doing it inline trips HA's blocking-call detector (scandir)
        # and stalls the event loop on a large or slow directory.
        urls = await hass.async_add_executor_job(
            resolve_sources, raw, default_dirs, mode
        )
        if not urls:
            return {
                "status": "no_file",
                "message": "没有可播放的音频。传 http(s) 地址、音频文件绝对路径或含音频的文件夹；未指定时需配置默认音乐目录。",
            }
        if any(is_loopback_url(u) for u in urls):
            return {
                "status": "no_file",
                "message": "回环地址音箱无法访问。请给局域网可达的 http(s) 地址或本地文件路径。",
            }

        speaker = (call.data.get("speaker") or "").strip() or _speaker()
        if not speaker:
            return {
                "status": "no_speaker",
                "message": "尚未设置默认 DLNA 音箱。调用 HomeAntDLNASelect 选择一台后再播。",
            }

        # play appends to the speaker's queue; it does not replace it.  A
        # single source adds one entry, a directory its whole expansion, a
        # '|'/newline argument every part's expansion.  The cursor jumps to the
        # first track of this batch, then the round is one full lap of the ring
        # -- exactly the firmware's autoplay_append (dlna_queue.c:377-392),
        # except that a lap here also plays the older entries it skips.
        # Same poll loop, same wrap detection, same end-of-round Stop (D27):
        # the Xiaomi renderer loops a finished HTTP track forever and never
        # reports idle on its own, so only the queue's wrap rule can end it.
        err = await _append_and_play(urls, speaker)
        if err:
            return {"status": "error", "message": f"播放失败：{err}"}
        total = len(queue.urls) if queue is not None else len(urls)
        return {
            "status": "ok",
            "message": (
                f"已追加 {len(urls)} 首（队列共 {total} 首），从本批第一首开始播放；"
                "播完自动切下一首，末首后停止。"
            ),
        }

    hass.services.async_register(DOMAIN, "play", play, supports_response=True)

    # ── sequential queue: all state in memory, gone on restart ─────────────
    queue: QueueState | None = None
    poll_task: asyncio.Task | None = None

    def _snapshot(speaker: str) -> dict[str, Any]:
        st = hass.states.get(speaker)
        if st is None:
            return {
                "state": "unavailable", "position": None,
                "duration": None, "updated_at": None,
            }
        return {
            "state": st.state,
            "position": st.attributes.get("media_position"),
            "duration": st.attributes.get("media_duration"),
            # When HA captured that position — secs_left needs it to turn a
            # ~10s-stale reading into an absolute end time.
            "updated_at": st.attributes.get("media_position_updated_at"),
        }

    async def _refresh(speaker: str) -> None:
        """Force HA to re-read the renderer instead of using its cache.

        Measured at 24-52ms per call; only used inside the tail window above,
        where the cached position is too coarse to stop before the loop.
        """
        await hass.services.async_call(
            "homeassistant", "update_entity", {"entity_id": speaker},
            blocking=True,
        )

    async def _push(speaker: str, url: str) -> None:
        await hass.services.async_call(
            "media_player", "play_media",
            {
                "entity_id": speaker,
                "media_content_type": "music",
                "media_content_id": _media_id(url),
            },
            blocking=True,
        )

    async def _push_alive(q: QueueState) -> str | None:
        """Push ``q.current``, stepping over entries the preflight calls dead.

        The probe is a gate and nothing else: a rejected entry is skipped by
        moving the cursor exactly as if that track had just ended, so the round
        still covers ``start .. start-1`` and no dead flag is recorded anywhere
        (Core keeps no per-entry state, and nothing is persisted).  Returns an
        error message when the whole remaining round is dead, else None.
        """
        while True:
            if await _probe(hass, q.current):
                if not q.advance(time.monotonic()):
                    return "队列里剩下的地址预检全部被拒，无法播放"
                continue
            await _push(q.speaker, q.current)
            return None

    async def _stop(speaker: str) -> None:
        """Send media_stop, treating "no stop right now" as already stopped.

        ``dlna_dmr`` derives its supported features from the live transport
        state: STOP is advertised only while the renderer reports
        playing/paused (measured on the S12: features 496191 playing vs 508478
        idle).  HA therefore raises ``ServiceNotSupported`` *before* the entity
        is touched once it went idle by itself — which is exactly the case when
        we stop a round that already ended.  That is "already stopped", not a
        failure, so it must not turn into a warning (and must not make stop /
        clear report an error).
        """
        try:
            await hass.services.async_call(
                "media_player", "media_stop", {"entity_id": speaker},
                blocking=True,
            )
        except (ServiceNotFound, ServiceNotSupported) as err:
            _LOGGER.debug(
                "DLNA stop: %s cannot stop in its current state (%s) - "
                "treated as already stopped", speaker, err,
            )

    async def _mute(speaker: str) -> None:
        """Push the silence needle, then stop twice — the firmware's sequence.

        Measured on this renderer: a Stop over a URI it never managed to fetch
        does not take it out of PLAYING, so the indicator stays lit.  Swapping
        in a real, playable silent file first gives Stop something it can
        actually stop.  Firmware timings (dlna_player.c:669-675): 1.5 s after
        the URI swap, then a second Stop 0.3 s later as insurance.
        """
        _LOGGER.warning("DLNA stop: mute needle on %s (last URL never played)", speaker)
        try:
            await hass.services.async_call(
                "media_player", "play_media",
                {
                    "entity_id": speaker,
                    "media_content_type": "music",
                    "media_content_id": _signed_url(MUTE_PATH),
                },
                blocking=True,
            )
        except Exception as err:  # noqa: BLE001 - never leave the speaker playing
            _LOGGER.warning("DLNA stop: mute needle failed (%s) - bare stop", err)
            await _stop(speaker)
            return
        await asyncio.sleep(MUTE_SETTLE)
        await _stop(speaker)
        await asyncio.sleep(MUTE_RETRY)
        await _stop(speaker)

    async def _stop_or_mute(q: QueueState | None, speaker: str) -> None:
        """Stop the speaker, with the needle when the last URL never played."""
        if needs_mute(q):
            await _mute(speaker)
        else:
            await _stop(speaker)

    async def _seek(speaker: str, position: float) -> None:
        await hass.services.async_call(
            "media_player", "media_seek",
            {"entity_id": speaker, "seek_position": position},
            blocking=True,
        )

    async def _refresh_quiet(speaker: str) -> None:
        """Force a re-read of the renderer, never letting it raise."""
        try:
            await _refresh(speaker)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("DLNA resume: refresh failed: %s", err)

    async def _wait_seekable(speaker: str) -> bool:
        """True once the renderer is PLAYING and reports a parsed duration.

        Same gate as the firmware's ``dur > 0`` condition: a Seek issued before
        the stream is parsed is answered 200 and ignored, so the seek-back must
        wait for a real duration instead of firing right after the push.
        """
        deadline = time.monotonic() + RESUME_SEEKABLE_TIMEOUT
        while time.monotonic() < deadline:
            await _refresh_quiet(speaker)
            snap = _snapshot(speaker)
            dur = snap.get("duration")
            if (
                str(snap.get("state") or "").strip().lower() not in IDLE_STATES
                and isinstance(dur, (int, float))
                and float(dur) > 0
            ):
                return True
            await asyncio.sleep(0.5)
        return False

    async def _position_now(speaker: str) -> float | None:
        await _refresh_quiet(speaker)
        pos = _snapshot(speaker).get("position")
        return float(pos) if isinstance(pos, (int, float)) else None

    async def _seek_landed(speaker: str, base: float | None) -> bool:
        """True once RelTime is seen moving again after the seek.

        The 2026-12-11 failure was not a rejected Seek: the renderer answered
        fine and then sat at the seek position with the state on PLAYING, no
        error anywhere.  The only proof the seek did anything is RelTime
        advancing, so that is what resume waits for before calling it done.
        """
        deadline = time.monotonic() + RESUME_ADVANCE_WATCH
        start = base
        while time.monotonic() < deadline:
            await asyncio.sleep(0.5)
            pos = await _position_now(speaker)
            if pos is None:
                continue
            if start is None:
                start = pos
            elif pos - start >= RESUME_ADVANCE_MIN:
                return True
        return False

    async def _poll_loop() -> None:
        """Poll the renderer and drive the queue.  Exits when queue is cleared.

        Normal cadence is POLL_INTERVAL and costs nothing — it only reads the
        state HA already holds.  Once the wall clock says the track is within
        TAIL_WATCH of its end, the cadence tightens and every tick forces a
        refresh first: the cached position is ~10s stale, fine for noticing a
        pause, far too coarse to stop *before* the renderer loops the track.
        """
        nonlocal queue
        while queue is not None:
            q = queue
            if q.finished:
                # Round over: the queue is kept for resume/replay, but there is
                # nothing to poll.  resume() restarts the loop.
                break
            tail = False
            try:
                snap = _snapshot(q.speaker)
                left = secs_left(snap, time.time())
                if left is not None and left <= TAIL_WATCH:
                    tail = True
                    try:
                        await _refresh(q.speaker)
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning("DLNA queue: refresh failed: %s", err)
                    else:
                        snap = _snapshot(q.speaker)
                    left = secs_left(snap, time.time())

                now = time.monotonic()
                action = q.observe(snap, now, left)
                if action == QueueState.NEXT:
                    if q.advance(now):
                        _LOGGER.warning(
                            "DLNA queue: track %d/%d wrapped -> next (ring %d)",
                            q.played, len(q.urls), q.idx,
                        )
                        err = await _push_alive(q)
                        if err:
                            _LOGGER.warning("DLNA queue: %s", err)
                            try:
                                # Nothing pushable was sent, so whatever is on
                                # the speaker may be the dead URI itself: the
                                # needle is the only thing that clears it.
                                await _stop_or_mute(q, q.speaker)
                            except Exception as stop_err:  # noqa: BLE001
                                _LOGGER.warning(
                                    "DLNA queue: stop failed: %s", stop_err
                                )
                            q.finished = True
                            break
                elif action == QueueState.STOP:
                    # Round over.  Firmware parity: stop and KEEP the ring, so
                    # resume can replay this round from its own head.  A round
                    # that ended on a URL which never played gets the needle --
                    # a bare Stop there leaves the renderer retrying it.
                    _LOGGER.warning(
                        "DLNA queue: round finished after %d/%d -> stop, queue kept",
                        q.played, len(q.urls),
                    )
                    try:
                        await _stop_or_mute(q, q.speaker)
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning("DLNA queue: stop failed: %s", err)
                    q.finished = True
                    break
                elif action == QueueState.IDLE:
                    # The cached position can be ~10 s stale and resume seeks to
                    # whatever is recorded here (measured 2026-12-11: resumed at
                    # 15 s on a track that had stopped at 23 s).  Re-read once
                    # while the renderer is quiet and correct the pause point.
                    await _refresh_quiet(q.speaker)
                    snap = _snapshot(q.speaker)
                    pos = snap.get("position")
                    if isinstance(pos, (int, float)) and float(pos) > 0:
                        q.paused_pos = float(pos)
                    _LOGGER.warning(
                        "DLNA queue: stopped externally, resume available"
                    )
            except Exception as err:  # noqa: BLE001 - never let the loop die
                _LOGGER.warning("DLNA queue poll error: %s", err)
            await asyncio.sleep(TAIL_POLL_INTERVAL if tail else POLL_INTERVAL)

    def _start_poll() -> None:
        nonlocal poll_task
        if poll_task is None or poll_task.done():
            poll_task = hass.async_create_task(_poll_loop())

    async def _append_and_play(urls: list[str], speaker: str) -> str | None:
        """Append a batch to the speaker's queue and start from its first track.

        ``play`` is the only caller.  Firmware parity: a call appends, it never
        replaces the list; the ring is capped at ``QUEUE_MAX`` and evicts the
        oldest entry; the cursor jumps to the first track of the batch just
        added, so earlier entries stay queued but silent.  Returns an error
        message, or None on success.  A failed first push leaves a pre-existing
        queue untouched and drops a queue this call created.
        """
        nonlocal queue
        q = queue
        if q is not None and q.speaker != speaker:
            # One queue belongs to one renderer.  Leaving the old one behind
            # would point a fresh cursor at another speaker's playlist.
            try:
                await _stop(q.speaker)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("DLNA queue: stop on speaker switch failed: %s", err)
            q = None
        fresh = q is None
        if q is None:
            q = QueueState(urls=[], speaker=speaker)

        # Chunked at BATCH_MAX: the firmware caps a call at 16 URLs and makes
        # the caller split, but here both halves run in one process, so the
        # split is ours to do and the ring sees the same 16-at-a-time writes.
        head = 0
        evicted: list[str] = []
        for start in range(0, len(urls), BATCH_MAX):
            first, gone = q.append(urls[start : start + BATCH_MAX])
            if start == 0:
                head = first
            evicted.extend(gone)
        if evicted:
            _LOGGER.warning(
                "DLNA queue: ring full, evicted %d oldest entr%s",
                len(evicted), "y" if len(evicted) == 1 else "ies",
            )

        q.play_batch(head)
        q.mark_pushed(time.monotonic())
        queue = q
        try:
            err = await _push_alive(q)
        except Exception as exc:  # noqa: BLE001
            err = str(exc)
        if err:
            q.finished = True
            if fresh:
                queue = None
            return err
        _start_poll()
        return None

    async def resume(call) -> dict[str, str]:
        """Continue a stopped/idle queue: seek to the pause point or replay."""
        nonlocal queue
        q = queue
        if q is None:
            return {
                "status": "no_queue",
                "message": "没有待续播的队列。先调用 HomeAntDLNAPlay 排入列表。",
            }
        now = time.monotonic()
        if q.finished:
            # Round over but the queue was kept: replay it from this round's
            # own head, the way the firmware rewinds rd to rstart.
            q.rewind(now)
            try:
                err = await _push_alive(q)
            except Exception as exc:  # noqa: BLE001
                err = str(exc)
            if err:
                return {"status": "error", "message": f"重播失败：{err}"}
            _start_poll()
            return {"status": "ok", "message": "本轮已播完，已从本批第一首重新开始。"}
        if q.phase != "idle":
            return {"status": "playing", "message": "当前曲目仍在播放，无需续播。"}
        target = q.resume_target()
        if target is not None:
            # Firmware parity (dlna_player.c:1301-1330): rebuild the session
            # from the same URI instead of calling Play on the torn-down one,
            # wait for a parsed duration, seek back once, then verify RelTime
            # actually moves -- the 2026-12-11 incident was a seek that was
            # accepted and then left the stream frozen at the seek position.
            try:
                await _push(q.speaker, q.current)
            except Exception as err:  # noqa: BLE001
                return {"status": "error", "message": f"续播失败：{err}"}
            q.mark_pushed(time.monotonic())
            _start_poll()
            if not await _wait_seekable(q.speaker):
                _LOGGER.warning(
                    "DLNA resume: renderer never reported a duration, playing "
                    "from the start"
                )
                return {
                    "status": "ok",
                    "message": "渲染器没给出时长，已从当前曲目开头播放。",
                }
            try:
                await _seek(q.speaker, target)
            except Exception as err:  # noqa: BLE001 - seek unsupported
                _LOGGER.warning("DLNA resume seek failed, replay from head: %s", err)
                try:
                    await _push(q.speaker, q.current)
                except Exception as err2:  # noqa: BLE001
                    return {"status": "error", "message": f"续播失败：{err2}"}
                q.mark_pushed(time.monotonic())
                return {
                    "status": "ok",
                    "message": "续播定位失败，已从当前曲目开头播放。",
                }
            base = await _position_now(q.speaker)
            if await _seek_landed(q.speaker, base):
                return {"status": "ok", "message": f"已从第 {target:.0f} 秒续播。"}
            _LOGGER.warning(
                "DLNA resume: seek accepted but RelTime stayed frozen, "
                "replaying from the head"
            )
            try:
                await _push(q.speaker, q.current)
            except Exception as err:  # noqa: BLE001
                return {"status": "error", "message": f"续播失败：{err}"}
            q.mark_pushed(time.monotonic())
            _start_poll()
            return {
                "status": "ok",
                "message": "续播定位没生效，已改从当前曲目开头播放。",
            }

        try:
            # Too near the head (or no position reading): replay from start.
            await _push(q.speaker, q.current)
            msg = "已从当前曲目开头续播。"
        except Exception as err:  # noqa: BLE001
            return {"status": "error", "message": f"续播失败：{err}"}
        q.mark_pushed(now)
        _start_poll()
        return {"status": "ok", "message": msg}

    async def pause(call) -> dict[str, str]:
        """Pause playback and keep everything (firmware: dlna.control pause).

        Same bookkeeping as ``stop`` before the call: the poll loop must not
        read the renderer going quiet as an external stop, and ``resume`` seeks
        back to the position recorded here.  Unlike ``stop`` this asks the
        renderer to pause instead of stopping it -- on this renderer a pause
        tears the stream down anyway (measured 2026-12-04), which is why
        ``resume`` rebuilds the session and seeks.
        """
        q = queue
        if q is None:
            return {"status": "no_queue", "message": "没有 DLNA 播放队列。"}
        if q.finished:
            return {
                "status": "round_finished",
                "message": "本轮已播完并停止；resume / replay 可从本批第一首重播。",
            }
        if q.phase != "playing":
            # Idempotent: a second pause must not touch the speaker again.
            return {"status": "already_paused", "message": "当前没有在播放，无需暂停。"}
        q.phase = "idle"
        q.paused_pos = q.last_pos
        try:
            await hass.services.async_call(
                "media_player", "media_pause", {"entity_id": q.speaker}, blocking=True,
            )
        except (ServiceNotFound, ServiceNotSupported) as err:
            # dlna_dmr derives its feature set from the live transport state, and
            # HA's cached state can be ~10 s stale right after a push.  Re-read
            # once: an idle renderer has nothing to pause (already_paused is the
            # honest answer), a playing one just needs the retry the stale
            # feature set denied.
            try:
                await _refresh(q.speaker)
            except Exception as refresh_err:  # noqa: BLE001
                _LOGGER.debug("DLNA pause: refresh failed: %s", refresh_err)
            if _snapshot(q.speaker)["state"] in IDLE_STATES:
                _LOGGER.debug("DLNA pause: %s is already idle (%s)", q.speaker, err)
                return {
                    "status": "already_paused",
                    "message": "音箱当前已停止，无需暂停；队列与进度已保留。",
                }
            try:
                await hass.services.async_call(
                    "media_player", "media_pause", {"entity_id": q.speaker},
                    blocking=True,
                )
            except (ServiceNotFound, ServiceNotSupported) as err2:
                # Nothing was paused, so undo the bookkeeping: the poll loop must
                # keep treating this track as live.
                q.phase = "playing"
                q.paused_pos = None
                _LOGGER.warning("DLNA pause: %s cannot pause now (%s)", q.speaker, err2)
                return {"status": "error", "message": f"暂停失败：{err2}"}
        return {
            "status": "ok",
            "message": "已暂停，队列保留；resume 可从当前进度续播。",
        }

    async def next_track(call) -> dict[str, str]:
        """Skip to the next track of this round (firmware: dlna.control next).

        One step only -- it does not reopen a round.  On the last track the
        round is over, so the same end-of-round handling as the poll loop runs
        (stop, with the needle when the track never played).
        """
        q = queue
        if q is None:
            return {"status": "no_queue", "message": "没有 DLNA 播放队列。"}
        now = time.monotonic()
        if not q.advance(now):
            try:
                await _stop_or_mute(q, q.speaker)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("DLNA next: stop failed: %s", err)
            q.finished = True
            return {
                "status": "round_finished",
                "message": "已是本轮最后一首，已停止；队列保留，replay 可重播。",
            }
        try:
            err = await _push_alive(q)
        except Exception as exc:  # noqa: BLE001
            err = str(exc)
        if err:
            try:
                await _stop_or_mute(q, q.speaker)
            except Exception as stop_err:  # noqa: BLE001
                _LOGGER.warning("DLNA next: stop failed: %s", stop_err)
            q.finished = True
            return {"status": "error", "message": f"下一首无法播放：{err}"}
        _start_poll()
        return {"status": "ok", "message": "已跳到下一首。"}

    async def replay(call) -> dict[str, str]:
        """Replay the kept queue from this round's head (firmware: dlna.control replay).

        Unlike ``resume`` it ignores the pause point: the cursor is rewound to
        ``rstart`` first, so replaying a finished round is the same call as
        restarting a running one from its head.
        """
        q = queue
        if q is None:
            return {"status": "no_queue", "message": "没有 DLNA 播放队列。"}
        now = time.monotonic()
        q.rewind(now)
        try:
            err = await _push_alive(q)
        except Exception as exc:  # noqa: BLE001
            err = str(exc)
        if err:
            q.finished = True
            return {"status": "error", "message": f"重播失败：{err}"}
        _start_poll()
        return {"status": "ok", "message": "已从本批第一首重新播放。"}

    async def stop(call) -> dict[str, str]:
        """Stop the speaker and KEEP the queue (firmware: dlna.control stop).

        The ring is untouched, so ``resume`` continues from where it stopped.
        This is the difference to ``clear``: stop is a pause at the queue level,
        clear is the only action that throws the queue away.
        """
        nonlocal queue
        q = queue
        if q is None:
            # Nothing queued here, but the speaker may be rendering something we
            # never pushed (an app, a voice command): the firmware sends its
            # SOAP Stop unconditionally, so do the same.
            speaker = _speaker()
            if speaker:
                await _stop(speaker)
            return {"status": "no_queue", "message": "没有 DLNA 播放队列；已向音箱发送停止。"}
        if q.finished:
            # Round already ended and was silenced there; a second needle would
            # only add 1.8 s of latency to a speaker that is already quiet.
            await _stop(q.speaker)
            return {
                "status": "ok",
                "message": "本轮已播完，队列保留；resume 可从这批第一首重播。",
            }
        # Mark the queue idle BEFORE stopping: the needle takes ~1.8 s and the
        # poll loop would otherwise see the renderer go quiet on its own and
        # log it as an external stop.  Same state as one, so resume still seeks
        # back to this point.
        q.phase = "idle"
        q.paused_pos = q.last_pos
        await _stop_or_mute(q, q.speaker)
        return {"status": "ok", "message": "已停止播放，队列保留；resume 可从当前曲目续播。"}

    async def clear(call) -> dict[str, str]:
        """Stop the speaker and DROP the queue (firmware: dlna.control clear).

        The only action that wipes the ring.  After this there is nothing to
        resume: the next play starts a fresh list.
        """
        nonlocal queue
        q = queue
        queue = None
        if q is None:
            speaker = _speaker()
            if speaker:
                await _stop(speaker)
            return {"status": "no_queue", "message": "没有 DLNA 队列可清空；已向音箱发送停止。"}
        await _stop_or_mute(q, q.speaker)
        return {"status": "ok", "message": "已停止播放并清空播放队列。"}

    hass.services.async_register(DOMAIN, "resume", resume, supports_response=True)
    hass.services.async_register(DOMAIN, "pause", pause, supports_response=True)
    hass.services.async_register(DOMAIN, "next", next_track, supports_response=True)
    hass.services.async_register(DOMAIN, "replay", replay, supports_response=True)
    hass.services.async_register(DOMAIN, "stop", stop, supports_response=True)
    hass.services.async_register(DOMAIN, "clear", clear, supports_response=True)

    @callback
    def _expose_scripts() -> None:
        # Imported here so the module stays importable in isolated unit tests.
        from homeassistant.components.homeassistant import async_should_expose
        from homeassistant.components.homeassistant.exposed_entities import (
            async_expose_entity,
        )

        for entry in er.async_get(hass).entities.values():
            if entry.domain == "script" and entry.original_name in (
                PLAY_SCRIPT_ALIAS, SELECT_SCRIPT_ALIAS, RESUME_SCRIPT_ALIAS,
                STOP_SCRIPT_ALIAS, CLEAR_SCRIPT_ALIAS,
                PAUSE_SCRIPT_ALIAS, NEXT_SCRIPT_ALIAS, REPLAY_SCRIPT_ALIAS,
            ):
                async_expose_entity(hass, ASSISTANT, entry.entity_id, True)
                if not async_should_expose(hass, ASSISTANT, entry.entity_id):
                    _LOGGER.warning("Failed to expose DLNA script %s", entry.entity_id)

    @callback
    def _on_start(_event) -> None:
        _expose_scripts()

    async def _on_stop(_event) -> None:
        """Silence the renderer when Core goes down.

        A DLNA push outlives its controller: the renderer keeps pulling the URL
        on its own, and the S12 loops a single URI instead of reporting STOPPED,
        so a stopped Core left one track playing forever (measured 2026-12-11:
        Core fully down, speaker still at 01:07/04:46 on the same URL).  Stop
        what is on the speaker -- needle first when the URI never played, the
        same rule the explicit stop uses -- and take the poll task down with it:
        it has nothing left to drive, and a task still ticking at final writes
        only delays shutdown.
        """
        nonlocal queue, poll_task
        task, poll_task = poll_task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("DLNA stop: poll task ended with %s", err)
        q, queue = queue, None
        if q is None or not q.urls:
            return
        try:
            await _stop_or_mute(q, q.speaker)
        except Exception as err:  # noqa: BLE001 - shutdown must never raise
            _LOGGER.warning("DLNA stop: shutdown stop failed: %s", err)

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_START, _on_start)
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop)
    return True
