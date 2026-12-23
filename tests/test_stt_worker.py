"""The STT worker's in-flight accounting (dmbot/stt/transcriber.py), without a Whisper model."""

from __future__ import annotations

import threading
import time

from dmbot.stt.transcriber import Transcriber


def test_a_worker_without_a_model_holds_up_no_turn_and_hoards_nothing() -> None:
    """Audit B-10: faster-whisper could not be loaded at all, the thread was gone, but every
    utterance still counted as pending — each auto turn then waited its full 4 s."""
    release = threading.Event()

    def broken_load():
        release.wait(5)
        raise RuntimeError("no model")

    stt = Transcriber(lambda *a: None)
    stt._load_model = broken_load
    stt.start()
    stt.submit("Timo", b"\0\0", 1.0, for_dm=True)  # spoken while the model was still loading
    assert not stt.wait_idle(0.05)
    release.set()
    assert stt.wait_idle(5)  # the failed load lets the waiting turn go
    stt._thread.join(5)
    stt.submit("Mara", b"\0\0", 1.0, for_dm=True)
    started = time.monotonic()
    assert stt.wait_idle(4) and time.monotonic() - started < 1
    assert stt._queue.empty()
