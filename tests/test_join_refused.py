"""When `!join` is refused before the bot enters the voice channel: a state.json it cannot read
(audit 2026-12-23, B-07; the file stays exactly as it is) and a session in another server (B-14)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from dmbot.memory.state import StateFileError, WorldState
from dmbot.voice.voicecog import VoiceCog

from fakes import make_runtime


@pytest.mark.parametrize("content", [
    "{ kaputt",                                    # not JSON
    '{"characters": [{"wounds": 3}]}',             # an entry without "name"
    '["keine", "Karte"]',                          # JSON, but no state object
    '{"time_minutes": "mittags"}',                 # a value that cannot be read
])
def test_an_unreadable_state_file_is_one_named_error(tmp_path, content) -> None:
    path = tmp_path / "state.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(StateFileError, match="state.json"):
        WorldState.load(path)


def _join(tmp_path):
    connects: list[object] = []

    async def connect(*, cls):
        connects.append(cls)
        raise ConnectionError("test stops here")

    sent: list[str] = []

    async def send(text: str, **_kw) -> None:
        sent.append(text)

    rt = make_runtime(_state_path=lambda cid: tmp_path / "state.json")
    cog = VoiceCog.__new__(VoiceCog)
    cog._rt = rt
    cog.bot = SimpleNamespace(voice_clients=[])
    voice = SimpleNamespace(channel=SimpleNamespace(id=7, name="Tisch", connect=connect))
    ctx = SimpleNamespace(author=SimpleNamespace(voice=voice), voice_client=None, send=send,
                          channel=SimpleNamespace(id=8))
    return cog, ctx, connects, sent, rt


def test_join_is_refused_with_a_line_and_the_file_stays(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{ kaputt", encoding="utf-8")
    cog, ctx, connects, sent, rt = _join(tmp_path)
    asyncio.run(cog.join.callback(cog, ctx))
    assert connects == [] and rt._active_vc_id is None and rt._sink is None  # never entered voice
    assert len(sent) == 1 and "state.json" in sent[0] and "nicht lesbar" in sent[0]
    assert path.read_text(encoding="utf-8") == "{ kaputt"
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]  # nothing moved aside


@pytest.mark.parametrize("content", [None, "{}"])
def test_a_missing_or_readable_state_file_joins_as_before(tmp_path, content) -> None:
    if content is not None:
        (tmp_path / "state.json").write_text(content, encoding="utf-8")
    cog, ctx, connects, sent, _rt = _join(tmp_path)
    with pytest.raises(ConnectionError):
        asyncio.run(cog.join.callback(cog, ctx))
    assert len(connects) == 1 and sent == []


def test_join_is_refused_while_a_session_runs_in_another_server(tmp_path) -> None:
    """Audit B-14: the runtime holds one session. A second `!join` elsewhere took over its sink and
    channel; the first server kept the voice connection and lost the pipeline."""
    cog, ctx, connects, sent, rt = _join(tmp_path)
    cog.bot.voice_clients.append(object())
    rt._active_vc_id = 4242
    asyncio.run(cog.join.callback(cog, ctx))
    assert connects == [] and rt._active_vc_id == 4242
    assert len(sent) == 1 and "anderen Server" in sent[0]
