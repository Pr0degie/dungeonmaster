"""`!lore` page builder (ADR 021): markdown sections → (title, body) embed pages, pure."""

from __future__ import annotations

from pathlib import Path

from dmbot.rag.lore import MAX_PAGE_CHARS, available_topics, lore_pages

_LORE_DIR = Path(__file__).resolve().parents[1] / "data" / "lore"

_FIXTURE = """# Das Imperium — Weltwissen

> Bot-interner Hinweis (Quelle lore_imperium, ADR 021). Nicht für Spieleraugen.
> Zweite Headerzeile.

## Der Imperator

Seit zehntausend Jahren auf dem Goldenen Thron.

## Die Inquisition

Das Schwert über allen Schwertern.

### Die Ordos der Inquisition

Malleus, Hereticus, Xenos.
"""


def test_headings_become_pages_and_header_is_skipped() -> None:
    pages = lore_pages(_FIXTURE)
    titles = [t for t, _ in pages]
    assert titles == ["Der Imperator", "Die Inquisition", "Die Ordos der Inquisition"]
    assert all(isinstance(t, str) and isinstance(b, str) and t and b for t, b in pages)
    combined = " ".join(b for _, b in pages)
    assert "Goldenen Thron" in combined
    assert "ADR 021" not in combined  # the blockquote source note never reaches players
    assert "Weltwissen" not in " ".join(titles)  # the H1 is not a page


def test_long_sections_split_under_the_embed_cap() -> None:
    long_md = "## Lang\n\n" + "\n\n".join("Absatz. " * 80 for _ in range(12))
    pages = lore_pages(long_md)
    assert len(pages) > 1
    assert all(t == "Lang" for t, _ in pages)  # title repeats on continuation pages
    assert all(len(b) <= MAX_PAGE_CHARS for _, b in pages)


def test_real_compendium_files_parse() -> None:
    imperium = lore_pages((_LORE_DIR / "imperium.md").read_text(encoding="utf-8"))
    chaos = lore_pages((_LORE_DIR / "chaos.md").read_text(encoding="utf-8"))
    assert len(imperium) >= 10 and len(chaos) >= 8
    assert all(len(b) <= MAX_PAGE_CHARS for _, b in imperium + chaos)


def test_available_topics_lists_the_md_stems(tmp_path) -> None:
    assert {"imperium", "chaos"} <= set(available_topics(_LORE_DIR))
    assert available_topics(tmp_path / "missing") == []


def test_lore_reader_advance_index_clamps_at_last() -> None:
    from dmbot.discord_ui.lore_read import advance_index

    assert advance_index(0, 3) == 1
    assert advance_index(1, 3) == 2
    assert advance_index(2, 3) == 2  # clamps at the last block (no wrap — Weiter disables there)
    assert advance_index(0, 1) == 0
    assert advance_index(0, 0) == 0  # empty is handled, never negative


def test_topic_path_only_serves_files_of_the_lore_folder(tmp_path) -> None:
    """``!lore <topic>`` is typed by anyone in the Discord server: a topic must be one of the
    folder's own ``*.md`` files, never a path built from the message (audit 2026-12-23)."""
    from dmbot.rag.lore import topic_path

    lore = tmp_path / "lore"
    lore.mkdir()
    (lore / "Chaos.md").write_text("## A\ntext\n", encoding="utf-8")
    (tmp_path / "secret.md").write_text("## spoiler\ntext\n", encoding="utf-8")

    assert topic_path(lore, "chaos") == lore / "Chaos.md"          # case-insensitive, like before
    assert topic_path(lore, " chaos ") == lore / "Chaos.md"
    assert topic_path(lore, "../secret") is None                    # parent folder
    assert topic_path(lore, str(tmp_path / "secret")) is None       # absolute path
    assert topic_path(lore, "chaos/../../secret") is None
    assert topic_path(lore, "") is None
    assert topic_path(lore, "unbekannt") is None
    assert topic_path(tmp_path / "missing", "chaos") is None


def test_lore_command_does_not_read_outside_the_lore_folder(tmp_path, monkeypatch) -> None:
    """The command path itself: ``!lore ../secret`` must fall through to the lore question
    (RAG lookup), and ``!lore tts ../secret`` must answer "kein Lore-Thema" — neither may post
    the file's sections."""
    import asyncio
    from types import SimpleNamespace

    from dmbot.voice import lorecog

    data = tmp_path / "data"
    (data / "lore").mkdir(parents=True)
    (data / "lore" / "imperium.md").write_text("## Terra\nDer Thron.\n", encoding="utf-8")
    (data / "secret.md").write_text("## Spoiler\nDer Mörder ist der Gärtner.\n", encoding="utf-8")
    monkeypatch.setattr(lorecog, "_DATA_DIR", data)

    sent: list[str] = []
    views: list[object] = []

    class _Rt:
        _tts_enabled = True
        _retriever = SimpleNamespace(available=lambda: False)

        async def _send_with_retry(self, channel, content=None, *, view=None, embed=None, file=None):
            views.append(view)

        async def speak(self, *args, **kwargs):
            return True

    class _Ctx:
        channel = object()
        guild = None

        async def send(self, text):
            sent.append(text)

    cog = lorecog.LoreCog(bot=None, runtime=_Rt())

    async def run() -> None:
        await lorecog.LoreCog.lore.callback(cog, _Ctx(), arg="../secret")
        await lorecog.LoreCog.lore.callback(cog, _Ctx(), arg="tts ../secret")
        await lorecog.LoreCog.lore.callback(cog, _Ctx(), arg="imperium")

    asyncio.run(run())
    assert len(views) == 1                       # only the real topic opened a paged view
    assert any("Kein RAG-Store" in s for s in sent)        # `../secret` went to the lore question
    assert any("Kein Lore-Thema" in s for s in sent)       # `tts ../secret` is no topic
    assert not any("Gärtner" in s or "Spoiler" in s for s in sent)
