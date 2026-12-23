"""The DM turn delivery pipeline: turn an answer (or a streaming generation) into spoken audio (via
Bot A's /speak bridge), the posted Discord text, the 🎲 dice button + scene-change proposal, and the
per-turn ``[latency]`` line. Split out of dmbot/voice/dmcog.py for context-leanness (ADR 035).

Composition, not inheritance: DMCog owns a ``DeliveryPipeline(runtime, post_deliver=...)`` and calls
into it. The pipeline holds the shared SessionRuntime and reaches everything shared through it (TTS,
bridge, brain, sink, speech-mode flags). The one thing it calls back into the cog for is the post-turn tail (autosave history -> re-anchor mic
-> rolling auto-recap), injected as ``post_deliver``: that stays a cog/session concern (and keeps the
auto-recap tests on the cog). Cross-cog flow (dice button, mic re-anchor) still goes through the
runtime hooks (ADR 029); the two turn-running hooks ``_run_and_deliver`` / ``_auto_dm_turn`` live
here and are registered on the runtime by the cog.

Bot replies are German; logs English.
"""
from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
from collections.abc import Callable

import discord

from ..tts.textsplit import has_speakable_content, split_completed
from ..tts.wavio import concat_wavs
from ..shutdown import to_daemon_thread
from ..gpu_health import health as gpu_health
from ..discord_ui.clock import ClockView
from ..discord_ui.flag import FlagView
from ..discord_ui.scene import SceneChangeView
from ..discord_ui.zeit import ZeitView
from ..memory.gametime import MAX_MARKER_ADVANCE_MINUTES, render_time_phase_de
from ..orchestrator import LLMCallFailedError, turn_user_msg
from ..rag.adventure import Scene
from ..rules.scene_flow import MoveTrigger, resolve_exit
from ..runtime import (
    SessionRuntime, _TurnTiming, _wav_duration_s, _safe_remove, _TTS_LOAD_TIMEOUT_S,
)

log = logging.getLogger(__name__)

# `!intro test` / `nahtlos` (ADR 031/033): the silence inserted between sentences when their
# separately-synthesised WAVs are joined into ONE continuous track (so a chunked monologue sounds
# like one read-aloud text, with natural sentence pacing). Tune by ear.
_INTRO_SENTENCE_PAUSE_S = 0.2


def erledigt_verdict(req, *, valid: set[str], already: set[str], seen: set[str]) -> str:
    """Pure accept/reject rule for one ``<<ERLEDIGT>>`` request (ADR 043): unparseable markers,
    ids foreign to the current scene, duplicates within the turn and already-resolved elements
    are ``"rejected"``, everything else ``"ok"``. The single source of truth shared by
    :meth:`DeliveryPipeline._handle_erledigt` and the replay harness (dm-eval, ADR 046)."""
    eid = req.element_id
    if not req.parsed or eid not in valid or eid in seen or eid in already:
        return "rejected"
    return "ok"


def uhr_verdict(req, *, known: set[str], full: set[str], seen: set[str]) -> str:
    """Pure accept/reject rule for one ``<<UHR>>`` request (ADR 047): unparseable markers,
    unknown clock ids, duplicates within the turn (the hard +1-per-clock-per-turn clamp) and
    already-full clocks are ``"rejected"``, everything else ``"ok"``. Shared by
    :meth:`DeliveryPipeline._handle_uhr` and the replay harness (dm-eval, ADR 046).
    Ids in the sets are lowercase; the request id is lowered here to match ``find_clock``."""
    cid = req.clock_id.strip().lower()
    if not req.parsed or cid not in known or cid in seen or cid in full:
        return "rejected"
    return "ok"


def zeit_verdict(req, *, seen: bool) -> tuple[str, int]:
    """Pure accept/clamp rule for one ``<<ZEIT>>`` request (ADR 048): unparseable/non-positive
    proposals and everything after the first honoured marker of the turn (``seen`` — advances
    are not idempotent, duplicates would double-advance) are ``("rejected", 0)``; a valid one
    is ``("ok", minutes)`` with minutes hard-clamped to +12h. Shared by
    :meth:`DeliveryPipeline._handle_zeit` and the replay harness (dm-eval, ADR 046)."""
    if not req.parsed or not req.minutes or req.minutes <= 0 or seen:
        return "rejected", 0
    return "ok", min(req.minutes, MAX_MARKER_ADVANCE_MINUTES)


class _SpeakingOrder:
    """Answers are spoken whole, in the order they were generated (D152). The bridge plays
    WAVs in arrival order, so two answers delivered sentence by sentence would be spoken
    into each other; each answer therefore waits for the one before it."""

    def __init__(self) -> None:
        self._last: asyncio.Event | None = None

    def join(self) -> tuple[asyncio.Event | None, asyncio.Event]:
        """``(the answer before, mine)``: wait for the first before speaking, set the second
        when this answer is done — also when it failed or had nothing to say."""
        before, mine = self._last, asyncio.Event()
        self._last = mine
        return before, mine


class DeliveryPipeline:
    """The answer->audio delivery pipeline (ADR 035). Owns TTS synth/speak, the batch + streaming
    delivery paths, the seamless (`nahtlos`) one-track speak, the `<<ORT>>` scene-marker drain, the
    per-turn timing record, and the two turn-running hooks (`_run_and_deliver` after a dice roll,
    `_auto_dm_turn` on mic release). Constructed once by DMCog with the shared runtime; the post-turn
    tail (autosave/mic re-anchor/auto-recap) is injected as `post_deliver` and runs on the cog."""

    def __init__(self, runtime: SessionRuntime, post_deliver: Callable) -> None:
        self._rt = runtime
        # The shared end-of-turn tail (autosave -> mic re-anchor -> auto-recap) lives on DMCog so the
        # recap/session concern — and its tests — stay there; both delivery paths call it via this.
        self._post_deliver = post_deliver
        # One narration call at a time (D152): a second trigger — a mic release a second after
        # the first, a roll finished while the DM still generates — waits and then answers with
        # the first answer in its history. Speaking has its own order, so the second answer is
        # generated while the first still plays.
        self._narration = asyncio.Lock()
        self._speaking = _SpeakingOrder()

    def narrating(self) -> asyncio.Lock:
        """``async with pipeline.narrating():`` around a narration call that does not go
        through :meth:`_deliver_streaming` (the batch paths of the typed commands)."""
        return self._narration

    async def _speak_in_order(self, speak: Callable) -> bool:
        """Speak one whole answer after the answer before it (batch delivery). ``speak`` builds
        the speaking coroutine. The place in the order is given up on every exit — a failed or
        cancelled answer must not leave the next one waiting."""
        before, spoken = self._speaking.join()
        try:
            if before is not None:
                await before.wait()
            return await speak()
        finally:
            spoken.set()

    def _synthesize(self, text: str) -> str | None:
        """Synthesise ``text`` to a WAV path, first waiting on the boot-time TTS preload
        (``_tts_ready``) so the very first spoken line waits for the model if it's still loading.
        Runs in a worker thread (``to_daemon_thread``), so the wait never blocks the event loop.
        ``None`` when no backend is available (load failed/timed out)."""
        # Wait for the background load, but with a ceiling: a hung load must degrade to text-only,
        # not freeze every spoken line forever. A normal XTTS load is a few seconds.
        if not self._rt._tts_ready.wait(timeout=_TTS_LOAD_TIMEOUT_S):
            self._rt._tts_enabled = False  # stop trying — later turns skip synth via the guard
            log.error("TTS not ready after %ss — disabling speech (text-only).", _TTS_LOAD_TIMEOUT_S)
            return None
        tts = self._rt._tts
        return tts.synthesize(text) if tts is not None else None

    async def _speak(self, text: str, guild_id: int | None,
                     timing: _TurnTiming | None = None, *,
                     speech_transform: Callable[[str], str] | None = None) -> bool:
        """Synthesise ``text`` and play it via Bot A's /speak bridge. Returns True if it played.

        Synthesis is blocking, so it runs in a thread. The WAV is deleted after playback so the
        temp dir doesn't fill up. Bot A's audio is filtered by user-ID (feedback layer 1), so
        DMbot does not transcribe its own DM voice even without pausing the VAD. ``timing`` (when
        a DM turn passes one) collects the tts / wav / bridge_wait stages for the [latency] line.
        ``speech_transform`` (optional): applied to ``text`` before synthesis only (e.g. the intro's
        punctuation strip) — the chat text the caller posted is unaffected.
        """
        if not self._rt._tts_enabled:
            return False
        if speech_transform is not None:
            text = speech_transform(text)
            if not has_speakable_content(text):
                return False
        try:
            t0 = time.perf_counter()
            # Daemon thread, not asyncio.to_thread: a GPU synth in flight at Ctrl+C must not
            # join-block shutdown (the WAV is moot once we're quitting). See dmbot/shutdown.py.
            # _synthesize waits for the boot-time TTS preload inside the thread (never the loop).
            wav = await to_daemon_thread(self._synthesize, text, on_abandoned=_safe_remove)
            if wav is None:
                return False
            tts_ms = round((time.perf_counter() - t0) * 1000)
            log.info("🔊 TTS %d ms → speaking", tts_ms)
        except Exception as exc:
            gpu_health.log_failure(log, exc, "Sprachausgabe", "TTS synthesis failed")
            return False
        if timing is not None:
            timing.tts_ms = tts_ms
            timing.wav_s = _wav_duration_s(wav)
        # Feedback protection layer 2 (ADR 003), now OPT-IN and off by default: pause the VAD while
        # Bot A speaks. It's redundant in normal use — layer 1 (the Bot-A user-ID filter, golden
        # rule #4, always on) already keeps the DM from transcribing its own voice, and the
        # push-to-talk routing gate keeps narration-time table talk out of the DM. We default it off
        # so the table keeps being transcribed (full transcript record) while the DM talks. Enable
        # DM_PAUSE_VAD_WHILE_SPEAKING=1 to restore the pause. /speak blocks until playback ends
        # (D15), so unmuting in finally reopens exactly when Bot A goes quiet; snapshot the sink so
        # a !leave mid-playback still unmutes the one we muted.
        sink = self._rt._sink if self._rt._pause_vad_while_speaking else None
        if sink is not None:
            sink.mute()
        try:
            tb = time.monotonic()
            played = await self._rt._bridge.speak(wav, guild_id=guild_id)
            if timing is not None:
                timing.bridge_ms = round((time.monotonic() - tb) * 1000)
            if not played:
                log.warning("playback did not succeed — is Bot A in the voice channel?")
            return played
        finally:
            if sink is not None:
                sink.unmute()
            try:
                os.remove(wav)
            except OSError:
                pass

    def _begin_turn(self, channel_id: int, *, kind: str = "") -> _TurnTiming:
        """Open a per-turn timing record: bump the turn counter, stamp the trigger, and claim the
        last DM-routed utterance's transcribe ms (the stt stage; None for typed/redo/dice turns)."""
        self._rt._turn_seq += 1
        return _TurnTiming(
            turn=self._rt._turn_seq,
            trigger=time.monotonic(),
            kind=kind,
            stt_ms=self._rt._last_stt_ms.pop(channel_id, None),
        )

    def _use_streaming(self) -> bool:
        """Stream the answer (ADR 017) only when streaming is on AND a TTS backend loaded — a
        text-only run has nothing to stream audio for, so it takes the byte-identical batch path."""
        return self._rt._streaming and self._rt._tts_enabled

    def _replay_note(self, channel, key: str, value) -> None:
        """Replay-journal note (ADR 046) for the turn in flight."""
        self._rt.replay_note(channel, key, value)

    async def _refresh_player_panel(self) -> None:
        """Re-render the player panel in place after something it shows changed (a flag, the
        time)."""
        await self._rt.update_player_panel()

    def _note_state_before(self, channel) -> None:
        """Replay journal (ADR 046): snapshot the world state the marker handlers are about to
        validate against — dm-eval re-runs the scene/flag verdicts on exactly this state."""
        state = self._rt._state.get(self._rt._brain_channel(channel))
        if state is not None:
            self._replay_note(channel, "state_before", state.to_dict())

    async def _handle_scene(self, channel) -> None:
        """Apply the DM turn's ``<<ORT id>>`` scene marker (auto scene transition, ADR 026): validate
        the target against the adventure and — if it survives — post a confirm button. The move is
        deterministic and human-confirmed (golden rule #3): the model never writes ``scene_id``, it
        only *requests* the move. In ``verbunden`` mode only the current scene's ``leads_to``
        neighbours are accepted; ``frei`` accepts any known scene. An illegal/unknown id is ignored
        and logged, never moved. At most one move per turn (the first request wins). Runs
        concurrently with playback like the dice button."""
        cid = self._rt._brain_channel(channel)
        reqs = self._rt._brain.take_pending_scenes(cid)
        if not reqs or self._rt._adventure is None:
            return
        state = self._rt._state.get(cid)
        if state is None:
            return
        req = reqs[0]  # ≤1 move per turn; ignore any extras the model emitted
        target = self._rt._adventure.resolve_move(
            state.scene_id, req.scene_id, self._rt._scene_mode,
            resolved_ids=state.resolved_ids(state.scene_id),  # gated exits, ADR 043
        )
        self._replay_note(channel, "scene_verdict", {
            "requested": req.scene_id, "accepted": target is not None,
            "mode": self._rt._scene_mode,
        })
        if target is None:  # no-op, unknown id, not a leads_to neighbour, or a locked gate
            # Loud, not log-only (ADR 057 #5): the runtime turns the reason into a [Regie] note
            # for the next turn plus an operator line.
            await self._rt.report_rejected_move(channel, resolve_exit(
                self._rt._adventure.get_scene(state.scene_id), req.scene_id,
                resolved_ids=state.resolved_ids(state.scene_id),
                known_scene_ids=[s for _, s, _ in self._rt._adventure.scene_overview()],
            ))
            return
        log.info("📖 Auto-Szenenwechsel vorgeschlagen → %s (%s)", target.id, target.title_de)
        message = await channel.send(
            f"📖 Szenenwechsel vorgeschlagen: **{target.title_de}** (Teil {target.part}). Wechseln?",
            view=SceneChangeView(target.title_de, target.part, self._make_scene_confirm(channel, target)),
        )
        # Retired by the next real move (runtime.move_scene).
        self._rt._scene_proposals[self._rt._brain_channel(channel)] = (message, target.id)

    def _make_scene_confirm(self, channel, scene: Scene):
        """Build the confirm callback for a proposed move to ``scene``: on click, perform the same
        deterministic pointer move ``!ort`` does (``_set_scene`` + persist + prompt refresh) and edit
        the proposal message to reflect it.

        The work itself lives in ``SessionRuntime.move_scene`` (D107) — one mover for the
        classifier, the flag gate, ``!ort`` and this fallback marker, so NPC registration, the NPC
        memory mining, the travel time, the overlay and the player panel cannot drift apart.
        ``announce=False``: this path already has a message to edit, and the human click IS the
        confirmation, so it needs no undo control on top."""
        async def _confirm(interaction: discord.Interaction) -> None:
            cid = self._rt._brain_channel(channel)
            state = self._rt._state.get(cid)
            if state is None:
                return
            moved = await self._rt.move_scene(channel, scene.id, trigger=MoveTrigger.MARKER,
                                              announce=False)
            if moved is None:  # the scene vanished between proposal and click — shouldn't happen
                return
            log.info("scene → %s (%s) [auto, bestätigt]", moved.id, moved.title_de)
            await interaction.edit_original_response(
                content=f"📖 Szene gewechselt: **{moved.title_de}** (Teil {moved.part})."
            )
        return _confirm

    async def _handle_erledigt(self, channel) -> None:
        """Apply the DM turn's ``<<ERLEDIGT id>>`` scene-element flags (ADR 043): validate each id
        against the CURRENT scene card and either post a confirm button per element
        (``DM_FLAG_CONFIRM=1``, default) or apply them immediately. The flag is deterministic
        (golden rule #3): the model never writes ``scene_flags``, it only *requests* the flag.
        Unlike ``<<ORT>>`` every valid request in the turn is processed — flags are idempotent and
        low-stakes. Unknown/foreign/duplicate ids are ignored + logged, never applied.

        The adventure check comes BEFORE the brain drain: without an adventure the requests are
        not drained and simply expire on redo/reset — harmless, they are never queued in practice
        without a scene card in the prompt."""
        if self._rt._adventure is None:
            return
        cid = self._rt._brain_channel(channel)
        reqs = self._rt._brain.take_pending_erledigt(cid)
        if not reqs:
            return
        state = self._rt._state.get(cid)
        if state is None:
            return
        scene = self._rt._adventure.get_scene(state.scene_id)
        if scene is None:
            return
        valid = set(scene.element_ids())
        already = set(state.resolved_ids(scene.id))
        seen_this_turn: set[str] = set()
        applied_any = False
        verdicts: list[dict] = []
        for req in reqs:
            eid = req.element_id
            if erledigt_verdict(req, valid=valid, already=already, seen=seen_this_turn) == "rejected":
                verdicts.append({"id": eid or req.raw, "verdict": "rejected"})
                log.info("🚫 ERLEDIGT '%s' abgelehnt (Szene '%s')", eid or req.raw, scene.id)
                continue
            seen_this_turn.add(eid)
            text = scene.element_text(eid) or eid
            if self._rt._flag_confirm:
                verdicts.append({"id": eid, "verdict": "proposed"})
                log.info("✅ Erledigt vorgeschlagen: %s (%s)", eid, scene.id)
                await channel.send(
                    f"✅ Erledigt vorgeschlagen: **{text}** (`{eid}`). Abhaken?",
                    view=FlagView(eid, text, self._make_flag_confirm(channel, eid)),
                )
            else:
                self._rt._set_scene_flag(state, eid, resolved=True)
                applied_any = True
                verdicts.append({"id": eid, "verdict": "applied"})
                log.info("✅ erledigt (auto): %s — %s (Szene '%s')", eid, text, scene.id)
        self._replay_note(channel, "flag_verdicts", verdicts)
        if applied_any:
            self._rt._persist_and_refresh(channel)
            await self._refresh_player_panel()

    def _make_flag_confirm(self, channel, element_id: str):
        """Build the confirm callback for a proposed element flag: on click, perform the same
        deterministic flag ``!erledigt`` does (``_set_scene_flag`` + persist + prompt refresh) and
        edit the proposal message. A click after a scene change degrades cleanly — the id no longer
        validates against the (new) current scene."""
        async def _confirm(interaction: discord.Interaction) -> None:
            cid = self._rt._brain_channel(channel)
            state = self._rt._state.get(cid)
            if state is None:
                return
            text = self._rt._set_scene_flag(state, element_id, resolved=True)
            if text is None:  # the scene changed between proposal and click
                await interaction.edit_original_response(
                    content="Nicht mehr aktuell — die Szene hat gewechselt."
                )
                return
            self._rt._persist_and_refresh(channel)
            await self._refresh_player_panel()
            log.info("✅ erledigt: %s [auto, bestätigt]", element_id)
            await interaction.edit_original_response(
                content=f"✅ Abgehakt: **{text}** (`{element_id}`)."
            )
        return _confirm

    async def _handle_uhr(self, channel) -> None:
        """Apply the DM turn's ``<<UHR id>>`` clock-tick requests (ADR 047): validate each id
        against ``WorldState.clocks`` and either post a ClockView confirm button per tick
        (``DM_FLAG_CONFIRM=1``, default — one knob for flags AND ticks) or apply immediately.
        The tick is deterministic (golden rule #3): the model never writes clock state, it only
        *requests* the tick. Hard clamp: max +1 per clock per turn — duplicates, unknown ids and
        already-full clocks are rejected + logged, never applied (and never guessed).

        Unlike the scene/flag handlers this needs no adventure — clocks live in the world state."""
        cid = self._rt._brain_channel(channel)
        # Drained either way, so a request never lingers into a later turn.
        reqs = self._rt._brain.take_pending_uhr(cid)
        if not reqs:
            return
        if not self._rt.clocks_enabled:
            # DM_CLOCKS=0: the marker is already stripped from the spoken text; nothing ticks.
            log.info("⏱ %d <<UHR>>-Anfrage(n) ignoriert — Uhren sind aus (DM_CLOCKS=0)", len(reqs))
            return
        state = self._rt._state.get(cid)
        if state is None:
            return
        known = {c.id.lower() for c in state.clocks}
        full = {c.id.lower() for c in state.clocks if c.full}
        seen_this_turn: set[str] = set()
        applied_any = False
        verdicts: list[dict] = []
        for req in reqs:
            key = req.clock_id.strip().lower()
            if uhr_verdict(req, known=known, full=full, seen=seen_this_turn) == "rejected":
                verdicts.append({"id": key or req.raw, "verdict": "rejected"})
                log.info("🚫 UHR '%s' abgelehnt (unbekannt/voll/Duplikat)", key or req.raw)
                continue
            seen_this_turn.add(key)  # the +1-per-clock-per-turn clamp (ADR 047 #2)
            clock = state.find_clock(key)
            if self._rt._flag_confirm:
                verdicts.append({"id": key, "verdict": "proposed"})
                log.info("⏱ Tick vorgeschlagen: %s (%d/%d)", clock.name, clock.filled, clock.size)
                await channel.send(
                    f"⏱ Tick vorgeschlagen: **{clock.name}** (`{clock.id}`) "
                    f"{clock.filled}/{clock.size} → {clock.filled + 1}/{clock.size}. Ticken?",
                    view=ClockView(clock.id, clock.name, self._make_uhr_confirm(channel, clock.id)),
                )
            else:
                ticked = self._rt._tick_clock(channel, key)
                if ticked is None:  # state raced away between validation and tick — log, move on
                    verdicts.append({"id": key, "verdict": "rejected"})
                    continue
                applied_any = True
                verdicts.append({"id": key, "verdict": "applied"})
                log.info("⏱ Tick (auto): %s → %d/%d", ticked.name, ticked.filled, ticked.size)
        self._replay_note(channel, "uhr_verdicts", verdicts)
        if applied_any:
            self._rt._persist_and_refresh(channel)
            await self._rt.update_clock_panel()

    def _make_uhr_confirm(self, channel, clock_id: str):
        """Build the confirm callback for a proposed tick: on click, perform the same
        deterministic advance ``!uhr tick`` does (``_tick_clock`` + persist + prompt refresh +
        panel update) and edit the proposal message. A click after the clock filled or was
        removed degrades cleanly (the id no longer validates)."""
        async def _confirm(interaction: discord.Interaction) -> None:
            clock = self._rt._tick_clock(channel, clock_id)
            if clock is None:  # removed or already full since the proposal
                await interaction.edit_original_response(
                    content="Nicht mehr aktuell — die Uhr ist voll oder wurde entfernt."
                )
                return
            self._rt._persist_and_refresh(channel)
            await self._rt.update_clock_panel()
            log.info("⏱ Tick: %s → %d/%d [bestätigt]", clock.name, clock.filled, clock.size)
            suffix = " — **VOLL**" if clock.full else ""
            await interaction.edit_original_response(
                content=f"⏱ **{clock.name}** (`{clock.id}`) → {clock.filled}/{clock.size}{suffix}"
            )
        return _confirm

    async def _handle_zeit(self, channel) -> None:
        """Apply the DM turn's ``<<ZEIT +…>>`` time-advance request (ADR 048): only the FIRST
        valid proposal per turn is honoured (advances are not idempotent — duplicates would
        double-advance), hard-clamped to +12h, and either posted as a ZeitView confirm button
        (``DM_FLAG_CONFIRM=1``, default — the one knob for the marker-confirm class) or applied
        immediately. The advance is deterministic (golden rule #3): the model never writes the
        counter, it only *requests* the advance. Unparseable/non-positive/surplus proposals are
        rejected + logged, never applied.

        Needs no adventure (time lives in the world state)."""
        cid = self._rt._brain_channel(channel)
        reqs = self._rt._brain.take_pending_zeit(cid)
        if not reqs:
            return
        state = self._rt._state.get(cid)
        if state is None:
            return
        seen_this_turn = False
        verdicts: list[dict] = []
        for req in reqs:
            verdict, minutes = zeit_verdict(req, seen=seen_this_turn)
            if verdict == "rejected":
                verdicts.append({"raw": req.raw, "verdict": "rejected"})
                log.info("🚫 ZEIT '%s' abgelehnt (unlesbar/rückwärts/Duplikat)", req.raw)
                continue
            seen_this_turn = True
            if minutes < (req.minutes or 0):
                log.info("🕐 ZEIT-Vorschlag %d min auf %d min geklemmt (max 12h pro Turn)",
                         req.minutes, minutes)
            if self._rt._flag_confirm:
                verdicts.append({"raw": req.raw, "minutes": minutes, "verdict": "proposed"})
                log.info("🕐 Zeitfortschritt vorgeschlagen: +%d min", minutes)
                hours, rest = divmod(minutes, 60)
                pretty = (f"{hours} Std {rest} Min" if hours and rest
                          else f"{hours} Std" if hours else f"{rest} Min")
                await channel.send(
                    f"🕐 Zeitfortschritt vorgeschlagen: **+{pretty}** "
                    f"(aktuell {render_time_phase_de(state.time_minutes)}). Anwenden?",
                    view=ZeitView(minutes, self._make_zeit_confirm(channel, minutes)),
                )
            else:
                applied = await self._rt._advance_time(channel, minutes)
                verdicts.append({"raw": req.raw, "minutes": applied, "verdict": "applied"})
                log.info("🕐 Zeitfortschritt (auto): +%d min → %s", applied,
                         render_time_phase_de(state.time_minutes))
        self._replay_note(channel, "zeit_verdicts", verdicts)

    def _make_zeit_confirm(self, channel, minutes: int):
        """Build the confirm callback for a proposed time advance: on click, perform the same
        deterministic advance ``!zeit +…`` does (``_advance_time`` incl. deadline-expiry notes
        + persist + prompt refresh + panel update) and edit the proposal message."""
        async def _confirm(interaction: discord.Interaction) -> None:
            applied = await self._rt._advance_time(channel, minutes)
            if applied <= 0:  # session gone between proposal and click
                await interaction.edit_original_response(content="Nicht mehr aktuell.")
                return
            cid = self._rt._brain_channel(channel)
            state = self._rt._state.get(cid)
            now = render_time_phase_de(state.time_minutes) if state is not None else "?"
            log.info("🕐 Zeitfortschritt: +%d min → %s [bestätigt]", applied, now)
            await interaction.edit_original_response(
                content=f"🕐 Zeit vergangen: **+{applied} Min** → jetzt **{now}**."
            )
        return _confirm

    async def _deliver_answer(self, channel, guild_id: int | None, answer: str,
                              timing: _TurnTiming) -> None:
        """Batch delivery: log, post (5xx-resilient), then speak and post the dice button
        **concurrently** so the 🎲 appears while the DM speaks (D40), and re-anchor the
        mic button. Closes out the per-turn ``timing`` (tts/bridge via the speak step) and emits the
        single ``[latency]`` line once ``/speak`` returned. Spoken delivery follows the global
        `!sprechmodus` (ADR 033): the intonation transform comes from ``self._rt.speech_transform()``
        (applied to the spoken text only, chat text untouched, D38), and ``nahtlos`` speaks the whole
        answer as ONE continuous track (`_speak_seamless`) while ``stream``/default speaks it as one
        `_speak`. (This batch path runs for `nahtlos` OR when streaming is off.)"""
        timing.answer_chars = len(answer)
        # The turn's own player line rides on its answer: the brain's last turn can already belong
        # to the next turn (a dice click during playback, D43) or be gone after a compaction.
        saved_user_msg = turn_user_msg(answer)
        if answer:
            log.info("🎭 %s", answer)  # rendered prominently in the console
        log.info("⏱ LLM %d ms%s", timing.respond_ms(), " (redo)" if timing.kind == "redo" else "")
        # A content-less answer (a marker-only turn the model wrapped in a code fence, etc.) must not
        # be posted or spoken — XTTS would read a lone quote for ~15 s. The dice button still posts.
        transform = self._rt.speech_transform()
        speakable = has_speakable_content(answer)
        speak_task = None
        if speakable:
            await self._rt._send_with_retry(channel, answer)
            # Spoken whole, after the answer before it (D152).
            if self._rt.deliver_seamless():
                speak_task = asyncio.create_task(self._speak_in_order(
                    lambda: self._speak_seamless(answer, guild_id, timing, transform=transform)
                ))
            else:
                speak_task = asyncio.create_task(self._speak_in_order(
                    lambda: self._speak(answer, guild_id, timing, speech_transform=transform)
                ))
        else:
            log.info("(inhaltslose Antwort — nichts gepostet/gesprochen; nur ggf. Würfel)")
        self._note_state_before(channel)  # replay journal (ADR 046): the verdict context
        dice_task = asyncio.create_task(self._rt.handle_dice(channel))
        marker_tasks = self._marker_proposal_tasks(channel, answer)
        # dice_task/marker tasks must ALWAYS be awaited — even if _speak raises a bridge-side error.
        # Otherwise the dice button is never posted and the orphaned tasks log "Task exception was
        # never retrieved". The finally awaits them (logging, not dropping, their own exceptions) and
        # lets a speak_task error propagate to the caller's handler afterwards.
        try:
            if speak_task is not None:
                await speak_task
            timing.end = time.monotonic()  # /speak returned → total stops here (mic re-anchor excluded)
            timing.log_line()
        finally:
            # The dice button must land before the mic button re-anchors at the bottom; likewise the
            # marker proposals. _await_turn_tasks awaits all and logs (never drops) their errors.
            await self._await_turn_tasks(dice_task, marker_tasks)
        await self._post_deliver(channel, answer, timing,
                                 saved_user_msg=saved_user_msg, redo=timing.kind == "redo")

    def _log_consistency_streamed(self, channel, answer: str) -> None:
        """Streaming-path consistency guard (ADR 045): by the time the full text exists the
        sentences have already been synthesized and (mostly) played, so regenerating would
        desync audio from text — the trade-off recorded in the ADR is to LOG the violation
        here, nothing more. The regenerate protection lives on the batch path. Fail-open."""
        checker = self._rt.consistency_checker(channel)
        if checker is None:
            return
        try:
            violations = checker(answer)
        except Exception:
            log.exception("consistency guard raised on streamed answer — ignoring (fail-open)")
            return
        if violations:
            log.warning("[consistency] streamed answer violates (%s) — audio already played, "
                        "logged only (ADR 045)",
                        ",".join(f"{v.kind}:{v.npc}" for v in violations))

    def _marker_proposal_tasks(self, channel, answer: str = "") -> list[tuple[asyncio.Task, str]]:
        """Spawn the per-marker proposal handlers as concurrent tasks (labelled for the error
        log). One list, used by both delivery paths right after ``_note_state_before`` snapshots
        the verdict context — a new marker's handler (its actual feature work, ADR 051) plugs in
        here once instead of at two hand-copied dispatch sites.

        The post-turn boundary of D107 (ADR 057/058/059 — clock, scene classifier, fact
        classifier, panel) rides along as the last entry, for the same reason the dice button
        does: it runs while the DM is still speaking, so its two LLM calls cost the table
        nothing. ``answer`` is what was narrated — without it there is nothing to classify."""
        tasks = [
            (asyncio.create_task(self._handle_scene(channel)), "scene proposal"),    # ADR 026
            (asyncio.create_task(self._handle_erledigt(channel)), "flag proposal"),  # ADR 043
            (asyncio.create_task(self._handle_uhr(channel)), "clock tick"),          # ADR 047
            (asyncio.create_task(self._handle_zeit(channel)), "time advance"),       # ADR 048
        ]
        if answer.strip():
            tasks.append((asyncio.create_task(self._rt.close_turn(channel, answer)), "turn boundary"))
        return tasks

    @staticmethod
    async def _await_turn_tasks(dice_task: asyncio.Task | None,
                                marker_tasks: list[tuple[asyncio.Task, str]]) -> None:
        """Await the concurrent dice-button and marker-proposal tasks, retrieving (and logging,
        never dropping) any exception each raised. Used by both delivery paths so a failing task
        can't leave a 'Task exception was never retrieved' warning. Order matters: dice first,
        then the proposals in spawn order, so all land before the mic button re-anchors at the
        bottom."""
        for task, what in ((dice_task, "dice button"), *marker_tasks):
            if task is None:
                continue
            try:
                await task
            except Exception:
                log.exception("%s task failed", what)

    async def _deliver_streaming(self, channel, guild_id: int | None, timing: _TurnTiming, *,
                                 redo: bool = False, extra_text: str | None = None,
                                 opening: str | None = None,
                                 opening_num_predict: int | None = None,
                                 opening_temperature: float | None = None) -> str | None:
        """Streaming delivery (ADR 017): the producer drives the brain's streaming turn while a
        synth→playback pipeline speaks each sentence (synth N+1 while N plays); the Discord text
        post + 🎲 dice button happen at generation-end (mid-playback). Layer-2 mute spans the whole
        answer (not per sentence); pause stops emission cleanly. Returns the stored answer or None.
        Raises :class:`LLMCallFailedError` when the LLM call broke before the first word — the
        brain kept the turn's input, the caller shows its error line.

        Each sentence is run through the global intonation transform (`self._rt.speech_transform()`,
        ADR 033) **before synthesis only** — `flach` strips all punctuation (no XTTS babble, D55),
        `intoniert` keeps it; the posted chat text is untouched (D38). This is the `stream` delivery
        mode (fast start, small gaps); `nahtlos` takes the batch path instead."""
        channel_id = self._rt._brain_channel(channel)
        transform = self._rt.speech_transform()         # global intonation axis, fixed for this turn
        prebuffer = self._rt.prebuffer_count()           # 1 = plain stream; >1 = puffer head-start
        sentence_q: asyncio.Queue = asyncio.Queue()
        # Bounds how far synth runs ahead of playback. In puffer mode this == the head-start depth,
        # so the cushion is kept ~prebuffer sentences deep during playback.
        wav_q: asyncio.Queue = asyncio.Queue(maxsize=max(1, prebuffer))
        sink = self._rt._sink if self._rt._pause_vad_while_speaking else None
        holder: dict = {"answer": None}

        async def on_sentence(s: str) -> None:
            await sentence_q.put(s)

        async def producer() -> None:
            try:
                if opening is not None:
                    # A GM-side director turn (dice suppressed): the short !start briefing or the
                    # longer !intro monologue (ADR 031) — same stream→speak pipeline, just a
                    # different brain entry point + an optional larger length budget for !intro.
                    holder["answer"] = await self._rt._brain.respond_opening_streaming(
                        channel_id, opening, on_sentence=on_sentence,
                        should_abort=lambda: self._rt._paused,
                        num_predict=opening_num_predict, temperature=opening_temperature,
                    )
                elif redo:
                    holder["answer"] = await self._rt._brain.redo_streaming(
                        channel_id, on_sentence=on_sentence, should_abort=lambda: self._rt._paused,
                    )
                else:
                    holder["answer"] = await self._rt._brain.respond_streaming(
                        channel_id, extra_text=extra_text, on_sentence=on_sentence,
                        should_abort=lambda: self._rt._paused,
                    )
                timing.llm_done = time.monotonic()
                timing.take_llm_stats(
                    self._rt._brain.last_llm_stats,
                    # an opening looks nothing up — last_rag_ms would be an earlier turn's
                    rag_ms=self._rt._brain.last_rag_ms if opening is None else None,
                )
            finally:
                await sentence_q.put(None)  # sentinel: generation finished

        async def synth_worker() -> None:
            while True:
                s = await sentence_q.get()
                if s is None:
                    await wav_q.put(None)
                    return
                if self._rt._paused or not self._rt._tts_enabled:
                    continue
                text = s
                if transform is not None:
                    text = transform(s)                # speech-only transform (e.g. strip punctuation)
                    if not has_speakable_content(text):
                        continue                       # a sentence that strips to nothing → no synth
                try:
                    t0 = time.perf_counter()
                    # Daemon thread (see dmbot/shutdown.py): a streamed-sentence synth in flight
                    # at Ctrl+C is abandoned, never join-blocking the shutdown. _synthesize waits
                    # for the boot-time TTS preload inside the thread (never the event loop).
                    wav = await to_daemon_thread(self._synthesize, text, on_abandoned=_safe_remove)
                    if wav is None:
                        continue
                except Exception as exc:
                    gpu_health.log_failure(log, exc, "Sprachausgabe",
                                           "TTS synthesis failed (streamed sentence) — skipping it")
                    continue
                timing.tts_ms = (timing.tts_ms or 0) + round((time.perf_counter() - t0) * 1000)
                dur = _wav_duration_s(wav)
                if dur is not None:
                    timing.wav_s = (timing.wav_s or 0.0) + dur
                try:
                    await wav_q.put(wav)
                except asyncio.CancelledError:
                    _safe_remove(wav)  # cancelled while the full queue made it wait
                    raise

        async def _play_one(wav: str) -> None:
            if before is not None and not before.is_set():
                tw = time.monotonic()
                await before.wait()  # the answer before this one is spoken to its end first
                timing.spoke_after_ms += round((time.monotonic() - tw) * 1000)
            if self._rt._paused:
                _safe_remove(wav)
                return
            if timing.first_audio is None:
                timing.first_audio = time.monotonic()
            tb = time.monotonic()
            try:
                await self._rt._bridge.speak(wav, guild_id=guild_id)
            finally:
                timing.bridge_ms = (timing.bridge_ms or 0) + round((time.monotonic() - tb) * 1000)
                _safe_remove(wav)

        async def play_worker() -> None:
            # Head-start (ADR 033 'puffer', D69): accumulate up to `prebuffer` synthesised WAVs
            # before the first plays, so the buffer cushions CPU synth falling behind realtime and
            # the inter-sentence gaps appear later (or not at all, for short turns). prebuffer == 1
            # is the plain 'stream' behaviour (play as soon as the first sentence is ready). Any WAVs
            # still buffered when the turn aborts (pause/cancel) are removed in `finally` — no leak.
            buffered: list[str] = []
            try:
                done = False
                while len(buffered) < prebuffer:
                    wav = await wav_q.get()
                    if wav is None:
                        done = True
                        break
                    buffered.append(wav)
                if prebuffer > 1 and buffered:
                    log.info("🔊 Puffer gefüllt (%d Satz/Sätze) — Wiedergabe startet", len(buffered))
                while buffered:
                    await _play_one(buffered.pop(0))
                if done:
                    return
                while True:
                    wav = await wav_q.get()
                    if wav is None:
                        return
                    await _play_one(wav)
            finally:
                for wav in buffered:
                    _safe_remove(wav)

        tq = time.monotonic()
        await self._narration.acquire()  # one narration call at a time (D152)
        timing.queued_ms = round((time.monotonic() - tq) * 1000)
        before, spoken = self._speaking.join()  # speaking order = generation order
        if sink is not None:
            sink.mute()  # layer 2: stay muted across the WHOLE answer, no flapping between sentences
        prod = asyncio.create_task(producer())
        sw = asyncio.create_task(synth_worker())
        pw = asyncio.create_task(play_worker())
        dice_task: asyncio.Task | None = None
        marker_tasks: list[tuple[asyncio.Task, str]] = []
        saved_user_msg: str | None = None
        failed: LLMCallFailedError | None = None
        try:
            try:
                await prod  # generation finished (mid-playback) — the full answer is known now
            except LLMCallFailedError as exc:
                failed = exc  # raised below, once the pipeline is cleaned up
            except Exception:
                log.exception("streaming producer failed")
            finally:
                self._narration.release()  # the next turn may generate while this one plays
            # The turn's own player line rides on its answer (D43: the dice button below can start
            # the next turn while the tail still plays; a compaction can clear the last turn).
            answer = holder["answer"]
            saved_user_msg = turn_user_msg(answer)
            if answer is not None:  # a turn happened ("" = a marker-only/content-less turn)
                timing.answer_chars = len(answer)
                if answer:
                    log.info("🎭 %s", answer)
                    self._log_consistency_streamed(channel, answer)
                log.info("⏱ LLM %d ms%s", timing.respond_ms(),
                         " (redo)" if timing.kind == "redo" else "")
                # Post the text only if there's something to read; the sentences were already
                # filtered for speakability before synthesis. A marker-only turn posts no text but
                # still posts its dice button below.
                if has_speakable_content(answer):
                    await self._rt._send_with_retry(channel, answer)
                self._note_state_before(channel)  # replay journal (ADR 046)
                dice_task = asyncio.create_task(self._rt.handle_dice(channel))
                marker_tasks = self._marker_proposal_tasks(channel, answer)
            # gather() re-raises the FIRST worker exception WITHOUT cancelling its siblings — so if
            # play_worker dies on a mid-stream bridge 5xx, synth_worker would hang forever on the
            # bounded wav_q.put and leak its temp WAV. Log a worker failure here; the finally then
            # cancels any still-running pipeline task and drains the queue (no orphan task / WAV leak).
            try:
                await asyncio.gather(sw, pw)  # wait for the last sentence to finish playing
            except Exception:
                log.exception("streaming synth/play worker failed mid-stream")
        finally:
            spoken.set()  # the next answer may speak — also when this one failed or was cut
            if sink is not None:
                sink.unmute()
            # Cancel any pipeline task still pending (producer/synth/play) after a mid-stream failure
            # and await its cancellation, then drain any temp WAVs the synth worker had queued so a
            # failed turn doesn't leave a hung task or leaked file behind. A clean run finds them all
            # done and the queue empty — this is a no-op then.
            for task in (prod, sw, pw):
                if not task.done():
                    task.cancel()
            for task in (prod, sw, pw):
                try:
                    await task
                except (asyncio.CancelledError, LLMCallFailedError):
                    pass
                except Exception:
                    log.exception("streaming pipeline task failed during cleanup")
            while not wav_q.empty():
                leftover = wav_q.get_nowait()
                if leftover is not None:
                    _safe_remove(leftover)
        if failed is not None:
            raise failed
        if holder["answer"] is not None:
            timing.end = time.monotonic()  # last /speak returned
            timing.log_line()
            await self._await_turn_tasks(dice_task, marker_tasks)
            await self._post_deliver(channel, holder["answer"], timing,
                                     saved_user_msg=saved_user_msg, redo=redo)
        return holder["answer"]

    async def _speak_seamless(self, text: str, guild_id: int | None, timing: _TurnTiming, *,
                              transform: Callable[[str], str] | None = None) -> bool:
        """Speak ``text`` as ONE continuous track (the `nahtlos` delivery, ADR 033): split into
        sentences, synthesise each separately (optionally ``transform``-ed, e.g. punctuation-stripped
        so XTTS doesn't babble, D55), `concat_wavs` them with a short `_INTRO_SENTENCE_PAUSE_S` silence
        between, and play the single track in one layer-2-muted bridge call — gapless, naturally
        paced. Trade-off: nothing is heard until the WHOLE text is synthesised (XTTS is slower than
        realtime; only snappy on a GPU). A pause aborts before/while synthesising; every temp WAV (the
        per-sentence parts and the merged track) is removed in `finally`, so an aborted/failed turn
        leaks nothing. Returns True if a track played."""
        completed, tail = split_completed(text)              # split on punctuation FIRST (then transform)
        sentences = completed + ([tail] if tail else [])
        parts: list[str] = []
        try:
            for i, sentence in enumerate(sentences, 1):
                if self._rt._paused:
                    log.info("🧩 nahtlos: pausiert — Synthese abgebrochen")
                    return False
                speech = transform(sentence) if transform is not None else sentence
                if not has_speakable_content(speech):
                    continue
                log.info("🧩 Satz %d/%d: %s", i, len(sentences), speech)
                try:
                    t0 = time.perf_counter()
                    wav = await to_daemon_thread(self._synthesize, speech, on_abandoned=_safe_remove)
                except Exception as exc:
                    gpu_health.log_failure(log, exc, "Sprachausgabe",
                                           "TTS synthesis failed (seamless sentence) — skipping it")
                    continue
                if wav is None:
                    continue
                timing.tts_ms = (timing.tts_ms or 0) + round((time.perf_counter() - t0) * 1000)
                parts.append(wav)
            if not parts or self._rt._paused:
                return False
            fd, merged = tempfile.mkstemp(prefix="dm_seamless_", suffix=".wav")
            os.close(fd)
            try:
                concat_wavs(parts, merged, gap_s=_INTRO_SENTENCE_PAUSE_S)
                timing.wav_s = _wav_duration_s(merged)
                # One continuous playback. Layer-2 mute spans it (ADR 003); /speak blocks until the
                # whole track finished, mirroring the streaming play_worker's bookkeeping.
                sink = self._rt._sink if self._rt._pause_vad_while_speaking else None
                if sink is not None:
                    sink.mute()
                if timing.first_audio is None:
                    timing.first_audio = time.monotonic()
                tb = time.monotonic()
                try:
                    played = await self._rt._bridge.speak(merged, guild_id=guild_id)
                finally:
                    timing.bridge_ms = (timing.bridge_ms or 0) + round((time.monotonic() - tb) * 1000)
                    if sink is not None:
                        sink.unmute()
                return bool(played)
            finally:
                _safe_remove(merged)
        finally:
            for wav in parts:
                _safe_remove(wav)

    async def _auto_dm_turn(self, channel, guild_id: int | None) -> None:
        """Auto-trigger a DM turn when the mic button is released (push-to-talk). Waits for the
        just-said utterances to finish transcribing (so the last thing said is included), then
        answers if anything was routed to the DM. Silent no-op when nothing was — no nagging."""
        if self._rt._paused:
            return
        channel_id = self._rt._active_vc_id if self._rt._active_vc_id is not None else channel.id
        # Trigger = mic release, before wait_idle, so trigger→llm_done covers the whole turn and the
        # wait_idle portion is broken out (wait=…ms).
        timing = self._begin_turn(channel_id, kind="auto")
        tw = time.monotonic()
        await asyncio.to_thread(self._rt._transcriber.wait_idle, 4.0)  # let the final utterance land
        timing.wait_ms = round((time.monotonic() - tw) * 1000)
        # The triggering utterance is usually still transcribing during wait_idle, so re-claim the
        # stt stage now that it has landed (keep _begin_turn's value if nothing new arrived).
        timing.stt_ms = self._rt._last_stt_ms.pop(channel_id, timing.stt_ms)
        if self._rt._brain.pending_count(channel_id) == 0:
            return
        if not self._rt.deliver_seamless() and self._use_streaming():
            timing.streamed = True
            try:
                await self._deliver_streaming(channel, guild_id, timing)
            except Exception:
                log.exception("DM turn failed (auto, stream)")
                await self._rt._send_with_retry(channel, "(Der Spielleiter schweigt — Fehler, siehe Log.)")
            return
        try:
            tq = time.monotonic()
            async with self._narration:
                timing.queued_ms = round((time.monotonic() - tq) * 1000)
                answer = await self._rt._brain.respond(
                    channel_id, check=self._rt.consistency_checker(channel)
                )
            timing.llm_done = time.monotonic()
            timing.take_llm_stats(self._rt._brain.last_llm_stats,
                                  rag_ms=self._rt._brain.last_rag_ms)
        except Exception:
            log.exception("DM turn failed (auto)")
            await self._rt._send_with_retry(channel, "(Der Spielleiter schweigt — Fehler, siehe Log.)")
            return
        if answer is not None:  # "" = a marker-only turn → still deliver (posts the dice button)
            await self._deliver_answer(channel, guild_id, answer, timing)

    async def _run_and_deliver(self, channel, guild_id: int | None, *, kind: str = "roll") -> None:
        """Run a DM turn and deliver it — used after a dice roll feeds its result back in so the
        DM narrates the consequence (architecture §9), and by the backend watcher when the LLM
        answers again after a short pause (``kind="resume"``: the kept turn is answered)."""
        if self._rt._paused:  # frozen — the roll result is already posted; narration waits for resume
            return
        timing = self._begin_turn(self._rt._brain_channel(channel), kind=kind)
        if not self._rt.deliver_seamless() and self._use_streaming():
            timing.streamed = True
            try:
                await self._deliver_streaming(channel, guild_id, timing)
            except Exception:
                log.exception("DM turn failed (after roll, stream)")
                await self._rt._send_with_retry(channel, "(Der Spielleiter schweigt — Fehler, siehe Log.)")
            return
        try:
            tq = time.monotonic()
            async with self._narration:
                timing.queued_ms = round((time.monotonic() - tq) * 1000)
                answer = await self._rt._brain.respond(
                    self._rt._brain_channel(channel), check=self._rt.consistency_checker(channel)
                )
            timing.llm_done = time.monotonic()
            timing.take_llm_stats(self._rt._brain.last_llm_stats,
                                  rag_ms=self._rt._brain.last_rag_ms)
        except Exception:
            log.exception("DM turn failed (after roll)")
            await self._rt._send_with_retry(channel, "(Der Spielleiter schweigt — Fehler, siehe Log.)")
            return
        if answer is not None:  # "" = the consequence narration was empty; nothing to deliver/speak
            await self._deliver_answer(channel, guild_id, answer, timing)

