"""Per-turn conversation autosave (D41 — crash recovery).

``DMBrain``'s history lives in memory; a crash loses the evening's conversational thread. World
state already persists separately (ADR 015: ``state.json``, atomic, saved per change). This is the
**third** session artifact: ``data/sessions/<channel_id>/history.jsonl`` — append-only, one JSON
line per completed DM turn (``{ts, user_msg, answer, redo}`` + optional replay fields, ADR 046)
plus typed journal events (``{"kind": …}``). It is code-owned like ``state.json``;
``characters.json`` stays the read-only sheet, so the ADR 015 split is not blurred. Restored on
``!join`` (only into an empty history), rotated on ``!leave``.

The auto-recap writes a ``{"kind": "compact", "keep": n}`` event when it folds the running
history into the recap: the restore then loads only the ``n`` turns before it that the recap does
not cover, and everything after it. Without the event a restart would put the compacted turns
back on top of the recap that already summarised them (D136, ADR 061 amendment 2026-11-13).

Pure file helpers (no Discord/asyncio) so they're unit-testable and run off the event loop via
``asyncio.to_thread`` in the cog.
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

log = logging.getLogger(__name__)

# The typed event the auto-recap leaves in the journal (see the module docstring).
COMPACT_KIND = "compact"

# One journal writer at a time. Turn autosaves run in worker threads (``asyncio.to_thread``), and
# :func:`append_compaction` counts the journal's tail and appends its event in one step — no turn
# may land between the count and the event, or the restore would drop it.
_WRITE_LOCK = threading.Lock()


def _write_line(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _is_turn(rec) -> bool:
    return isinstance(rec, dict) and rec.get("user_msg") is not None and rec.get("answer") is not None


def append_event(path: Path, record: dict) -> None:
    """Append one journal record as a JSON line (creates the parent dir). Append-only — no atomic
    rename needed; a torn final line is tolerated on load. Besides the per-turn records this also
    carries typed events (``{"kind": "session", …}``, ADR 046; ``{"kind": "scene", …}``, ADR 053)
    — :func:`load_recent` skips those (no ``user_msg``/``answer``), so old and new consumers
    coexist on one file."""
    with _WRITE_LOCK:
        _write_line(Path(path), record)


def journal_size(path: Path) -> int:
    """The journal's size in bytes (``0`` if it does not exist) — the position mark the auto-recap
    takes at the moment it starts summarising. Cheap (one ``stat``), so it can run on the event
    loop right before the summary call, with no await in between."""
    with _WRITE_LOCK:  # never inside a half-written line
        try:
            return Path(path).stat().st_size
        except OSError:
            return 0


def append_compaction(path: Path, *, ts: str, since: int) -> int | None:
    """Append the compaction event after a successful auto-recap and return its ``keep`` count —
    or write nothing and return ``None`` when the journal is no longer the file the mark was taken
    on (it is gone or shorter than ``since``: ``!leave`` rotated it while the LLM summarised).
    That recap belongs to the rotated session; an event here would leave a live journal behind
    after a clean leave, or hide a new session's turns from the restore.

    ``since`` is the :func:`journal_size` taken when the summary started: every turn record
    written before it is covered by the new recap. Turn records written after it were autosaved
    while the LLM summarised — the recap does not hold them, so ``keep`` counts them and
    :func:`load_recent` restores exactly those plus whatever follows the event. A record of a
    turn that was already in the history when the summary started can land in that window too
    (its playback ended late); it is then restored although the recap covers it. The count only
    ever errs that way — a turn too many, never one lost."""
    path = Path(path)
    with _WRITE_LOCK:
        try:
            size = path.stat().st_size
        except OSError:
            size = -1
        if size < since:
            return None
        with path.open("rb") as fh:
            fh.seek(max(since, 0))
            tail = fh.read().decode("utf-8", errors="replace")
        keep = 0
        for raw in tail.splitlines():
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if _is_turn(rec):
                keep += 1
        _write_line(path, {"kind": COMPACT_KIND, "ts": ts, "keep": keep})
    return keep


def append_turn(
    path: Path, *, ts: str, user_msg: str, answer: str, redo: bool = False,
    extra: dict | None = None,
) -> None:
    """Append one completed turn as a JSON line. ``redo=True`` marks a re-run so the
    loader replaces the prior turn instead of stacking (mirrors :meth:`DMBrain.redo`).
    ``extra`` carries the optional replay fields (raw LLM text, parsed markers, router
    verdict, … — ADR 046); the four core keys always win over a colliding extra."""
    record = dict(extra or {})
    record.update({"ts": ts, "user_msg": user_msg, "answer": answer, "redo": redo})
    append_event(path, record)


def load_recent(path: Path, max_turns: int) -> list[tuple[str, str]]:
    """Read the saved turns and return the last ``max_turns`` as ``(user_msg, answer)`` pairs.

    A ``redo`` record **replaces** the previous turn (so a restored session doesn't resurrect a
    superseded answer — same semantics as :meth:`DMBrain.redo`). A compaction event
    (:func:`append_compaction`) drops the turns before it except its ``keep`` newest: the recap
    holds the rest. A journal without such an event (an older file) drops nothing. Corrupt lines are skipped with a warning (an append-only file can have a torn
    tail). A missing file → ``[]``."""
    path = Path(path)
    if not path.is_file():
        return []
    turns: list[tuple[str, str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            log.warning("history autosave: skipping a corrupt line in %s", path)
            continue
        if not isinstance(rec, dict):
            continue  # valid JSON, but not a record
        if rec.get("kind") == COMPACT_KIND:
            keep = rec.get("keep")
            turns = turns[-keep:] if isinstance(keep, int) and keep > 0 else []
            continue
        if not _is_turn(rec):
            continue
        user_msg, answer = rec["user_msg"], rec["answer"]
        if rec.get("redo") and turns:
            turns[-1] = (user_msg, answer)  # the redo replaced the prior turn
        else:
            turns.append((user_msg, answer))
    return turns[-max_turns:] if max_turns and max_turns > 0 else turns


def rotate(path: Path, *, stamp: str, debug: bool = False) -> Path | None:
    """Rename the history file to ``history.<stamp>.jsonl`` (keep it, don't delete) on ``!leave``,
    so the next session starts fresh while the record survives. No-op (``None``) if the file
    doesn't exist; otherwise returns the rotated path. ``debug=True`` (a debug-campaign run,
    ADR 055) names the archive ``history.<stamp>.debug.jsonl`` instead — the marker that keeps
    debug archives distinguishable from real session records forever after, in a session
    directory both kinds share. Waits for an append in flight — Windows refuses to rename a file
    another thread has open."""
    path = Path(path)
    if not path.is_file():
        return None
    suffix = ".debug.jsonl" if debug else ".jsonl"
    target = path.with_name(f"history.{stamp}{suffix}")
    with _WRITE_LOCK:
        path.replace(target)
    return target
