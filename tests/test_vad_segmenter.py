"""UtteranceSegmenter: what ends up in the clip, with a scripted VAD (no model, no audio device).

Pins the trailing trim. A naturally ended utterance carries 600 ms of silence, of which only the
200 ms pad belongs in the clip. A forced cut (mic button released, mute, leave) may come in the
middle of a word: it must not lose speech to a trim that assumes the full 600 ms were silence
(audit 2026-12-23 — the last ~400 ms of the sentence were cut off).
"""

from __future__ import annotations

import numpy as np

from dmbot.voice.vad import _SR, _WINDOW, UtteranceSegmenter

_SPEECH, _SILENCE = 0.9, 0.0


class _ScriptedVad:
    """Returns the next probability of the script per window; state/context are passed through."""

    def __init__(self, probs: list[float]) -> None:
        self._probs = iter(probs)

    @staticmethod
    def new_state() -> np.ndarray:
        return np.zeros(1, dtype=np.float32)

    @staticmethod
    def new_context() -> np.ndarray:
        return np.zeros(1, dtype=np.float32)

    def __call__(self, window, state, context):
        return next(self._probs), state, context


def _run(probs: list[float], *, flush: bool) -> list[int]:
    """Feed one window per probability; return each emitted clip's length in windows."""
    clips: list[int] = []
    seg = UtteranceSegmenter(_ScriptedVad(probs), lambda pcm, dur: clips.append(len(pcm) // 2 // _WINDOW))
    seg.feed(np.zeros(_WINDOW * len(probs), dtype=np.float32))
    if flush:
        seg.flush()
    return clips


def test_natural_end_keeps_only_the_pad_of_the_trailing_silence() -> None:
    # 3 quiet windows, 20 of speech, then silence until the segmenter ends the utterance (19).
    clips = _run([_SILENCE] * 3 + [_SPEECH] * 20 + [_SILENCE] * 19, flush=False)
    # lead-in 3 + speech 20 + pad 6 (of the 19 silent windows)
    assert clips == [3 + 20 + 6]


def test_forced_cut_mid_speech_keeps_every_spoken_window() -> None:
    clips = _run([_SILENCE] * 3 + [_SPEECH] * 20, flush=True)
    assert clips == [3 + 20]


def test_forced_cut_trims_only_the_silence_that_was_there() -> None:
    # 9 silent windows before the cut: 6 are the pad, 3 go.
    clips = _run([_SILENCE] * 3 + [_SPEECH] * 20 + [_SILENCE] * 9, flush=True)
    assert clips == [3 + 20 + 6]
    # fewer silent windows than the pad: nothing is trimmed
    assert _run([_SPEECH] * 20 + [_SILENCE] * 4, flush=True) == [20 + 4]


def test_clip_duration_matches_its_samples() -> None:
    durations: list[float] = []
    seg = UtteranceSegmenter(_ScriptedVad([_SPEECH] * 20), lambda pcm, dur: durations.append(dur))
    seg.feed(np.zeros(_WINDOW * 20, dtype=np.float32))
    seg.flush()
    assert durations == [20 * _WINDOW / _SR]
