"""
MediaController — provider-agnostic orchestration.

Holds the player registry across providers, routes control calls by player_id
prefix, and exposes a flat snapshot for the UI. Sources live here too, so routes
have one entry point. Owns a per-player queue and auto-advances finished tracks
from the service poll loop. Queue and play methods are side-effect-contained so
the automation engine can call them directly.
"""
from __future__ import annotations

import asyncio
import logging
from collections import deque
from typing import Dict, List, Optional

from modules.media.models import MediaItem, PlayerState, PlaybackState
from modules.media.players.base import PlayerProvider
from modules.media.players.zone import zone_id
from modules.media.sources.base import SourceProvider
from modules.media.queue import QueueController

logger = logging.getLogger("modules.media.controller")

_ACTIVE = (PlaybackState.PLAYING, PlaybackState.BUFFERING)


class MediaController:
    def __init__(self):
        self._players: Dict[str, PlayerProvider] = {}   # provider key -> provider
        self._sources: Dict[str, SourceProvider] = {}   # source key   -> source
        self._cache: Dict[str, PlayerState] = {}        # player_id -> last state
        self._queue = QueueController()
        self._prev_states: Dict[str, PlayerState] = {}  # for end-transition detection
        self._advancing: set[str] = set()               # players mid auto-advance
        # media_type -> async (source_id) -> fresh url. Lets sources (e.g. Tidal)
        # re-resolve time-limited stream URLs just before playback.
        self._resolvers: Dict[str, "callable"] = {}
        # async (seed_source_id) -> [MediaItem]. Appends similar tracks to keep
        # a "radio" queue infinite. Set by the source via register_extender.
        self._extender = None
        self._extending: set[str] = set()
        # Background volume-fade tasks per player (wake-up ramps / sleep timers).
        self._fades: Dict[str, asyncio.Task] = {}
        # Recently-played history (most-recent first), for quick replay in the UI.
        self._recent: deque = deque(maxlen=30)
        # Players whose restored queue still needs aligning to what the device
        # actually reports now-playing (it may have advanced while we were down).
        self._needs_reconcile: set[str] = set()
        # Server-side EQ proxy for Cast targets (set by the service). When a
        # cast player has EQ enabled, play_url routes its stream through it.
        self._eq_engine = None

    def set_eq_engine(self, engine) -> None:
        self._eq_engine = engine

    # Session persistence (survive restart/upgrade — keep controlling casts)
    def sessions_snapshot(self) -> dict:
        """Serialisable state for persistence: the per-player queues, plus which
        players were actually playing at the time.

        The queues alone are not enough to resume anything. A queue says what
        *would* play next; it does not say whether the speaker was mid-stream
        when the process went down, and resuming something the user had already
        stopped would be worse than not resuming at all."""
        return {"queues": self._queue.snapshot(),
                "playback": self._playback_snapshot()}

    def _playback_snapshot(self) -> dict:
        out = {}
        zoned = self._zoned()
        for pid, st in self._cache.items():
            if st.state not in _ACTIVE:
                continue
            # Playing the zone's stream, not its own queue: resuming that queue
            # would start a stale item under the zone's own resume.
            if pid in zoned:
                continue
            # A self-advancing provider snapshots and resumes its own session
            # (MediaService._resume_playback); two resume paths would fight.
            if self._self_advancing(pid):
                continue
            q = self._queue.get(pid)
            cur = q.current() if q else None
            if cur is None:
                continue
            eq = self._eq_engine
            out[pid] = {
                "title": cur.item.title or st.title or "",
                # Whether we were in this player's audio path. If we were not,
                # the speaker is fetching the source itself and a restart is
                # invisible to it — there is nothing to resume.
                "proxied": bool(eq and eq.wants(pid, cur.item.media_type)),
            }
        return out

    def _zoned(self) -> set:
        """Members of every zone that is playing."""
        return {m for s in self._cache.values()
                if zone_id(s.player_id) and s.state in _ACTIVE
                for m in s.group_members}

    def restore_sessions(self, data: dict) -> int:
        """Restore queues saved before a restart so next/prev + the Tidal source
        linkage (lyrics, artist, now_playing_id) keep working. The cursor is
        reconciled to the device's actual now-playing on the next poll."""
        # Files written before playback state was persisted are a bare
        # player_id -> queue mapping.
        queues = (data or {}).get("queues")
        if queues is None:
            queues = {k: v for k, v in (data or {}).items()
                      if k not in ("playback", "saved_at")}
        n = self._queue.restore(queues)
        if n:
            self._needs_reconcile = set(queues.keys())
            logger.info(f"Restored {n} media session(s) from persistence")
        return n

    async def resolve_source_url(self, media_type: str, source_id: str,
                                 player_id: Optional[str] = None,
                                 provider: Optional[str] = None,
                                 owner: str = "") -> str:
        """Current playable URL for a source that issues time-limited ones.

        The target decides the format, so pass whichever names it: a player_id
        to resolve as that device would, or ``provider`` directly for a caller
        that has no single player to speak for (the sync engine decodes one
        timeline for a whole zone)."""
        resolver = self._resolvers.get(media_type)
        if not resolver or not source_id:
            return ""
        if provider is None and player_id:
            provider = player_id.split(":", 1)[0]
        fresh = await resolver(source_id, provider, owner)
        if isinstance(fresh, dict):
            return fresh.get("url") or ""
        return fresh or ""

    async def resume_players(self, player_ids) -> int:
        """Re-issue playback for players that were streaming through us when the
        process went down. Call after a refresh, so the live state is known.

        A player that is already playing is left strictly alone: either its
        audio never passed through us and survived the restart untouched, or it
        recovered on its own, and interrupting it to 'resume' it would be the
        one visible fault this whole mechanism exists to avoid."""
        resumed = 0
        for pid in list(player_ids or []):
            st = self._cache.get(pid)
            if st is None or not st.available or st.state in _ACTIVE:
                continue
            q = self._queue.get(pid)
            cur = q.current() if q else None
            if cur is None:
                continue
            try:
                await self.play_url(pid, cur.item)
                resumed += 1
                logger.info(f"Resumed {pid} after restart — {cur.item.title}")
            except Exception as e:
                logger.warning(f"Could not resume {pid} after restart: {e}")
        return resumed

    # Registration / lifecycle
    def add_player_provider(self, provider: PlayerProvider) -> None:
        self._players[provider.provider] = provider

    def add_source(self, source: SourceProvider) -> None:
        self._sources[source.source] = source

    def get_source(self, key: str) -> Optional[SourceProvider]:
        return self._sources.get(key)

    def register_resolver(self, media_type: str, resolver) -> None:
        """Register an async `(source_id, provider, owner) -> fresh_url` for a
        media_type whose stream URLs expire (e.g. Tidal). Called just before
        each play. `owner` names the user whose account it resolves against —
        this runs on auto-advance and on resume, where no request is in scope
        to ask."""
        self._resolvers[media_type] = resolver

    def register_extender(self, extender) -> None:
        """Register an async `(seed_source_id, owner) -> [MediaItem]` used to
        keep a `auto_extend` ('radio') queue infinite by appending similar
        tracks. `owner` comes off the seed item — a radio queue must top up
        from the library it started in."""
        self._extender = extender

    async def start(self) -> None:
        await asyncio.gather(
            *(p.start() for p in self._players.values()),
            *(s.start() for s in self._sources.values()),
            return_exceptions=True,
        )

    async def stop(self) -> None:
        await asyncio.gather(
            *(p.stop() for p in self._players.values()),
            *(s.stop() for s in self._sources.values()),
            return_exceptions=True,
        )

    # State
    def _provider_for(self, player_id: str) -> Optional[PlayerProvider]:
        prefix = player_id.split(":", 1)[0]
        return self._players.get(prefix)

    def _self_advancing(self, player_id: str) -> bool:
        p = self._provider_for(player_id)
        return bool(p is not None and p.self_advancing)

    def shows_queue_as_one(self, player_id: str) -> bool:
        """Whether this player labels a whole queue once rather than per item.

        A zone streams its queue as a single endless session, so its endpoint
        displays carry one title for the lot (docs/open-zone.md §10.7). Callers
        ask before paying for anything only such a player can use."""
        p = self._provider_for(player_id)
        return bool(p is not None and p.labels_queue_once)

    async def refresh(self) -> List[PlayerState]:
        """Poll all providers and update the cache. Returns the flat snapshot."""
        results = await asyncio.gather(
            *(p.list_players() for p in self._players.values()),
            return_exceptions=True,
        )
        snapshot: List[PlayerState] = []
        for res in results:
            if isinstance(res, Exception):
                logger.debug(f"Provider list_players failed: {res}")
                continue
            snapshot.extend(res)
        for s in snapshot:
            self._attach_queue(s)
        self._follow_zones(snapshot)
        self._cache = {s.player_id: s for s in snapshot}
        return snapshot

    def _follow_zones(self, snapshot: List[PlayerState]) -> None:
        """Paint a playing zone's current item onto the members it is feeding.

        Their own displays carry the session label and cannot be revised
        (open-zone.md §10.7), so the item is the zone's to say. Position and
        duration stay the device's: a finite length on a member would arm
        ``_transition_ended`` against its own queue when the zone stops."""
        fed = getattr(self._players.get("zone"), "fed_members", None)
        if fed is None:
            return
        by_id = {s.player_id: s for s in snapshot}
        for z in snapshot:
            if not zone_id(z.player_id) or z.state not in _ACTIVE or not z.title:
                continue
            for pid in fed(z.player_id):
                s = by_id.get(pid)
                if s is None:
                    continue
                s.title, s.artist = z.title, z.artist
                s.artwork_url = z.artwork_url or s.artwork_url
                s.media_type, s.now_playing_id = z.media_type, z.now_playing_id

    async def live_state(self, player_id: str) -> Optional[PlayerState]:
        """Fresh, on-demand state for ONE player (forces a live device read where
        the provider supports it), enriched with the queue's now-playing info.
        Used by the lyrics views to re-anchor sync far tighter than the 10s poll."""
        prov = self._provider_for(player_id)
        if not prov:
            return None
        getter = getattr(prov, "live_state", None)
        try:
            s = await (getter(player_id) if getter else prov.get_state(player_id))
        except Exception as e:
            logger.debug(f"live_state failed for {player_id}: {e}")
            return None
        if s:
            self._attach_queue(s)
            self._cache[s.player_id] = s
        return s

    def _attach_queue(self, s: PlayerState) -> None:
        """Attach queue summary + enrich now-playing from the known queue item.
        Devices often expose no metadata for a raw URL, so the queue item (which
        we *do* know) is the better source of title/artist/artwork."""
        q = self._queue.get(s.player_id)
        if not q or not q.items:
            return
        # First poll after a restore: the device may have advanced while we were
        # down — align the restored cursor to what it actually reports playing.
        if s.player_id in self._needs_reconcile:
            if s.state in _ACTIVE + (PlaybackState.PAUSED,) and s.title:
                if q.align_to_title(s.title):
                    logger.info(f"Reconciled {s.player_id} queue to '{s.title}'")
                self._needs_reconcile.discard(s.player_id)
        # A self-advancing provider owns the cursor and the now-playing fields;
        # follow it rather than overwrite what it reported.
        if self._self_advancing(s.player_id):
            q.align_to_source_id(s.now_playing_id)
            s.queue = q.to_dict()
            return
        s.queue = q.to_dict()
        if s.foreign:
            return     # the art test below cannot see this on a box with no art
        cur = q.current()
        if cur and s.state in _ACTIVE + (PlaybackState.PAUSED,):
            it = cur.item
            # A device reporting its own art under a different title is playing
            # something started elsewhere (a zone, the Home app); the queue's
            # item would paint stale art over it. Art is required too: WiiM
            # reports none and tag titles that drift, so there the queue is
            # the only picture available.
            if s.artwork_url and s.title and it.title and \
                    s.title.strip().casefold() != it.title.strip().casefold():
                return
            if it.title:
                s.title = it.title
            if it.artist:
                s.artist = it.artist
            if it.artwork_url:
                s.artwork_url = it.artwork_url
            if it.media_type:
                s.media_type = it.media_type
            if it.source_id:
                s.now_playing_id = it.source_id

    def snapshot(self) -> List[PlayerState]:
        return list(self._cache.values())

    # Control (routed by player_id prefix)
    async def play_url(self, player_id: str, item: MediaItem) -> None:
        eq = self._eq_engine
        proxied = bool(eq and eq.wants(player_id, item.media_type))
        # Proxied playback is decoded server-side, so ask sources for their
        # plain single-URL form (Tidal → AAC), not the Cast-only DASH manifest
        # ffmpeg would otherwise have to chew through.
        item = await self._resolve(item, None if proxied else player_id)
        self._record_recent(item)
        if proxied and item.url:
            from dataclasses import replace
            url, ctype = eq.wrap(player_id, item.url)
            # A copy, not a mutation: the queue keeps the direct URL so a
            # later replay (or EQ turned off) starts from the true source.
            item = replace(item, url=url, content_type=ctype)
        await self._dispatch(player_id, "play_url", item)

    def _record_recent(self, item: MediaItem) -> None:
        # Announcements (TTS) are transient — never history-worthy.
        if item.media_type == "tts" or not (item.title or item.url):
            return
        if self._recent and self._recent[0].get("title") == item.title \
                and self._recent[0].get("source_id") == item.source_id:
            return                                  # dedupe consecutive repeats
        self._recent.appendleft({
            "title": item.title, "artist": item.artist,
            "artwork_url": item.artwork_url, "media_type": item.media_type,
            "source_id": item.source_id, "url": item.url,
        })

    def recently_played(self) -> List[dict]:
        return list(self._recent)

    async def _resolve(self, item: MediaItem, player_id: Optional[str] = None) -> MediaItem:
        """Refresh a time-limited stream URL via the source's resolver, if any.

        The resolver may return a plain URL string, or a ``{"url","content_type"}``
        dict when the playable format depends on the target device (e.g. Tidal
        lossless is DASH on Cast but AAC on WiiM). The provider is derived from
        ``player_id`` so the source can choose, and ``item.owner`` names the
        account it resolves against."""
        resolver = self._resolvers.get(item.media_type)
        if resolver and item.source_id:
            provider = player_id.split(":", 1)[0] if player_id else None
            try:
                fresh = await resolver(item.source_id, provider,
                                       getattr(item, "owner", ""))
                if isinstance(fresh, dict):
                    if fresh.get("url"):
                        item.url = fresh["url"]
                    if fresh.get("content_type"):
                        item.content_type = fresh["content_type"]
                elif fresh:
                    item.url = fresh
            except Exception as e:
                logger.warning(f"URL resolve failed for {item.media_type}:{item.source_id}: {e}")
        return item

    async def control(self, player_id: str, action: str) -> None:
        # next/prev navigate the queue when there is one (radio/Tidal URLs have
        # no device-native next/prev); otherwise fall back to the provider.
        if action == "next":
            return await self.queue_next(player_id)
        if action == "prev":
            return await self.queue_prev(player_id)
        action_map = {"pause": "pause", "resume": "resume", "stop": "stop_playback"}
        method = action_map.get(action)
        if not method:
            raise ValueError(f"Unknown action: {action}")
        if action == "stop":
            self._advancing.discard(player_id)
            # Release the proxy even if the device call fails — otherwise an
            # unreachable speaker leaves the decoder running with a live token.
            try:
                await self._dispatch(player_id, method)
            finally:
                await self._release_eq(player_id)
            return
        await self._dispatch(player_id, method)

    async def _release_eq(self, player_id: str) -> None:
        """Drop any server-side EQ stream feeding this player. No-op when EQ is
        off or unbuilt; never lets a proxy failure break the control call."""
        eq = self._eq_engine
        if eq is None:
            return
        try:
            await eq.release(self._eq_key(player_id))
        except Exception as e:
            logger.warning(f"EQ release failed for {player_id}: {e}")

    # Queue (automation-ready)
    async def play_items(self, player_id: str, items: List[MediaItem],
                         start: int = 0, auto_extend: bool = False,
                         collection: Optional[dict] = None) -> None:
        """Replace the player's queue with `items` and start playing `start`.
        `auto_extend` marks the queue as infinite radio (appends similar tracks).
        `collection` names the set the items came from, for the players that
        show one label for a whole queue (see `shows_queue_as_one`)."""
        if not items:
            return
        q = self._queue.get(player_id, create=True)
        cur = q.load(items, start, collection)
        q.auto_extend = auto_extend
        self._advancing.discard(player_id)
        if not cur:
            return
        if self._self_advancing(player_id):
            await self._push_queue(player_id, q)
            return
        await self.play_url(player_id, cur.item)

    async def _push_queue(self, player_id: str, q) -> None:
        """Hand a self-advancing provider the whole queue in play order.

        Shuffle is materialised here rather than left to the queue's own
        random pick: the provider walks the list it is given, so the order it
        holds and the cursor we hold have to be the same one.
        """
        if q.shuffle:
            q.load([qi.item for qi in q.shuffled_order()], 0, q.collection)
        await self._dispatch(player_id, "play_queue",
                             [qi.item for qi in q.items], q.index,
                             q.repeat == "all", q.collection)

    async def queue_add(self, player_id: str, items: List[MediaItem]) -> None:
        q = self._queue.get(player_id, create=True)
        was_empty = not q.items
        q.add(items)
        if was_empty and q.current():
            await self.play_url(player_id, q.current().item)

    async def queue_next(self, player_id: str) -> None:
        if self._self_advancing(player_id):
            return await self._step_queue(player_id, 1)
        q = self._queue.get(player_id)
        if q and q.items:
            nxt = q.advance()
            self._advancing.discard(player_id)
            if nxt:
                await self.play_url(player_id, nxt.item)
                return
        await self._dispatch(player_id, "next_track")

    async def queue_prev(self, player_id: str) -> None:
        if self._self_advancing(player_id):
            return await self._step_queue(player_id, -1)
        q = self._queue.get(player_id)
        if q and q.items:
            prev = q.previous()
            self._advancing.discard(player_id)
            if prev:
                await self.play_url(player_id, prev.item)
                return
        await self._dispatch(player_id, "prev_track")

    async def _step_queue(self, player_id: str, delta: int) -> None:
        """Navigate a self-advancing provider by index. Linear, because the
        order it holds is the order we handed it (see _push_queue)."""
        q = self._queue.get(player_id)
        if not q or not q.items:
            return await self._dispatch(
                player_id, "next_track" if delta > 0 else "prev_track")
        n = len(q.items)
        idx = q.index + delta
        if idx >= n:
            idx = 0 if q.repeat == "all" else n - 1
        elif idx < 0:
            idx = n - 1 if q.repeat == "all" else 0
        q.move_to(idx)
        await self._dispatch(player_id, "skip_to", idx)

    def set_repeat(self, player_id: str, mode: str) -> None:
        self._queue.get(player_id, create=True).set_repeat(mode)

    def set_shuffle(self, player_id: str, on: bool) -> None:
        self._queue.get(player_id, create=True).set_shuffle(on)

    def get_queue(self, player_id: str) -> Optional[dict]:
        return self._queue.summary(player_id)

    async def clear_queue(self, player_id: str) -> None:
        self._queue.clear(player_id)
        self._advancing.discard(player_id)
        # Clearing the queue is the UI's "delete" — it must not leave the
        # decoder running behind an emptied queue.
        await self._release_eq(player_id)

    # Auto-advance (called from the service poll loop after refresh)
    async def tick(self) -> None:
        for player_id, state in list(self._cache.items()):
            q = self._queue.get(player_id)
            if not q or not q.items or not state.available:
                continue
            # The provider walks its own queue; _attach_queue already followed
            # its cursor, and advancing here would fight it.
            if self._self_advancing(player_id):
                cur = q.current()
                if (q.auto_extend and q.remaining() <= 3 and state.state in _ACTIVE
                        # It may be playing something started elsewhere.
                        and cur and cur.item.source_id == state.now_playing_id
                        and player_id not in self._extending):
                    await self._extend_queue(player_id, q)
                continue
            # A new track is running → clear the advance latch.
            if state.state in _ACTIVE:
                self._advancing.discard(player_id)
            # Infinite radio: top up the queue before it runs dry.
            if q.auto_extend and q.remaining() <= 3 and player_id not in self._extending:
                await self._extend_queue(player_id, q)
            ended = state.ended or self._transition_ended(player_id, state)
            if ended and player_id not in self._advancing:
                nxt = q.advance()
                if nxt:
                    self._advancing.add(player_id)   # latch until next track plays
                    try:
                        await self.play_url(player_id, nxt.item)
                        logger.info(f"Queue auto-advanced {player_id} → {nxt.item.title}")
                    except Exception as e:
                        logger.warning(f"Auto-advance failed for {player_id}: {e}")
                        self._advancing.discard(player_id)
        self._prev_states = dict(self._cache)

    async def _extend_queue(self, player_id: str, q) -> None:
        """Append more similar tracks to an infinite-radio queue (deduped)."""
        if not self._extender:
            return
        cur = q.current()
        seed = cur.item.source_id if cur else None
        if not seed:
            return
        owner = getattr(cur.item, "owner", "")
        self._extending.add(player_id)
        try:
            more = await self._extender(seed, owner)
            have = q.source_ids()
            fresh = [it for it in (more or []) if it.source_id and it.source_id not in have]
            if fresh:
                if self._self_advancing(player_id):     # first, so a refusal leaves both alike
                    await self._dispatch(player_id, "queue_append", fresh,
                                         [qi.item.source_id for qi in q.items])
                q.add(fresh)
                logger.info(f"Radio extended {player_id} +{len(fresh)} tracks")
        except LookupError as e:
            q.auto_extend = False          # its radio is over; don't keep asking
            logger.info(f"Radio ended for {player_id}: {e}")
        except Exception as e:
            logger.warning(f"Radio extend failed for {player_id}: {e}")
        finally:
            self._extending.discard(player_id)

    def _transition_ended(self, player_id: str, state: PlayerState) -> bool:
        """Fallback end-detection: was playing a finite track, now idle near its end."""
        prev = self._prev_states.get(player_id)
        if not prev:
            return False
        if prev.state in _ACTIVE and state.state == PlaybackState.IDLE and prev.duration_ms > 0:
            return prev.position_ms >= prev.duration_ms - 5000
        return False

    async def set_volume(self, player_id: str, level: float) -> None:
        level = max(0.0, min(1.0, level))
        await self._dispatch(player_id, "set_volume", level)
        cached = self._cache.get(player_id)
        if cached:
            # Keep the cache current so back-to-back relative adjusts stack
            # correctly between polls.
            cached.volume = level
            provider = self._provider_for(player_id)
            if provider is not None and provider.fans_out_volume:
                return                      # the provider already did it
            # WiiM/LinkPlay slaves don't follow their master's volume (Cast
            # groups do, and list no members here) — push the level to each.
            for member_id in cached.group_members:
                if member_id == player_id:
                    continue
                try:
                    await self._dispatch(member_id, "set_volume", level)
                    m = self._cache.get(member_id)
                    if m:
                        m.volume = level
                except Exception as e:
                    logger.warning(f"Group volume {player_id} → {member_id} failed: {e}")

    async def adjust_volume(self, player_id: str, delta: float) -> float:
        """Relative volume change: current level + ``delta`` (both 0.0–1.0
        scale), clamped. Returns the level actually set."""
        cached = self._cache.get(player_id) or await self.live_state(player_id)
        current = cached.volume if cached else 0.3
        target = round(max(0.0, min(1.0, current + delta)), 4)
        await self.set_volume(player_id, target)
        return target

    def fade_volume(self, player_id: str, target: float, duration_s: int,
                    stop_at_end: bool = False) -> None:
        """Ramp a player's volume to ``target`` over ``duration_s`` in the
        background (wake-up ramp up, or sleep-timer fade out + optional stop).
        Fire-and-forget; a new fade cancels any running one for that player."""
        old = self._fades.pop(player_id, None)
        if old and not old.done():
            old.cancel()
        self._fades[player_id] = asyncio.create_task(
            self._run_fade(player_id, target, duration_s, stop_at_end))

    async def _run_fade(self, player_id: str, target: float, duration_s: int,
                        stop_at_end: bool) -> None:
        try:
            cached = self._cache.get(player_id)
            start = cached.volume if cached else 0.3
            target = max(0.0, min(1.0, target))
            duration_s = max(1, int(duration_s))
            steps = max(1, min(duration_s // 3, 60))   # ~every 3s, capped at 60
            interval = duration_s / steps
            for i in range(1, steps + 1):
                await self.set_volume(player_id, start + (target - start) * (i / steps))
                await asyncio.sleep(interval)
            if stop_at_end:
                await self.control(player_id, "stop")
            logger.info(f"Volume fade {player_id} → {target:.0%} over {duration_s}s done")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"Volume fade failed for {player_id}: {e}")
        finally:
            self._fades.pop(player_id, None)

    async def set_muted(self, player_id: str, muted: bool) -> None:
        await self._dispatch(player_id, "set_muted", muted)

    @staticmethod
    def _eq_key(player_id: str) -> str:
        """A zone equalises inside its own decode loop, keyed by group."""
        gid = zone_id(player_id)
        return f"syncgroup:{gid}" if gid else player_id

    def _eq_proxied(self, player_id: str) -> bool:
        """Cast EQ lives in the stream proxy, not on the (DSP-less) device;
        a zone's lives in the sync engine's chain. Neither is on the device."""
        return bool(self._eq_engine
                    and (player_id.startswith("cast:") or zone_id(player_id)))

    async def eq_info(self, player_id: str) -> Optional[dict]:
        if self._eq_proxied(player_id):
            return self._eq_engine.info(self._eq_key(player_id))
        provider = self._provider_for(player_id)
        if not provider:
            raise ValueError(f"No provider for player {player_id}")
        return await provider.eq_info(player_id)

    async def set_eq(self, player_id: str, enabled: Optional[bool] = None,
                     preset: Optional[str] = None,
                     gains: Optional[List[float]] = None) -> Optional[dict]:
        if self._eq_proxied(player_id):
            key = self._eq_key(player_id)
            r = self._eq_engine.set(key, enabled, preset, gains)
            # A zone builds its chain at session start, so any change to it
            # needs the session rebuilt — not only the off→on the proxy flags.
            restart = r.get("restart") or (self._self_advancing(player_id)
                                           and enabled is not None)
            restarted = False
            if restart:
                # The audio path itself changes (direct → proxy), which only a
                # fresh load can do. Gain changes never come through here as a
                # restart — the proxy retunes those live.
                restarted = await self._replay_current(player_id)
            return {**self._eq_engine.info(key), "restarted": restarted}
        await self._dispatch(player_id, "set_eq", enabled, preset)
        return await self.eq_info(player_id)

    async def device_panel(self, player_id: str) -> Optional[dict]:
        provider = self._provider_for(player_id)
        if not provider:
            raise ValueError(f"No provider for player {player_id}")
        return await provider.device_panel(player_id)

    async def device_action(self, player_id: str, action: str, value=None) -> None:
        await self._dispatch(player_id, "device_action", action, value)

    async def _replay_current(self, player_id: str) -> bool:
        """Re-issue the current queue item so it loads via the new path.
        The track restarts from the top — acceptable for the rare on/off
        toggle, never needed for slider moves."""
        state = self._cache.get(player_id)
        if not state or state.state not in _ACTIVE + (PlaybackState.PAUSED,):
            return False
        q = self._queue.get(player_id)
        cur = q.current() if q and q.items else None
        if not cur:
            return False
        try:
            if self._self_advancing(player_id):
                await self._push_queue(player_id, q)   # keeps the whole queue
            else:
                await self.play_url(player_id, cur.item)
            return True
        except Exception as e:
            logger.warning(f"EQ replay failed for {player_id}: {e}")
            return False

    async def join_group(self, master_id: str, member_ids: List[str]) -> None:
        provider = self._provider_for(master_id)
        if not provider:
            raise ValueError(f"No provider for {master_id}")
        # Native groups only — all members must share the master's ecosystem.
        prefix = master_id.split(":", 1)[0]
        bad = [m for m in member_ids if not m.startswith(f"{prefix}:")]
        if bad:
            raise ValueError(
                f"Cross-ecosystem grouping unsupported (Phase 1). "
                f"Members not on '{prefix}': {bad}"
            )
        await provider.join_group(master_id, member_ids)

    async def ungroup(self, master_id: str) -> None:
        provider = self._provider_for(master_id)
        if not provider:
            raise ValueError(f"No provider for {master_id}")
        await provider.ungroup(master_id)

    async def _dispatch(self, player_id: str, method: str, *args):
        provider = self._provider_for(player_id)
        if not provider:
            raise ValueError(f"No provider for player {player_id}")
        await getattr(provider, method)(player_id, *args)
