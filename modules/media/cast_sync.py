"""
OpenZone — synchronised multi-speaker casting.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import secrets
import logging
import os
import re
import socket
import struct
import tempfile
import time
import uuid as uuid_mod
from collections import deque
from datetime import datetime, timezone
from typing import Dict, List, NamedTuple, Optional, Tuple

import httpx
import numpy as np
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response, StreamingResponse

try:
    from modules.media import sync_db as _sdb
except Exception:                                    # pragma: no cover
    _sdb = None

from modules.media import latency_seed as _seed
from modules.media.trim_graph import TrimGraph
from modules.media import sync_align as _align
from modules.media import sync_chirp as _chirp
from modules.media import sync_resample as _rs
from modules.media import sync_source as _src
from modules.media.sync_source import (RATE, CHANNELS, GeneratedSource,
                                       MediaSource)

logger = logging.getLogger("modules.media.cast_sync")

SYNC_NAMESPACE = "urn:x-cast:zmm.sync"
# Custom-receiver transport (open-zone.md §4.4a).
RECEIVER_CONNECT_MAX_S = 20.0   # no hello by then: default receiver instead
RECEIVER_FLUSH_LEAD_S = 0.25    # a skip cuts a receiver this far ahead of its DAC
RECEIVER_HIST_S = 4.0           # reader history kept per receiver, for a flush
WS_PCM = 1                      # binary message type: [u8 type][u64 frame][s16le]
# A client that registers itself rather than being launched by Cast (§4.4b).
RECEIVER_PREFIX = "receiver:"
RECEIVER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
RECEIVER_NAME_MAX = 60
# Pairing (§4.4c): a 32-byte key per client, a 6-digit code to admit it.
RECEIVER_KEY_RE = re.compile(r"^[0-9a-f]{64}$")
RECEIVER_PAIR_FAILS = 5         # wrong codes before the enrolment is dropped


def _pair_code(key_hex: str) -> str:
    """The code a client shows to be admitted: a fingerprint of its key, so
    typing it in approves that key and no other."""
    mac = hmac.new(bytes.fromhex(key_hex), b"openzone-pair",
                   hashlib.sha256).digest()
    return f"{int.from_bytes(mac[:4], 'big') % 1_000_000:06d}"


def _auth_mac(key_hex: str, cid: str, nonce: str) -> str:
    return hmac.new(bytes.fromhex(key_hex),
                    f"openzone-auth|{cid}|{nonce}".encode(),
                    hashlib.sha256).hexdigest()

DEFAULT_APP_ID = "CC1AD845"      # built-in default media receiver (no registration)
STREAM_BLOCK_S = 0.2             # stream-mode PCM block size
STREAM_AHEAD_S = 1.2             # serve at most this far ahead of the timeline
STREAM_LAG_MARGIN_S = 0.35       # common target lag = max natural lag + this
STREAM_POLL_S = 2.5              # monitor poll interval once baselines exist
STREAM_POLL_FAST_S = 1.0         # cadence while acquiring
STREAM_STATUS_READS = 3          # media-time reads per poll (median)
STREAM_STATUS_READS_ACQ = 5      # ...while acquiring: denser + more robust.
STREAM_STATUS_WAIT_S = 0.2       # wait for each status push to land
STREAM_STATUS_MAX_AGE_S = 5.0
STREAM_COOLDOWN_S = 7.0          # ignore polls this long after a jump
# Ceiling on the observation latency one lag reading may buy itself: the
# cooldown scales with the device's lag, so a bogus reading would otherwise
# blind the ladder for as long as it was wrong (§7.1).
STREAM_COOLDOWN_MAX_S = 45.0
STREAM_CONNECT_GRACE_S = 4.0     # ignore polls this long after a stream
STREAM_RECONNECT_GRACE_S = 15.0
# Floor between forced re-LOADs of one receiver: a LOAD costs its buffer and
# seconds of re-acquisition, so it must not be reachable in a tight loop.
STREAM_RELOAD_MIN_INTERVAL_S = 30.0
# Reloads of one device before the group is re-aligned instead. A reload
# converges only inside `target_lag - (delay_s + trim + precomp)`, so past a
# couple of attempts it cannot work rather than merely being slow (§7.1).
STREAM_RELOADS_BEFORE_REALIGN = 2
# A re-align re-LOADs every receiver, costing the whole zone several seconds.
STREAM_REALIGN_MIN_INTERVAL_S = 180.0
# Re-aligns that do not bring the zone to lock cannot be the cure: past this
# many in the window the device triggering them is parked instead (§7.1).
STREAM_REALIGN_CAP_N = 3
STREAM_REALIGN_CAP_WINDOW_S = 900.0
# A step corrects by the error it measured, so the next error should be a
# fraction of it. Still this large a cooldown later means the reader moved and
# the device did not follow (§7.1).
STREAM_STEP_FUTILE_FRACTION = 0.5
# Consecutive futile steps before escalating past the step rung. Each is an
# audible discontinuity, so two is a demonstration rather than a sample.
STREAM_FUTILE_STEPS = 2
# No playable media time for this long = out of the correction loop's reach
# (§7.1). Must exceed a re-LOAD's re-acquisition, stamped as a fresh reading.
STREAM_SILENT_MAX_S = 30.0
STREAM_CLAMP_LOG_EVERY_S = 10.0  # a clamped step now re-decides every poll
# Lag rows are buffered and written this often, not per monitor tick: one
# executemany per second was a DuckDB transaction per second (§A.1).
SAMPLE_FLUSH_S = 10.0
STREAM_JUMP_MIN_S = 0.10         # hard resync only beyond this
# Kept clear of the write head when seating or stepping: the slack
# sync_source._gap_close leaves above the furthest reader, plus the block it is
# about to serve. The bare head is the one seat a reader must never get (§A.2).
STREAM_HEAD_GUARD_S = _src.XFADE_READER_MARGIN_S + STREAM_BLOCK_S
STREAM_SLEW_FAST_PPM = 1000.0    # |offset| > fast threshold (≈1.7 cents, inaudible)
# Steady-state slew cap. It has to *outrun* the drift left over after the
# rate term, not merely nudge against it: at 20 ppm it was the same order
# as that residual, so inside the quiet band the correction had no
# authority over the disturbance and the offset settled wherever the two
# balanced — tens of ms, held there indefinitely. 0.02% of pitch, about
# a third of a cent, well under a tenth of what anyone can hear.
STREAM_SLEW_GENTLE_PPM = 200.0
STREAM_SLEW_FAST_THRESH_S = 0.030
STREAM_RATE_MAX_PPM = 50.0


class _Ladder(NamedTuple):
    """The ladder's sensor-sized thresholds (open-zone.md §7.1): ``fast`` is
    the quiet band and the pre-lock step, ``jump`` the step past lock and the
    slew cap (equal, so a slew never disarms the step), ``fresh`` what makes a
    fast slew a new decision rather than the same one re-read."""
    fast: float
    jump: float
    fresh: float


# ~2σ of a Cast media status, aggregated.
LADDER_CAST = _Ladder(STREAM_SLEW_FAST_THRESH_S, STREAM_JUMP_MIN_S, 0.010)
# ~2σ of the receiver's clock sync, the noise floor of its DAC reports.
LADDER_RECEIVER = _Ladder(0.004, 0.050, 0.001)
# Readings averaged before a correction below the step, from the device's own
# report noise: some sensors are worse than the ladder is sized for, and three
# of their readings cross its threshold by chance (open-zone.md §7.1).
STREAM_NOISE_QUIET_S = 0.018     # up to this, three readings are enough
STREAM_AVG_NOISE_S = 0.0125      # noise an average is brought down to
STREAM_AVG_MAX_POLLS = 15
STREAM_NOISE_POLLS = 40          # readings the noise is estimated from
STREAM_NOISE_MIN_POLLS = 20
STREAM_FIT_MIN_POINTS = 8        # polls needed before the drift fit runs
STREAM_FIT_MAX_POINTS = 360      # ≈20 min of polls
STREAM_FIT_APPLY_SPAN_S = 60.0   # shorter baselines are all noise — hold off
STREAM_RATE_EMA = 0.25           # max blend of a new fit into rate_ppm
STREAM_RATE_EMA_SPAN_S = 240.0   # EMA scales up linearly to full at this span
STREAM_FIT_MIN_SIGMA = 2.0
STREAM_RATE_STALE_S = 90.0       # unsupported this long → fall back to prior
STREAM_RATE_DECAY = 0.05         # per poll, toward rate_prior
TRIM_MODEL_AGREE_MS = 25         # units of one model trimmed further apart
STREAM_TRIM_QUIET_MS = 10        # trim steps at or below this are inside the
STREAM_TRIM_SETTLE_S = 3.0
STREAM_ACQUIRE_MAX_S = 15.0      # never hold the group silent longer than this
START_DEDUPE_S = 30.0
STREAM_FADE_IN_S = 0.4
# A speaker rejoining a zone that is already playing is held silent until it
# is on the zone's target (open-zone.md §7.5): a seat the delay line cannot
# reach puts it seconds early, and playing through the step that fixes it is
# an echo in that room. Never longer than this — a probe, a step and the
# step's cooldown fit inside it; a device that still is not on target is one
# the ladder is failing on, and silence there is no better than sound.
STREAM_JOIN_HOLD_MAX_S = 60.0
# An interruption leaves the receiver's buffer intact, so it resumes exactly as
# far behind as it was held — an offset larger than the reader can step away.
# Read off player_state rather than inferred from silence (§7.1).
STREAM_INTERRUPT_MIN_S = 1.0
# Floor between interruption-driven reloads of one device: a receiver held down
# longer than one attempt is retried steadily rather than hammered.
STREAM_INTERRUPT_RELOAD_MIN_S = 10.0
# A reload's own fill reads as BUFFERING for about the device's latency; read
# as an interruption, a device slower than STREAM_INTERRUPT_MIN_S re-arms the
# rung on every reload and never stops being reloaded. Grace on top of latency.
STREAM_RELOAD_BUFFER_GRACE_S = STREAM_ACQUIRE_MAX_S
# How often a parked device is probed for its return. Frequent enough to catch
# a multi-minute outage ending, and cheap: resolution is one mDNS lookup (§7.1).
STREAM_PARK_RETRY_S = 30.0
# A device parked for never playing doubles its retry up to this: each retry
# is a LOAD, which takes a LinkPlay box off whatever input it is on.
STREAM_NOPLAY_RETRY_MAX_S = 600.0
# Yielded: present, but something else owns the speaker — another Cast app,
# or a physical input on a LinkPlay box (open-zone.md §7.1). Re-checked this
# often, and let back in only once free for the whole settle window: an input
# flaps as a TV wakes or sleeps, and a Cast app can end one track early.
STREAM_YIELD_PROBE_S = 5.0
STREAM_YIELD_FREE_CAST_S = 6.0
STREAM_YIELD_FREE_INPUT_S = 20.0
# While a zone plays, a LinkPlay member's input is read this often: Cast may go
# on reporting PLAYING from a box that has switched to HDMI-ARC, and without
# this the silence sweep is the only thing that notices (tens of seconds of
# the zone "playing" a speaker that is carrying the TV). Two readings in a row
# before acting, so one glitched reply does not drop a speaker.
STREAM_INPUT_POLL_S = 2.5
STREAM_INPUT_STRIKES = 2
# A lag reading this recent means Cast's PLAYING is live, not a stale status —
# the only condition under which a box's mode is learned as Cast's own.
STREAM_INPUT_FRESH_S = 6.0
# A lock is the user saying so, not a sensor reading: lifting it lets the
# device straight back in at the next probe.
STREAM_YIELD_FREE_LOCK_S = 0.0
# Per-device zone policy (open-zone.md §7.1). ``auto`` yields to whatever else
# is using a device and rejoins once it is free; ``sticky`` turns another input
# into a lock, so only a person lets it back; ``reclaim`` never yields — the
# zone takes the device back, as it did before yielding existed. A lock is
# orthogonal to all three and outranks them.
POLICY_MODES = ("auto", "sticky", "reclaim")
# Lifting a lock is handing the speaker back: the next LOAD goes ahead even
# over another input (so a TV left on HDMI does not keep it), once, within
# this long — a session started hours later must not take it from a game.
HANDBACK_S = 600.0
# Live artwork (open-zone.md §10.7): the default receiver takes one artwork URL
# at load and never asks again, so the URL is a stream of images and each track's
# cover is a new part of it. Only for models seen to redraw it — elsewhere the
# picture would be missing rather than merely fixed. Matched as substrings of
# the lower-cased model name.
LIVE_ART_MODELS = ("pixel tablet", "nest hub")
LIVE_ART_BOUNDARY = "zmmart"
LIVE_ART_MAX_BYTES = 2 * 1024 * 1024
LIVE_ART_POLL_S = 1.0
# The Cast home screen: nothing owns the device.
BACKDROP_APP_ID = "E8C28D3C"
# Every URL a zone serves its devices, whatever the session.
STREAM_PATH = "/sync/stream/"

# --- Pre-roll latency probe (open-zone.md §7.3) ----------------------------
# Every device is LOADed onto a silent lead as the source opens and its
# pipeline latency read off that lead while the delay line fills. The two costs
# are independent, so acquisition is free inside the prime and content starts
# already aligned instead of being corrected in front of the listener.
PREROLL_POLL_S = 0.5
PREROLL_READS = 7            # median window: accuracy comes from here
PREROLL_MIN_READS = 4        # ...stability from this many inside the band
PREROLL_SETTLE_S = 0.100     # spread that reads as "the buffer has stopped
                             # filling" — a stability gate, not the accuracy
                             # of the answer, which the median supplies
PREROLL_QUORUM_S = 8.0       # after this, start on the devices that answered
PREROLL_MAX_S = 20.0         # never hold content longer than this
# A probe reading this many times the device's learned pipeline describes how
# slowly it started, not what it is (open-zone.md §7.3). It still seats the
# load — a late start is never made up — but it is not learned. Loose enough
# to pass a genuinely deep pipeline re-measuring itself: the widest real
# session-to-session spread observed is under 3x.
PROBE_MODEL_FACTOR = 3.0
# ...and only once the reading is large in absolute terms. Below this a bad
# probe cannot drag the group far enough to be worth second-guessing.
PROBE_MODEL_MIN_S = 1.0
# Sessions of readings the floor is taken over. A slow start only ever *adds*
# to a probe, so the pipeline is the floor of what a device has been seen to
# do, never the average — an average of a one-sidedly contaminated population
# sits between the two answers and recognises neither. A window rather than a
# running minimum so a device that genuinely slowed is not pinned forever to
# one lucky session: the old readings age out and the floor rises with them.
PROBE_HISTORY = 8

# Cap on the lead a reload opens to re-measure one device (open-zone.md §7.5).
# The wait is that speaker playing silence; past it the model is the answer.
STREAM_PROBE_MAX_S = 15.0
# Total silence a re-align may cost the zone — the lead *and* any acquisition
# after it, which is why it replaces STREAM_ACQUIRE_MAX_S rather than adding to
# it. Session start's budgets are the wrong shape here: nobody is listening
# when a session opens, where this lands mid-track. Sized to still measure the
# slowest device in the reference deployment (§3: ~6.3 s of pipeline, plus the
# settling window and a LOAD round trip) — past it the model is the answer.
STREAM_REALIGN_MAX_S = 12.0

SPECTRUM_FFT_N = 2048
SPECTRUM_BANDS = 48
SPECTRUM_FPS = 15                # display cadence; see _spectrum_feed on cost
SPECTRUM_F_LO = 25.0
SPECTRUM_F_HI = 18000.0
SPECTRUM_FLOOR_DB = -72.0

# The media block a session start accepts (SyncMediaBody). Named here because
# a zone stores one, and stored config must round-trip through the same
# vocabulary the start path reads. `items`/`start_index` are excluded on
# purpose — an explicit queue is one act of playback, not a standing choice.
MEDIA_FIELDS = ("url", "station_uuid", "source_id", "media_type", "kind",
                "title", "artwork_url", "artist", "loop", "owner")


_GENERATED = GeneratedSource()


def _is_client(player_id: str) -> bool:
    """A registered receiver client, reached on its own socket, not via Cast."""
    return (player_id or "").startswith(RECEIVER_PREFIX)


def _lan_ip() -> str:
    """The address LAN devices reach this host on. A UDP connect sends
    nothing; it only picks the interface the default route leaves by."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 9))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        return "127.0.0.1"


def _spectrum_watched() -> bool:
    """Whether a browser has the zone spectrum on screen (open-zone.md §A.1).
    Imported lazily and defensively: the feed is decoration, and a websocket
    layer that is absent or mid-reload must degrade to "no display" rather
    than raise into the session."""
    try:
        from routes.websocket_routes import manager
        return manager.watching("zone_spectrum")
    except Exception:
        return False


async def _broadcast_spectrum(payload: dict) -> None:
    try:
        from routes.websocket_routes import manager
        await manager.send_topic("zone_spectrum",
                                 {"type": "zone_spectrum", "payload": payload})
    except Exception:
        pass


async def _acall(fn, *args):
    """A sync callable as a coroutine, so it can be sent to another loop."""
    return fn(*args)


def _media_key(media: Optional[dict]) -> tuple:
    """Identity of a start request's media, for duplicate detection."""
    m = media or {}
    # An explicit list has no id of its own — without it, two different queues
    # collide and the second start is swallowed as a duplicate.
    items = tuple(str(r.get("source_id") or "") for r in (m.get("items") or []))
    return (str(m.get("kind") or "track").lower(),
            m.get("media_type") or "", m.get("source_id") or "",
            m.get("station_uuid") or "", (m.get("url") or "").strip(), items)


def _encode_s16(pcm: np.ndarray) -> bytes:
    """Interleaved s16le from float samples shaped ``(frames, CHANNELS)``."""
    return (np.clip(pcm, -0.98, 0.98) * 32767).astype("<i2").tobytes()


# Yielded by _pcm_stream where a receiver must drop what it holds from
# ``st.served`` on (_apply_flush); never reaches an HTTP fetch.
_FLUSH = object()


def _wav_header() -> bytes:
    """WAV header for an endless live stream (RIFF/data sizes maxed out —
    the default receiver treats it as unbounded)."""
    byte_rate = RATE * CHANNELS * 2
    return (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 1, CHANNELS, RATE,
                                    byte_rate, CHANNELS * 2, 16)
            + b"data" + struct.pack("<I", 0xFFFFFFFF))


class _SyncMessageController:
    """pychromecast controller for our custom namespace — created lazily so
    pychromecast stays an optional import (mirrors MediaService's approach)."""

    def __new__(cls):
        from pychromecast.controllers import BaseController

        class _Ctrl(BaseController):
            def __init__(self):
                super().__init__(SYNC_NAMESPACE)

            def receive_message(self, _message, _data):  # receiver → sender (unused)
                return True

            def push(self, payload: dict):
                self.send_message(payload)

        return _Ctrl()


class _Receiver:
    """One connected receiver WebSocket (== one Cast device running the app)."""

    def __init__(self, sid: str, ws):
        self.sid = sid
        self.ws = ws
        self.player_id: str = ""     # filled from the session's launch table
        self.name: str = ""
        self.stats: dict = {}
        self.connected_at = time.monotonic()


class _Stream:
    """Stream-mode per-device state (the default-receiver counterpart of
    _Receiver). ``pos`` is the (fractional) next timeline sample its WAV
    stream will serve; every deliberate timeline move (jump, slew, trim)
    must also be reflected in ``shift`` so the monitor's position estimate
    stays consistent."""

    def __init__(self, sid: str, player_id: str, name: str):
        self.sid = sid
        self.player_id = player_id
        self.name = name
        self.connected = False       # WAV stream currently being consumed
        self.gen = 0          # newest fetch wins (open-zone.md §A.5)
        self.pos: Optional[float] = None  # next timeline sample (fractional)
        self.start_pos: int = 0      # timeline sample of the first PCM byte
        self.shift: float = 0.0      # cumulative deliberate moves (samples)
        self.natural_lag: Optional[float] = None   # first stable lag (s)
        self.trim_ms: int = 0  # LATCHED for the session (open-zone.md §A.4)
        self.cooldown_until: float = 0.0   # skip polls until then after a jump
        self.resyncs: int = 0
        self.reconnects: int = 0     # control-socket resets seen this session
        self.reloads: int = 0        # receiver re-LOADs forced this session
        # Reloads since this device was last aligned, separate from the session
        # counter the UI reports: the ladder asks whether reloading still works
        # against the *current* target, which a re-align resets.
        self.reloads_since_align: int = 0
        # None, not 0.0: these gate a rung on elapsed time, and 0.0 reads as
        # "long ago" only because time.monotonic() is usually large. On a hub
        # inside its first minutes of uptime that suppresses the session's
        # first escalation, which is the one that matters (§7.1).
        self.last_reload: Optional[float] = None
        self.clamp_logged: float = 0.0     # rate-limit for the "not moved" warn
        # Last usable media time. A receiver out of PLAYING reports nothing,
        # which is silence the ladder cannot read as an error (_sweep_silent).
        self.last_lag_at: Optional[float] = None   # None = never seated
        # Interruption sensing: ``state`` is the last player_state seen,
        # ``interrupted_since`` is set when it stops being PLAYING and cleared
        # into ``interrupt_held`` when it returns, so the sweep sees both a
        # running interruption and one that ended between polls.
        # Parked is distinct from both: the provider cannot resolve the device
        # at all, so it is out of the group entirely (_park_stream).
        self.parked_since: Optional[float] = None
        self.park_probe_at: float = 0.0    # next resolution attempt
        self.park_probing: bool = False    # one probe in flight at a time
        self.parks: int = 0
        # A park is either absence or yielding (_yield_stream): "" for the
        # former, else "cast" or "input" for what took the device, with the
        # owner named in ``yield_reason`` and the start of its current free
        # run in ``free_since``.
        self.yield_kind: str = ""
        self.yield_reason: str = ""
        self.free_since: Optional[float] = None
        self.yields: int = 0
        # Input polling of a LinkPlay member (_sweep_inputs). ``input_mode``
        # is None for a device that is not LinkPlay or has not answered.
        self.input_check_at: float = 0.0
        self.input_checking: bool = False
        self.input_strikes: int = 0
        self.input_mode: Optional[int] = None
        self.input_owner: str = ""
        self.input_idle: bool = False       # on an idle TV input, so free to take
        self.input_learn_mode: Optional[int] = None   # last live candidate
        self.state: str = ""
        self.interrupted_since: Optional[float] = None
        self.interrupt_held: float = 0.0
        self.interrupts: int = 0
        self.last_interrupt_reload: Optional[float] = None
        # Pre-roll probe. ``opened_at`` is when this fetch began serving, which
        # is the origin the device's reported media time counts from, so
        # (now - opened_at) - ct is its whole pipeline latency.
        self.opened_at: Optional[float] = None
        self.preroll_frames: int = 0
        self.probe_hist: List[float] = []
        self.latency_s: float = 0.0
        # On a silent lead alone, being re-measured after a reload
        # (open-zone.md §7.5). Separate from OpenZone._preroll, which is the
        # whole zone. While set the generator serves the lead and the monitor
        # skips the device: every lag it could read describes the lead.
        self.probing: bool = False
        self.probe_task = None
        self.futile_steps: int = 0         # consecutive steps that did not take
        self.last_step_error: Optional[float] = None
        self.learn_lag: bool = True  # False once a re-align re-measured this
                                     # device: the lag it shows after a forced
                                     # LOAD is a re-acquisition figure, not the
                                     # device's natural startup latency, and
                                     # writing it to the model would seed every
                                     # future session with it (§7.2)
        self.stats: dict = {}
        self.rate_ppm: float = 0.0   # >0 = device clock slow, serve faster
        self.rate_prior: float = 0.0
        self.slew_ppm: float = 0.0   # rate the pending slew was issued at
        # No new slew until the pending one has been served and played out.
        # A hold on *deciding*, not on measuring: the drift fit adds deliberate
        # moves back (`moved_s`), so a slew in flight does not spoil it, and
        # skipping the poll outright would starve it (§7.2).
        self.slew_hold_until: float = 0.0
        self.slew_s: float = 0.0     # pending offset to slew away (s, >0 =
        self.moved_s: float = 0.0
        self.err_hist: List[float] = []   # recent poll errors, newest last
        # Changes between successive free-running lags: the sensor's noise,
        # clear of the loop's own moves. Kept across reloads.
        self.noise_hist: deque = deque(maxlen=STREAM_NOISE_POLLS)
        self.noise_prev: Optional[float] = None
        self.acquired: bool = False
        # Rejoining under silence (_join_gain): when the hold began, and
        # when its fade-in did.
        self.join_hold: Optional[float] = None
        self.join_fade: Optional[float] = None
        # Any media-time reading since the last LOAD. A device that never gave
        # one is not playing, and no re-align of the others can change that.
        self.heard_since_load: bool = False
        self.noplay_parks = 0
        # The one zone re-align a device that cannot be seated is allowed
        # before it is parked; cleared once it acquires or returns.
        self.join_realigned: bool = False
        self.inject: Optional[tuple] = None   # (timeline sample, wave)
        self.lag_hist: List[tuple] = []   # (t, lag+moved_s) for drift fitting
        self.fit_lost_at: float = 0.0
        self.precomp_s: float = 0.0  # model-predicted lag pre-compensation
        self.resampler = None
        # Transport: "http" is the default receiver pulling a WAV, "ws" the
        # custom receiver fed over its socket (open-zone.md §4.4a).
        self.transport: str = "http"
        self.http_fallback = False   # custom receiver never connected here
        self.ws = None
        self.ws_task = None
        self.ws_load = 0             # last start sent; a new one drops its buffer
        self.ws_hello_load = -1      # last start the receiver answered
        self.ws_report: Optional[dict] = None   # {"frame", "at", "state", "recv"}
        self.served = 0              # frames served on this load = media time
        # (served, pos, shift, moved_s, slew_s) at each block's start, so a
        # flush can rewind the reader to exactly where a cut frame was cut from.
        self.hist: deque = deque()
        self.flush_to: Optional[int] = None    # frame a skip cuts the receiver at
        self.flush_pos: Optional[float] = None  # ...and the reader position there

    @property
    def ladder(self) -> "_Ladder":
        """Thresholds for this device's sensor, which its transport decides."""
        return LADDER_RECEIVER if self.transport == "ws" else LADDER_CAST

    def note_noise(self, free_lag: float) -> None:
        """Take one lag reading with the deliberate moves added back."""
        if self.noise_prev is not None:
            self.noise_hist.append(abs(free_lag - self.noise_prev))
        self.noise_prev = free_lag

    def readings_needed(self) -> int:
        """How many readings a correction below the step is decided on."""
        n = len(self.noise_hist)
        if n < STREAM_NOISE_MIN_POLLS:
            return 3
        # Without the largest fifth, so a bad reading does not count as noise;
        # 1.27 takes that mean to one reading's sigma.
        kept = sorted(self.noise_hist)[:int(n * 0.8)]
        noise = 1.27 * sum(kept) / len(kept)
        if noise <= STREAM_NOISE_QUIET_S:
            return 3
        return min(round(3 * (noise / STREAM_AVG_NOISE_S) ** 2),
                   STREAM_AVG_MAX_POLLS)


def _lock_label(lock: dict) -> str:
    """How a lock reads where a yield's owner would: "locked", "locked until
    21:30", "locked — HDMI-ARC"."""
    out = "locked"
    until = (lock or {}).get("until")
    if until:
        out += f" until {datetime.fromtimestamp(float(until)).strftime('%H:%M')}"
    if (lock or {}).get("reason"):
        out += f" — {lock['reason']}"
    return out


class _ConnWatch:
    """Control-socket status listener for one Cast device."""

    __slots__ = ("st", "_dropped")

    def __init__(self, st: Optional[_Stream] = None):
        self.st = st
        self._dropped = False

    def new_connection_status(self, status) -> None:
        st = self.st
        state = getattr(status, "status", "") or ""
        if state in ("DISCONNECTED", "LOST", "FAILED", "FAILED_RESOLVE"):
            self._dropped = True
            return
        if state != "CONNECTED" or not self._dropped:
            return          # first connect of the session is not a RE-connect
        self._dropped = False
        if st is None:
            return
        st.reconnects += 1
        st.cooldown_until = max(st.cooldown_until,
                                time.monotonic() + STREAM_RECONNECT_GRACE_S)
        st.err_hist = []
        st.lag_hist = []
        st.fit_lost_at = time.monotonic()
        st.stats["reconnects"] = st.reconnects
        logger.info(f"Sync control socket reconnected: {st.name} — holding "
                    f"corrections {STREAM_RECONNECT_GRACE_S:.0f}s "
                    f"(reconnect #{st.reconnects})")


class OpenZone:
    def __init__(self, cast_provider, cfg: dict):
        cfg = cfg or {}
        self.cast = cast_provider                      # CastPlayerProvider
        # (player_id) -> PlayerProvider, so model identity can be asked of
        # whichever ecosystem owns the device rather than only of Cast. Unset
        # falls back to the Cast provider (_model_key).
        self._provider_resolver = None
        # async (host) -> owner name | None: what, other than a network
        # stream, holds this box's input (LinkPlay HDMI-ARC, optical, BT…).
        # Unset means every device is judged on its Cast state alone.
        self._input_resolver = None
        # async (host) -> {"mode", "owner", "input", "stale"} | None, and
        # (host, mode) -> bool: the per-poll reading and the record of the
        # mode a box reports while a zone plays on it (_check_input).
        self._input_reader = None
        self._input_claimer = None
        self._input_idle = None
        self._input_learner = None
        # The app's loop, when the engine runs on its own (zone_loop.py).
        # None means one shared loop, which is what the tests run on.
        self._main_loop: Optional[asyncio.AbstractEventLoop] = None
        self._spectrum_post = None      # last frame still in flight to the UI
        self._sample_buf: Dict[str, List[dict]] = {}   # group -> unwritten rows
        self._sample_flushed = time.monotonic()
        self.http_port = int(cfg.get("http_port", 8010))
        self.app_id = (cfg.get("app_id") or "").strip()
        self._trims_file = cfg.get("trims_file", "./data/cast_sync_trims.json")
        self._trims: Dict[str, int] = {
            k: int(v) for k, v in self._read_json(self._trims_file).items()}
        self._model_trims_file = cfg.get("model_trims_file",
                                         "./data/cast_sync_model_trims.json")
        self._model_trims: Dict[str, int] = {
            k: int(v) for k, v in self._read_json(self._model_trims_file).items()}
        self._model_trims_reconciled = False
        self._graph_file = cfg.get("trim_graph_file",
                                   "./data/cast_sync_trim_graph.json")
        self._graph = TrimGraph(
            lambda: self._read_json(self._graph_file),
            lambda d: self._write_json(self._graph_file, d))
        self._policy_file = cfg.get("policy_file",
                                    "./data/zone_device_policy.json")
        self._policies: Dict[str, dict] = self._read_json(self._policy_file)
        # Registered clients, by the id each generated for itself: the name is
        # theirs to change, the id never does (open-zone.md §4.4b).
        self._clients_file = cfg.get("receivers_file", "./data/zone_receivers.json")
        self._clients: Dict[str, dict] = self._read_json(self._clients_file)
        self._client_ws: Dict[str, object] = {}     # id -> live socket
        self._groups_file = cfg.get("groups_file", "./data/cast_sync_groups.json")
        self._groups: Dict[str, dict] = self._read_json(self._groups_file)
        # What each zone last played, for a play that names no source.
        self._last_file = cfg.get("last_file", "./data/cast_sync_last.json")
        self._last: Dict[str, dict] = self._read_json(self._last_file)
        self._active_group: str = ""               # gid of the running session
        self._session_media: Optional[dict] = None  # media of the running session
        self._conn_watch: Dict[str, _ConnWatch] = {}
        self._session_players: List[str] = []
        self._session_started_at: float = 0.0
        self._model_file = cfg.get("model_file", "./data/cast_sync_model.json")
        self._model: Dict[str, dict] = self._read_json(self._model_file)
        self._session_id: str = ""
        self._mic_device = cfg.get("mic_device") or None
        self._calibrating = False
        self._aligning: Optional[dict] = None      # by-ear session (§7.7)
        self._mic_cache: Optional[Tuple[float, dict]] = None

        self._source = _GENERATED
        self._resampler_kind = str(cfg.get("resampler", "rust"))
        # The delay line's depth ahead of the play point. The serve loop paces
        # readers `STREAM_AHEAD_S` behind it, so the ladder's whole forward step
        # authority is `source_delay_s - STREAM_AHEAD_S` — 2.8 s here, enough to
        # step away a loop stall of the size actually observed (§7.1). Costs 2 s
        # of group latency (music only, §10.2) and a longer prime. It does NOT
        # widen what a reload can fix: target_lag grows with delay_s, so the
        # term cancels out of that budget (_escalate_shortfall).
        self._source_delay_s = float(cfg.get("source_delay_s", 4.0))
        # Must span the delay plus the widest startup pre-compensation (§4.1),
        # ~9.8 s for a five-device group at the delay above.
        self._ring_capacity_s = float(cfg.get("ring_capacity_s", 20.0))
        self._crossfade_s = float(cfg.get("crossfade_s", 0.0))
        self._session_crossfade_s = self._crossfade_s
        self._eq_engine = None
        # async (media_type, source_id, owner) -> url. `owner` names the user
        # whose source account it resolves against; a zone outlives the request
        # that started it, so the row carries it rather than a principal.
        self._url_resolver = None
        self._queue_resolver = None    # async (media_type, kind, id, owner) -> [items]
        self._queue: List[dict] = []
        self._queue_pos = 0
        self._trim_learn_tasks: Dict[str, asyncio.Task] = {}
        self._fade_start: Optional[float] = None

        self._http_server = None                       # uvicorn.Server
        self._http_task: Optional[asyncio.Task] = None
        # Last now-playing pushed to the custom receivers, as (queue position,
        # timeline origin). The origin is in the key because an item can repeat
        # at the same position — a one-track loop is the same row starting
        # again, and its screens should say so.
        self._now_key: Optional[tuple] = None
        self._auto_stop: Optional[asyncio.Task] = None
        self._duration_s: int = 0                      # 0 = run until stopped
        self._launch_tasks: List[asyncio.Task] = []

        self.running = False
        self._session_lock = asyncio.Lock()
        self._epoch: float = 0.0
        self._receivers: Dict[str, _Receiver] = {}     # sid -> _Receiver
        self._pending: Dict[str, dict] = {}            # sid -> {player_id, name}
        self._controllers: Dict[str, object] = {}      # cast uuid -> controller
        self._streams: Dict[str, _Stream] = {}         # sid -> _Stream
        self._monitor: Optional[asyncio.Task] = None
        models = cfg.get("live_art_models", LIVE_ART_MODELS)
        self._live_art_models = tuple(str(m).lower() for m in (models or ()))
        self._art_task: Optional[asyncio.Task] = None
        self._art_urls: Dict[str, str] = {}     # stream URL -> its art URL
        # (key, content type, bytes) of the cover the zone is hearing now.
        self._art_now: Optional[tuple] = None
        self._spectrum: Optional[asyncio.Task] = None
        self._target_lag: Optional[float] = None       # common lag target (s)
        self._realigning: bool = False                 # _realign_group in flight
        self._last_realign: Optional[float] = None   # see _Stream.last_reload
        self._realign_log: List[float] = []   # since the zone last locked
        self._starve_logged = 0.0
        self._target_warned = 0.0
        # Bounds on deriving _target_lag: nothing before _target_wait_until,
        # and after _acquire_deadline take whatever has reported. Both are set
        # at session start and again by _realign_group.
        self._target_wait_until: float = 0.0
        self._acquire_deadline: float = 0.0
        # Pre-roll: every reader is unseated and every device is playing a
        # silent lead while the delay line fills (_preroll_probe).
        self._preroll: bool = False
        self._preroll_task: Optional[asyncio.Task] = None
        self._preroll_target_s: float = 0.0
        # The pre-roll is a re-align's, not a session start's: the delay line is
        # already full, the readings must not teach the model, and readers hold
        # a stale seat rather than none (_realign_group).
        self._preroll_realign: bool = False
        # Origin of the acquisition budget. Not the epoch: a pre-roll that did
        # its job would have spent half of that budget before content started.
        self._acquire_from: float = 0.0
        # How long that budget runs. A re-align narrows it and starts it at the
        # re-align rather than at the end of the lead, so the two phases share
        # one bound instead of each getting its own (_realign_group).
        self._acquire_max_s: float = STREAM_ACQUIRE_MAX_S

    def start(self):
        """Bring up the plain-HTTP receiver/WS listener (idempotent)."""
        if self._http_task is not None:
            return
        import uvicorn
        config = uvicorn.Config(
            self._build_http_app(), host="0.0.0.0", port=self.http_port,
            log_level="warning", lifespan="off",
        )
        self._http_server = uvicorn.Server(config)
        self._http_task = asyncio.create_task(self._http_server.serve())
        logger.info(f"OpenZone HTTP listener on :{self.http_port} "
                    f"(receiver at /cast/sync_receiver.html)")

    def stop(self):
        if self.running:
            asyncio.ensure_future(self.stop_session())
        if self._http_server is not None:
            self._http_server.should_exit = True
        self._http_task = None
        if _sdb is not None:
            _sdb.close_all()

    async def _on_main(self, coro):
        """Await ``coro`` on the app's loop. The Cast connect lock, LinkPlay's
        HTTP session, the source resolvers and the UI websockets are bound to
        that loop (open-zone.md §A.1)."""
        loop = self._main_loop
        if loop is None or loop is asyncio.get_running_loop():
            return await coro
        return await asyncio.wrap_future(
            asyncio.run_coroutine_threadsafe(coro, loop))

    def _post_main(self, coro):
        """Fire ``coro`` on the app's loop without waiting for it."""
        loop = self._main_loop
        if loop is None or loop is asyncio.get_running_loop():
            return asyncio.ensure_future(coro)
        return asyncio.run_coroutine_threadsafe(coro, loop)

    def set_eq_engine(self, engine) -> None:
        self._eq_engine = engine

    def set_url_resolver(self, fn) -> None:
        """``async (media_type, source_id, owner) -> url`` for sources whose URLs
        expire. Wired by MediaService; absent means URL-only sources."""
        self._url_resolver = fn

    def set_queue_resolver(self, fn) -> None:
        """``async (media_type, kind, id) -> [MediaItem-ish dicts]``, which is
        what makes a Tidal album, playlist, mix or artist playable to a zone
        rather than just a single track. Wired by MediaService."""
        self._queue_resolver = fn

    def now_playing(self) -> dict:
        """The item a zone is currently on, for the UI and the Cast display.
        ``position_ms`` is where the group *hears*, not where the decoder is,
        so it is comparable with any other player's."""
        q, i = self._queue, self._queue_pos
        item = q[i] if 0 <= i < len(q) else {}
        duration_ms = int(item.get("duration_ms") or 0)
        pos_s = self._source.item_position_s() if self.running else None
        position_ms = int(max(0.0, pos_s) * 1000) if pos_s is not None else 0
        if duration_ms:
            position_ms = min(position_ms, duration_ms)
        return {"title": item.get("title", ""), "artist": item.get("artist", ""),
                "artwork_url": item.get("artwork_url", ""),
                "source_id": item.get("source_id", ""),
                "media_type": (item.get("media_type")
                               or (self._session_media or {}).get("media_type", "")),
                "duration_ms": duration_ms, "position_ms": position_ms,
                "index": i if q else 0, "count": len(q)}

    async def extend_queue(self, group_id: str, rows: List[dict],
                           after: List[str]) -> dict:
        """Add rows to the end of the queue being played. ``after`` is the
        source ids the caller thinks it holds: rows meant for another queue
        are refused."""
        if not self.running or self._active_group != group_id:
            return {"success": False, "error": "That zone is not playing"}
        if [r.get("source_id") or "" for r in self._queue] != list(after):
            return {"success": False, "other": True,
                    "error": "That zone is playing something else"}
        self._queue.extend(dict(r) for r in rows)
        # What a resume, after a stop or a restart, starts from.
        self._session_media = {**(self._session_media or {}),
                               "items": [dict(r) for r in self._queue]}
        return {"success": True, "count": len(self._queue)}

    async def skip_to(self, index: int) -> dict:
        """Move the zone's queue to ``index`` and re-cut the timeline there.
        The target is spliced in just ahead of the furthest reader once its
        head is decoded — open-zone.md §4.1b."""
        if not self.running:
            return {"success": False, "error": "This zone is not playing"}
        n = len(self._queue)
        if not n:
            return {"success": False, "error": "This zone has no queue to move through"}
        if not 0 <= index < n:
            return {"success": False,
                    "error": f"No item {index + 1} in a queue of {n}"}
        if index == self._queue_pos:
            return {"success": True, "index": index, "unchanged": True}
        previous, self._queue_pos = self._queue_pos, index
        if not self._source.skip():
            self._queue_pos = previous
            return {"success": False,
                    "error": "This zone's source cannot be skipped"}
        logger.info(f"Zone queue moved {previous + 1} → {index + 1} of {n}")
        return {"success": True, "index": index}

    def set_input_resolver(self, fn) -> None:
        """Supply ``async (host) -> owner | None`` naming what holds a device's
        input when it is not the network — the one thing a Cast receiver
        cannot report about itself (_foreign_owner)."""
        self._input_resolver = fn

    def set_input_reader(self, reader, learner=None) -> None:
        """Supply the per-poll input reading for a running session
        (_sweep_inputs), and optionally a learner told which mode a box
        reports while the zone is audibly playing on it."""
        self._input_reader = reader
        self._input_learner = learner

    def set_input_claimer(self, fn) -> None:
        """Supply ``async (host) -> input taken from | "" | None`` that puts a
        box on its network input (_claim_input)."""
        self._input_claimer = fn

    def set_input_idle(self, fn) -> None:
        """Supply ``async (host) -> bool``: a TV input nothing is playing
        through, which ``auto`` takes as free (_foreign_owner)."""
        self._input_idle = fn

    def set_provider_resolver(self, resolver) -> None:
        """Supply ``(player_id) -> PlayerProvider`` so model identity, and the
        trim defaults keyed on it, work for every ecosystem in a zone."""
        self._provider_resolver = resolver

    def _provider_for(self, player_id: str) -> object:
        """The provider that owns this id, or None.

        A resolver that answers None is saying no ecosystem here claims the
        id, which is not the same as having no resolver: falling back to Cast
        on that would hand an unknown prefix Cast's capabilities, and a zone
        would admit a device nothing can drive or measure.
        """
        resolve = self._provider_resolver
        if resolve is None:
            return getattr(self, "cast", None)
        try:
            return resolve(player_id)
        except Exception:
            return None

    def _zone_capable(self, player_id: str) -> bool:
        """Whether a zone can drive this device at all.

        A member has to be one the engine can both serve and measure, which is
        a property of its ecosystem rather than of the id. Asking the provider
        keeps the answer in one place as more of them learn to carry a
        timeline; a prefix test here would have to be edited to match and
        silently drops whatever it has not heard of.
        """
        prov = self._provider_for(player_id)
        if _is_client(player_id) and not self._client_paired(player_id):
            return False          # admitted by pairing, not by connecting
        return bool(getattr(prov, "zone_transport", False))

    def _device_key(self, player_id: str) -> str:
        try:
            get = getattr(self._provider_for(player_id), "device_key", None)
            return get(player_id) if callable(get) else ""
        except Exception:
            return ""

    def _sibling_trim(self, player_id: str) -> Optional[int]:
        """An explicit trim set on the same physical box under another
        ecosystem's id.

        One speaker can answer two providers at once, and then the trim a
        listener set on it through one is invisible to the other — the same
        hardware, aligned twice, learned twice, and disagreeing with itself.
        The output pipeline it describes belongs to the box, not to the
        protocol the box was reached through.
        """
        key = self._device_key(player_id)
        if not key:
            return None
        for pid, trim in self._trims.items():
            if pid != player_id and self._device_key(pid) == key:
                return int(trim)
        return None

    def _model_key(self, player_id: str) -> str:
        try:
            get = getattr(self._provider_for(player_id), "model_key", None)
            return get(player_id) if callable(get) else ""
        except Exception:
            return ""

    def _reconcile_model_trims(self) -> None:
        """Fold legacy ``cast_type/model`` model-trim keys onto the model name.

        The key used to prefix cast_type, which mDNS reports inconsistently, so
        one physical device could write under two keys (open-zone.md §7.4).
        Runs once per process at session start, not at load: the tiebreak needs
        discovery up.

        One legacy value carries over. Several: an explicit per-device trim on
        a unit of that model decides, being a value the listener set
        deliberately. Failing that, values agreeing within
        ``TRIM_MODEL_AGREE_MS`` collapse to their median and the rest are
        dropped — contradictory evidence is the case §7.4 abandons the default
        for. Explicit per-device trims are untouched either way."""
        if self._model_trims_reconciled:
            return
        self._model_trims_reconciled = True
        if not any("/" in k for k in self._model_trims):
            return
        explicit: Dict[str, List[int]] = {}
        for pid, val in self._trims.items():
            key = self._model_key(pid)
            if key:
                explicit.setdefault(key, []).append(int(val))

        folded: Dict[str, List[int]] = {}
        for key, val in self._model_trims.items():
            folded.setdefault(key.split("/", 1)[-1].strip() or key,
                              []).append(int(val))

        out: Dict[str, int] = {}
        for model, vals in folded.items():
            uniq = sorted(set(vals))
            if len(uniq) == 1:
                out[model] = uniq[0]
                continue
            owned = explicit.get(model) or []
            match = [v for v in uniq
                     if any(abs(v - e) <= TRIM_MODEL_AGREE_MS for e in owned)]
            if len(set(match)) == 1:
                out[model] = match[0]
                logger.info(
                    f"Model trim for '{model}' resolved to {match[0]:+d} ms "
                    f"from {', '.join(f'{v:+d}' for v in uniq)} — the value a "
                    f"unit of this model is explicitly trimmed to")
            elif max(uniq) - min(uniq) <= TRIM_MODEL_AGREE_MS:
                out[model] = int(round(self._median([float(v) for v in uniq])))
            else:
                logger.warning(
                    f"Model trim for '{model}' dropped: the store held "
                    f"{', '.join(f'{v:+d}' for v in uniq)} ms under different "
                    f"cast_type keys for one model, and nothing decides between "
                    f"them — per-device trims are unaffected")
        if out != self._model_trims:
            self._model_trims = out
            self._write_json(self._model_trims_file, out)
            self._graph.invalidate()

    def trim_ms(self, player_id: str) -> int:
        """Effective trim: an explicit per-device value, else whatever this
        model has been found to need on this network, else the shipped prior
        for the model, else nothing.

        Direct beats derived beats shipped. The prior stays reachable after
        ``_learn_model_trim`` drops a disputed model: that dispute is between
        units each carrying an explicit trim, which this never sees, while an
        untrimmed unit still has the hardware constant to start from.
        """
        if player_id in self._trims:
            return int(self._trims[player_id])
        sibling = self._sibling_trim(player_id)
        if sibling is not None:
            return sibling
        key = self._model_key(player_id)
        if not key:
            return 0
        learned = self._model_trims.get(key)
        if learned is not None:
            return int(learned)
        derived = self._solve_graph().get(key)
        if derived is not None:
            return int(derived)
        return _seed.trim_ms(key)

    def _solve_graph(self) -> Dict[str, int]:
        """Absolutes the trim graph implies, pinned to what this network has
        learned and, failing that, to the shipped table (open-zone.md §7.6)."""
        priors = {m: v for m in self._graph.models()
                  if m not in self._model_trims and (v := _seed.trim_ms(m))}
        return self._graph.solve(dict(self._model_trims), priors)

    def _learn_model_trim(self, player_id: str, trim_ms: int) -> None:
        """Record a settled trim against the device's model."""
        key = self._model_key(player_id)
        if not key:
            return
        task = self._trim_learn_tasks.pop(key, None)
        if task is not None:
            task.cancel()

        async def _settle():
            try:
                await asyncio.sleep(STREAM_TRIM_SETTLE_S)
            except asyncio.CancelledError:
                return
            self._trim_learn_tasks.pop(key, None)
            # Explicit trims only: an effective one the graph supplied would
            # feed its own output back in (trim_graph.observe_session).
            self._graph.observe_session(
                [(self._model_key(pid), int(self._trims[pid]))
                 for pid in self._session_players if pid in self._trims])
            peers = [int(v) for pid, v in self._trims.items()
                     if pid != player_id and self._model_key(pid) == key]
            disputed = [v for v in peers if abs(v - trim_ms) > TRIM_MODEL_AGREE_MS]
            if disputed:
                if self._model_trims.pop(key, None) is not None:
                    self._write_json(self._model_trims_file, self._model_trims)
                    self._graph.invalidate()
                logger.info(
                    f"Model trim for '{key}' dropped: units disagree "
                    f"({trim_ms:+d} ms vs {', '.join(f'{v:+d}' for v in disputed)} ms) "
                    f"— this trim is positional, not a property of the hardware")
                return
            if self._model_trims.get(key) == trim_ms:
                return
            self._model_trims[key] = int(trim_ms)
            self._write_json(self._model_trims_file, self._model_trims)
            self._graph.invalidate()   # graph unchanged, its pinning is not
            logger.info(f"Learned trim {trim_ms:+d} ms for model '{key}' — new "
                        f"devices of this model will start pre-aligned")

        self._trim_learn_tasks[key] = asyncio.create_task(_settle())

    def session_snapshot(self) -> dict:
        """What it would take to stand this session back up, or {} when idle."""
        if not self.running or not self._streams:
            return {}
        media = self._session_media
        if media and media.get("items"):
            # Resume where the queue got to, not where it was told to start.
            media = {**media, "start_index": self._queue_pos}
        snap = {
            "group_id": self._active_group,
            "player_ids": [st.player_id for st in self._streams.values()],
            "media": media,
        }
        if self._duration_s:
            elapsed = time.monotonic() - self._epoch
            snap["remaining_s"] = max(0, int(self._duration_s - elapsed))
        return snap

    def _remember_last(self) -> None:
        """Keep what a zone was playing when it stopped, queue position
        included, so playing it again without naming a source carries on."""
        gid = self._active_group
        media = self.session_snapshot().get("media") if gid else None
        if not media:
            return
        media = dict(media)
        if media.get("station_uuid"):
            media.pop("url", None)     # directory URLs move; resolved at start
        if self._last.get(gid) != media:
            self._last[gid] = media
            self._write_json(self._last_file, self._last)

    def last_media(self, group_id: str) -> Optional[dict]:
        """The media block this zone last played, or None."""
        return self._last.get(group_id) or None

    async def resume_session(self, rec: dict, age_s: float) -> bool:
        """Re-launch a session that a restart interrupted."""
        if self.running or not rec:
            return False
        remaining = rec.get("remaining_s")
        if remaining is not None:
            remaining = int(remaining - age_s)
            if remaining <= 5:
                logger.info("Not resuming sync session — its window had expired")
                return False
        players = rec.get("player_ids") or []
        gid = rec.get("group_id") or ""
        if not gid and not players:
            return False
        logger.info(f"Resuming sync session after restart ({age_s:.0f}s gap)")
        res = await self.start_session(players if not gid else None,
                                       group_id=gid,
                                       duration_s=int(remaining or 0),
                                       media=rec.get("media"))
        if not res.get("success"):
            logger.warning(f"Sync session resume failed: {res.get('error')}")
        return bool(res.get("success"))

    async def _build_source(self, media: Optional[dict], group_id: str):
        """Master timeline for this session: real media when given, else the
        generated test signal. Failing to open the media is reported rather
        than silently falling back — a group playing a test tone when the user
        asked for a station is worse than an error."""
        media = dict(media or {})
        provider = None
        self._queue, self._queue_pos = [], 0
        stype, sid = media.get("media_type") or "", media.get("source_id") or ""
        # Whose source account this block plays on. A row may name its own —
        # a queue can mix accounts — and falls back to the block's.
        owner = media.get("owner") or ""
        kind = (media.get("kind") or "track").strip() or "track"
        loop_forever = bool(media.get("loop"))
        rows = media.get("items") or []
        if (sid or rows) and self._url_resolver is not None:
            if rows:
                # Order settled by the caller (shuffle/repeat already applied).
                self._queue = [dict(r) for r in rows
                               if r.get("source_id") or r.get("url")]
                if not self._queue:
                    return None, "that queue has no playable items"
                start = int(media.get("start_index") or 0)
                self._queue_pos = start if 0 <= start < len(self._queue) else 0
            elif kind != "track" and self._queue_resolver is not None:
                try:
                    self._queue = list(await self._on_main(self._queue_resolver(
                        stype, kind, sid, owner)))
                except Exception as e:
                    return None, f"could not open {kind}: {e}"
                if not self._queue:
                    return None, (f"that {kind} is empty, unavailable, or needs "
                                  f"a signed-in {stype or 'source'} account")
            else:
                self._queue = [{"source_id": sid,
                                "title": (media.get("title") or "").strip(),
                                "artwork_url": media.get("artwork_url") or "",
                                "owner": owner}]

            async def resolve(item: dict) -> str:
                # Mixed queues: an item's own media_type wins over the block's.
                sub = item.get("source_id") or ""
                if not sub:
                    return item.get("url") or ""
                return await self._on_main(self._url_resolver(
                    item.get("media_type") or stype,
                    sub, item.get("owner") or owner)) or ""

            async def provider(last_rc=None):
                # 0 = the item played out, so step on; anything else (a fault,
                # a skip) re-resolves where the cursor already is.
                if last_rc == 0:
                    self._queue_pos += 1
                    if self._queue_pos >= len(self._queue):
                        if not loop_forever:
                            return ""
                        self._queue_pos = 0
                item = self._queue[self._queue_pos]
                url = await resolve(item)
                if not url:
                    return ""
                return {"url": url, "title": item.get("title") or ""}

            async def next_item():
                """The successor, resolved without moving the cursor."""
                at = self._queue_pos
                i = at + 1
                if i >= len(self._queue):
                    if not loop_forever:
                        return None
                    i = 0
                item = self._queue[i]
                url = await resolve(item)
                if not url:
                    return None
                return {"url": url, "title": item.get("title") or "",
                        "index": i, "from": at}

            def advance(rec: dict) -> bool:
                if self._queue_pos != rec.get("from"):
                    return False         # a skip moved the cursor meanwhile
                self._queue_pos = rec["index"]
                return True

            def item_duration():
                q, i = self._queue, self._queue_pos
                ms = (q[i].get("duration_ms") or 0) if 0 <= i < len(q) else 0
                return ms / 1000.0 if ms else None

            try:
                first = await provider()
            except Exception as e:
                return None, f"could not resolve {stype or 'source'}: {e}"
            media["url"] = (first or {}).get("url") if isinstance(first, dict) else first
            if not media["url"]:
                return None, (f"{stype or 'source'} returned no playable stream "
                              f"(is the account still signed in?)")
            media.setdefault("title", "")
            media["title"] = (media["title"]
                              or self._queue[self._queue_pos].get("title") or "")
        if not media or not (media.get("url") or "").strip():
            return _GENERATED, ""
        chain = None
        if self._eq_engine is not None:
            try:
                chain = self._eq_engine.make_chain(f"syncgroup:{group_id}")
            except Exception as e:
                logger.debug(f"Sync EQ chain unavailable: {e}")
        queued = provider is not None
        src = MediaSource(media["url"].strip(), self._epoch,
                          delay_s=self._source_delay_s,
                          capacity_s=self._ring_capacity_s, eq_chain=chain,
                          # A queue repeats at its seams; ffmpeg's own loop
                          # would repeat its first item forever instead.
                          loop_forever=loop_forever and not queued,
                          title=(media.get("title") or "").strip(),
                          url_provider=provider,
                          crossfade_s=self._session_crossfade_s,
                          reader_pos=self._reader_head,
                          next_provider=next_item if queued else None,
                          before_splice=self._flush_receivers,
                          advance=advance if queued else None,
                          item_duration=item_duration if queued else None)
        try:
            await src.start()
        except Exception as e:
            await src.close()
            return None, str(e)
        return src, ""

    async def _prime_source(self, max_precomp_s: float) -> None:
        """Fill the delay line before any device reads from it."""
        src = self._source
        if src is _GENERATED:
            return
        target = src.delay_s + max(0.0, max_precomp_s)
        if await src.prime(timeout=target + 3.0, target_s=target):
            logger.info(f"Sync source primed {target:.1f}s of timeline")
        else:
            logger.warning(
                f"Sync source primed only {src.buffered_s():.1f}s of the "
                f"{target:.1f}s needed — expect silence at session start")

    def _reader_head(self) -> Optional[int]:
        """Furthest-ahead device read position in timeline samples, for the
        source's rework budget (open-zone.md §4.1a). None = nothing reading."""
        heads = [st.flush_pos if st.flush_to is not None else st.pos
                 for st in self._streams.values() if st.pos is not None]
        return max(heads) if heads else None

    def _reader_ceiling(self, source) -> float:
        """The furthest a reader may be seated or stepped, in timeline samples.
        Two bounds, tighter wins (open-zone.md §A.2).

        **The write head, less STREAM_HEAD_GUARD_S.** A reader on the bare head
        overtakes it every block, and ``sync_source._gap_close`` covers the
        overtake with silence in the timeline the *whole zone* reads — a latch
        the ladder cannot even see, since the device's buffer absorbs the step
        and it goes on reporting an on-target lag.

        **The play point.** A reader past it has no decoded headroom left, so
        the next decoder hiccup puts it past the head regardless of the guard.

        A closed-form source has neither: there is no head to overtake and no
        decoder to hiccup, and with ``delay_s`` 0 its readers sit past the play
        point by design, so either bound would refuse every correction.
        """
        if getattr(source, "closed_form", False):
            return float("inf")
        play_now = (time.monotonic() - self._epoch) * RATE
        _latest = getattr(source, "latest_sample", None)
        if not callable(_latest):
            return play_now
        return min(play_now,
                   _latest() - _rs.READ_MARGIN - RATE * STREAM_HEAD_GUARD_S)

    def _source_starving(self) -> bool:
        """The write head is behind the play point: the source, not any device,
        is short of audio (open-zone.md §7.1)."""
        src = self._source
        if src is None or getattr(src, "closed_form", False):
            return False
        latest = getattr(src, "latest_sample", None)
        if not callable(latest):
            return False
        return latest() < (time.monotonic() - self._epoch) * RATE

    def _target_lag_cap(self) -> float:
        """Deepest target the delay line can seat every present device against.

        A device is seated ``target - latency`` behind the play point, and the
        oldest resident sample is ``capacity - delay_s`` behind it, so the
        fastest device binds (open-zone.md §A.2).
        """
        lats = [st.latency_s for st in self._streams.values()
                if st.parked_since is None and st.latency_s > 0.0]
        fastest = min(lats) if lats else 0.0
        return max(self._source.delay_s,
                   self._ring_capacity_s - self._source.delay_s
                   - STREAM_AHEAD_S - _src.XFADE_READER_MARGIN_S + fastest)

    def _bounded_target(self, lags: Dict[str, float]) -> Optional[float]:
        """The group's target lag from the readings the delay line can serve,
        or None if there are none (open-zone.md §7.3, §A.2).

        ``max(lag) + margin`` is the target every other device is then
        pre-compensated onto. A reading past the cap is not a device this zone
        can serve, so it is left out and left to the ladder: clamping the
        target onto the cap instead seats no fast speaker at all.
        """
        cap = self._target_lag_cap()
        fit = {sid: lag for sid, lag in lags.items()
               if lag + STREAM_LAG_MARGIN_S <= cap}
        if len(fit) < len(lags):
            now = time.monotonic()
            if now - self._target_warned > STREAM_CLAMP_LOG_EVERY_S:
                self._target_warned = now
                over = ", ".join(
                    f"{self._stream_name(sid)} {lag:.1f}s"
                    for sid, lag in sorted(lags.items(), key=lambda kv: -kv[1])
                    if sid not in fit)
                logger.warning(
                    f"Sync stream target ignores {over}: past the {cap:.2f}s "
                    f"this {self._ring_capacity_s:.0f}s delay line can seat "
                    f"against; leaving those to the correction ladder")
        if not fit:
            return None
        return max(fit.values()) + STREAM_LAG_MARGIN_S

    def _stream_name(self, sid: str) -> str:
        st = self._streams.get(sid)
        return st.name if st is not None else sid

    def _sane_probe(self, st: _Stream, measured: float) -> Tuple[float, bool]:
        """What to seat this load from, and whether it may be learned
        (open-zone.md §7.3).

        ``latency = (now - opened_at) - reported media time`` reads a deep
        pipeline and a device that took seconds to begin playing as the same
        number, and for seating they *are* the same: the stream is paced to
        real time, so a late start is never made up and the device stays that
        far behind for the life of the load. The reading is therefore the
        seat, whichever it was.

        The model is a different question — what this hardware does when it
        starts cleanly — and a slow start is not that. So a reading several
        times the learned floor seats this load and is kept out of the model.

        The one reading not seated from is one the delay line could not serve
        the rest of the zone against: that device is seated from the model and
        left to the ladder, rather than setting everyone's geometry.

        Returns ``(latency, learn)``.
        """
        m = self._model.get(st.player_id, {})
        learned = m.get("probe_floor_s", m.get("probe_s"))
        if (learned is None or measured <= PROBE_MODEL_MIN_S
                or measured <= learned * PROBE_MODEL_FACTOR):
            return measured, True
        reach = (self._target_lag_cap() - self._source.delay_s
                 - STREAM_LAG_MARGIN_S)
        if measured > reach:
            logger.warning(
                f"OpenZone {st.name} probed {measured * 1000:.0f} ms, past the "
                f"{reach * 1000:.0f} ms this delay line can hold the zone back "
                f"for — seating from the learned {learned * 1000:.0f} ms and "
                f"leaving it to the correction ladder")
            return learned, False
        logger.info(
            f"OpenZone {st.name} probed {measured * 1000:.0f} ms against a "
            f"learned {learned * 1000:.0f} ms — a slow start: seated where it "
            f"measured, not learned")
        return measured, False

    def _slew_cooldown_s(self, st: _Stream) -> float:
        """How long a fast slew needs before its effect can be read back
        (open-zone.md §7.1).

        A slew is applied to the *stream*; it reaches the listener only once
        the stream has been served and the device's own pipeline has played it
        out. Re-deciding before then reads the very error the slew was issued
        for — the correction is in flight, not yet in the sound — and issues
        it again; the two together overshoot, the next poll reverses, and the
        device hunts instead of converging.

        Only the portion above the fast threshold is waited for. Below it the
        remainder drains at the gentle rate by design, and the branch that
        owns that case does not issue another fast slew.
        """
        ppm = st.slew_ppm or STREAM_SLEW_FAST_PPM
        drain = abs(st.slew_s) / (ppm / 1e6)
        return min(STREAM_COOLDOWN_MAX_S,
                   drain + st.latency_s + STREAM_POLL_S)

    def _seat_fits(self, st: _Stream, precomp_s: float) -> bool:
        """Whether a reader at this pre-compensation lands inside the delay
        line, rather than being clamped to its edge (open-zone.md §A.2)."""
        trim = int(st.trim_ms * RATE / 1000)
        pos = (int((time.monotonic() - self._epoch - self._source.delay_s)
                   * RATE) - trim - int(precomp_s * RATE))
        return (self._source.earliest_sample() + _rs.READ_MARGIN
                <= pos <= self._reader_ceiling(self._source))

    def _step_cooldown_s(self, lag: Optional[float] = None) -> float:
        """How long to ignore a device's polls after moving its reader
        (open-zone.md §7.1).

        The device reveals a step only after draining what it had buffered, so
        a shorter cooldown leaves pre-step readings in the median window and
        they re-authorise the step that produced them. What it holds is *its
        own* lag — a device the ladder moves is behind by `error` and so holds
        `target + error` — hence the reading that authorised the move, not the
        group target. Capped so one wrong reading cannot blind the ladder for
        as long as it was wrong.
        """
        observed = max(self._target_lag or 0.0, lag or 0.0)
        return min(STREAM_COOLDOWN_MAX_S,
                   max(STREAM_COOLDOWN_S, observed + STREAM_POLL_S))

    def _crossfade_max(self) -> float:
        """Ceiling advertised to the UI: the write head runs ``delay`` ahead of
        the play point and the furthest reader ``delay - STREAM_AHEAD_S``
        behind it, and a successor decoded ahead spends none of the gap
        resolving. Still decided per seam against measured headroom
        (open-zone.md §4.1a)."""
        return max(0.0, 2 * self._source_delay_s - STREAM_AHEAD_S
                   - _src.XFADE_READER_MARGIN_S - _src.XFADE_GUARD_S)

    async def start_session(self, player_ids: Optional[List[str]] = None,
                            group_id: str = "", duration_s: int = 0,
                            media: Optional[dict] = None,
                            crossfade_s: Optional[float] = None) -> dict:
        async with self._session_lock:
            return await self._start_session_locked(
                player_ids, group_id, duration_s, media, crossfade_s)

    async def _start_session_locked(self, player_ids: Optional[List[str]],
                                    group_id: str, duration_s: int,
                                    media: Optional[dict],
                                    crossfade_s: Optional[float]) -> dict:
        if group_id:
            group = self._groups.get(group_id)
            if not group:
                return {"success": False, "error": "Unknown sync group"}
            player_ids = group.get("members", [])
        if not player_ids:
            return {"success": False, "error": "No players to start"}
        if (self.running
                and self._active_group == group_id
                and sorted(player_ids) == sorted(self._session_players)
                and _media_key(media) == _media_key(self._session_media)
                and time.monotonic() - self._session_started_at < START_DEDUPE_S):
            logger.info("Duplicate sync start ignored — same request "
                        f"{time.monotonic() - self._session_started_at:.1f}s "
                        "after the session it asks for started")
            return {"success": True, "duplicate": True,
                    "launched": [{"player_id": i["player_id"],
                                  "name": i["name"], "sid": sid}
                                 for sid, i in self._pending.items()],
                    "errors": {},
                    "mode": "stream" if not self.app_id else "receiver",
                    "source": self._source.kind,
                    "duration_s": self._duration_s}
        if self.running:
            await self._stop_session_locked()
        self._active_group = group_id
        self._session_players = list(player_ids)
        # One engine either way; the custom receiver is a transport for it.
        receiver = bool(self.app_id)
        self._session_id = uuid_mod.uuid4().hex[:8]
        self._duration_s = max(0, int(duration_s or 0))
        self._session_crossfade_s = (
            self._crossfade_s if crossfade_s is None
            else min(max(float(crossfade_s), 0.0), self._crossfade_max()))

        # Needs discovery, so it cannot run at construction; once per
        # process, before any trim is latched into a stream.
        self._reconcile_model_trims()

        if _sdb is not None:
            try:
                db_model = await asyncio.to_thread(_sdb.query_device_model)
                for pid, m in db_model.items():
                    self._model[pid] = {**self._model.get(pid, {}), **m}
            except Exception as e:
                logger.debug(f"Sync model DB load failed (using JSON model): {e}")

        self._epoch = time.monotonic()
        self._now_key = None
        self._receivers = {}
        self._streams = {}
        self._pending = {}
        self._target_lag = None
        self._realigning = False
        self._last_realign = None
        self._realign_log = []
        self._target_wait_until = 0.0
        self._acquire_deadline = self._epoch + 25
        self._acquire_from = self._epoch
        self._acquire_max_s = STREAM_ACQUIRE_MAX_S   # not a re-align's budget
        self._preroll = False
        self._preroll_realign = False
        self._fade_start = None      # every session re-acquires under silence
        source, err = await self._build_source(media, group_id)
        if source is None:
            self._active_group = ""
            return {"success": False, "error": f"Could not open media: {err}"}
        self._source = source
        self._session_media = media or None
        self.running = True
        self._session_started_at = time.monotonic()

        model_target = None
        model_lags = {pid: self._model.get(pid, {}).get("lag_s")
                      for pid in player_ids}
        if all(v is not None for v in model_lags.values()):
            model_target = max(model_lags.values()) + STREAM_LAG_MARGIN_S
        max_precomp = max((max(0.0, (model_target or 0.0) - (lag or 0.0))
                           for lag in model_lags.values()), default=0.0)
        # The probe's own readings from previous sessions size the lead the
        # delay line must hold before content can start: they measure the
        # same spread, without the target lag's common term. Only a seed —
        # the pre-roll re-measures it before anything is seated against it.
        probes = [self._model.get(pid, {}).get("probe_s")
                  for pid in player_ids]
        if probes and all(v is not None for v in probes):
            max_precomp = max(max_precomp, max(probes) - min(probes))
        # No blocking prime: devices are LOADed onto a silent lead and the
        # delay line fills underneath them (_preroll_probe). The target lag
        # is left unset deliberately — the monitor derives it from the lags
        # the *measured* pre-comp produces, which is the derivation that
        # converges; a model target fixes it to a previous session's
        # numbers and makes every device chase a common offset.
        self._preroll = True
        self._preroll_target_s = self._source.delay_s + max_precomp

        launched, errors = [], {}
        for pid in player_ids:
            sid = uuid_mod.uuid4().hex[:12]
            name = self._player_name(pid)
            self._pending[sid] = {"player_id": pid, "name": name}
            try:
                st = _Stream(sid, pid, name)
                st.trim_ms = self.trim_ms(pid)   # latched for the session
                st.resampler = _rs.make(self._resampler_kind, RATE, CHANNELS)
                m = self._model.get(pid, {})
                # A fallback only: the pre-roll overwrites this with what
                # it measures, and reaches _end_preroll's else-branch — so
                # keeps this — only if no device reported at all.
                if model_target is not None and m.get("lag_s") is not None:
                    st.precomp_s = max(0.0, model_target - m["lag_s"])
                st.rate_ppm = max(-STREAM_RATE_MAX_PPM,
                                  min(STREAM_RATE_MAX_PPM,
                                      float(m.get("drift_ppm", 0.0))))
                st.rate_prior = st.rate_ppm
                if receiver or _is_client(pid):
                    st.transport = "ws"
                self._streams[sid] = st
                # Starting a zone is a deliberate takeover of other Cast
                # apps, as casting to one speaker is — but not of a box
                # someone has switched to another input (_foreign_owner).
                task = asyncio.create_task(
                    self._launch_stream(pid, sid, gate="input"))
                self._launch_tasks.append(task)
                launched.append({"player_id": pid, "name": name, "sid": sid})
            except Exception as e:
                errors[pid] = str(e)
        self._preroll_task = asyncio.create_task(self._preroll_probe())
        self._monitor = asyncio.create_task(self._stream_monitor())
        if self._live_art_models and len(self._queue) > 1:
            self._art_task = asyncio.create_task(self._art_watch())
        self._spectrum = asyncio.create_task(self._spectrum_feed())
        if self._duration_s:
            self._auto_stop = asyncio.create_task(
                self._auto_stop_after(self._duration_s))
        logger.info(f"Cast sync session started for {len(launched)} device(s) "
                    f"({'custom receiver' if receiver else 'default-receiver stream'} mode"
                    f", source={self._source.kind}"
                    f"{f', {self._duration_s}s window' if self._duration_s else ''})")
        return {"success": True, "launched": launched, "errors": errors,
                "mode": "receiver" if receiver else "stream",
                "source": self._source.kind,
                "duration_s": self._duration_s}

    async def _auto_stop_after(self, secs: int):
        """End the session when its fixed test window elapses."""
        try:
            await asyncio.sleep(secs)
            if self.running:
                logger.info(f"Sync session test window over ({secs}s) — stopping")
                await self.stop_session()
        except asyncio.CancelledError:
            pass

    async def stop_session(self) -> dict:
        async with self._session_lock:
            return await self._stop_session_locked()

    async def _stop_session_locked(self) -> dict:
        self._remember_last()
        self.running = False
        # Cleared before the task is cancelled so _end_preroll, which runs in
        # its finally, sees a session that is already over and touches nothing.
        self._preroll = False
        self._preroll_realign = False
        if self._preroll_task:
            self._preroll_task.cancel()
            self._preroll_task = None
        # Same order per device: cleared first so the _end_probe in the task's
        # finally has nothing left to release onto.
        for st in self._streams.values():
            st.probing = False
            if st.probe_task is not None:
                st.probe_task.cancel()
                st.probe_task = None
        for t in self._launch_tasks:
            t.cancel()
        self._launch_tasks = []
        if self._monitor:
            self._monitor.cancel()
            self._monitor = None
        if self._sample_buf:
            await self._flush_samples()
        if self._art_task:
            self._art_task.cancel()
            self._art_task = None
        self._art_now = None
        self._art_urls = {}
        if self._spectrum:
            self._spectrum.cancel()
            self._spectrum = None
        if self._auto_stop and self._auto_stop is not asyncio.current_task():
            self._auto_stop.cancel()
        self._auto_stop = None
        if self._streams:    # persist what this session taught the model
            self._write_json(self._model_file, self._model)
        for st in self._streams.values():
            if st.ws_task is not None:
                st.ws_task.cancel()
            if st.resampler is not None:
                try:
                    st.resampler.close()
                except Exception:
                    pass
        self._streams = {}   # generators see running=False and finish
        for w in self._conn_watch.values():
            w.st = None
        if self._source is not _GENERATED:
            try:
                await self._source.close()
            except Exception as e:
                logger.debug(f"Sync source close failed: {e}")
            self._source = _GENERATED
        for r in list(self._receivers.values()):
            try:
                if _is_client(r.player_id):
                    await r.ws.send_json({"type": "stop"})   # back to idle
                else:
                    await r.ws.close()
            except Exception:
                pass
        self._receivers = {}
        for info in list(self._pending.values()):
            uuid_str = info["player_id"].split(":", 1)[1]
            cast = self.cast._casts.get(uuid_str)
            if cast is not None:
                try:
                    await asyncio.to_thread(cast.quit_app)
                except Exception as e:
                    logger.debug(f"quit_app failed for {info['player_id']}: {e}")
        self._pending = {}
        self._active_group = ""
        self._session_media = None
        self._session_players = []
        self._session_started_at = 0.0
        self._queue, self._queue_pos = [], 0
        self._fade_start = None
        for t in self._trim_learn_tasks.values():
            t.cancel()
        self._trim_learn_tasks = {}
        logger.info("Cast sync session stopped")
        return {"success": True}

    def _mic_status(self) -> dict:
        """Capture-device probe for the OpenZone mic badge (cached 30 s)."""
        now = time.monotonic()
        if self._mic_cache and now - self._mic_cache[0] < 30.0:
            return self._mic_cache[1]
        info: dict = {"available": False, "selected": None,
                      "configured": self._mic_device, "inputs": []}
        try:
            import sounddevice as sd
            prev = self._mic_cache[1] if self._mic_cache else None
            if not self._calibrating and (prev is None
                                          or not prev["available"]):
                sd._terminate()
                sd._initialize()
            info["inputs"] = [d["name"] for d in sd.query_devices()
                              if d["max_input_channels"] > 0]
            sel = (sd.query_devices(self._mic_device, "input")
                   if self._mic_device is not None
                   else sd.query_devices(kind="input"))
            info["selected"] = sel["name"]
            info["available"] = True
        except Exception as e:
            info["error"] = str(e)
        self._mic_cache = (now, info)
        return info

    def status(self) -> dict:
        devices = []
        for sid, info in self._pending.items():
            r = self._receivers.get(sid)
            s = self._streams.get(sid)
            devices.append({
                "sid": sid,
                "player_id": info["player_id"],
                "name": info["name"],
                "connected": (s is not None and s.connected
                              and s.parked_since is None),
                "parked": bool(s is not None and s.parked_since is not None
                               and not s.yield_kind),
                "yielded": (s.yield_reason if s is not None
                            and s.parked_since is not None
                            and s.yield_kind else ""),
                "input": ({"mode": s.input_mode, "owner": s.input_owner}
                          if s is not None and s.input_mode is not None
                          else None),
                "trim_ms": (s.trim_ms if s is not None
                            else self.trim_ms(info["player_id"])),
                "transport": s.transport if s is not None else "",
                "stats": {**(s.stats if s else {}),
                          **({"receiver": r.stats} if r and r.stats else {})},
            })
        elapsed = (time.monotonic() - self._epoch) if self.running else 0
        return {
            "running": self.running,
            "configured": bool(self.app_id),
            "mode": "receiver" if self.app_id else "stream",
            "http_port": self.http_port,
            "receiver_url": self.receiver_url(),
            "receivers": self.receivers(),
            "group_id": self._active_group,
            "elapsed_s": elapsed,
            "duration_s": self._duration_s if self.running else 0,
            "remaining_s": (max(0, self._duration_s - elapsed)
                            if self.running and self._duration_s else None),
            "mic": self._mic_status(),
            "trim_graph": {"edges": self._graph.describe(),
                           "derived": self._solve_graph()},
            "align": self.align_status(),
            "now_playing": self.now_playing(),
            "source": self._source.stats(),
            "resampler": {"kind": self._resampler_kind, **_rs.available()},
            "crossfade": {
                "default_s": self._crossfade_s,
                "session_s": self._session_crossfade_s,
                "max_s": round(self._crossfade_max(), 2),
                "min_s": _src.XFADE_MIN_S,
            },
            "devices": devices,
            "policies": self.policies(),
        }

    async def set_trim(self, player_id: str, trim_ms: int) -> dict:
        trim_ms = max(-2000, min(2000, int(trim_ms)))
        self._trims[player_id] = trim_ms
        self._write_json(self._trims_file, self._trims)
        self._learn_model_trim(player_id, trim_ms)
        for s in self._streams.values():
            if s.player_id != player_id:
                continue
            delta_ms = trim_ms - s.trim_ms
            delta_s = delta_ms / 1000.0
            s.trim_ms = trim_ms
            if s.pos is None:
                continue          # not serving yet: picked up when it opens
            # Reducing a trim walks the reader forward, and the full ±2 s range
            # is enough to walk it into the write head — the same seat that
            # takes the whole zone to silence (_reader_ceiling). Bound it here
            # too; a trim the timeline cannot hold is one the listener has to
            # ask for again, which is cheap, and audible only to them.
            moved = -delta_s * RATE
            ceil = self._reader_ceiling(self._source)
            if s.pos + moved > ceil:
                moved = max(0.0, ceil - s.pos)
                logger.warning(
                    f"Sync stream trim {s.name} clamped to "
                    f"{moved / RATE * 1000:+.0f} ms — no timeline ahead of it")
            s.pos += moved
            s.shift += moved
            s.moved_s += moved / RATE
            if abs(delta_ms) > STREAM_TRIM_QUIET_MS:
                s.cooldown_until = time.monotonic() + self._step_cooldown_s()
                s.err_hist = []   # baseline moved — old medians invalid
            await self._record_samples([self._sample_row(s, "trim")])
        return {"success": True, "player_id": player_id, "trim_ms": trim_ms}

    # Alignment by ear (open-zone.md §7.7)

    def _align_streams(self, reference_id: str, subject_id: str):
        """The two live streams, or an error dict."""
        if not self.running:
            return {"success": False,
                    "error": "Alignment needs a running zone"}
        if self._calibrating:
            return {"success": False, "error": "Chirp calibration is running"}
        if self._target_lag is None:
            return {"success": False,
                    "error": "Devices still acquiring — try again in a few seconds"}
        if reference_id == subject_id:
            return {"success": False,
                    "error": "Pick two different speakers"}
        found = {}
        for st in self._streams.values():
            if st.player_id in (reference_id, subject_id):
                if st.connected and st.pos is not None and st.parked_since is None:
                    found[st.player_id] = st
        if len(found) < 2:
            return {"success": False,
                    "error": "Both speakers must be connected and playing"}
        return found[reference_id], found[subject_id]

    async def align_start(self, reference_id: str, subject_id: str) -> dict:
        """Begin a by-ear alignment of ``subject`` against ``reference``."""
        picked = self._align_streams(reference_id, subject_id)
        if isinstance(picked, dict):
            return picked
        ref, subj = picked
        self._aligning = {
            "search": _align.Bisection(),
            "ref_sid": ref.sid, "subj_sid": subj.sid,
            "reference": ref.name, "subject": subj.name,
            "subject_id": subject_id,
            "trim0": subj.trim_ms,
            "wave": _align.click_train(RATE),
        }
        logger.info(f"Alignment started: {subj.name} against {ref.name} "
                    f"(from trim {subj.trim_ms:+d} ms)")
        return await self._align_probe()

    async def _align_probe(self) -> dict:
        """Schedule one click train on each device, the subject's delayed by
        the bracket's midpoint, and report what the listener is about to hear."""
        a = self._aligning
        if a is None:
            return {"success": False, "error": "No alignment in progress"}
        ref = self._streams.get(a["ref_sid"])
        subj = self._streams.get(a["subj_sid"])
        if ref is None or subj is None or not (ref.connected and subj.connected):
            self._aligning = None
            return {"success": False, "error": "A speaker left the zone"}
        delta_ms = a["search"].delta_ms
        # Ahead of the furthest reader, with room for a negative delta to still
        # land in front of it.
        head = max((s.pos - s.shift) / RATE for s in (ref, subj))
        at = head + _chirp.CHIRP_LEAD_S + max(0, -delta_ms) / 1000.0
        ceil = self._reader_ceiling(self._source) / RATE
        if at + len(a["wave"]) / RATE > ceil:
            self._aligning = None
            return {"success": False,
                    "error": "No timeline ahead to place the clicks in"}
        ref.inject = (int(at * RATE), a["wave"])
        subj.inject = (int((at + delta_ms / 1000.0) * RATE), a["wave"])
        return {"success": True, **self.align_status()}

    async def align_answer(self, answer: str) -> dict:
        """Take one judgement — ``subject``, ``reference``, ``together`` — or
        ``replay`` to hear the same probe again."""
        a = self._aligning
        if a is None:
            return {"success": False, "error": "No alignment in progress"}
        if answer == "replay":
            return await self._align_probe()
        try:
            a["search"].answer(answer)
        except ValueError:
            return {"success": False, "error": f"Unknown answer '{answer}'"}
        if not a["search"].done:
            return await self._align_probe()
        return await self._align_finish()

    async def _align_finish(self) -> dict:
        a = self._aligning
        search = a["search"]
        delta = search.result()
        for sid in (a["ref_sid"], a["subj_sid"]):
            st = self._streams.get(sid)
            if st is not None:
                st.inject = None
        self._aligning = None
        if delta is None:
            logger.info(
                f"Alignment of {a['subject']} inconclusive after "
                f"{search.rounds} rounds — trim unchanged")
            return {"success": False, "done": True, "applied": False,
                    "rounds": search.rounds,
                    "error": "Answers did not converge — the speakers may be "
                             "too far apart to judge, or too close to separate"}
        trim = max(-2000, min(2000, a["trim0"] + delta))
        logger.info(f"Alignment of {a['subject']} against {a['reference']}: "
                    f"{delta:+d} ms in {search.rounds} rounds "
                    f"→ trim {trim:+d} ms")
        # Feeds _learn_model_trim, and through it the differential graph.
        await self.set_trim(a["subject_id"], trim)
        return {"success": True, "done": True, "applied": True,
                "subject": a["subject"], "reference": a["reference"],
                "rounds": search.rounds, "delta_ms": delta, "trim_ms": trim}

    def align_cancel(self) -> dict:
        a, self._aligning = self._aligning, None
        if a is None:
            return {"success": False, "error": "No alignment in progress"}
        for sid in (a["ref_sid"], a["subj_sid"]):
            st = self._streams.get(sid)
            if st is not None:
                st.inject = None
        logger.info(f"Alignment of {a['subject']} cancelled — trim unchanged")
        return {"success": True, "cancelled": True}

    def align_status(self) -> dict:
        a = self._aligning
        if a is None:
            return {"running": False}
        search = a["search"]
        return {"running": True, "subject": a["subject"],
                "reference": a["reference"], "round": search.rounds + 1,
                "remaining": search.remaining, "delta_ms": search.delta_ms,
                "bracket_ms": [search.lo, search.hi],
                "trim_ms": a["trim0"] + search.delta_ms}

    async def calibrate(self) -> dict:
        """Chirp sequence → GCC-PHAT arrivals → trims. Runs during normal
        playback: each device plays a 100 ms 2–8 kHz chirp in its own time
        slot; one mic recording covers all slots, so every common-mode
        error (mic start latency, mic clock, shared path) cancels when the
        arrivals are differenced across devices."""
        if not self.running:
            return {"success": False,
                    "error": "Calibration needs a running zone"}
        if self._calibrating:
            return {"success": False, "error": "Calibration already running"}
        if self._target_lag is None:
            return {"success": False,
                    "error": "Devices still acquiring — try again in a few seconds"}
        streams = [s for s in self._streams.values()
                   if s.connected and s.pos is not None
                   and s.parked_since is None]
        if len(streams) < 2:
            return {"success": False,
                    "error": "Need at least two connected speakers"}
        try:
            import sounddevice  # noqa: F401 — fail early with a clear error
        except Exception as e:
            return {"success": False,
                    "error": f"Mic unavailable (sounddevice/PortAudio): {e}"}
        self._calibrating = True
        try:
            return await self._run_chirp_sequence(streams)
        finally:
            for s in streams:
                s.inject = None
            self._calibrating = False

    async def _run_chirp_sequence(self, streams: List[_Stream]) -> dict:
        wave = _chirp.chirp_wave(RATE)
        head_s = max((s.pos - s.shift) / RATE for s in streams)
        plan = []          # (stream, expected arrival in elapsed-seconds)
        for i, s in enumerate(streams):
            slot_s = head_s + _chirp.CHIRP_LEAD_S + i * _chirp.CHIRP_GAP_S
            s.inject = (int(slot_s * RATE), wave)
            trim_s = s.trim_ms / 1000.0
            plan.append((s, slot_s + self._target_lag + trim_s))
        rec_start = time.monotonic() - self._epoch
        rec_dur = (max(t for _, t in plan) - rec_start
                   + _chirp.SEARCH_S + _chirp.CHIRP_S + 0.5)
        if not 0 < rec_dur <= 30:
            return {"success": False,
                    "error": f"Calibration window infeasible ({rec_dur:.0f}s)"}
        logger.info(f"Chirp calibration: {len(plan)} device(s), "
                    f"recording {rec_dur:.1f}s")
        try:
            mic = await asyncio.to_thread(
                _chirp.record, rec_dur, RATE, self._mic_device)
        except Exception as e:
            return {"success": False, "error": f"Mic capture failed: {e}"}

        devices, deltas = [], {}
        for s, t_exp in plan:
            a = max(0, int((t_exp - _chirp.SEARCH_S - rec_start) * RATE))
            b = min(len(mic),
                    int((t_exp + _chirp.SEARCH_S + _chirp.CHIRP_S
                         - rec_start) * RATE))
            idx, quality = _chirp.gcc_phat(mic[a:b].astype(np.float64), wave)
            info = {"player_id": s.player_id, "name": s.name,
                    "quality": round(quality, 1), "detected": False}
            if idx is not None and quality >= _chirp.MIN_PEAK_RATIO:
                t_arr = rec_start + (a + idx) / RATE
                deltas[s.sid] = t_arr - t_exp
                info["detected"] = True
            devices.append(info)
        if len(deltas) < 2:
            detail = ", ".join(f"{d['name']} peak×{d['quality']}"
                               f"{'' if d['detected'] else ' (no chirp)'}"
                               for d in devices)
            logger.warning(
                f"Chirp calibration found no usable arrivals — trims unchanged. "
                f"Needs a mic that can hear the speakers (min peak ratio "
                f"{_chirp.MIN_PEAK_RATIO}): {detail}")
            return {"success": False, "devices": devices,
                    "error": "Chirps not detected on enough speakers — "
                             "check the mic and its input level"}
        mean_d = sum(deltas.values()) / len(deltas)
        rows = []
        for info, (s, _) in zip(devices, plan):
            if s.sid not in deltas:
                continue
            rel = deltas[s.sid] - mean_d
            info["rel_ms"] = round(rel * 1000, 1)
            new_trim = int(round(s.trim_ms - rel * 1000))
            info["trim_ms"] = max(-2000, min(2000, new_trim))
            rows.append(self._sample_row(s, "chirp", error=rel))
            await self.set_trim(s.player_id, new_trim)
            logger.info(f"Chirp calibration {s.name}: {rel * 1000:+.1f} ms "
                        f"in-air → trim {info['trim_ms']} ms")
        await self._record_samples(rows)
        return {"success": True, "devices": devices,
                "spread_ms": round((max(deltas.values()) - min(deltas.values()))
                                   * 1000, 1)}

    def list_groups(self) -> dict:
        groups = []
        for gid, g in self._groups.items():
            groups.append({
                "id": gid,
                "name": g.get("name", gid),
                "members": [{
                    "player_id": pid,
                    "name": self._player_name(pid),
                    "trim_ms": self.trim_ms(pid),
                } for pid in g.get("members", [])],
                "active": self.running and self._active_group == gid,
                "play": self.group_config(gid),
            })
        return {"success": True, "groups": groups}

    def fed_players(self) -> List[str]:
        """Players the running session is streaming to — not parked or yielded."""
        return [st.player_id for st in self._streams.values()
                if st.connected and st.parked_since is None]

    @property
    def active_group(self) -> str:
        """Group id of the running session, "" when idle or when the session
        was started from a loose list of players."""
        return self._active_group if self.running else ""

    def group_config(self, group_id: str) -> dict:
        """What this zone plays when nobody says otherwise.

        A zone that only ever existed in a browser tab could not be started by
        a schedule or a rule; holding the choice here is what makes the zone a
        thing the server can act on. ``media`` and the two timing fields are
        read by the start path; ``key``, ``custom_url`` and ``loop`` are the
        picker's own memory, stored so any browser opens on the same state.
        None for a timing field means "never chosen" — the server default
        stands, which is not the same as a deliberate 0.
        """
        play = (self._groups.get(group_id) or {}).get("play") or {}
        dur, xf = play.get("duration_s"), play.get("crossfade_s")
        return {
            "key": str(play.get("key") or ""),
            "custom_url": str(play.get("custom_url") or ""),
            "loop": bool(play.get("loop")),
            "media": play.get("media") or None,
            "duration_s": None if dur is None else int(dur),
            "crossfade_s": None if xf is None else float(xf),
        }

    def set_group_config(self, group_id: str, cfg: dict) -> dict:
        """Replace a zone's playback config wholesale. The caller holds the
        whole block already, so a partial merge would only invite the two
        copies to disagree."""
        if group_id not in self._groups:
            return {"success": False, "error": "Unknown sync group"}
        cfg = cfg or {}
        media = cfg.get("media")
        if media is not None:
            if not isinstance(media, dict):
                return {"success": False, "error": "media must be an object"}
            # Only the fields the start path understands, so an old browser
            # cannot park arbitrary keys in the group file.
            media = {k: media[k] for k in MEDIA_FIELDS if k in media}
            if not (media.get("url") or media.get("station_uuid")
                    or media.get("source_id")):
                return {"success": False,
                        "error": "media needs a url, station_uuid or source_id"}
        dur, xf = cfg.get("duration_s"), cfg.get("crossfade_s")
        self._groups[group_id]["play"] = {
            "key": str(cfg.get("key") or "")[:128],
            "custom_url": str(cfg.get("custom_url") or "")[:2048],
            "loop": bool(cfg.get("loop")),
            "media": media,
            "duration_s": (None if dur is None
                           else min(max(int(dur), 0), 3600)),
            "crossfade_s": (None if xf is None
                            else min(max(float(xf), 0.0), self._crossfade_max())),
        }
        self._write_json(self._groups_file, self._groups)
        return {"success": True, "play": self.group_config(group_id)}

    def save_group(self, name: str, members: List[str],
                   group_id: str = "") -> dict:
        name = (name or "").strip()
        members = [m for m in (members or []) if self._zone_capable(m)]
        if not name:
            return {"success": False, "error": "Group needs a name"}
        if len(members) < 2:
            return {"success": False,
                    "error": "Pick at least two speakers a zone can drive"}
        gid = group_id or uuid_mod.uuid4().hex[:8]
        if group_id and group_id not in self._groups:
            return {"success": False, "error": "Unknown sync group"}
        existing = self._groups.get(gid) or {}
        self._groups[gid] = {"name": name, "members": members}
        # Renaming a zone or changing its speakers must not silently discard
        # what it plays — that config is edited through its own endpoint.
        if existing.get("play"):
            self._groups[gid]["play"] = existing["play"]
        self._write_json(self._groups_file, self._groups)
        return {"success": True, "id": gid}

    async def delete_group(self, group_id: str) -> dict:
        if group_id not in self._groups:
            return {"success": False, "error": "Unknown sync group"}
        if self.running and self._active_group == group_id:
            await self.stop_session()
        self._groups.pop(group_id)
        self._write_json(self._groups_file, self._groups)
        return {"success": True}

    def _player_name(self, player_id: str) -> str:
        if _is_client(player_id):
            rec = self._clients.get(player_id[len(RECEIVER_PREFIX):]) or {}
            return rec.get("name") or player_id
        uuid_str = player_id.split(":", 1)[-1]
        info = (getattr(self.cast, "_infos", None) or {}).get(uuid_str)
        return getattr(info, "friendly_name", player_id) if info else player_id

    def _local_ip_for(self, host: str) -> str:
        """Our LAN IP as seen from ``host`` (the cast device) — the stream
        URL must be reachable from the device, not from localhost."""
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect((host, 9))    # no packets sent for UDP connect
                return s.getsockname()[0]
            finally:
                s.close()
        except Exception:
            return socket.gethostbyname(socket.gethostname())

    async def _launch_stream(self, player_id: str, sid: str,
                             gate: str = "full"):
        """Point the built-in default media receiver at this device's live
        WAV stream. One retry, mirroring the provider's cold-start hardening.

        Every LOAD a zone issues comes through here, so this is where a device
        someone else is using is left alone (_foreign_owner). ``gate`` is
        "full" for recovery, "input" for session start (a deliberate takeover
        of other Cast apps, not of a physical input), "none" when the caller
        has just checked."""
        if _is_client(player_id):
            await self._launch_client(player_id, sid, gate)
            return
        uuid_str = player_id.split(":", 1)[1]
        cast = await self._on_main(self.cast._get_cast(uuid_str))
        if not cast:
            # Resolution failed: the device is not on the network. This is the
            # only signal that separates absence from misalignment, and it is
            # the one every rung above needs, so it parks the device rather
            # than returning quietly and leaving the silence sweep to escalate
            # a fault no reload or re-align can fix (_park_stream).
            st = self._streams.get(sid)
            if st is not None:
                self._park_stream(st, "the cast provider cannot resolve it")
            else:
                logger.warning(f"Sync stream launch: {player_id} unreachable")
            return
        self._watch_connection(cast, uuid_str, self._streams.get(sid))
        st = self._streams.get(sid)
        if st is not None and gate != "none":
            owner = await self._foreign_owner(st, cast_apps=(gate == "full"))
            if owner is not None:
                self._yield_stream(st, *owner)
                return
        await self._claim_input(player_id, idle=st is not None and st.input_idle)
        self._consume_handback(player_id)
        if st is not None and st.transport == "ws":
            if await self._start_receiver(cast, st):
                return
            # Per device, not per zone: a speaker that cannot run the custom
            # receiver still plays, through the one every Cast device has.
            st.transport, st.http_fallback = "http", True
            logger.warning(f"Sync receiver on {st.name} never connected — "
                           "playing it through the default receiver instead "
                           "(App ID registered? serial enabled for dev?)")
        host = getattr(getattr(cast, "cast_info", None), "host", None) or \
            getattr(getattr(cast, "socket_client", None), "host", "")
        base = f"http://{self._local_ip_for(host)}:{self.http_port}"
        url = f"{base}/sync/stream/{sid}.wav"
        live = self._live_art_url(player_id, sid, base)
        if live:
            self._art_urls[url] = live
        for attempt in (1, 2):
            if not self.running:
                return
            try:
                await asyncio.to_thread(self._play_stream, cast, url)
                logger.info(f"Sync stream playing on {self._pending.get(sid, {}).get('name', player_id)}")
                return
            except Exception as e:
                logger.warning(f"Sync stream launch attempt {attempt} failed "
                               f"for {player_id}: {e}")
                await asyncio.sleep(2)
        # Every sweep is gated on a seated reader, and one is seated only once
        # the device has fetched its stream. A device that refused both LOADs
        # without fetching would be invisible to all of them, so it is parked
        # here, where the retry reads its input before LOADing again.
        if (self.running and st is not None and self._streams.get(sid) is st
                and st.pos is None and not st.connected
                and st.parked_since is None):
            self._park_unplayed(st, "it refused the stream when loaded")

    def _watch_connection(self, cast, uuid_str: str,
                          st: Optional[_Stream]) -> None:
        """Point this device's connection watcher at the current stream,
        registering it with pychromecast the first time we see the device.
        """
        try:
            watch = self._conn_watch.get(uuid_str)
            if watch is None:
                sock = getattr(cast, "socket_client", None)
                reg = getattr(sock, "register_connection_listener", None)
                if reg is None:
                    return
                watch = _ConnWatch()
                reg(watch)
                self._conn_watch[uuid_str] = watch
            watch.st = st
        except Exception as e:
            logger.debug(f"Sync connection watch unavailable for {uuid_str}: {e}")

    def _session_art(self) -> tuple:
        """(artwork_url, title, artist) for the whole session.

        The default receiver reads this once, off the load that starts each
        device's stream, and there is no way to revise it while that stream
        runs (docs/open-zone.md §10.7) — so this labels the *set*, and the
        caller is expected to have named one. Falling back to the item the
        queue opens on is a last resort, and says how many tracks follow it
        rather than leaving a 40-track playlist looking like one song."""
        m = self._session_media or {}
        title = (m.get("title") or "").strip() or "ZMM OpenZone"
        art = (m.get("artwork_url") or "").strip()
        artist = (m.get("artist") or "").strip()
        if not art and self._queue:
            head = self._queue[self._queue_pos] if \
                0 <= self._queue_pos < len(self._queue) else self._queue[0]
            art = (head.get("artwork_url") or "").strip()
        if len(self._queue) > 1:
            artist = artist or f"{len(self._queue)} tracks"
        return art, title, artist

    def _now_payload(self) -> dict:
        """The item a custom receiver should be showing, and from when.

        ``at`` is a server-clock instant, not a duration: the receiver already
        estimates the server clock for its position reports, so a boundary sent
        this way lands on its screen at the moment the seam reaches its
        speakers — not when the decoder crossed it, which is one delay line and
        one buffer earlier. Without an origin (the test signal, or before the
        first item opens) it falls back to "now", which is the best a source
        with no item boundaries can mean.
        """
        np_ = self.now_playing()
        at = self._heard_at()
        if at is None:
            at = time.monotonic()
        return {"type": "now", "at": at,
                "title": np_.get("title", ""), "artist": np_.get("artist", ""),
                "artwork": np_.get("artwork_url", ""),
                "duration_ms": int(np_.get("duration_ms") or 0),
                "index": int(np_.get("index") or 0),
                "count": int(np_.get("count") or 0)}

    async def _push_now(self, receiver: Optional[_Receiver] = None) -> None:
        """Send the now-playing to one receiver, or to all of them."""
        payload = self._now_payload()
        targets = [receiver] if receiver is not None \
            else list(self._receivers.values())
        for r in targets:
            try:
                await r.ws.send_json(payload)
            except Exception:
                self._receivers.pop(r.sid, None)

    async def _push_now_if_changed(self) -> None:
        """Fan the now-playing out when the queue has moved on. Cheap enough to
        ask every chunk: it is two attribute reads until something changes."""
        if not self._receivers:
            return
        try:
            origin = self._source.item_origin_s()
        except Exception:
            origin = None
        key = (self._queue_pos, origin)
        if key == self._now_key:
            return
        self._now_key = key
        await self._push_now()

    def _live_art_url(self, player_id: str, sid: str, base: str) -> str:
        """The live-artwork URL for this device, or "" where the session's own
        cover is the right answer: one item, or a model not known to redraw."""
        if self._art_task is None:
            return ""
        model = (self._model_key(player_id) or "").lower()
        if not any(m in model for m in self._live_art_models):
            return ""
        return f"{base}/sync/art/{sid}.mjpg"

    async def _art_watch(self) -> None:
        """Keep ``_art_now`` on the cover of the item the zone is *hearing*.

        The queue index moves when the decoder opens an item, a delay line
        ahead of the speakers, so a change is held until the item's first
        sample is heard: its timeline origin plus the group's lag. A skip
        splices nearer the readers than a seam does, so a fixed hold would
        be seconds late. The first cover is not held: nothing is on screen."""
        shown = None
        try:
            async with httpx.AsyncClient(timeout=10.0,
                                         follow_redirects=True) as http:
                while self.running:
                    try:
                        np_ = self.now_playing()
                        url = np_.get("artwork_url") or self._session_art()[0]
                        key = (np_.get("index"), url)
                        if url and key != shown:
                            if shown is not None:
                                await asyncio.sleep(self._until_heard())
                            got = await self._fetch_art(http, url)
                            if got is not None:
                                self._art_now = (key, *got)
                                shown = key
                    except Exception as e:      # a picture, never the session
                        logger.debug(f"Zone artwork watch: {e}")
                    await asyncio.sleep(LIVE_ART_POLL_S)
        except asyncio.CancelledError:
            pass

    def _heard_at(self) -> Optional[float]:
        """Server-clock instant the current item's first sample reaches the
        room: its timeline origin plus the group's lag. None without one."""
        try:
            origin = self._source.item_origin_s()
        except Exception:
            origin = None
        if origin is None:
            return None
        return self._epoch + origin + (self._target_lag or self._source.delay_s)

    def _until_heard(self) -> float:
        """Seconds until the current item's first sample reaches the room."""
        at = self._heard_at()
        if at is None:
            return self._target_lag or self._source.delay_s
        return max(0.0, at - time.monotonic())

    @staticmethod
    async def _fetch_art(http, url: str) -> Optional[tuple]:
        """``(content type, bytes)`` of one cover, or None to try again."""
        try:
            r = await http.get(url)
            r.raise_for_status()
        except Exception as e:
            logger.debug(f"Zone artwork fetch failed for {url}: {e}")
            return None
        ctype = (r.headers.get("content-type") or "").split(";")[0].strip()
        if not ctype.startswith("image/") or not r.content \
                or len(r.content) > LIVE_ART_MAX_BYTES:
            return None
        return ctype, r.content

    async def _art_stream(self, st: _Stream):
        """One device's artwork: an image that never ends, a part per cover."""
        sent = None
        while self.running and self._streams.get(st.sid) is st:
            now = self._art_now
            if now is not None and now[0] != sent:
                sent, ctype, body = now
                part = (f"--{LIVE_ART_BOUNDARY}\r\nContent-Type: {ctype}\r\n"
                        f"Content-Length: {len(body)}\r\n\r\n").encode() \
                    + body + b"\r\n"
                # Twice: a part is drawn once the next one begins.
                yield part
                yield part
            await asyncio.sleep(LIVE_ART_POLL_S)

    def _play_stream(self, cast, url: str):
        cast.wait(timeout=10)
        mc = cast.media_controller
        art, title, artist = self._session_art()
        art = self._art_urls.get(url) or art
        meta = {"metadataType": 3, "title": title, "artist": artist}
        if art:
            meta["images"] = [{"url": art}]
        kwargs = dict(content_type="audio/wav", stream_type="LIVE",
                      title=title, thumb=art or None, metadata=meta)
        try:
            mc.play_media(url, **kwargs)
        except TypeError:
            mc.play_media(url, "audio/wav", stream_type="LIVE", title=title)
        mc.block_until_active(timeout=15)
        deadline = time.time() + 8
        while time.time() < deadline:
            if mc.status.player_state in ("PLAYING", "BUFFERING"):
                return
            time.sleep(0.5)
        raise RuntimeError(f"media did not start (state={mc.status.player_state})")

    def _source_spent(self) -> bool:
        """True once the material has run out AND been heard."""
        src = self._source
        if not getattr(src, "finished", False):
            return False
        try:
            head_s = float(src.stats().get("head_s") or 0.0)
        except Exception:
            return True
        return (time.monotonic() - self._epoch) >= head_s + (self._target_lag or 0.0)

    async def _stream_monitor(self):
        """Converge all stream-mode devices onto a common lag behind the
        server clock. Each poll reads the default receiver's reported media
        time; deliberate stream jumps land after the device drains its HTTP
        buffer, hence the post-jump cooldown."""
        try:
            while self.running:
                await asyncio.sleep(self._poll_interval())
                if self._preroll:
                    continue     # nothing is seated yet — _preroll_probe owns
                                 # this phase, and every lag it could read
                                 # would be a reading of the silent lead
                if self._source_spent():
                    logger.info("Sync source finished and drained — "
                                "stopping the session")
                    asyncio.create_task(self.stop_session())
                    return
                if self._source_starving():
                    # Every device drifts away together while the head is
                    # behind the play point; none of them is the fault, and the
                    # silence must not count against any (open-zone.md §7.1).
                    now = time.monotonic()
                    for st in self._streams.values():
                        if st.pos is not None:
                            st.last_lag_at = now
                            st.interrupted_since = None
                            st.interrupt_held = 0.0
                    if now - self._starve_logged > STREAM_CLAMP_LOG_EVERY_S:
                        self._starve_logged = now
                        logger.warning("Sync source is behind the play point — "
                                       "holding every correction until it "
                                       "catches up")
                    continue
                items = [(sid, st) for sid, st in list(self._streams.items())
                         if st.connected and st.pos is not None
                         and st.parked_since is None
                         and not st.probing]
                # A probing device is skipped, not merely held in cooldown: its
                # media time counts from a silent lead, so every lag derived
                # from it describes the lead (_probe_reload).
                results = []
                if items:
                    results = await asyncio.gather(
                        *(self._measure_lag(st) for _, st in items),
                        return_exceptions=True)
                lags: Dict[str, float] = {
                    sid: r for (sid, _), r in zip(items, results)
                    if isinstance(r, float)}
                # Stamped for every device that answered, including ones still
                # in cooldown: a device being ignored is not a device that has
                # gone quiet, and the sweep below must not confuse the two.
                for sid in lags:
                    st = self._streams.get(sid)
                    if st is not None:
                        st.last_lag_at = time.monotonic()
                        st.heard_since_load = True
                        st.noplay_parks = 0
                self._sweep_parked()
                self._sweep_inputs()
                self._sweep_interrupted()
                self._sweep_silent()
                if not lags:
                    continue
                if self._target_lag is None:
                    # A re-align clears the target so it can be re-derived, but
                    # every receiver is refilling at that moment and reporting a
                    # media time near zero — deriving from those would define
                    # "aligned" as the middle of the disturbance. Nothing is
                    # read until the re-acquisition cooldown has run out. Zero
                    # at session start, so that path is unchanged.
                    if time.monotonic() < self._target_wait_until:
                        continue
                    n_connected = len([s for s in self._streams.values()
                                       if s.connected
                                       and s.parked_since is None
                                       and not s.probing])
                    if (len(lags) < n_connected
                            and time.monotonic() < self._acquire_deadline):
                        continue     # wait until every connected device reports
                    target = self._bounded_target(lags)
                    if target is None:
                        continue
                    self._target_lag = target
                    logger.info(f"Sync stream target lag: {self._target_lag:.2f}s")
                batch = []
                for sid, lag in lags.items():
                    st = self._streams.get(sid)
                    if st is None:
                        continue
                    if time.monotonic() < st.cooldown_until:
                        continue
                    if st.slew_hold_until and (time.monotonic()
                                               >= st.slew_hold_until):
                        # The slew has landed. Readings taken while it was in
                        # flight describe the offset it was issued for, not the
                        # one it left behind.
                        st.slew_hold_until = 0.0
                        st.err_hist = []
                    if st.natural_lag is None:
                        st.natural_lag = lag
                        if st.learn_lag:
                            self._model_learn(st, "lag_s", lag - st.precomp_s)
                        batch.append(self._sample_row(st, "startup", lag=lag))
                    error = lag - self._target_lag   # >0: behind, serve faster
                    # Rebuilt each poll, so every counter has to be restated
                    # here — anything written into stats elsewhere is wiped.
                    st.stats = {"offset_ms": round(error * 1000),
                                "rtt_ms": "n/a", "late": 0,
                                "resyncs": st.resyncs,
                                "reconnects": st.reconnects,
                                "reloads": st.reloads,
                                "interrupts": st.interrupts,
                                "parks": st.parks,
                                "latency_ms": round(st.latency_s * 1000),
                                "drift_ppm": round(st.rate_ppm)}
                    batch.append(self._sample_row(st, "poll", lag=lag,
                                                  error=error))
                    st.note_noise(lag + st.moved_s)
                    st.err_hist = (st.err_hist + [error])[
                        -max(3, STREAM_AVG_MAX_POLLS):]
                    last3 = st.err_hist[-3:]
                    med3 = self._median(last3)
                    residual = med3 - st.slew_s
                    lad = st.ladder
                    # Only corrections below the step are averaged: a real jump
                    # stands clear of the noise and must not wait.
                    need = st.readings_needed()
                    med = (med3 if need == 3
                           else self._median(st.err_hist[-need:]))
                    jump_min = lad.jump if st.acquired else lad.fast
                    if not st.acquired and len(st.err_hist) >= 2 \
                            and (abs(med3) <= lad.fast
                                 or self._step_reversed(st, med3)):
                        st.acquired = True
                        st.join_realigned = False
                        # Reloading works against the current target, which is
                        # the only question the count asks. Otherwise unrelated
                        # interruptions accumulate over a session and re-align
                        # the zone for faults already fixed.
                        st.reloads_since_align = 0
                    concordant = (len(last3) >= 3
                                  and min(abs(e) for e in last3) > jump_min
                                  and min(last3) * max(last3) > 0)
                    # An offset with no timeline in front of it is not made
                    # reachable by a third reading, and waiting for one costs
                    # two polls of audible double-playback. Two same-signed
                    # readings past the ceiling escalate. This is the path of an
                    # interruption that kept reporting PLAYING while its clock
                    # stalled, which _sweep_interrupted cannot see (§7.1).
                    reach_s = max(0.0, self._reader_ceiling(self._source)
                                  - st.pos) / RATE
                    unreachable = (len(st.err_hist) >= 2
                                   and min(st.err_hist[-2:])
                                   > reach_s + lad.jump)
                    if abs(residual) > jump_min \
                            and (concordant or unreachable
                                 or (not st.acquired and len(st.err_hist) >= 2)):
                        # Bounded by the timeline that exists (open-zone.md
                        # A.2) — and by the guard band above it, which is the
                        # part that is not merely arithmetic (_reader_ceiling).
                        step = med3 * RATE
                        ceil = self._reader_ceiling(self._source)
                        shortfall = 0.0
                        if st.pos + step > ceil:
                            # Move nothing (§A.2). A partial step cannot close
                            # an offset the timeline is too short to hold, and
                            # every sample of it drags the reader toward the
                            # head. One device out of alignment is a local
                            # fault; a reader on the head silences the zone.
                            shortfall = (step - max(0.0, ceil - st.pos)) / RATE
                            step = 0.0
                            if time.monotonic() - st.clamp_logged \
                                    > STREAM_CLAMP_LOG_EVERY_S:
                                st.clamp_logged = time.monotonic()
                                logger.warning(
                                    f"Sync stream resync {st.name} not moved: "
                                    f"wanted {med3 * 1000:+.0f} ms with only "
                                    f"{max(0.0, ceil - st.pos) / RATE * 1000:.0f} ms "
                                    f"of timeline ahead of the reader — only a "
                                    f"reload or a group re-align fits")
                        if step:
                            # The step rung's own failure signal (§7.1). The
                            # cooldown outlasts the buffer, so the next error
                            # should be a fraction of this one; still this
                            # large and same-signed means the reader moved and
                            # the device did not follow. Without it, a device
                            # whose steps are all accepted and none effective
                            # resyncs indefinitely and never escalates.
                            prev = st.last_step_error
                            unmoved = (prev is not None
                                       and med3 * prev > 0
                                       and abs(med3) >= abs(prev)
                                       * STREAM_STEP_FUTILE_FRACTION)
                            st.futile_steps = st.futile_steps + 1 if unmoved else 0
                            st.last_step_error = med3
                            st.pos += step
                            st.shift += step
                            st.moved_s += step / RATE
                            st.slew_s = 0.0   # jump supersedes any pending slew
                            st.slew_ppm = 0.0
                            st.slew_hold_until = 0.0
                            if st.resampler is not None:
                                st.resampler.reset()
                            st.resyncs += 1
                            # Long enough for the step to reach the device's
                            # output, measured against its own lag — what it
                            # holds undrained — not the group target.
                            st.cooldown_until = (time.monotonic()
                                                 + self._step_cooldown_s(lag))
                            st.err_hist = []
                            st.lag_hist = []  # device-buffer transient follows
                            st.fit_lost_at = time.monotonic()
                            batch.append(self._sample_row(st, "resync", lag=lag,
                                                          error=med3))
                            logger.info(f"Sync stream resync {st.name}: "
                                        f"{med3 * 1000:+.0f} ms")
                            if st.futile_steps >= STREAM_FUTILE_STEPS:
                                self._escalate_shortfall(
                                    st, f"{st.name} still {med3 * 1000:+.0f} ms "
                                        f"out after {st.futile_steps + 1} "
                                        f"consecutive steps")
                        # A clamped step is not a step (§A.4): no discontinuity
                        # to wait out, and clearing the history would cost three
                        # fresh readings on top of the blackout. Both left alone
                        # so the next poll re-confirms and the rung below fires
                        # on its own floor; the warning is rate-limited instead.
                        # Only a fresh LOAD closes this, by dropping the buffer
                        # the reader cannot reach. Not awaited: the poll pass
                        # owns the other speakers.
                        if shortfall > lad.jump:
                            self._escalate_shortfall(
                                st, f"{st.name} {med3 * 1000:+.0f} ms out with "
                                    f"only {shortfall * 1000:.0f} ms more "
                                    f"timeline than the reader can reach")
                    elif (time.monotonic() < st.slew_hold_until
                          or abs(st.slew_s) > lad.fast
                          or len(st.err_hist) < (2 if need == 3 else need)
                          # The step's vote is one poll away; a slew issued
                          # now would hold it off for its whole drain.
                          or (need > 3 and abs(med3) > lad.jump)):
                        self._pll_update(st, lag)
                    elif abs(med) > lad.fast:
                        fresh = abs(med - st.slew_s) > lad.fresh
                        # Ceiling keeps the jump rung armed (§A.4).
                        st.slew_s = max(-lad.jump, min(lad.jump, med))
                        st.slew_ppm = STREAM_SLEW_FAST_PPM
                        if fresh:
                            # Nothing may re-decide until this has actually
                            # reached the speaker, or the reading it was issued
                            # for authorises it a second time (_slew_cooldown_s).
                            st.slew_hold_until = (time.monotonic()
                                                  + self._slew_cooldown_s(st))
                            batch.append(self._sample_row(st, "slew", lag=lag,
                                                          error=error))
                            logger.info(f"Sync stream slew {st.name}: "
                                        f"{st.slew_s * 1000:+.0f} ms @ "
                                        f"{STREAM_SLEW_FAST_PPM:.0f} ppm"
                                        + (f" (of {med * 1000:+.0f} ms —"
                                           " excess left for resync)"
                                           if abs(med) > lad.jump
                                           else ""))
                        self._pll_update(st, lag)
                    else:
                        # Inside the sensor's own noise: whatever the last step
                        # was aimed at is gone, so it is not evidence about the
                        # next one.
                        st.slew_s = med
                        st.slew_ppm = STREAM_SLEW_GENTLE_PPM
                        st.futile_steps = 0
                        st.last_step_error = None
                        self._pll_update(st, lag)
                    st.stats["slew_ms"] = round(st.slew_s * 1000, 1)
                    st.stats["silent_s"] = round(
                        time.monotonic() - (st.last_lag_at or 0.0), 1)
                if self._realign_log and self._group_locked():
                    self._realign_log = []     # settled: the cap counts afresh
                await self._record_samples(batch)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Sync stream monitor died: {e}")

    async def _spectrum_feed(self) -> None:
        """Broadcast the zone's live spectrum for the EQ display."""
        n = SPECTRUM_FFT_N
        win = np.hanning(n).astype(np.float32)
        edges = SPECTRUM_F_LO * (SPECTRUM_F_HI / SPECTRUM_F_LO) ** (
            np.arange(SPECTRUM_BANDS + 1) / SPECTRUM_BANDS)
        bins = np.clip((edges / (RATE / 2) * (n // 2)).astype(int), 0, n // 2)
        try:
            while self.running:
                await asyncio.sleep(1.0 / SPECTRUM_FPS)
                src = self._source
                if src is None:
                    continue
                if not _spectrum_watched():
                    continue
                # Frames queue on a stalled app loop; drop rather than pile up.
                if self._spectrum_post is not None \
                        and not self._spectrum_post.done():
                    continue
                lag = self._target_lag if self._target_lag is not None \
                    else getattr(src, "delay_s", 0.0)
                n0 = int((time.monotonic() - self._epoch - lag) * RATE)
                if n0 < getattr(src, "earliest_sample", lambda: 0)():
                    continue
                block = src.peek(n0, n)
                if block is None or len(block) < n:
                    continue
                mono = block.mean(axis=1) * win
                mag = np.abs(np.fft.rfft(mono))
                out = np.empty(SPECTRUM_BANDS, dtype=np.float32)
                for b in range(SPECTRUM_BANDS):
                    i0 = bins[b]
                    i1 = max(i0 + 1, bins[b + 1])
                    out[b] = mag[i0:i1].max()
                db = 20.0 * np.log10(np.maximum(out * (4.0 / n), 1e-7))
                lvl = np.clip((db - SPECTRUM_FLOOR_DB)
                              / (0.0 - SPECTRUM_FLOOR_DB), 0.0, 1.0)
                self._spectrum_post = self._post_main(_broadcast_spectrum({
                    "group_id": self._active_group,
                    "session_id": self._session_id,
                    "bands": [int(v) for v in np.round(lvl * 255)],
                    "f_lo": SPECTRUM_F_LO, "f_hi": SPECTRUM_F_HI,
                    "floor_db": SPECTRUM_FLOOR_DB,
                    "peak_db": round(float(db.max()), 1),
                    "eq": bool(getattr(src, "_eq", None) is not None),
                }))
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.debug(f"Sync spectrum feed stopped: {e}")

    async def hearing(self, ahead_s: float, frames: int) -> Optional[np.ndarray]:
        """The frames the speakers play from ahead_s from now, for an observer; None when there are none.
        A coroutine so ZoneLoop runs it on this loop, the only one that may read the ring (§A.1)."""
        src = self._source
        if not self.running or self._preroll or src is None:
            return None
        lag = self._target_lag if self._target_lag is not None else getattr(src, "delay_s", 0.0)
        n0 = int((time.monotonic() - self._epoch - lag + ahead_s) * RATE)
        return src.peek(n0, frames) if n0 >= max(0, src.earliest_sample()) else None

    async def served(self, after: Optional[int], past_s: float, frames: int):
        """(first sample, frames, the sample being heard, where the track begins): sound for an observer that
        works ahead of the speakers. Only what a device was already sent, which no skip or crossfade can
        change. after: the sample to go on from, or None to begin past_s before what is heard. On this loop,
        as `hearing`."""
        src = self._source
        if not self.running or self._preroll or src is None:
            return None
        lag = self._target_lag if self._target_lag is not None else getattr(src, "delay_s", 0.0)
        heard = int((time.monotonic() - self._epoch - lag) * RATE)
        first = max(0, src.earliest_sample(), heard - int(past_s * RATE) if after is None else after)
        head = self._reader_head()
        n = min(frames, int(heard if head is None else max(head, heard)) - first)
        origin = getattr(src, "item_origin_s", lambda: None)()
        return first, src.peek(first, n) if n > 0 else None, heard, None if origin is None else round(origin * RATE)

    def _sample_row(self, st: _Stream, kind: str, lag: Optional[float] = None,
                    error: Optional[float] = None) -> dict:
        return {"session_id": self._session_id,
                "player_id": st.player_id, "kind": kind, "lag_s": lag,
                "error_ms": None if error is None else error * 1000,
                "rate_ppm": st.rate_ppm,
                "trim_ms": st.trim_ms,
                "precomp_s": st.precomp_s, "target_lag_s": self._target_lag}

    async def _record_samples(self, rows: List[dict]):
        """Queue measurement rows for the session group's DB (best-effort),
        stamped now so a late flush keeps their time."""
        if not rows or _sdb is None:
            return
        now = datetime.now()
        for r in rows:
            r.setdefault("ts", now)
        self._sample_buf.setdefault(self._active_group or "", []).extend(rows)
        if time.monotonic() - self._sample_flushed >= SAMPLE_FLUSH_S:
            await self._flush_samples()

    async def _flush_samples(self):
        self._sample_flushed = time.monotonic()
        buf, self._sample_buf = self._sample_buf, {}
        for group, rows in buf.items():
            try:
                await asyncio.to_thread(_sdb.write_samples, group, rows)
            except Exception as e:
                logger.debug(f"Sync sample write failed: {e}")

    @staticmethod
    def _median(xs: List[float]) -> float:
        """True median. ``sorted(xs)[len(xs) // 2]`` is the upper of the two
        middle values on an even-length list, so on two samples it returns the
        MORE POSITIVE one rather than their midpoint — a selector biased toward
        reporting a device as behind, and toward reporting the larger of any
        pair. Every jump ran through that expression."""
        s = sorted(xs)
        n = len(s)
        if not n:
            return 0.0
        return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])

    @staticmethod
    def _fit_slope(pts: List[tuple]) -> Optional[float]:
        """Least-squares slope of (t, y) points; None if degenerate."""
        got = OpenZone._fit_slope_se(pts)
        return None if got is None else got[0]

    @staticmethod
    def _fit_slope_se(pts: List[tuple]) -> Optional[tuple]:
        """Least-squares slope **and its standard error**."""
        n = len(pts)
        if n < 3:
            return None
        tm = sum(p[0] for p in pts) / n
        ym = sum(p[1] for p in pts) / n
        den = sum((p[0] - tm) ** 2 for p in pts)
        if den <= 0:
            return None
        slope = sum((p[0] - tm) * (p[1] - ym) for p in pts) / den
        resid = [p[1] - (ym + slope * (p[0] - tm)) for p in pts]
        s2 = sum(r * r for r in resid) / (n - 2)
        return slope, (s2 / den) ** 0.5

    def _pll_update(self, st: _Stream, lag: float):
        """Drift estimator (open-zone.md §7.2): fit the slope of the device's
        FREE-RUNNING lag — measured lag with every deliberate timeline move
        (rate term, slews, jumps) added back via ``moved_s``. That slope IS
        the device's clock drift, measured independently of whatever
        correction is currently applied, so the estimate cannot chase its
        own actuator. (The old integral form folded 0.5× the slope of the
        *corrected* lag into rate_ppm every poll: correction-induced motion
        and ±15 ms poll noise over a 30 s window — a ~300 ppm slope noise
        floor — fed straight back into the estimate, which is why it railed
        at the clamp and sign-flipped on a ~90 s period in live sessions.)"""
        st.lag_hist.append((time.monotonic(), lag + st.moved_s))
        del st.lag_hist[:-STREAM_FIT_MAX_POINTS]
        span = st.lag_hist[-1][0] - st.lag_hist[0][0]
        if len(st.lag_hist) < STREAM_FIT_MIN_POINTS \
                or span < STREAM_FIT_APPLY_SPAN_S:
            if st.fit_lost_at and (time.monotonic() - st.fit_lost_at
                                   > STREAM_RATE_STALE_S):
                st.rate_ppm += STREAM_RATE_DECAY * (st.rate_prior - st.rate_ppm)
                st.stats["drift_fit"] = "stale — decaying to prior"
            return
        st.fit_lost_at = 0.0
        slope = self._fit_slope(st.lag_hist)
        if slope is None:
            return
        n = len(st.lag_hist)
        tm = sum(p[0] for p in st.lag_hist) / n
        ym = sum(p[1] for p in st.lag_hist) / n
        resid = [p[1] - (ym + slope * (p[0] - tm)) for p in st.lag_hist]
        sd = (sum(r * r for r in resid) / n) ** 0.5
        fit = self._fit_slope_se(st.lag_hist)
        if sd > 0:
            kept = [p for p, r in zip(st.lag_hist, resid) if abs(r) <= 3 * sd]
            if STREAM_FIT_MIN_POINTS <= len(kept) < n:
                fit = self._fit_slope_se(kept)
        if fit is None:
            return
        slope, se = fit
        if abs(slope) * 1e6 > 4 * STREAM_RATE_MAX_PPM:
            st.lag_hist = st.lag_hist[-1:]
            st.fit_lost_at = time.monotonic()
            return
        if se <= 0 or abs(slope) < STREAM_FIT_MIN_SIGMA * se:
            st.stats["drift_fit"] = "below noise"
            return
        confidence = min(1.0, abs(slope) / se - STREAM_FIT_MIN_SIGMA)
        st.stats["drift_fit"] = f"{slope * 1e6:+.1f}±{se * 1e6:.1f} ppm"
        w = confidence * min(1.0, span / STREAM_RATE_EMA_SPAN_S)
        blended = w * slope * 1e6 + (1.0 - w) * st.rate_prior
        if abs(blended) >= STREAM_RATE_MAX_PPM:
            st.rate_ppm = st.rate_prior
            st.lag_hist = st.lag_hist[-1:]
            st.fit_lost_at = time.monotonic()
            st.stats["drift_fit"] = f"rejected {blended:+.0f} ppm (at bound)"
            return
        st.rate_ppm = blended
        if span >= STREAM_RATE_EMA_SPAN_S:
            self._model_learn(st, "drift_ppm", st.rate_ppm)

    def _model_learn(self, st: _Stream, key: str, value: float):
        """EMA-update one field of the device's learned latency model."""
        m = self._model.setdefault(st.player_id, {})
        old = m.get(key)
        m[key] = round(value if old is None else 0.7 * old + 0.3 * value, 4)
        m["sessions"] = m.get("sessions", 0) + (1 if key == "lag_s" else 0)
        if key == "probe_s":
            self._learn_probe_floor(m, value)

    @staticmethod
    def _learn_probe_floor(m: dict, measured: float) -> None:
        """Keep the recent probe readings, and the floor over them
        (open-zone.md §7.3).

        A probe reads startup delay and pipeline latency as one number, and
        startup delay is one-sided: it can only make the reading larger, never
        smaller, because nothing starts faster than its own pipeline. So the
        pipeline is the smallest reading in the window, and the average —
        which is what ``probe_s`` is — sits between the two populations and
        describes neither. Keeping the readings rather than a running minimum
        is what lets the floor rise again: a device that genuinely slowed has
        its fast sessions age out of the window.

        A store written before this existed carries only the average, which
        the same slow starts contaminated upward. It seeds the window as one
        reading, so the floor can start no higher than it and then falls as
        honest readings arrive.
        """
        hist = m.get("probe_recent")
        if not isinstance(hist, list) or not hist:
            prior = m.get("probe_s")
            hist = ([round(float(prior), 4)]
                    if isinstance(prior, (int, float)) else [])
        hist = [float(v) for v in hist if isinstance(v, (int, float))]
        hist.append(round(measured, 4))
        del hist[:-PROBE_HISTORY]
        m["probe_recent"] = hist
        m["probe_floor_s"] = round(min(hist), 4)

    def _acquiring(self) -> bool:
        """True while any device's drift-fit baseline is still building
        (fresh session, or a jump cleared it) — the phase where extra
        measurements buy convergence."""
        for st in self._streams.values():
            if not st.connected or st.pos is None:
                continue
            span = (st.lag_hist[-1][0] - st.lag_hist[0][0]
                    if len(st.lag_hist) >= 2 else 0.0)
            if span < STREAM_FIT_APPLY_SPAN_S:
                return True
        return False

    def _poll_interval(self) -> float:
        """Fast cadence while acquiring — more points early is what lets
        the slope fit beat the sensor noise. Relax once every baseline
        spans the apply threshold.

        Fast again while any device is out of playback: there, the cadence is
        not buying precision, it is how long the zone goes on playing that
        device's stale buffer before the reload that ends it lands.
        """
        if any(st.interrupted_since is not None
               for st in self._streams.values()):
            return STREAM_POLL_FAST_S
        return STREAM_POLL_FAST_S if self._acquiring() else STREAM_POLL_S

    async def _read_media_time(self, st: _Stream) -> Optional[tuple]:
        """One status read → ``(read time, reported media time)``, or None.

        Also the session's only sensor for *interruption* (open-zone.md §A.3).
        A receiver that leaves PLAYING keeps its buffer and resumes into it, as
        far behind as it was held; that state must stay distinguishable from
        the ``None`` meaning unreachable, stale or not started, or the 30 s
        silence sweep is the only backstop (`_sweep_interrupted`).
        """
        if st.transport == "ws":
            return self._ws_media_time(st)
        uuid_str = st.player_id.split(":", 1)[1]
        cast = self.cast._casts.get(uuid_str)
        if cast is None:
            return None
        try:
            mc = cast.media_controller
            await asyncio.to_thread(mc.update_status)
            await asyncio.sleep(STREAM_STATUS_WAIT_S)   # let the push arrive
            status = mc.status
            state = getattr(status, "player_state", "") or ""
            st.state = state
            owner = (None if self.policy(st.player_id)["mode"] == "reclaim"
                     else self._cast_owner(cast))
            if owner is not None:
                # Someone else's app or media, not an interruption of ours:
                # the interruption rung would re-LOAD over it.
                self._yield_stream(st, "cast", owner)
                return None
            if state != "PLAYING":
                if (state == "BUFFERING" and st.last_reload is not None
                        and time.monotonic() - st.last_reload
                        < st.latency_s + STREAM_RELOAD_BUFFER_GRACE_S):
                    return None   # our own LOAD filling, not an interruption
                if st.interrupted_since is None:
                    st.interrupted_since = time.monotonic()
                return None
            if st.interrupted_since is not None:
                # Ended between two polls. Held here rather than acted on
                # inline: the sweep owns the rung, and it must see the length
                # of an interruption that is already over.
                st.interrupt_held = max(
                    st.interrupt_held, time.monotonic() - st.interrupted_since)
                st.interrupted_since = None
            lu = getattr(status, "last_updated", None)
            if lu is not None:
                try:
                    ref = datetime.now(lu.tzinfo) if lu.tzinfo else datetime.now()
                    age = (ref - lu).total_seconds()
                except Exception:
                    age = 0.0
                if age > STREAM_STATUS_MAX_AGE_S or age < -1.0:
                    st.stats["stale_reads"] = st.stats.get("stale_reads", 0) + 1
                    return None
            ct = getattr(status, "adjusted_current_time", None)
            if ct is None:
                ct = getattr(status, "current_time", None)
            if not ct or ct <= 0:
                return None
        except Exception as e:
            logger.debug(f"Sync stream status failed for {st.player_id}: {e}")
            return None
        return time.monotonic(), float(ct)

    async def _measure_lag_once(self, st: _Stream) -> Optional[float]:
        """One media-time read → lag vs server clock (s), trim excluded."""
        got = await self._read_media_time(st)
        if got is None:
            return None
        now, ct = got
        played_timeline_s = (st.start_pos + st.shift) / RATE + ct
        trim_s = st.trim_ms / 1000.0
        return (now - self._epoch) - played_timeline_s - trim_s

    async def _probe_once(self, st: _Stream) -> None:
        """One pre-roll latency reading for a device playing the silent lead.

        The reported media time counts from the first byte of this fetch, so
        against the moment the generator opened it the difference is the
        device's whole pipeline latency — network, receiver buffer, decoder,
        DAC. Measured on the device itself, this session, before a sample of
        content has been served; the model's ``lag_s`` only ever estimated it
        from a previous one.
        """
        if st.opened_at is None:
            return
        got = await self._read_media_time(st)
        if got is None:
            return
        now, ct = got
        lat = (now - st.opened_at) - ct
        if lat < 0.0:
            return          # a superseded fetch or a clock step, not a latency
        st.heard_since_load = True
        st.probe_hist = (st.probe_hist + [lat])[-PREROLL_READS:]

    @staticmethod
    def _probe_settled(st: _Stream) -> bool:
        """Whether this device's latency has stopped moving. The device
        buffers before it starts reporting, so the first readings describe a
        buffer that is still filling; only once consecutive readings agree
        does the number mean the pipeline's steady-state depth."""
        h = st.probe_hist[-PREROLL_MIN_READS:]
        return (len(h) >= PREROLL_MIN_READS
                and max(h) - min(h) <= PREROLL_SETTLE_S)

    async def _measure_lag(self, st: _Stream) -> Optional[float]:
        """Median of several consecutive reads (more while acquiring).
        adjusted_current_time extrapolates each report to read time, so the
        reads target the same quantity and the median suppresses ~√N of the
        per-read noise while discarding a single bogus status outright."""
        n = (1 if st.transport == "ws"         # one report, read N times
             else STREAM_STATUS_READS_ACQ if self._acquiring()
             else STREAM_STATUS_READS)
        reads: List[float] = []
        for _ in range(n):
            if not self.running:
                break
            lag = await self._measure_lag_once(st)
            if lag is not None:
                reads.append(lag)
        if not reads:
            return None
        return self._median(reads)

    @staticmethod
    def _step_reversed(st: _Stream, error: float) -> bool:
        """Whether a small step was answered by a small error the other way:
        that is the sensor's noise, and stepping on it again never settles
        (open-zone.md §7.5)."""
        prev, near = st.last_step_error, 2 * st.ladder.fast
        return (prev is not None and prev * error < 0
                and abs(prev) <= near and abs(error) <= near)

    def _group_locked(self) -> bool:
        """Every connected device has been measured and pulled into place.
        A parked device is not one the zone is waiting for: it is absent, and
        holding the fade-in for it would keep the group silent for as long as
        it stays off the network."""
        live = [s for s in self._streams.values()
                if s.connected and s.parked_since is None]
        return bool(live) and all(s.acquired for s in live)

    def _acquire_gain(self, frames: int):
        """Output gain for one block: None means unity (the common case)."""
        if self._fade_start is None:
            # From the end of the pre-roll, not the epoch: the budget is for
            # acquisition, and acquisition has not begun until content has.
            elapsed = time.monotonic() - (self._acquire_from or self._epoch)
            if self._group_locked() or elapsed > self._acquire_max_s:
                self._fade_start = time.monotonic()
                logger.info(
                    f"Sync group locked after {elapsed:.1f}s — fading in"
                    f"{'' if self._group_locked() else ' (acquisition timed out)'}")
            else:
                return np.zeros(frames, dtype=np.float32)
        t0 = time.monotonic() - self._fade_start
        if t0 >= STREAM_FADE_IN_S:
            return None
        ramp = (t0 + np.arange(frames) / RATE) / STREAM_FADE_IN_S
        return np.clip(ramp, 0.0, 1.0).astype(np.float32)

    def _join_gain(self, st: _Stream, frames: int):
        """Output gain for a rejoining device: silent until it is on target,
        then faded in. None means unity."""
        if st.join_hold is None:
            return None
        now = time.monotonic()
        if st.join_fade is None:
            held = now - st.join_hold
            if not st.acquired and held <= STREAM_JOIN_HOLD_MAX_S:
                return np.zeros(frames, dtype=np.float32)
            st.join_fade = now
            logger.info(
                f"Sync stream {st.name} on target after {held:.1f}s held "
                f"silent — fading in"
                f"{'' if st.acquired else ' (not acquired; hold timed out)'}")
        t0 = now - st.join_fade
        if t0 >= STREAM_FADE_IN_S:
            st.join_hold = None
            return None
        ramp = (t0 + np.arange(frames) / RATE) / STREAM_FADE_IN_S
        return np.clip(ramp, 0.0, 1.0).astype(np.float32)

    async def _preroll_probe(self) -> None:
        """Measure every device's latency while the delay line fills
        (open-zone.md §7.3).

        The prime and the receiver probe are independent costs, so the second
        runs inside the first: every device is LOADed onto a silent lead, its
        pipeline latency read off that lead (`_probe_once`), and content starts
        only once the buffer is deep enough *and* the spread is known. Readers
        are then seated with that spread pre-compensated, so the first content
        sample is aligned rather than corrected in front of the listener.

        Bounded at both ends: a device that never reports is left behind after
        ``PREROLL_QUORUM_S``, and the phase is capped at ``PREROLL_MAX_S``,
        past which the learned model beats more waiting.
        """
        start = time.monotonic()
        quorum_until = start + PREROLL_QUORUM_S
        deadline = start + (STREAM_REALIGN_MAX_S if self._preroll_realign
                            else max(PREROLL_MAX_S,
                                     self._preroll_target_s + 5.0))
        try:
            while self.running and self._preroll:
                await asyncio.sleep(PREROLL_POLL_S)
                if time.monotonic() > deadline:
                    logger.warning(
                        "OpenZone pre-roll timed out — starting content on "
                        "whatever the probe has")
                    break
                live = [st for st in self._streams.values()
                        if st.connected and st.opened_at is not None
                        and st.parked_since is None]
                if not live:
                    continue
                await asyncio.gather(*(self._probe_once(st) for st in live),
                                     return_exceptions=True)
                expected = len([st for st in self._streams.values()
                                if st.parked_since is None])
                if len(live) < expected and time.monotonic() < quorum_until:
                    continue          # a device is still coming up
                if not all(self._probe_settled(st) for st in live):
                    continue
                if self._preroll_realign:
                    break      # the delay line is already full and maintained;
                               # the measurement is the only thing being waited
                               # on (_realign_group)
                vals = [self._median(st.probe_hist) for st in live]
                # The lead the delay line has to hold is the source's own
                # delay, plus the widest pre-compensation the measurements are
                # about to ask for, plus the largest positive trim — every one
                # of those seats a reader further back, and seating one past
                # what the timeline reaches is what _seat_position clamps and
                # warns on.
                need = (self._source.delay_s + (max(vals) - min(vals))
                        + max(0.0, max(st.trim_ms for st in live) / 1000.0))
                if await self._source.prime(timeout=0.0, target_s=need):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"OpenZone pre-roll probe failed: {e}")
        finally:
            self._end_preroll()

    def _end_preroll(self) -> None:
        """Set the group's pre-compensation from what the probe measured and
        release the readers onto content.

        Only the *differences* are an alignment: the slowest device sets the
        group's clock and every other reader is seated that much further back,
        which is the same relation the model path builds from ``lag_s`` —
        except these numbers were measured seconds ago on this network, on
        this content, rather than averaged over previous sessions.

        The target lag itself is deliberately not set here. The monitor
        derives it from the lags that actually result, which is the one
        derivation known to converge (`_realign_group`); with the spread
        already compensated those lags agree on arrival, so it lands on the
        first poll instead of after a correction the listener can hear.
        """
        if not self._preroll:
            return
        # Only probes with a full median window. A device that reported once
        # or twice reported from inside a buffer that was still filling, and
        # that number is worse than the model it would replace.
        # Parked devices excluded: absent, so they must not set the group's
        # spread — and at a re-align their probe_hist is a stale session-start
        # reading that was never cleared (_realign_group).
        lats = {sid: self._median(st.probe_hist)
                for sid, st in self._streams.items()
                if len(st.probe_hist) >= PREROLL_MIN_READS
                and st.parked_since is None}
        for st in self._streams.values():
            # Coming up is not PLAYING either, so the lead's own startup has
            # been accumulating as an interruption. Carrying it past the
            # pre-roll would fire the reload rung on the first poll of every
            # session (_sweep_interrupted).
            st.interrupted_since = None
            st.interrupt_held = 0.0
        if lats:
            # Vetted before anything is derived from them: the slowest reading
            # sets every other device's pre-compensation, so one the delay
            # line cannot serve must not be admitted (_sane_probe).
            trusted = {}
            for sid in list(lats):
                st = self._streams.get(sid)
                if st is None:
                    continue
                lats[sid], trusted[sid] = self._sane_probe(st, lats[sid])
            slowest = max(lats.values())
            for sid, lat in lats.items():
                st = self._streams.get(sid)
                if st is None:
                    continue
                st.latency_s = lat
                st.precomp_s = max(0.0, slowest - lat)
                if not self._preroll_realign and trusted.get(sid, True):
                    # A re-align measures every receiver refilling at once,
                    # which is a re-acquisition figure rather than this
                    # device's natural startup latency (§A.4).
                    self._model_learn(st, "probe_s", lat)
            # A complete settled probe IS the lock: every connected device has
            # been measured and seated at the offset that measurement asks for,
            # which is exactly what _group_locked waits to observe. Holding the
            # zone silent for another two polls to re-derive it from content
            # would put the pre-roll's saving straight back.
            live = [st for st in self._streams.values()
                    if st.connected and st.parked_since is None]
            if live and all(st.sid in lats and self._probe_settled(st)
                            for st in live):
                self._fade_start = time.monotonic()
            logger.info(
                "OpenZone pre-roll measured "
                + ", ".join(f"{self._streams[sid].name} {lat * 1000:.0f} ms"
                            for sid, lat in lats.items())
                + f" — pre-compensating up to {slowest * 1000:.0f} ms")
        else:
            logger.warning("OpenZone pre-roll measured nothing — falling back "
                           "to the learned model")
        now = time.monotonic()
        # Nothing may be read until the lead has drained. Every device is
        # still playing silence off the front of its fetch, so its reported
        # media time is inside the lead and the lag computed from it is wrong
        # by whatever is left of it — deriving the group's target from those
        # readings would define "aligned" as the middle of the changeover.
        # Same hold, and for the same reason, as a re-align's (_realign_group).
        self._target_wait_until = (now + (max(lats.values()) if lats else 0.0)
                                   + STREAM_AHEAD_S + STREAM_POLL_S)
        self._acquire_deadline = self._target_wait_until + 25
        if self._preroll_realign:
            # The budget is NOT restarted here. A re-align's bound is on the
            # silence the zone hears, and the lead is part of that silence —
            # restarting would hand the acquisition a fresh budget on top of
            # the one the lead just spent (_realign_group).
            #
            # A reader seats on leaving the lead, so a device that never
            # fetched would keep its pre-realign seat. At session start there
            # is no seat to keep and the generator's own `pos is None` path
            # covers it; here the fallback has to be explicit (_end_probe).
            for st in self._streams.values():
                if (st.pos is not None and st.opened_at is None
                        and st.parked_since is None):
                    self._seat_position(st, self._source)
        else:
            # A budget for finding alignment in content: measuring it from the
            # epoch would have spent most of it before content was served.
            self._acquire_from = now
        self._preroll_realign = False
        self._preroll = False

    def _precomp_for_target(self, latency_s: float) -> Optional[float]:
        """Pre-compensation that seats a device of this latency on the group's
        current target lag; None when there is no target to aim at.

        A fresh seat satisfies ``lag = delay_s + precomp + latency`` (the trim
        cancels, §6.1) and the ladder drives every lag onto ``_target_lag``, so
        the pre-compensation is the difference. Not clamped at zero: a device
        slower than the one that set the target is served newer audio to come
        out on time, and ``_seat_position`` owns the only real bound (§A.2).
        """
        if self._target_lag is None:
            return None
        return self._target_lag - self._source.delay_s - latency_s

    async def _probe_reload(self, st: _Stream) -> None:
        """Measure one device's latency on the lead its reload opened, and seat
        it on the group's target from that rather than from the model
        (open-zone.md §7.5).

        The reading is not written to the model: it comes from a device just
        disturbed badly enough to need a reload, and the model seeds every
        future session's pre-compensation (§A.4).
        """
        deadline = time.monotonic() + STREAM_PROBE_MAX_S
        measured: Optional[float] = None
        try:
            while (self.running and st.probing
                   and self._streams.get(st.sid) is st):
                await asyncio.sleep(PREROLL_POLL_S)
                if st.parked_since is not None:
                    break      # absent: nothing to measure, and the lead would
                               # outlast the absence (_park_stream)
                if st.connected and st.opened_at is not None:
                    await self._probe_once(st)
                    if self._probe_settled(st):
                        measured = self._median(st.probe_hist)
                        break
                if time.monotonic() > deadline:
                    break
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"Sync reload probe failed for {st.name}: {e}")
        finally:
            self._end_probe(st, measured)

    def _end_probe(self, st: _Stream, measured: Optional[float]) -> None:
        """Apply what the probe measured and release the device onto content.
        Clearing ``probing`` is what lets the generator leave the lead, so it
        comes last: the seat it then takes reads the pre-comp set here."""
        if not st.probing:
            return
        if measured is not None:
            # Never learned here either way (§7.5); this only keeps a reading
            # the delay line cannot serve from choosing the seat.
            measured, _ = self._sane_probe(st, measured)
        precomp = (self._precomp_for_target(measured)
                   if measured is not None else None)
        if precomp is not None and not self._seat_fits(st, precomp):
            # A joiner slower than the target allows asks to be served audio
            # newer than the timeline holds. Seating it anyway clamps it to the
            # edge, where it plays early and no move of the reader can bring it
            # back — the one late-joiner failure the ladder cannot undo. Only
            # re-deriving the target with this device in it converges.
            st.latency_s = measured
            st.probing = False
            if st.join_realigned:
                self._park_stream(
                    st, f"it still cannot be seated against the "
                        f"{self._target_lag:.2f}s target after a re-align "
                        f"around it",
                    retry_s=STREAM_REALIGN_CAP_WINDOW_S)
                return
            st.join_realigned = True
            logger.warning(
                f"Sync stream {st.name} cannot be seated against the group's "
                f"{self._target_lag:.2f}s target (needs {precomp * 1000:.0f} ms "
                f"of pre-comp) — re-aligning the zone around it, once")
            # Past the interval floor: this is the one re-align it gets, and
            # waiting out the floor would leave it playing early meanwhile.
            self._request_realign(
                st, f"{st.name} needs a target this zone has not set",
                honour_interval=False)
            return
        if precomp is not None:
            st.latency_s = measured
            st.precomp_s = precomp
            logger.info(
                f"Sync stream {st.name} re-measured at {measured * 1000:.0f} ms "
                f"— seating at pre-comp {precomp * 1000:.0f} ms against a "
                f"{self._target_lag:.2f}s target")
        else:
            logger.info(
                f"Sync stream {st.name} probe did not settle — seating from "
                f"the learned model")
        # The generator seats on leaving the lead, so it only does so if it
        # ever entered one. A probe that ends before the device fetches would
        # otherwise leave the reader on its pre-reload seat — the seat the
        # unprobed path takes here is the one this replaces, not an extra.
        # Safe against the generator racing in: neither this nor the lead's
        # entry awaits between reading the flag and setting the other.
        if st.opened_at is None:
            self._seat_position(st, self._source)
        st.probing = False

    def _seat_after_preroll(self, st: _Stream, source) -> None:
        """Seat a reader whose device has already been playing this fetch.

        ``_seat_position`` assumes a fresh LOAD — media time restarting at zero,
        empty queue. After a lead neither holds, and the two corrections are
        independent.

        **The clock did not restart.** The device has consumed the same HTTP
        response since ``opened_at``, so its reported time is ``preroll_frames``
        past the first content sample; the lag reading is
        ``(start_pos + shift) / RATE + reported_time``, so the lead comes off
        the base or the session is wrong by its length.

        **The queue may not be empty.** ``latency_s`` is the steady part of the
        pipeline; the serve loop's pacing sawtooth is queue too. The caller
        pays it down before seating, so only its sleep-granularity residue
        arrives here — corrected anyway, since it is exact and one subtraction.

        ``precomp_s`` is restored afterwards: it is the model-comparable
        quantity ``_model_learn`` subtracts back out of the first stable lag,
        and a queue residue belongs to this changeover, not the device.
        """
        serve_ahead = max(0.0, st.preroll_frames / RATE
                          - (time.monotonic() - (st.opened_at or 0.0)))
        model_precomp = st.precomp_s
        st.precomp_s = model_precomp - serve_ahead
        try:
            self._seat_position(st, source)
        finally:
            st.precomp_s = model_precomp
        st.start_pos -= st.preroll_frames
        # Nothing may be read until the lead has drained, and what is left of
        # it at this moment is exactly the queue above: the part inside the
        # device plus the part the serve loop had run ahead. A reading taken
        # before that describes the silence, not the content.
        st.cooldown_until = max(
            st.cooldown_until,
            time.monotonic() + st.latency_s + serve_ahead + STREAM_POLL_S)
        logger.info(
            f"OpenZone {st.name} on content: latency "
            f"{st.latency_s * 1000:.0f} ms, pre-comp "
            f"{model_precomp * 1000:.0f} ms, lead "
            f"{st.preroll_frames / RATE:.1f}s ({serve_ahead * 1000:.0f} ms "
            f"of it still queued)")

    def _seat_position(self, st: _Stream, source) -> None:
        """Seat a reader for a device whose media clock starts at zero.

        Zeroes ``shift`` and re-bases ``start_pos`` because the lag reading is
        ``(start_pos + shift) / RATE + reported_time`` — a fresh LOAD restarts
        the reported time, so leaving either behind makes every subsequent
        measurement wrong by however far the session had already moved.
        Bounded by both ends of the delay line (open-zone.md §A.2)."""
        trim = int(st.trim_ms * RATE / 1000)
        precomp = int(st.precomp_s * RATE)
        pos = (int((time.monotonic() - self._epoch - source.delay_s) * RATE)
               - trim - precomp)
        floor = source.earliest_sample() + _rs.READ_MARGIN
        ceil = self._reader_ceiling(source)
        if pos < floor:
            logger.warning(
                f"Sync stream {st.name} clamped {(floor - pos) / RATE:.2f}s "
                f"forward — delay line was short at launch")
            pos = floor
        if pos > ceil >= floor:
            logger.warning(
                f"Sync stream {st.name} clamped {(pos - ceil) / RATE:.2f}s "
                f"back — seat was inside the write head's guard band")
            pos = ceil
        st.shift = 0.0
        st.moved_s = 0.0
        st.pos = float(pos)
        st.start_pos = int(pos)
        # Seating is the moment the device becomes the ladder's responsibility,
        # so it is also when its silence clock starts: one that never reports
        # is escalated rather than left in the zone unwatched.
        st.last_lag_at = time.monotonic()

    def _park_stream(self, st: _Stream, reason: str,
                     quiet: bool = False,
                     retry_s: float = STREAM_PARK_RETRY_S) -> None:
        """Take an absent device out of the group until it answers again
        (open-zone.md §7.1).

        Every rung assumes a device that is *present and wrong*, and the top
        one is actively harmful for a device that is not: it re-LOADs the whole
        zone on behalf of a speaker that cannot receive the LOAD. Absence is
        therefore its own state, not the bottom of the ladder — excluded from
        measurement, target derivation, the acquisition lock and re-alignment,
        and probed for its return on its own backoff (`_sweep_parked`).

        The signal is the cast provider failing to *resolve* the device, which
        is what separates absence from every kind of misbehaviour.

        Pre-compensation and trim are left alone: they are properties of the
        device and the room, unchanged by the absence, and they let it rejoin
        against the existing target instead of forcing a re-derivation.
        """
        now = time.monotonic()
        if st.parked_since is not None:
            st.park_probe_at = now + STREAM_PARK_RETRY_S
            # Resolution failing now outranks why it was yielded: it is
            # absent, so it is probed as absent until it answers.
            st.yield_kind = ""
            st.yield_reason = ""
            return
        st.parked_since = now
        st.parks += 1
        st.yield_kind = ""
        st.yield_reason = ""
        st.park_probe_at = now + retry_s
        st.acquired = False
        st.err_hist = []
        st.lag_hist = []
        st.slew_s = 0.0
        st.slew_ppm = 0.0
        st.slew_hold_until = 0.0
        st.futile_steps = 0
        st.last_step_error = None
        st.interrupted_since = None
        st.interrupt_held = 0.0
        # An absence must not push the group toward a re-align. The count asks
        # whether reloading works against the current target, and a device
        # that was not on the network never answered that question.
        st.reloads_since_align = 0
        st.stats = {**st.stats, "parked": True, "parks": st.parks}
        if quiet:
            return
        logger.warning(
            f"Sync stream parking {st.name} — {reason}. Out of the group "
            f"until it answers, retried in {retry_s:.0f}s; the zone is not "
            f"re-aligned for it (park #{st.parks})")

    def _park_unplayed(self, st: _Stream, reason: str) -> None:
        """Park a device that answers but does not play, on a doubling
        back-off: every retry is a LOAD (open-zone.md §7.1)."""
        st.noplay_parks += 1
        self._park_stream(
            st, reason,
            retry_s=min(STREAM_PARK_RETRY_S * 2 ** st.noplay_parks,
                        STREAM_NOPLAY_RETRY_MAX_S))

    # Per-device policy and locks
    def _policy_key(self, player_id: str) -> str:
        """The zone-member id a policy is stored under.

        A zone streams to ``cast:<uuid>``, but a lock is set on whatever the
        user is looking at — a WiiM card is ``wiim:<ip>`` — so any other id is
        matched to the Cast device answering on the same address. The uuid is
        stable where the address follows the DHCP lease."""
        pid = (player_id or "").strip()
        if not pid or pid.startswith("cast:"):
            return pid
        host = self._device_key(pid)
        infos = getattr(self.cast, "_infos", None) or {}
        for uuid_str, info in list(infos.items()):
            if host and (getattr(info, "host", "") or "").strip() == host \
                    and not getattr(info, "is_group", False):
                return f"cast:{uuid_str}"
        return pid

    def policy(self, player_id: str) -> dict:
        """``{"mode", "lock"}`` for a device; ``lock`` is None or
        ``{"until": epoch|None, "reason", "by", "at"}``. An expired lock is
        cleared here, so every reader sees the same answer."""
        key = self._policy_key(player_id)
        rec = self._policies.get(key) or {}
        lock = rec.get("lock")
        if lock and lock.get("until") and time.time() >= float(lock["until"]):
            rec = {**rec, "lock": None}
            self._store_policy(key, rec)
            logger.info(f"Zone lock on {self._player_name(key)} expired")
            lock = None
        mode = rec.get("mode") if rec.get("mode") in POLICY_MODES else "auto"
        handback = (not lock and float(rec.get("handback_until") or 0)
                    > time.time())
        return {"mode": mode, "lock": lock or None, "handback": handback}

    def policies(self) -> dict:
        return {pid: {**self.policy(pid), "name": self._player_name(pid)}
                for pid in list(self._policies)}

    def _store_policy(self, key: str, rec: dict) -> None:
        if float(rec.get("handback_until") or 0) <= time.time():
            rec.pop("handback_until", None)
        if (rec.get("mode", "auto") == "auto" and not rec.get("lock")
                and not rec.get("handback_until")):
            self._policies.pop(key, None)       # the default is not stored
        else:
            self._policies[key] = rec
        self._write_json(self._policy_file, self._policies)

    def _set_lock(self, player_id: str, locked: bool, minutes: float = 0,
                  reason: str = "", by: str = "") -> Optional[dict]:
        key = self._policy_key(player_id)
        rec = dict(self._policies.get(key) or {})
        if locked:
            now = time.time()
            rec.pop("handback_until", None)
            rec["lock"] = {
                "until": now + float(minutes) * 60 if minutes else None,
                "reason": reason, "by": by, "at": now,
            }
            logger.info(f"Zone lock on {self._player_name(key)}"
                        f"{f' for {minutes:g} min' if minutes else ''}"
                        f"{f' — {reason}' if reason else ''}"
                        f"{f' (by {by})' if by else ''}")
        else:
            if rec.get("lock"):
                logger.info(f"Zone lock on {self._player_name(key)} lifted"
                            f"{f' (by {by})' if by else ''} — handed back "
                            f"to the zone")
                rec["handback_until"] = time.time() + HANDBACK_S
            rec["lock"] = None
        self._store_policy(key, rec)
        return rec.get("lock")

    async def set_policy(self, player_id: str, mode: Optional[str] = None,
                         lock: Optional[str] = None, minutes: float = 0,
                         by: str = "") -> dict:
        """Change a device's zone policy and apply it to a running session.

        ``lock`` is "lock", "unlock" or "toggle"; ``minutes`` bounds a lock
        (0 = until lifted). Takes effect at once: locking a device the zone
        is playing on stops the zone's stream there, so the speaker is free
        for its input; lifting one lets it back in at the next probe."""
        key = self._policy_key(player_id)
        if not key:
            return {"success": False, "error": "player_id required"}
        if mode is not None:
            if mode not in POLICY_MODES:
                return {"success": False, "error": f"unknown mode '{mode}'"}
            rec = dict(self._policies.get(key) or {})
            rec["mode"] = mode
            self._store_policy(key, rec)
        if lock is not None:
            if lock not in ("lock", "unlock", "toggle"):
                return {"success": False, "error": f"unknown lock action '{lock}'"}
            want = (not self.policy(key)["lock"]) if lock == "toggle" \
                else lock == "lock"
            self._set_lock(key, want, minutes=minutes, by=by)
        await self._apply_policy(key)
        return {"success": True, "player_id": key, **self.policy(key)}

    async def _apply_policy(self, key: str) -> None:
        pol = self.policy(key)
        for st in list(self._streams.values()):
            if st.player_id != key:
                continue
            if pol["lock"]:
                if st.parked_since is not None and st.yield_kind == "lock":
                    continue
                playing_ours = st.parked_since is None
                self._yield_stream(st, "lock", _lock_label(pol["lock"]))
                if playing_ours:
                    await self._release_device(st)
            elif st.parked_since is not None and st.yield_kind:
                st.free_since = None
                st.park_probe_at = 0.0          # re-judge it at the next poll

    def _consume_handback(self, player_id: str) -> None:
        """A handback buys one LOAD: spent as it is issued."""
        key = self._policy_key(player_id)
        rec = self._policies.get(key)
        if rec and rec.get("handback_until"):
            rec = {**rec, "handback_until": 0}
            self._store_policy(key, rec)

    async def _release_device(self, st: _Stream) -> None:
        """Stop the zone's stream on a device it has just given up, so the
        speaker is idle for whatever the user switches it to — only while
        what it is playing is still ours."""
        if _is_client(st.player_id):
            if st.ws is not None:
                try:
                    await st.ws.send_json({"type": "stop"})
                except Exception:
                    pass
            return
        casts = getattr(self.cast, "_casts", None) or {}
        cast = casts.get(st.player_id.split(":", 1)[1])
        if cast is None or self._cast_owner(cast) is not None:
            return
        try:
            await asyncio.to_thread(cast.quit_app)
        except Exception as e:
            logger.debug(f"Sync release of {st.name} failed: {e}")

    def _cast_owner(self, cast) -> Optional[str]:
        """The Cast app or media that holds this device instead of the zone,
        or None. Read off cached receiver/media status: no network.

        Foreign is another app in the foreground, or the default receiver
        playing media that is not a zone stream (an announcement, a phone
        casting a track). Nothing running, the home screen, or the default
        receiver idle on someone else's finished media are all free.
        """
        try:
            cs = getattr(cast, "status", None)
            app = getattr(cs, "app_id", None) or ""
            # The custom receiver and the default one are both ours: a device
            # that fell back from the first plays on the second.
            if app and app not in (DEFAULT_APP_ID, BACKDROP_APP_ID) \
                    and app != self.app_id:
                return getattr(cs, "display_name", "") or f"Cast app {app}"
            if not app or app in (BACKDROP_APP_ID, self.app_id):
                return None
            ms = cast.media_controller.status
            cid = getattr(ms, "content_id", "") or ""
            state = getattr(ms, "player_state", "") or ""
            if (cid and STREAM_PATH not in cid
                    and state in ("PLAYING", "BUFFERING", "PAUSED")):
                return (f"another cast ({getattr(ms, 'title', '') or cid})")
        except Exception as e:
            logger.debug(f"Sync cast owner read failed: {e}")
        return None

    async def _claim_input(self, player_id: str, idle: bool = False) -> None:
        """Put a box the zone is entitled to take on its network input, ahead
        of the LOAD (open-zone.md §7.1): ``reclaim``, a lock just lifted, or a
        TV input found idle.

        The LOAD makes the same switch on a box that is awake to take it; said
        to the box itself, it does not depend on Cast having noticed."""
        pol = self.policy(player_id)
        if self._input_claimer is None or not (
                pol["mode"] == "reclaim" or pol["handback"] or idle):
            return
        host = self._device_key(player_id)
        if not host:
            return
        try:
            took = await self._on_main(self._input_claimer(host))
        except Exception as e:
            logger.debug(f"Sync input claim failed for {player_id}: {e}")
            return
        if took:
            logger.info(f"Sync stream {self._player_name(player_id)} switched "
                        f"to its network input — taken from {took}")

    async def _foreign_owner(self, st: _Stream, cast=None,
                             cast_apps: bool = True,
                             input_owner=None) -> Optional[tuple]:
        """``(kind, owner)`` when someone else is using this device, else None.

        Two sensors, because Cast sees only half of it. Another Cast app shows
        in the receiver status ("cast"). A LinkPlay box switched to HDMI-ARC,
        optical, Bluetooth… just looks like a receiver that stopped playing,
        and a LOAD switches it back to the network input — so its input is
        read from the box itself ("input"), and that answer wins.
        ``input_owner`` passes a reading the caller has just taken.
        """
        pol = self.policy(st.player_id)
        st.input_idle = False
        if pol["lock"]:
            return "lock", _lock_label(pol["lock"])
        if pol["mode"] == "reclaim":
            return None           # the zone wins: every LOAD goes ahead
        resolve = self._input_resolver
        if resolve is not None or input_owner is not None:
            host = self._device_key(st.player_id)
            if host or input_owner is not None:
                owner = input_owner
                if owner is None:
                    try:
                        owner = await self._on_main(resolve(host))
                    except Exception as e:
                        logger.debug(f"Sync input check failed for {st.name}: {e}")
                        owner = None
                if owner and pol["handback"]:
                    logger.info(f"Sync stream {st.name} handed back to the "
                                f"zone — taking it from {owner}")
                    owner = None
                if owner and pol["mode"] == "auto" and self._input_idle is not None:
                    try:
                        st.input_idle = bool(host) and await self._on_main(
                            self._input_idle(host))
                    except Exception as e:
                        logger.debug(f"Sync idle check failed for {st.name}: {e}")
                    if st.input_idle:
                        logger.info(f"Sync stream {st.name} is on {owner} with "
                                    f"nothing playing — free to take")
                        owner = None
                if owner:
                    if pol["mode"] == "sticky":
                        # Switching input is the lock: going back to the
                        # network input on its own (a TV sleeping) must not
                        # hand the speaker back mid-game.
                        lock = self._set_lock(st.player_id, True,
                                              reason=owner, by="sticky")
                        return "lock", _lock_label(lock)
                    return "input", owner
        if not cast_apps:
            return None
        if cast is None:
            casts = getattr(self.cast, "_casts", None) or {}
            cast = casts.get(st.player_id.split(":", 1)[1])
        owner = self._cast_owner(cast) if cast is not None else None
        return ("cast", owner) if owner else None

    def _yield_stream(self, st: _Stream, kind: str, owner: str) -> None:
        """Step a device out of the zone because someone else is using it
        (open-zone.md §7.1).

        A park in every respect the ladder cares about — out of measurement,
        the target, acquisition and re-align — but probed for the owner
        leaving rather than for the device answering, and let back in only
        after a settled free run (_yield_over). Nothing is LOADed meanwhile.
        """
        if st.parked_since is not None and st.yield_kind:
            if (kind, owner) != (st.yield_kind, st.yield_reason):
                logger.info(f"Sync stream {st.name} now held by {owner}")
            st.yield_kind, st.yield_reason = kind, owner
            st.free_since = None
            return
        was_parked = st.parked_since is not None
        self._park_stream(st, owner, quiet=True)
        logger.warning(
            f"Sync stream yielding {st.name} to {owner} — out of the group "
            f"and not re-LOADed while it is in use; rejoins "
            f"{'when unlocked' if kind == 'lock' else 'once free'} "
            f"(yield #{st.yields + 1})")
        st.yield_kind, st.yield_reason = kind, owner
        st.free_since = None
        st.yields += 1
        if not was_parked:
            st.parks -= 1        # a yield is not an absence
        st.park_probe_at = time.monotonic() + STREAM_YIELD_PROBE_S
        st.stats = {**st.stats, "parked": False, "parks": st.parks,
                    "yielded": owner, "yields": st.yields}

    async def _yield_over(self, st: _Stream, cast) -> bool:
        """Whether a yielded device has been free for its whole settle window.
        Longer after an input than after a Cast app: inputs flap as a TV
        wakes or sleeps."""
        owner = await self._foreign_owner(st, cast)
        now = time.monotonic()
        if owner is not None:
            if owner != (st.yield_kind, st.yield_reason):
                self._yield_stream(st, *owner)
            st.free_since = None
            return False
        if st.free_since is None:
            st.free_since = now
        if st.yield_kind == "lock" or self.policy(st.player_id)["mode"] == "reclaim":
            settle = STREAM_YIELD_FREE_LOCK_S     # a person decided
        elif st.input_idle:
            settle = 0.0                          # two silent minutes are its settling
        elif st.yield_kind == "input":
            settle = STREAM_YIELD_FREE_INPUT_S
        else:
            settle = STREAM_YIELD_FREE_CAST_S
        return now - st.free_since >= settle

    async def _rejoin_stream(self, st: _Stream) -> None:
        """Probe a parked device and put it back if it answers.

        The rejoin is a per-device reload, not a group event: the target is
        already established and this device's pre-compensation still describes
        it, so it re-seats against what the zone is already doing and the
        ladder converges whatever residue is left. Nothing the other speakers
        are doing changes.
        """
        try:
            if not self.running or self._streams.get(st.sid) is not st:
                return
            uuid_str = st.player_id.split(":", 1)[1]
            if _is_client(st.player_id):
                # Present is connected: a client is reached on its own socket.
                cast = uuid_str in self._client_ws or None
                why = "the receiver is not connected"
            else:
                try:
                    cast = await self._on_main(self.cast._get_cast(uuid_str))
                except Exception as e:
                    logger.debug(f"Sync rejoin probe failed for {st.name}: {e}")
                    cast = None
                why = "the cast provider cannot resolve it"
            if not cast:
                if st.yield_kind:
                    self._park_stream(st, why)
                st.park_probe_at = time.monotonic() + STREAM_PARK_RETRY_S
                return
            if cast is True:
                cast = None
            if st.yield_kind and not await self._yield_over(st, cast):
                return
            away = time.monotonic() - (st.parked_since or time.monotonic())
            st.parked_since = None
            st.stats = {**st.stats, "parked": False, "yielded": ""}
            if st.yield_kind:
                logger.info(
                    f"Sync stream {st.name} free again after {away:.0f}s "
                    f"yielded to {st.yield_reason} — rejoining against the "
                    f"group's existing target")
            else:
                logger.info(
                    f"Sync stream {st.name} answered again after {away:.0f}s "
                    f"away — rejoining against the group's existing target")
            st.yield_kind = ""
            st.yield_reason = ""
            st.free_since = None
            st.join_realigned = False      # a new return earns its own re-align
            # If it drops again between this probe and the LOAD, _launch_stream
            # parks it once more and the backoff simply resumes.
            st.reloads_since_align = 0     # back from absent, not failing
            await self._reload_stream(st, rejoin=True)
        finally:
            st.park_probing = False

    def _sweep_parked(self) -> None:
        """Probe each parked device for its return, on its own backoff.

        Off the poll: resolution can block for as long as the provider's own
        timeout, and the poll pass owns every other speaker in the zone.
        """
        if self._realigning:
            return
        now = time.monotonic()
        for st in list(self._streams.values()):
            if st.parked_since is None or st.park_probing:
                continue
            if now < st.park_probe_at:
                continue
            st.park_probing = True
            st.park_probe_at = now + (STREAM_YIELD_PROBE_S if st.yield_kind
                                      else STREAM_PARK_RETRY_S)
            asyncio.create_task(self._rejoin_stream(st))

    def _sweep_inputs(self) -> None:
        """Read each present member's input, off the poll (open-zone.md §7.1).

        Cast cannot see a LinkPlay box leave for HDMI-ARC and may go on
        reporting PLAYING from it; this is what notices within seconds rather
        than when the silence sweep escalates. One read in flight per device.
        """
        if self._input_reader is None or self._realigning or self._preroll:
            return
        now = time.monotonic()
        for st in list(self._streams.values()):
            if (st.parked_since is not None or st.pos is None or st.probing
                    or st.input_checking or now < st.input_check_at):
                continue
            st.input_checking = True
            st.input_check_at = now + STREAM_INPUT_POLL_S
            asyncio.create_task(self._check_input(st))

    async def _check_input(self, st: _Stream) -> None:
        try:
            host = self._device_key(st.player_id)
            if not host:
                return
            try:
                got = await self._on_main(self._input_reader(host))
            except Exception as e:
                logger.debug(f"Sync input read failed for {st.name}: {e}")
                return
            if got is None:                     # not LinkPlay
                st.input_mode, st.input_owner, st.input_strikes = None, "", 0
                return
            mode, owner = got.get("mode"), got.get("owner") or ""
            st.input_mode, st.input_owner = mode, owner
            if (self._streams.get(st.sid) is not st
                    or st.parked_since is not None):
                return
            live = (st.state == "PLAYING" and st.last_lag_at is not None
                    and time.monotonic() - st.last_lag_at < STREAM_INPUT_FRESH_S)
            candidate = (live and not got.get("stale")
                         and not got.get("input"))
            if candidate and st.input_learn_mode == mode \
                    and self._input_learner is not None:
                # The zone is audibly playing here, and has been across two
                # readings of the same mode, so that mode is Cast's own — not
                # an AirPlay takeover read before Cast's status caught up.
                # Learned rather than listed: the API document does not say
                # which mode Cast is.
                try:
                    if await self._on_main(
                            _acall(self._input_learner, host, mode)):
                        owner = ""
                        st.input_owner = ""
                except Exception as e:
                    logger.debug(f"Sync input learn failed for {st.name}: {e}")
            st.input_learn_mode = mode if candidate else None
            if not owner:
                st.input_strikes = 0
                return
            st.input_strikes += 1
            if st.input_strikes < STREAM_INPUT_STRIKES:
                return
            st.input_strikes = 0
            verdict = await self._foreign_owner(st, cast_apps=False,
                                                input_owner=owner)
            if self._streams.get(st.sid) is not st \
                    or st.parked_since is not None:
                return
            if verdict is not None:
                self._yield_stream(st, *verdict)
                return
            now = time.monotonic()
            if (self.policy(st.player_id)["mode"] == "reclaim"
                    and (st.last_reload is None or now - st.last_reload
                         > STREAM_RELOAD_MIN_INTERVAL_S)):
                # Nothing steps aside, so the box is taken back: Cast goes on
                # reporting PLAYING from an input, and no other rung sees it.
                st.last_reload = now
                logger.warning(f"Sync stream reclaiming {st.name} from {owner}")
                asyncio.create_task(self._reload_stream(st, rejoin=True))
        finally:
            st.input_checking = False

    def _sweep_interrupted(self) -> None:
        """Reload any receiver taken out of playback (open-zone.md §7.1).

        An interruption produces no measured error while it lasts, and the
        device resumes into its own buffer — as far behind as it was held,
        which is past the reader's forward authority. Every rung below the
        reload is unreachable by construction, so this decides on the cause
        (``player_state``) rather than waiting three polls for the symptom.

        Retried every ``STREAM_INTERRUPT_RELOAD_MIN_S`` while the device stays
        down; issuing a LOAD into a held receiver is still worth it, since it
        is the only thing that drops the buffer it would resume into.

        Gated on ``natural_lag`` so a device still starting is left to the
        launch path, and on the cooldown so a reload's own re-acquisition is
        not read as the fault. Not routed through ``_escalate_shortfall``: this
        is a local fault, and re-aligning the zone for it is wrong at any count.
        """
        if self._realigning or self._preroll:
            return
        now = time.monotonic()
        for st in list(self._streams.values()):
            if st.pos is None or st.natural_lag is None:
                continue
            if st.parked_since is not None:
                continue     # absent, not interrupted (_park_stream)
            if st.probing:
                continue     # already on the rung this would reach: it is
                             # playing a lead a reload opened (_probe_reload)
            held = (now - st.interrupted_since
                    if st.interrupted_since is not None else st.interrupt_held)
            if held < STREAM_INTERRUPT_MIN_S or now < st.cooldown_until:
                continue
            if (st.last_interrupt_reload is not None
                    and now - st.last_interrupt_reload
                    < STREAM_INTERRUPT_RELOAD_MIN_S):
                continue
            st.last_interrupt_reload = now
            st.interrupt_held = 0.0
            st.interrupts += 1
            st.stats["interrupts"] = st.interrupts
            logger.warning(
                f"Sync stream {st.name} left playback for {held:.1f}s "
                f"(state={st.state or 'unknown'}) — reloading rather than "
                f"waiting out an offset the reader cannot step away")
            asyncio.create_task(self._reload_stream(st))

    def _sweep_silent(self) -> None:
        """Escalate any device that has stopped reporting a playable position
        (open-zone.md §7.1).

        The ladder runs on measured error, so a device reporting none is not
        merely uncorrected but unseen — it falls out of ``lags`` and plays
        whatever it has left for the rest of the session. Silence is therefore
        its own fault class, escalated through the same ladder: only a fresh
        LOAD retrieves a receiver that has stopped following the stream.

        Held off during a re-align, when every receiver is expected to be
        quiet, and gated on ``last_lag_at`` so a device still coming up is not
        escalated before it has had a chance to report.
        """
        if self._realigning:
            return
        now = time.monotonic()
        for st in list(self._streams.values()):
            if st.pos is None or st.last_lag_at is None:
                continue
            if st.parked_since is not None:
                continue     # its silence is already accounted for, and the
                             # rungs this would reach cannot touch it
            if st.probing:
                continue     # silent by design, and bounded: the lead is
                             # capped at STREAM_PROBE_MAX_S (_probe_reload)
            silent = now - st.last_lag_at
            if silent < STREAM_SILENT_MAX_S:
                continue
            st.stats["silent_s"] = round(silent, 1)
            self._escalate_shortfall(
                st, f"{st.name} has reported no playable position for "
                    f"{silent:.0f}s")

    def _escalate_shortfall(self, st: _Stream, reason: str) -> None:
        """A correction the rung below could not deliver: pick the one above
        (open-zone.md §7.1).

        Which rung applies is a question of capability, not severity. A reload
        re-seats at ``play_now - delay_s - trim - precomp`` and the device plays
        that sample only once refilled, so it lands on target only if it
        resumes within ``target_lag - (delay_s + trim + precomp)`` — a budget
        fixed by the group's geometry, and a couple of hundred milliseconds for
        the most pre-compensated speaker against refills measured in seconds.
        Past ``STREAM_RELOADS_BEFORE_REALIGN`` it re-creates the fault rather
        than rescuing it, and only re-deriving the target converges."""
        if st.parked_since is not None:
            return       # absent: no rung applies, and the one above would
                         # re-LOAD the zone for it (_park_stream)
        if self._source_starving():
            return       # the source is short, not this device
        now = time.monotonic()
        if st.reloads_since_align >= STREAM_RELOADS_BEFORE_REALIGN:
            if not st.heard_since_load:
                # Never played since its LOAD: re-loading every other room
                # cannot change that, so it waits out of the group instead.
                self._park_unplayed(
                    st, f"{reason}; it has not played since it was loaded")
                return
            # Past this point a reload is not a slower rescue but one that
            # cannot work, so a re-align held off by its own floor waits — it
            # must not fall back to re-dropping this device's buffer for
            # nothing, which is a loop that outlasts the outage it is treating.
            self._request_realign(
                st, f"{reason}, after {st.reloads_since_align} reload(s)")
            return
        # Rate-limited, and safe to lose to that limit: the rung below either
        # moved nothing or moved something the device did not follow, so a
        # deferred reload costs alignment on one device rather than leaving its
        # reader on the head.
        if (st.last_reload is None
                or now - st.last_reload > STREAM_RELOAD_MIN_INTERVAL_S):
            # Stamped here, not in the coroutine: the interval must close when
            # the reload is decided, or a second poll schedules another before
            # the first runs.
            st.last_reload = now
            logger.warning(f"Sync stream escalating — {reason}")
            asyncio.create_task(self._reload_stream(st))

    def _request_realign(self, st: _Stream, reason: str,
                         honour_interval: bool = True) -> bool:
        """Start a group re-align on ``st``'s behalf, within the cap
        (open-zone.md §7.1). Past the cap ``st`` is parked instead.
        False if nothing was started."""
        if self._realigning:
            return False
        now = time.monotonic()
        self._realign_log = [t for t in self._realign_log
                             if now - t < STREAM_REALIGN_CAP_WINDOW_S]
        if len(self._realign_log) >= STREAM_REALIGN_CAP_N:
            self._park_stream(
                st, f"the zone re-aligned {len(self._realign_log)} times in "
                    f"{STREAM_REALIGN_CAP_WINDOW_S / 60:.0f} min without "
                    f"settling ({reason})",
                retry_s=STREAM_REALIGN_CAP_WINDOW_S)
            return False
        if (honour_interval and self._last_realign is not None
                and now - self._last_realign <= STREAM_REALIGN_MIN_INTERVAL_S):
            return False
        self._last_realign = now      # stamped on decision, not in the task
        self._realign_log.append(now)
        asyncio.create_task(self._realign_group(reason))
        return True

    async def _realign_group(self, reason: str) -> None:
        """Re-establish the whole group's timing, as at session start
        (open-zone.md §7.1). The ladder's last rung.

        Session start converges because it does not aim at a fixed target: every
        device is LOADed together and ``_target_lag`` is *derived* from the lags
        that result, so whatever the receivers did defines aligned. A per-device
        reload inherits a target set under different conditions and cannot move
        it, which is how it reproduces one offset indefinitely.

        So: re-LOAD everyone onto the silent lead session start uses, re-measure
        every device on it, seat from that, and clear the target so the monitor
        re-derives it. The source is untouched — the timeline was never the
        problem, only the devices' relationship to it.

        The group is muted for the re-acquisition rather than playing through
        it (§7.5): pulling five devices together on content is the echo this
        exists to remove, and silence in every room is the better cost.

        The re-measured lags must NOT reach the model: they are re-acquisition
        figures, not natural startup latency, and would seed every future
        session's pre-compensation with this incident (§A.4).
        """
        if not self.running:
            return
        # A parked device is not re-LOADed with the group: it cannot receive
        # the LOAD, and including it would re-derive the target from a set the
        # zone is not actually playing on. It rejoins on its own probe.
        streams = [st for st in self._streams.values()
                   if st.pos is not None and st.parked_since is None]
        if not streams:
            return
        self._realigning = True
        try:
            logger.warning(f"Sync group re-aligning {len(streams)} device(s) "
                           f"— {reason}")
            # Read before clearing the target: _step_cooldown_s is derived from
            # it, and the cooldown below has to outlast a full re-acquisition.
            cooldown = self._step_cooldown_s()
            self._target_lag = None
            # One poll past the per-device cooldown, not level with it: the
            # target must come from readings taken after the devices became
            # eligible, not from the ones straddling the boundary.
            self._target_wait_until = time.monotonic() + cooldown + STREAM_POLL_S
            self._acquire_deadline = self._target_wait_until + 25
            model_lags = {st.player_id: self._model.get(st.player_id, {}).get("lag_s")
                          for st in streams}
            provisional = (max(model_lags.values()) + STREAM_LAG_MARGIN_S
                           if all(v is not None for v in model_lags.values())
                           else None)
            now = time.monotonic()
            for st in streams:
                lag = model_lags.get(st.player_id)
                st.precomp_s = (max(0.0, provisional - lag)
                                if provisional is not None and lag is not None
                                else 0.0)
                st.natural_lag = None     # re-derive the target from what lands
                st.learn_lag = False
                st.reloads_since_align = 0
                st.clamp_logged = 0.0
                st.err_hist = []
                st.lag_hist = []
                st.slew_s = 0.0
                st.slew_ppm = 0.0
                st.slew_hold_until = 0.0
                st.acquired = False
                st.futile_steps = 0
                st.last_step_error = None
                # The device is about to be quiet for a re-acquisition, which
                # is expected and must not read as the silence fault — nor,
                # once it leaves PLAYING to take the LOAD, as an interruption.
                st.last_lag_at = now
                st.interrupted_since = None
                st.interrupt_held = 0.0
                st.preroll_frames = 0
                st.opened_at = None
                st.heard_since_load = False
                # Supersedes any probe in flight: this re-LOADs the device
                # anyway, and the probe aims at a target about to be cleared.
                st.probing = False
                if st.probe_task is not None:
                    st.probe_task.cancel()
                    st.probe_task = None
                st.probe_hist = []
                st.fit_lost_at = now
                st.cooldown_until = now + cooldown
                if st.resampler is not None:
                    st.resampler.reset()
                # Not seated here: the lead below re-measures where each reader
                # belongs, and _end_preroll seats from that. The model values
                # above stand as the fallback if nothing measures.
            # Re-enter the session's own pre-roll (§7.5). Set before the LOADs,
            # because the generator decides on this flag as each fetch opens.
            self._preroll_realign = True
            self._preroll = True
            self._preroll_target_s = 0.0      # the delay line is already full
            # Silence, not an echo: the group is muted until the probe settles,
            # so the re-acquisition is not performed in front of the listener
            # (_acquire_gain). _end_preroll releases the fade.
            #
            # One budget spans the lead and the acquisition after it, timed
            # from here, so the zone's total silence is bounded by
            # STREAM_REALIGN_MAX_S however the two divide.
            self._fade_start = None
            self._acquire_from = now
            self._acquire_max_s = STREAM_REALIGN_MAX_S
            if self._preroll_task is not None:
                self._preroll_task.cancel()
            self._preroll_task = asyncio.create_task(self._preroll_probe())
            await asyncio.gather(
                *(self._launch_stream(st.player_id, st.sid, gate="full")
                  for st in streams),
                return_exceptions=True)
        except Exception as e:
            logger.warning(f"Sync group re-align failed: {e}")
        finally:
            self._realigning = False

    async def _reload_stream(self, st: _Stream, rejoin: bool = False) -> None:
        """Re-LOAD one receiver and re-seat its reader at the live edge.

        The escape hatch for a device the ladder cannot reach: an assistant
        notification or an incoming call holds the receiver for long enough
        that the device ends up further behind than there is buffer ahead of
        it, and no move of the reader can close a gap that large on a live
        source (open-zone.md §A.2). Only the device's own buffer can be
        dropped, which is what a fresh LOAD does."""
        if not self.running or self._streams.get(st.sid) is not st:
            return
        # Before any counter moves: a device someone else is using is not a
        # device the ladder failed to reach, and re-LOADing it takes it back
        # from them (a WiiM on HDMI-ARC flips to the network input).
        owner = await self._foreign_owner(st)
        if owner is not None:
            self._yield_stream(st, *owner)
            return
        if not self.running or self._streams.get(st.sid) is not st:
            return
        st.reloads += 1
        # The re-align budget counts reloads that failed to fix a device the
        # ladder could not reach. A device that was absent has not failed at
        # anything, and charging its return a strike leaves it one ordinary
        # correction away from muting the whole zone.
        if not rejoin:
            st.reloads_since_align += 1
        st.last_reload = time.monotonic()
        # A fresh LOAD restarts the reported media time, so the silent lead
        # this device may have been seated against no longer exists — and the
        # probe's clock origin along with it.
        st.preroll_frames = 0
        st.opened_at = None
        st.probe_hist = []
        st.heard_since_load = False
        # Re-measure on the lead this fetch opens instead of re-seating from
        # the model (_probe_reload). Needs a target to aim at; during pre-roll
        # the device is already on the shared lead and _end_preroll owns it.
        probing = (self._target_lag is not None
                   and not self._preroll
                   and st.parked_since is None)
        st.probing = probing
        # This interruption has now been treated. Leaving the reading behind
        # would re-fire the rung one cooldown later on evidence the reload
        # already answered — and the reload's own re-acquisition, which is not
        # PLAYING either, re-arms it immediately if the device is still down.
        st.interrupted_since = None
        st.interrupt_held = 0.0
        logger.warning(f"Sync stream reloading {st.name} — the correction "
                       f"ladder could not reach it by moving the reader "
                       f"(reload #{st.reloads})")
        if not probing:
            self._seat_position(st, self._source)
        # else: the seat is what the probe is measuring, so it waits for the
        # lead to end (_seat_after_preroll). The stale `pos` stands until then;
        # nothing reads from it on the lead, and leaving it set keeps the
        # device present to the sweeps.
        st.err_hist = []
        st.lag_hist = []
        st.slew_s = 0.0
        st.slew_ppm = 0.0
        st.slew_hold_until = 0.0
        st.acquired = False          # re-acquiring: step small offsets away
        if rejoin:
            st.join_hold, st.join_fade = time.monotonic(), None
        st.futile_steps = 0          # a fresh LOAD is a fresh relationship
        st.last_step_error = None
        # A reload's own re-acquisition is silence the sweep must not charge
        # against the device, and it is also what paces the next escalation:
        # a receiver that does not come back reaches the rung above one
        # STREAM_SILENT_MAX_S later, not immediately.
        st.last_lag_at = time.monotonic()
        st.fit_lost_at = time.monotonic()
        # The heaviest disturbance there is — the device drops its buffer and
        # refills it — so it needs at least the full observation latency before
        # its readings mean anything (_step_cooldown_s). A reload demotes the
        # device to unacquired, where two readings authorise a step, so a
        # cooldown that expires early does not merely delay the recovery: the
        # stale pair steps the reader straight back to where the reload just
        # rescued it from.
        st.cooldown_until = time.monotonic() + self._step_cooldown_s()
        if st.resampler is not None:
            st.resampler.reset()
        if probing:
            # Before the LOAD, so the cap covers a launch that never lands —
            # otherwise the lead stays open indefinitely.
            if st.probe_task is not None:
                st.probe_task.cancel()
            st.probe_task = asyncio.create_task(self._probe_reload(st))
        await self._launch_stream(st.player_id, st.sid, gate="none")

    async def _pcm_stream(self, st: _Stream, header: bool = True):
        """Async generator: endless WAV cut from the shared timeline for one
        device, paced to stay at most STREAM_AHEAD_S ahead of real time.
        ``header=False`` for the receiver socket, which also gets ``_FLUSH``
        where a skip cuts it (_apply_flush)."""
        st.gen += 1
        mine = st.gen
        st.connected = True
        st.cooldown_until = max(st.cooldown_until,
                                time.monotonic() + STREAM_CONNECT_GRACE_S)
        logger.info(f"Sync stream opened: {st.name}"
                    f"{f' (fetch #{mine}, superseding #{mine - 1})' if mine > 1 else ''}")
        try:
            if header:
                yield _wav_header()
            source = self._source
            delay = source.delay_s
            block = int(RATE * STREAM_BLOCK_S)
            if self._preroll or st.probing:
                # A silent lead, paced to real time exactly as content is, so
                # that the device's own buffering shows up as a lag in its
                # reported media time and the probe can read it off
                # (_preroll_probe). Nothing is read from the source and no
                # reader is seated: the delay line is still filling, and where
                # this reader belongs is not known until the probe says so.
                # After a reload only the second reason applies, and it applies
                # unchanged (_probe_reload).
                silence = _encode_s16(np.zeros((block, CHANNELS),
                                               dtype=np.float32))
                if st.opened_at is None:
                    # Only a fresh LOAD restarts the media clock, so only a
                    # fresh LOAD re-origins the probe. A fetch superseding a
                    # dropped one (§A.5) is the same clock through a new socket:
                    # re-stamping would subtract the lead so far from the
                    # latency, re-zeroing it from the seat.
                    st.opened_at = time.monotonic()
                    st.preroll_frames = 0
                    st.probe_hist = []
                while (self.running and (self._preroll or st.probing)
                       and self._streams.get(st.sid) is st and st.gen == mine):
                    ahead = (st.preroll_frames / RATE
                             - (time.monotonic() - st.opened_at))
                    if ahead > STREAM_AHEAD_S:
                        await asyncio.sleep(STREAM_BLOCK_S / 2)
                        continue
                    st.preroll_frames += block
                    st.served += block
                    yield silence
                if not (self.running and self._streams.get(st.sid) is st
                        and st.gen == mine):
                    return       # superseded mid-lead: seating would describe
                                 # a fetch that is no longer being consumed
                # Pay the serve-ahead down before seating. Where in the serve
                # loop's sawtooth a generator sits when the lead ends is
                # arbitrary and per-device, but it is queue the device plays
                # before reaching content, so seating against it leaves
                # neighbours a block apart. Waiting costs nothing: the device
                # plays that queue either way, and it is silence.
                while (self.running and self._streams.get(st.sid) is st
                       and st.gen == mine):
                    over = (st.preroll_frames / RATE
                            - (time.monotonic() - st.opened_at))
                    if over <= 0.0:
                        break
                    await asyncio.sleep(min(over, STREAM_BLOCK_S / 2))
                if not (self.running and self._streams.get(st.sid) is st
                        and st.gen == mine):
                    return
                self._seat_after_preroll(st, source)
            if st.pos is None:
                self._seat_position(st, source)
            while (self.running and self._streams.get(st.sid) is st
                   and st.gen == mine):
                if st.flush_to is not None:
                    self._apply_flush(st)
                    yield _FLUSH
                    continue
                ahead = ((st.pos - st.shift) / RATE + delay
                         - (time.monotonic() - self._epoch))
                if ahead > STREAM_AHEAD_S:
                    await asyncio.sleep(STREAM_BLOCK_S / 2)
                    continue
                if st.transport == "ws":
                    st.hist.append((st.served, st.pos, st.shift, st.moved_s,
                                    st.slew_s))
                    while len(st.hist) > RECEIVER_HIST_S / STREAM_BLOCK_S:
                        st.hist.popleft()
                rm = 0.0
                if st.slew_s:
                    # The rate a slew was issued at, not one re-chosen from
                    # what is left of it: re-choosing drops a correction to the
                    # gentle rate the moment its remainder falls under the
                    # threshold, and the gentle rate cannot clear that
                    # remainder in any useful time (§7.1).
                    ppm = st.slew_ppm or STREAM_SLEW_GENTLE_PPM
                    lim = (block / RATE) * ppm / 1e6
                    rm = max(-lim, min(lim, st.slew_s))
                adv = block * (1.0 + st.rate_ppm / 1e6) + rm * RATE
                # Window on the loop, filter off it (open-zone.md §A.1).
                pos0 = st.pos
                win = st.resampler.window(source, st.pos, block, adv, st.inject)
                out, used = await asyncio.to_thread(st.resampler.render, win)
                if st.pos != pos0 or st.flush_to is not None:
                    continue     # jump or flush landed mid-render; drop it
                st.slew_s -= rm
                st.pos += used
                st.shift += used - block
                st.moved_s += (used - block) / RATE   # decompensate drift fit
                gain = self._acquire_gain(block)
                if gain is not None:
                    out = out * gain[:, None]
                gain = self._join_gain(st, block)
                if gain is not None:
                    out = out * gain[:, None]
                st.served += block
                yield _encode_s16(out)
        except asyncio.CancelledError:
            pass
        finally:
            if st.gen == mine:
                st.connected = False
            logger.info(f"Sync stream closed: {st.name}"
                        f"{'' if st.gen == mine else f' (superseded fetch #{mine})'}")

    # Custom-receiver transport (open-zone.md §4.4a)

    async def _ws_feed(self, st: _Stream, ws) -> None:
        """Serve one receiver load over its socket: the same generator an
        HTTP fetch pulls, framed with the stream frame each block starts at,
        which is the media time the receiver reports back against."""
        gen = self._pcm_stream(st, header=False)
        try:
            async for block in gen:
                if block is _FLUSH:
                    await ws.send_json({"type": "flush", "frame": st.served})
                    continue
                frames = len(block) // (2 * CHANNELS)
                await ws.send_bytes(struct.pack("<BQ", WS_PCM,
                                                st.served - frames) + block)
                # Cheapest place to notice a seam: this loop already wakes
                # once per block, and the screens are what waits on it.
                await self._push_now_if_changed()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.debug(f"Sync receiver feed for {st.name} ended: {e}")
        finally:
            await gen.aclose()

    def _ws_media_time(self, st: _Stream) -> Optional[tuple]:
        """``_read_media_time`` for a receiver: its last report of the frame
        leaving its DAC, extrapolated to now. No network, so no median of
        repeated reads either (_measure_lag)."""
        now = time.monotonic()
        uuid_str = st.player_id.split(":", 1)[1]
        cast = (getattr(self.cast, "_casts", None) or {}).get(uuid_str)
        if cast is not None and self.policy(st.player_id)["mode"] != "reclaim":
            owner = self._cast_owner(cast)
            if owner is not None:
                self._yield_stream(st, "cast", owner)
                return None
        rep = st.ws_report
        fresh = rep is not None and now - rep["recv"] <= STREAM_STATUS_MAX_AGE_S
        if st.ws is None or not fresh or rep["state"] != "playing":
            st.state = "IDLE" if st.ws is None else "BUFFERING"
            if (st.state == "BUFFERING" and st.last_reload is not None
                    and now - st.last_reload
                    < st.latency_s + STREAM_RELOAD_BUFFER_GRACE_S):
                return None       # our own restart filling
            if st.interrupted_since is None:
                st.interrupted_since = now
            return None
        st.state = "PLAYING"
        if st.interrupted_since is not None:
            st.interrupt_held = max(st.interrupt_held,
                                    now - st.interrupted_since)
            st.interrupted_since = None
        ct = rep["frame"] / RATE + (now - rep["at"])
        return (now, ct) if ct > 0 else None

    def _flush_receivers(self) -> None:
        """Before a skip splices the timeline: cut every receiver's queue
        RECEIVER_FLUSH_LEAD_S ahead of what it is playing and rewind its
        reader to the block it was cut at, so the splice can land behind
        audio that was sent but will now never be heard (open-zone.md §4.1b).
        The rewind is taken by the serve loop between blocks (_apply_flush);
        until then ``_reader_head`` already counts the reader as rewound."""
        now = time.monotonic()
        for st in self._streams.values():
            rep = st.ws_report
            if (st.transport != "ws" or st.ws is None or rep is None
                    or st.pos is None or not st.hist
                    or now - rep["recv"] > STREAM_STATUS_MAX_AGE_S):
                continue
            playing = rep["frame"] + (now - rep["at"]) * RATE
            cut = playing + RECEIVER_FLUSH_LEAD_S * RATE
            entry = next((e for e in st.hist if e[0] >= cut), None)
            if entry is None:
                continue
            st.flush_to, st.flush_pos = entry[0], entry[1]

    @staticmethod
    def _apply_flush(st: _Stream) -> None:
        """Rewind the reader to the block at ``flush_to``: every deliberate
        move since is undone with it, because none of it will be heard."""
        frame, st.flush_to, st.flush_pos = st.flush_to, None, None
        entry = None
        for e in st.hist:
            if e[0] == frame:
                entry = e          # the latest: a dropped render re-records
        if entry is None:
            return
        st.served, st.pos, st.shift, st.moved_s, st.slew_s = entry
        while st.hist and st.hist[-1][0] >= frame:
            st.hist.pop()

    async def _launch_client(self, player_id: str, sid: str, gate: str) -> None:
        """``_launch_stream`` for a registered client: no Cast to launch it,
        so it is started on its own socket, and one that is not connected is
        absent — parked until it registers again (open-zone.md §4.4b)."""
        st = self._streams.get(sid)
        if st is None:
            return
        if gate != "none":
            owner = await self._foreign_owner(st, cast_apps=False)
            if owner is not None:
                self._yield_stream(st, *owner)
                return
        self._consume_handback(player_id)
        if not self._client_paired(player_id):
            self._park_stream(st, "the receiver is not paired")
            return
        if player_id[len(RECEIVER_PREFIX):] not in self._client_ws:
            self._park_stream(st, "the receiver is not connected")
            return
        if not await self._start_receiver(None, st):
            self._park_stream(st, "the receiver did not answer")

    def receivers(self) -> List[dict]:
        """Every client that has enrolled, connected or not. Never the key."""
        return [{"id": cid, "player_id": RECEIVER_PREFIX + cid,
                 "name": rec.get("name") or cid,
                 "paired": bool(rec.get("paired")),
                 "connected": cid in self._client_ws,
                 "volume": float(rec.get("volume", 1.0)),
                 "muted": bool(rec.get("muted", False)),
                 "last_seen": rec.get("last_seen")}
                for cid, rec in self._clients.items()]

    async def set_receiver_volume(self, cid: str, level: Optional[float] = None,
                                  muted: Optional[bool] = None) -> bool:
        """Kept per client and applied by its page, so it survives reconnects."""
        rec = self._clients.get(cid)
        if rec is None:
            return False
        if level is not None:
            rec["volume"] = max(0.0, min(1.0, float(level)))
        if muted is not None:
            rec["muted"] = bool(muted)
        self._save_clients()
        await self._send_volume(cid)
        return True

    async def _send_volume(self, cid: str) -> None:
        ws, rec = self._client_ws.get(cid), self._clients.get(cid) or {}
        if ws is None:
            return
        try:
            await ws.send_json({"type": "volume",
                                "level": float(rec.get("volume", 1.0)),
                                "muted": bool(rec.get("muted", False))})
        except Exception:
            pass

    def _save_clients(self) -> None:
        """The registry holds each client's key: owner-only on disk."""
        self._write_json(self._clients_file, self._clients)
        try:
            os.chmod(self._clients_file, 0o600)
        except OSError:
            pass

    def _client_paired(self, player_id: str) -> bool:
        rec = self._clients.get(player_id[len(RECEIVER_PREFIX):]) or {}
        return bool(rec.get("paired"))

    async def pair_receiver(self, cid: str, code: str) -> dict:
        """Admit a client by the code it is showing (open-zone.md §4.4c)."""
        rec = self._clients.get(cid)
        if rec is None or not rec.get("key"):
            return {"success": False, "error": "No receiver waiting to pair"}
        if rec.get("paired"):
            return {"success": True, "id": cid, "name": rec.get("name", "")}
        given = "".join(ch for ch in str(code or "") if ch.isdigit())
        if hmac.compare_digest(given, _pair_code(rec["key"])):
            rec["paired"], rec["pair_fails"] = True, 0
            self._save_clients()
            await self._notify_client(cid, {"type": "paired"})
            logger.info(f"OpenZone receiver paired: {rec.get('name')}")
            await self._client_registered(cid, self._client_ws.get(cid))
            return {"success": True, "id": cid, "name": rec.get("name", "")}
        rec["pair_fails"] = int(rec.get("pair_fails", 0)) + 1
        if rec["pair_fails"] >= RECEIVER_PAIR_FAILS:
            # The code is a fingerprint of the key, so a new code needs a new
            # key: the page makes one when told it was forgotten.
            await self.forget_receiver(cid)
            return {"success": False, "error": "Too many wrong codes — the "
                    "receiver will show a new one"}
        self._save_clients()
        return {"success": False, "error": "That code does not match",
                "left": RECEIVER_PAIR_FAILS - rec["pair_fails"]}

    async def forget_receiver(self, cid: str) -> bool:
        """Drop a client and its key. A connected one is told, and enrols
        again with a fresh key — so a new code — if it is to come back."""
        if self._clients.pop(cid, None) is None:
            return False
        self._save_clients()
        await self._notify_client(cid, {"type": "forgotten"}, close=True)
        return True

    async def _notify_client(self, cid: str, msg: dict,
                             close: bool = False) -> None:
        ws = self._client_ws.get(cid)
        if ws is None:
            return
        try:
            await ws.send_json(msg)
            if close:
                self._client_ws.pop(cid, None)
                await ws.close()
        except Exception:
            pass

    def receiver_url(self) -> str:
        """Where a browser or tablet joins, on the hub's LAN address: the
        listener is LAN-only and is never behind the public tunnel."""
        return f"http://{_lan_ip()}:{self.http_port}/receiver"

    async def _admit_client(self, ws, claim: dict) -> str:
        """An authenticated socket becomes the client's one live socket."""
        cid = claim["id"]
        rec = self._clients[cid]
        rec["name"] = claim["name"] or rec.get("name") or "OpenZone receiver"
        rec["ua"] = claim["ua"]
        rec["last_seen"] = time.time()
        self._save_clients()
        old = self._client_ws.get(cid)
        self._client_ws[cid] = ws
        if old is not None and old is not ws:
            # The newest wins — the old may be half-open after a sleep — and is
            # told first, so a second tab on one device does not reconnect and
            # evict this one in turn. Only a socket that proved the key gets
            # this far, so nobody else can evict a client.
            try:
                await old.send_json({"type": "replaced"})
                await old.close()
            except Exception:
                pass
        paired = bool(rec.get("paired"))
        await ws.send_json({"type": "registered", "id": cid,
                            "player_id": RECEIVER_PREFIX + cid,
                            "name": rec["name"], "paired": paired})
        logger.info(f"OpenZone receiver connected: {rec['name']}"
                    f"{'' if paired else ' (waiting to be paired)'}")
        await self._client_registered(cid, ws)
        return cid

    async def _client_registered(self, cid: str, ws) -> None:
        """A client is back: send its volume, and if a running zone parked it
        for being away, rejoin it now rather than on the next probe."""
        await self._send_volume(cid)
        if not (self._clients.get(cid) or {}).get("paired"):
            return
        pid = RECEIVER_PREFIX + cid
        for st in list(self._streams.values()):
            if (st.player_id == pid and self.running and st.parked_since is not None
                    and not st.yield_kind and not st.park_probing):
                st.park_probing = True
                asyncio.create_task(self._rejoin_stream(st))

    async def _push_start(self, cast, uuid_str: str, payload: dict) -> None:
        """One start message to the custom receiver on this device."""
        ctrl = self._controllers.get(uuid_str)
        if ctrl is None:
            ctrl = _SyncMessageController()
            await asyncio.to_thread(cast.register_handler, ctrl)
            self._controllers[uuid_str] = ctrl
        await asyncio.to_thread(ctrl.push, payload)

    async def _start_receiver(self, cast, st: _Stream) -> bool:
        """Launch the custom receiver and start a fresh load on it. A new
        load drops whatever the receiver holds and restarts its media time,
        which is what a LOAD does on the default receiver. False if it never
        answered."""
        uuid_str = st.player_id.split(":", 1)[1]
        # The old load stops serving now: anything it served from here on
        # would advance a reader the new load is about to be seated against.
        if st.ws_task is not None:
            st.ws_task.cancel()
        st.ws_load += 1
        load = st.ws_load
        payload = {"type": "start", "sid": st.sid, "load": load}
        if st.ws is None and cast is not None:
            await asyncio.to_thread(self.cast._ensure_app, cast, self.app_id)
        deadline = time.monotonic() + RECEIVER_CONNECT_MAX_S
        pushed = 0.0
        while (self.running and self._streams.get(st.sid) is st
               and time.monotonic() < deadline):
            if st.ws_hello_load == load:
                return True
            if time.monotonic() - pushed >= 2.0:
                pushed = time.monotonic()
                try:
                    # Over the open socket when there is one: no Cast round
                    # trip, and the receiver keeps its connection.
                    ws = st.ws or self._client_ws.get(
                        uuid_str if _is_client(st.player_id) else "")
                    if ws is not None:
                        await ws.send_json(payload)
                    elif cast is not None:
                        await self._push_start(cast, uuid_str, payload)
                except Exception as e:
                    logger.debug(f"Sync start message to {st.name} failed: {e}")
            await asyncio.sleep(0.1)
        return not self.running or self._streams.get(st.sid) is not st

    def _build_http_app(self):
        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

        @app.get("/cast/sync_receiver.html")
        async def receiver_page():
            return FileResponse("static/cast/sync_receiver.html",
                                media_type="text/html")

        @app.get("/receiver")
        async def standalone_receiver():
            # The same page; off a Cast device it registers itself (§4.4b).
            return FileResponse("static/cast/sync_receiver.html",
                                media_type="text/html",
                                headers={"Cache-Control": "no-store"})

        @app.get("/health")
        async def health():
            return {"ok": True, "running": self.running}

        @app.get("/sync/stream/{sid}.wav")
        async def stream_wav(sid: str):
            st = self._streams.get(sid)
            if st is None or not self.running:
                return Response(status_code=404)
            return StreamingResponse(self._pcm_stream(st),
                                     media_type="audio/wav",
                                     headers={"Cache-Control": "no-store"})

        @app.get("/sync/art/{sid}.mjpg")
        async def stream_art(sid: str):
            st = self._streams.get(sid)
            if st is None or not self.running:
                return Response(status_code=404)
            return StreamingResponse(
                self._art_stream(st),
                media_type="multipart/x-mixed-replace; "
                           f"boundary={LIVE_ART_BOUNDARY}",
                headers={"Cache-Control": "no-store"})

        @app.websocket("/ws")
        async def ws_endpoint(ws: WebSocket):
            await ws.accept()
            receiver: Optional[_Receiver] = None
            st: Optional[_Stream] = None
            client_id = ""
            claim: Optional[dict] = None     # a register awaiting its proof
            nonce = ""
            try:
                while True:
                    msg = await ws.receive_json()
                    mtype = msg.get("type")
                    if mtype == "ping":
                        await ws.send_json({"type": "pong", "t": msg.get("t"),
                                            "s": time.monotonic()})
                    elif mtype == "register":
                        # A client says who it is; it is believed only once it
                        # proves the key it enrolled with (open-zone.md §4.4c).
                        cid = str(msg.get("id") or "")
                        if not RECEIVER_ID_RE.match(cid):
                            await ws.send_json({"type": "error",
                                                "error": "bad receiver id"})
                            continue
                        claim = {"id": cid,
                                 "name": " ".join(str(msg.get("name") or "")
                                                  .split())[:RECEIVER_NAME_MAX],
                                 "ua": str(msg.get("ua") or "")[:200]}
                        if (self._clients.get(cid) or {}).get("key"):
                            nonce = secrets.token_hex(16)
                            await ws.send_json({"type": "challenge",
                                                "nonce": nonce})
                        else:
                            nonce = ""
                            await ws.send_json({"type": "enrol"})
                    elif mtype == "enrol" and claim and not nonce:
                        key = str(msg.get("key") or "").lower()
                        cid = claim["id"]
                        if not RECEIVER_KEY_RE.match(key) \
                                or (self._clients.get(cid) or {}).get("key"):
                            await ws.send_json({"type": "error",
                                                "error": "enrolment refused"})
                            continue
                        # Trust on first use, and only as far as pending: the
                        # key admits nothing until its code is typed in.
                        self._clients[cid] = {"key": key, "paired": False}
                        client_id = await self._admit_client(ws, claim)
                        claim = None
                    elif mtype == "auth" and claim and nonce:
                        cid = claim["id"]
                        rec = self._clients.get(cid) or {}
                        given = str(msg.get("mac") or "")
                        ok = bool(rec.get("key")) and hmac.compare_digest(
                            given, _auth_mac(rec["key"], cid, nonce))
                        nonce = ""
                        if not ok:
                            await ws.send_json({"type": "error",
                                                "error": "authentication failed"})
                            logger.warning(f"OpenZone receiver {cid[:8]}… "
                                           "failed authentication")
                            await ws.close()
                            return
                        client_id = await self._admit_client(ws, claim)
                        claim = None
                    elif mtype == "pos" and st is not None and st.ws is ws:
                        st.ws_report = {
                            "frame": int(msg.get("frame") or 0),
                            "at": float(msg.get("at") or 0.0),
                            "state": str(msg.get("state") or ""),
                            "recv": time.monotonic()}
                    elif mtype == "hello":
                        sid = str(msg.get("sid") or "")
                        info = self._pending.get(sid)
                        st = self._streams.get(sid)
                        if not info or st is None or st.transport != "ws" or (
                                _is_client(st.player_id) and st.player_id
                                != RECEIVER_PREFIX + client_id):
                            # A client's stream goes only to the socket that
                            # proved it is that client, not to whoever has the sid.
                            await ws.send_json({"type": "error",
                                                "error": "unknown sid"})
                            st = None
                            continue
                        receiver = _Receiver(sid, ws)
                        receiver.player_id = info["player_id"]
                        receiver.name = info["name"]
                        self._receivers[sid] = receiver
                        if st.ws_task is not None:
                            st.ws_task.cancel()   # newest load wins (§A.5)
                        st.ws, st.ws_report = ws, None
                        st.hist.clear()
                        st.served = 0
                        st.flush_to = st.flush_pos = None
                        # Frame 0 of this load is served from here, so it is
                        # seated here; on a lead the seat waits for content.
                        if (st.pos is not None and not self._preroll
                                and not st.probing):
                            self._seat_position(st, self._source)
                        await ws.send_json({"type": "hello_ack", "rate": RATE,
                                            "channels": CHANNELS})
                        # What to show, before any audio: a receiver that
                        # joins mid-session must not sit blank until the next
                        # seam, which on an album is three minutes away.
                        await self._push_now(receiver)
                        st.ws_hello_load = int(msg.get("load") or 0)
                        st.ws_task = asyncio.create_task(self._ws_feed(st, ws))
                        logger.info(f"Sync receiver connected: {info['name']} "
                                    f"(load #{st.ws_hello_load})")
                    elif mtype == "stats" and receiver is not None:
                        receiver.stats = {k: v for k, v in msg.items()
                                          if k != "type"}
            except WebSocketDisconnect:
                pass
            except Exception as e:
                logger.debug(f"Sync WS error: {e}")
            finally:
                if client_id and self._client_ws.get(client_id) is ws:
                    self._client_ws.pop(client_id, None)
                    rec = self._clients.get(client_id)
                    if rec is not None:
                        rec["last_seen"] = time.time()
                        self._save_clients()
                if receiver is not None and \
                        self._receivers.get(receiver.sid) is receiver:
                    self._receivers.pop(receiver.sid, None)
                if st is not None and st.ws is ws:
                    st.ws = None
                    if st.ws_task is not None:
                        st.ws_task.cancel()
                    # A closed socket is a receiver that has stopped, and
                    # that is known now, not a silence sweep later. A client
                    # has nothing to relaunch it: it is away until it
                    # registers again (_client_registered).
                    if (self.running and _is_client(st.player_id)
                            and self._streams.get(st.sid) is st
                            and st.parked_since is None):
                        self._park_stream(st, "the receiver disconnected")
                    elif self.running and st.interrupted_since is None:
                        st.interrupted_since = time.monotonic()
                    logger.info(f"Sync receiver disconnected: {st.name}")

        return app

    @staticmethod
    def _read_json(path: str) -> dict:
        try:
            with open(path, "r", encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except FileNotFoundError:
            return {}
        except Exception as e:
            logger.warning(f"Could not read {path}: {e}")
            return {}

    @staticmethod
    def _write_json(path: str, obj: dict) -> None:
        try:
            d = os.path.dirname(path) or "."
            os.makedirs(d, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(obj, f, indent=2)
            os.replace(tmp, path)
        except Exception as e:
            logger.error(f"Could not write {path}: {e}")
