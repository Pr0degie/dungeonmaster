"""Temp WAVs never outlive a failed or cancelled synthesis (audit 2026-12-23, B-09)."""

from __future__ import annotations

import asyncio
import tempfile
import threading

import pytest

from dmbot.shutdown import to_daemon_thread


@pytest.fixture
def temp_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    return tmp_path


class _FailingModel:
    """Writes a file, then fails from call ``fail_at`` on — a CUDA fault mid-answer."""

    def __init__(self, fail_at: int) -> None:
        self.calls = 0
        self.fail_at = fail_at

    def tts_to_file(self, **kw) -> None:
        self.calls += 1
        if self.calls >= self.fail_at:
            raise RuntimeError("CUDA error")
        open(kw["file_path"], "wb").close()


def _xtts(model):
    from dmbot.tts.xtts import XttsTTS

    tts = XttsTTS.__new__(XttsTTS)
    tts._tts, tts._speaker, tts._language, tts._lock = model, "x", "de", threading.Lock()
    return tts


@pytest.mark.parametrize("text, fail_at", [
    ("Ein Satz.", 1),
    ("Die Halle ist still und kalt, und niemand sagt ein Wort. " * 12, 2),  # several chunks
])
def test_a_failed_xtts_synthesis_leaves_no_file(temp_dir, text, fail_at) -> None:
    model = _FailingModel(fail_at)
    with pytest.raises(RuntimeError, match="CUDA"):
        _xtts(model).synthesize(text)
    assert model.calls == fail_at and list(temp_dir.glob("*.wav")) == []


def test_a_failed_piper_synthesis_leaves_no_file(temp_dir) -> None:
    from dmbot.tts.piper import PiperTTS

    class _Voice:
        def synthesize_wav(self, text, wav_file) -> None:
            raise RuntimeError("espeak")

    tts = PiperTTS.__new__(PiperTTS)
    tts._voice = _Voice()
    with pytest.raises(Exception):  # wave itself may complain about the unwritten header
        tts.synthesize("Ein Satz.")
    assert list(temp_dir.glob("*.wav")) == []


def test_the_result_of_a_cancelled_daemon_thread_is_handed_to_its_cleanup() -> None:
    abandoned: list[str] = []
    started, finish = threading.Event(), threading.Event()

    def synth() -> str:
        started.set()
        finish.wait(5)
        return "a.wav"

    async def go() -> None:
        task = asyncio.create_task(to_daemon_thread(synth, on_abandoned=abandoned.append))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        finish.set()
        for _ in range(100):
            if abandoned:
                break
            await asyncio.sleep(0.01)
        # and a result somebody receives is never cleaned up behind their back
        assert await to_daemon_thread(lambda: "b.wav", on_abandoned=abandoned.append) == "b.wav"

    asyncio.run(go())
    assert abandoned == ["a.wav"]
