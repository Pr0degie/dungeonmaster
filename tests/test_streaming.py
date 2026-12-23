"""Streaming pipeline (ADR 017): the sentence accumulator/emitter + the brain's streaming turn.

The whole point is to verify, without Discord or Ollama, that streaming a turn produces the *same*
stored answer as the batch path (history parity) while never speaking the bits the sanitizers drop
(leading meta-preamble, a trailing 'Was tut ihr?', dice markers, a puppeted speaker label, a
mid-sentence num_predict cut). Plus the tiny NDJSON line parser and the degrade-on-error path.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from dmbot.llm.client import _parse_stream_line
from dmbot.orchestrator import (
    DMBrain,
    StreamAssembler,
    LLMCallFailedError,
    _ROLE_LABELS,
    finalize_answer_markers,
)
from dmbot.rules import profile as profile_mod

_IM = profile_mod.load("imperium_maledictum")
LABELS = ["Timo", "Seskin", "Pr0degie", *_ROLE_LABELS]


def _norm(text: str) -> str:
    return " ".join(text.split())


def _run(deltas, labels=LABELS, profile=None):
    """Feed ``deltas`` to a StreamAssembler; return (spoken sentences, finish result, assembler)."""
    a = StreamAssembler(labels, profile)
    spoken: list[str] = []
    for d in deltas:
        spoken.extend(a.feed(d))
        if a.stopped:
            break
    res = a.finish()
    spoken.extend(res.remaining)
    return spoken, res, a


# --- the NDJSON line parser ---------------------------------------------------------------------

def test_parse_stream_line_delta():
    delta, final = _parse_stream_line('{"message":{"content":"Hallo"},"done":false}')
    assert delta == "Hallo" and final is None


def test_parse_stream_line_final_carries_counts():
    delta, final = _parse_stream_line(
        '{"message":{"content":""},"done":true,"prompt_eval_count":120,"eval_count":42}'
    )
    assert delta == ""
    assert final == {"prompt_eval_count": 120, "eval_count": 42}


def test_parse_stream_line_blank_or_garbage():
    assert _parse_stream_line("") == ("", None)
    assert _parse_stream_line("   ") == ("", None)
    assert _parse_stream_line("not json") == ("", None)


# --- the assembler's hold-back rules ------------------------------------------------------------

def test_meta_preamble_in_first_chunk_is_never_spoken():
    deltas = [
        "Als Spielleitung beschreibe ich: Die Gasse ist dunkel.",
        " Ein Schatten regt sich.",
        " Es ist kalt.",
    ]
    spoken, res, _ = _run(deltas)
    joined = " ".join(spoken)
    assert "Als Spielleitung" not in joined
    assert "Als Spielleitung" not in res.answer
    assert spoken[0].startswith("Die Gasse ist dunkel")


def test_trailing_prompt_split_across_last_deltas_is_held_and_stripped():
    deltas = ["Die Tür ist verschlossen. Es zieht kalt.", " Was tut", " ihr?"]
    spoken, res, _ = _run(deltas)
    joined = " ".join(spoken)
    assert "Was tut ihr" not in joined  # held back, then stripped — never spoken
    assert "Was tut ihr" not in res.answer


def test_marker_split_across_a_boundary_is_extracted_not_spoken():
    deltas = ["Du schleichst zur Tür. <<TEST Heim", "lichkeit Schwer für Timo>> Der Gang ist still."]
    spoken, res, _ = _run(deltas, profile=_IM)
    joined = " ".join(spoken)
    assert "<<" not in joined and "TEST" not in joined  # no partial/whole marker ever spoken
    assert "<<" not in res.answer
    assert res.tests and res.tests[0].skill == "Heimlichkeit"
    assert res.tests[0].target_name == "Timo"


def test_stop_label_mid_stream_truncates_and_signals_stop():
    deltas = ["Du schlägst zu.", "\nSeskin: Ich helfe dir!"]
    spoken, res, assembler = _run(deltas)
    joined = " ".join(spoken)
    assert assembler.stopped is True
    assert "Seskin" not in joined and "Ich helfe" not in joined
    assert "Ich helfe" not in res.answer


def test_stream_ending_mid_sentence_drops_the_dangling_fragment():
    deltas = ["Der Raum ist groß. Eine Lampe flackert. Plötzlich"]
    spoken, res, _ = _run(deltas)
    joined = " ".join(spoken)
    assert "Plötzlich" not in joined
    assert res.answer.endswith("flackert.")


def test_history_parity_with_the_batch_sanitizer_chain():
    cases = [
        ["Als Spielleitung beschreibe ich: Die Gasse ist dunkel.", " Ein Schatten regt sich.", " Es ist kalt."],
        ["Die Tür ist verschlossen. Es zieht kalt.", " Was tut", " ihr?"],
        ["Du schleichst zur Tür. <<TEST Heim", "lichkeit Schwer für Timo>> Der Gang ist still."],
        ["Der Raum ist groß. Eine Lampe flackert. Plötzlich"],
        ["Du schlägst zu.", "\nSeskin: Ich helfe dir!"],
    ]
    for deltas in cases:
        spoken, res, _ = _run(deltas, profile=_IM)
        raw = "".join(deltas)
        expected, _markers = finalize_answer_markers(raw, LABELS, _IM)
        # the stored answer is byte-identical to the batch path on the same raw text
        assert res.answer == expected
        # and the concatenation of what was spoken equals the stored answer (modulo whitespace)
        assert _norm(" ".join(spoken)) == _norm(res.answer)


# --- the brain's streaming turn -----------------------------------------------------------------

class _FakeStreamClient:
    """An OllamaClient stand-in whose chat_stream yields the given deltas (chat returns the join)."""

    def __init__(self, deltas: list[str]) -> None:
        self._deltas = deltas
        self.last_stats = {"prompt_eval_count": 10, "eval_count": 5, "num_ctx": 8192}

    async def chat_stream(self, system, messages, *, options=None):
        for d in self._deltas:
            yield d

    async def chat(self, system, messages, *, options=None, format=None):
        return "".join(self._deltas)

    async def aclose(self) -> None:
        pass


def test_respond_streaming_stores_the_canonical_answer_and_speaks_it():
    deltas = ["Du öffnest die Tür. ", "Es ist dunkel. ", "Ein Geräusch. Was tut ihr?"]
    brain = DMBrain(_FakeStreamClient(deltas))
    ch = 1
    brain.add_player_line(ch, "Timo", "Ich öffne die Tür.")
    spoken: list[str] = []

    async def on_s(s):
        spoken.append(s)

    answer = asyncio.run(brain.respond_streaming(ch, on_sentence=on_s))
    raw = "".join(deltas)
    expected, _markers = finalize_answer_markers(raw, ["Timo", *_ROLE_LABELS], None)
    assert answer == expected  # the trailing "Was tut ihr?" is stripped
    assert brain._session(ch).history[-1]["content"] == answer  # stored == returned
    assert _norm(" ".join(spoken)) == _norm(answer)  # spoken == stored
    assert brain.last_llm_stats == {"prompt_eval_count": 10, "eval_count": 5, "num_ctx": 8192}


def test_streaming_marker_only_turn_speaks_nothing_but_requests_a_test():
    # the live failure (2026-06-10): the model streamed ONLY a backticked marker. Nothing speakable
    # must be emitted (no 15 s lone-quote), but the dice request still surfaces.
    brain = DMBrain(_FakeStreamClient(["`<<TEST Kampf für Timo>>`"]), profile=_IM)
    ch = 1
    brain.add_player_line(ch, "Timo", "Ich greife den Kultisten an.")
    spoken: list[str] = []

    async def on_s(s):
        spoken.append(s)

    answer = asyncio.run(brain.respond_streaming(ch, on_sentence=on_s))
    assert answer == ""  # nothing speakable left after stripping the fenced marker
    assert spoken == []  # and nothing was handed to TTS
    tests = brain.take_pending_tests(ch)
    assert tests and tests[0].skill == "Kampf"  # the dice button still gets posted by the cog


class _SeqStreamClient:
    """Yields a different one-sentence answer on each chat_stream call (for the redo test)."""

    def __init__(self) -> None:
        self._calls = 0
        self.last_stats = None

    async def chat_stream(self, system, messages, *, options=None):
        self._calls += 1
        yield f"Antwort {self._calls}."

    async def aclose(self) -> None:
        pass


def test_redo_streaming_replaces_the_last_turn_without_stacking():
    brain = DMBrain(_SeqStreamClient())
    ch = 1
    brain.add_player_line(ch, "Timo", "Ich öffne die Tür.")

    async def noop(s):
        pass

    a1 = asyncio.run(brain.respond_streaming(ch, on_sentence=noop))
    n = len(brain._session(ch).history)
    a2 = asyncio.run(brain.redo_streaming(ch, on_sentence=noop))
    assert a1 == "Antwort 1." and a2 == "Antwort 2."
    assert len(brain._session(ch).history) == n  # replaced, not stacked
    assert brain._session(ch).history[-1]["content"] == "Antwort 2."
    assert brain._session(ch).history[-2]["content"] == "Timo: Ich öffne die Tür."


class _DyingStreamClient:
    """Yields two sentences then raises mid-stream (a dropped Ollama connection)."""

    def __init__(self) -> None:
        self.last_stats = None

    async def chat_stream(self, system, messages, *, options=None):
        yield "Du öffnest die Tür. "
        yield "Es ist dunkel. "
        raise httpx.ConnectError("boom")

    async def aclose(self) -> None:
        pass


def test_stream_dies_mid_turn_keeps_partial_and_notes_history():
    brain = DMBrain(_DyingStreamClient())
    ch = 1
    brain.add_player_line(ch, "Timo", "Ich öffne die Tür.")
    spoken: list[str] = []

    async def on_s(s):
        spoken.append(s)

    answer = asyncio.run(brain.respond_streaming(ch, on_sentence=on_s))  # must NOT raise
    assert "Du öffnest die Tür" in answer
    stored = brain._session(ch).history[-1]["content"]
    assert "[Antwort unterbrochen]" in stored  # the marker note lives in history, not the spoken text
    assert "[Antwort unterbrochen]" not in " ".join(spoken)


class _DeadThenAliveClient:
    """The LLM host is down: ``chat_stream`` raises before the first delta, ``fail`` times."""

    def __init__(self, fail: int) -> None:
        self.fail = fail
        self.last_stats = None

    async def chat_stream(self, system, messages, *, options=None):
        if self.fail:
            self.fail -= 1
            raise httpx.ConnectError("connection refused")
        yield "Die Tür knarrt."

    async def chat(self, system, messages, *, options=None):
        return "".join([delta async for delta in self.chat_stream(system, messages)])

    async def aclose(self) -> None:
        pass


async def _silent(s):
    raise AssertionError(f"nothing may be spoken: {s!r}")


async def _any(s):
    pass


def test_a_stream_dead_before_the_first_word_keeps_the_lines_for_the_next_turn():
    """Audit B-05: the turn used to end as an empty answer — lines gone, an empty DM message in
    the history, nothing said at the table."""
    brain = DMBrain(_DeadThenAliveClient(fail=1))
    ch = 1
    brain.add_player_line(ch, "Timo", "Ich öffne die Tür.")
    brain.add_test_result(ch, "Kampf: Erfolg")
    with pytest.raises(LLMCallFailedError):
        asyncio.run(brain.respond_streaming(ch, on_sentence=_silent))
    assert brain.history_messages(ch) == []  # no empty pair
    assert brain.pending_count(ch) == 1 and brain.last_user_msg(ch) is None
    assert not brain.turn_held(ch)  # that flag means "the game is paused", which it is not

    brain.add_player_line(ch, "Mara", "Ich halte Wache.")
    assert asyncio.run(brain.respond_streaming(ch, on_sentence=_any)) == "Die Tür knarrt."
    user = brain.history_messages(ch)[0]["content"]
    assert user.splitlines() == [
        "[Würfel] Kampf: Erfolg", "Timo: Ich öffne die Tür.", "Mara: Ich halte Wache."]
    assert brain.pending_count(ch) == 0


def test_a_redo_dead_before_the_first_word_keeps_the_old_answer():
    client = _DeadThenAliveClient(fail=0)
    brain = DMBrain(client)
    ch = 1
    brain.add_player_line(ch, "Timo", "Ich öffne die Tür.")
    asyncio.run(brain.respond_streaming(ch, on_sentence=_any))
    before = brain.history_messages(ch)
    client.fail = 1
    with pytest.raises(LLMCallFailedError):
        asyncio.run(brain.redo_streaming(ch, on_sentence=_silent))
    assert brain.history_messages(ch) == before and brain.pending_count(ch) == 0
    assert asyncio.run(brain.redo_streaming(ch, on_sentence=_any)) == "Die Tür knarrt."
    assert len(brain.history_messages(ch)) == 2  # still replaced, not stacked


def test_an_opening_dead_before_the_first_word_stores_nothing():
    brain = DMBrain(_DeadThenAliveClient(fail=1))
    with pytest.raises(LLMCallFailedError):
        asyncio.run(brain.respond_opening_streaming(1, "Eröffne.", on_sentence=_silent))
    assert brain.history_messages(1) == []


# The batch path (``DM_STREAMING=0``, ``nahtlos``) keeps the turn the same way (audit B-05, D163).


def test_a_failed_batch_call_keeps_the_lines_for_the_next_turn():
    brain = DMBrain(_DeadThenAliveClient(fail=1))
    ch = 1
    brain.add_player_line(ch, "Timo", "Ich öffne die Tür.")
    brain.add_test_result(ch, "Kampf: Erfolg")
    with pytest.raises(LLMCallFailedError):
        asyncio.run(brain.respond(ch))
    assert brain.history_messages(ch) == []
    assert brain.pending_count(ch) == 1 and brain.last_user_msg(ch) is None
    assert not brain.turn_held(ch)

    brain.add_player_line(ch, "Mara", "Ich halte Wache.")
    assert asyncio.run(brain.respond(ch)) == "Die Tür knarrt."
    user = brain.history_messages(ch)[0]["content"]
    assert user.splitlines() == [
        "[Würfel] Kampf: Erfolg", "Timo: Ich öffne die Tür.", "Mara: Ich halte Wache."]
    assert brain.pending_count(ch) == 0


def test_a_failed_batch_redo_keeps_the_old_answer():
    client = _DeadThenAliveClient(fail=0)
    brain = DMBrain(client)
    ch = 1
    brain.add_player_line(ch, "Timo", "Ich öffne die Tür.")
    asyncio.run(brain.respond(ch))
    before = brain.history_messages(ch)
    client.fail = 1
    with pytest.raises(LLMCallFailedError):
        asyncio.run(brain.redo(ch))
    assert brain.history_messages(ch) == before and brain.pending_count(ch) == 0


def test_a_batch_echo_retry_that_fails_keeps_the_lines():
    """The host dies between the two calls of one turn: nothing reached the table."""
    class _EchoThenDead(_DeadThenAliveClient):
        async def chat(self, system, messages, *, options=None):
            if self.fail:
                raise httpx.ConnectError("connection refused")
            self.fail = 1
            return "Ich öffne die Tür."

    brain = DMBrain(_EchoThenDead(fail=0))
    brain.add_player_line(1, "Timo", "Ich öffne die Tür.")
    with pytest.raises(LLMCallFailedError):
        asyncio.run(brain.respond(1))
    assert brain.history_messages(1) == [] and brain.pending_count(1) == 1
