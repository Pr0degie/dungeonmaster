"""Orchestrator tuning (player input → DM answer): meta-preamble stripping + buffer cap.

Two playability levers, both deterministic and unit-testable:
- ``_sanitize`` strips the "Als Spielleitung beschreibe ich: …" preamble nemo prepends despite
  the persona forbidding it (it would be read aloud verbatim), without eating real narration.
- ``DMBrain`` only forwards the most recent ``max_buffer_lines`` to the LLM, so continuous-
  transcription table-talk between !dm presses doesn't drown the latest action.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict

from dmbot.orchestrator import (
    ChannelSession,
    DMBrain,
    _ROLE_LABELS,
    _sanitize,
    _strip_leading_label,
    finalize_answer_markers,
)
from dmbot.rules import profile as profile_mod

_IM = profile_mod.load("imperium_maledictum")


def test_strip_leading_player_label() -> None:
    # the model answering AS a player — leading "Name:" must go, narration must stay
    labels = ["SezBoss69", "Timo", "Spielleitung", "DM"]
    assert _strip_leading_label("SezBoss69: Das wäre cool.", labels) == "Das wäre cool."
    assert _strip_leading_label("timo: Ich renne.", labels) == "Ich renne."  # case-insensitive
    # a name not in this turn's labels, or a colon mid-narration, is left untouched
    assert _strip_leading_label("Marko: Bleib stehen.", labels) == "Marko: Bleib stehen."
    assert _strip_leading_label("Du siehst: Rost und Asche.", labels) == "Du siehst: Rost und Asche."


def test_sanitize_strips_meta_preamble() -> None:
    assert _sanitize("Als Spielleitung beschreibe ich: Du siehst eine Tür.") == "Du siehst eine Tür."
    assert _sanitize("Als die Spielleitung beschreibe ich euch: Test.") == "Test."
    assert _sanitize("Spielleitung: Der Rover rollt.") == "Der Rover rollt."


def test_sanitize_strips_code_fence_backticks() -> None:
    # nemo wraps output / a bare marker in `code fences`; backticks would be read aloud — strip them
    assert _sanitize("`Du öffnest die Tür.`") == "Du öffnest die Tür."
    assert _sanitize("```\nEs ist dunkel.\n```") == "Es ist dunkel."


def test_finalize_marker_only_in_backticks_is_empty() -> None:
    # the live failure: the model emits ONLY a marker wrapped in backticks → nothing to speak, but
    # the dice request still surfaces (the cog then posts the button and stays silent).
    raw = "`<<TEST Kampf Schwer für Mortn>>`"
    answer, markers = finalize_answer_markers(raw, ["Mortn", *_ROLE_LABELS], _IM)
    assert answer == ""
    assert [t.skill for t in markers["tests"]] == ["Kampf"]


def test_results_only_turn_suppresses_inline_marker() -> None:
    # a post-roll consequence narration must NOT request a new roll, or the dice loop never ends.
    class _C:
        last_stats = None  # LLMClient surface (ADR 061)
        async def chat(self, system, messages, options=None):
            return "Der Kultist weicht zurück. <<TEST Kampf für Mortn>>"

        async def aclose(self) -> None:
            pass

    brain = DMBrain(_C(), profile=_IM)
    ch = 1
    brain.add_test_result(ch, "🎲 Kampf: 28")  # results-only: a dice result, no player line
    answer = asyncio.run(brain.respond(ch))
    assert "<<" not in answer  # marker stripped from the spoken text
    assert brain.take_pending_tests(ch) == []  # but NO new dice button — the loop is broken


def test_player_action_turn_keeps_inline_marker() -> None:
    class _C:
        last_stats = None  # LLMClient surface (ADR 061)
        async def chat(self, system, messages, options=None):
            return "Du schleichst zur Tür. <<TEST Heimlichkeit für Timo>>"

        async def aclose(self) -> None:
            pass

    brain = DMBrain(_C(), profile=_IM)
    ch = 1
    brain.add_player_line(ch, "Timo", "Ich schleiche zur Tür.")
    asyncio.run(brain.respond(ch))
    tests = brain.take_pending_tests(ch)
    assert len(tests) == 1 and tests[0].skill == "Heimlichkeit"  # real player action → marker honoured


def test_queued_markers_remember_their_narrator() -> None:
    # D140 + review 2026-11-14: the narrator is recorded when the markers are queued, so a later
    # prose call overwriting last_llm_stats does not change who decides the test.
    class _C:
        last_stats = {"backend": "claude"}
        async def chat(self, system, messages, options=None):
            return "Du schleichst zur Tür. <<TEST Heimlichkeit für Timo>>"

        async def aclose(self) -> None:
            pass

    brain = DMBrain(_C(), profile=_IM)
    ch = 1
    brain.add_player_line(ch, "Timo", "Ich schleiche zur Tür.")
    asyncio.run(brain.respond(ch))
    brain.last_llm_stats = {"backend": "ollama"}  # a later call answered on the other side
    assert brain.tests_narrator(ch) == "claude"
    assert brain.tests_narrator(2) is None  # a channel that queued nothing


def test_sanitize_keeps_real_narration() -> None:
    # "Als der Inquisitor …" is narration, not a role-preamble — must survive untouched.
    text = "Als der Inquisitor eintrifft, wird es still."
    assert _sanitize(text) == text
    assert _sanitize("Du öffnest die schwere Eisentür.") == "Du öffnest die schwere Eisentür."


def test_sanitize_strips_trailing_meta_disclaimer() -> None:
    # nemo's read-aloud disclaimer at the end of a turn must go.
    assert (
        _sanitize("Der Tech-Priester weicht zurück. (Bitte beachte, dass ich keine Repliken "
                  "der Spielenden erfinde.)")
        == "Der Tech-Priester weicht zurück."
    )
    assert (
        _sanitize("Was tut ihr? (Die Spielleitung spricht die Spielenden mit Namen an.)")
        == "Was tut ihr?"
    )


def test_sanitize_keeps_in_fiction_parenthetical() -> None:
    # a genuine in-fiction aside has no meta-language — keep it.
    text = "Du öffnest die Tür (ein Schuss fällt)."
    assert _sanitize(text) == text


def test_sanitize_strips_meta_preamble_with_and_without_colon() -> None:
    # nemo opens with "Als Spielleitung beschreibe ich …" in several shapes — all must go.
    assert _sanitize("Als Spielleitung beschreibe ich: Du siehst eine Tür.") == "Du siehst eine Tür."
    assert (
        _sanitize("Als Spielleitung beschreibe ich eine dunkle Gasse, in der ihr steht.")
        == "Eine dunkle Gasse, in der ihr steht."
    )
    out = _sanitize("Als Spielleitung beschreibe ich die Szene, wie der Mann näher kommt.")
    assert "Als Spielleitung" not in out and out[0].isupper()
    # "… beschreibe ich die Szene so:" must strip fully, not leave a stray "So:" (seen live).
    assert (
        _sanitize("Als Spielleitung beschreibe ich die Szene so:\n\nDu betrittst die Halle.")
        == "Du betrittst die Halle."
    )


def test_sanitize_strips_intro_meta_open_and_unwraps_quotes() -> None:
    # The live !intro tic (D84): "Als Spielleitung beginne ich die Sitzung:" + the whole monologue
    # wrapped in one pair of quotes + a trailing "Was werdet ihr … tun?" — all three must go.
    raw = ('Als Spielleitung beginne ich die Sitzung: "Willkommen, meine Freunde. '
           'Ihr steht in Rokarth. Was werdet ihr als nächstes tun?"')
    assert _sanitize(raw) == "Willkommen, meine Freunde. Ihr steht in Rokarth."


def test_sanitize_strips_intro_meta_open_verb_variants() -> None:
    assert _sanitize("Als Spielleitung eröffne ich die Sitzung: Die Halle ist still.") == "Die Halle ist still."
    assert _sanitize("Als Spielleitung beginne ich die Runde: Ihr erwacht.") == "Ihr erwacht."


def test_sanitize_strips_answering_meta_preamble() -> None:
    # Live 2026-08-15: a player addressed an NSC, nemo replied in narrator voice —
    # "Als Spielleitung antworte ich: …" — and it was read aloud verbatim, twice.
    assert (
        _sanitize('Als Spielleitung antworte ich: "Natürlich!", sagt der Inquisitor.')
        == '"Natürlich!", sagt der Inquisitor.'
    )
    assert _sanitize("Als Spielleitung reagiere ich: Der Wachmann tritt zurück.") == "Der Wachmann tritt zurück."
    assert _sanitize("Als Spielleitung erwidere ich: Es bleibt still.") == "Es bleibt still."
    # The "<verb> ich" anchor must not eat in-fiction narration that merely opens with "Als …".
    keep = "Als der Inquisitor antwortet, senkt sich seine Stimme."
    assert _sanitize(keep) == keep


def test_unwrap_clean_envelope_only() -> None:
    assert _sanitize('"Es ist dunkel und kalt."') == "Es ist dunkel und kalt."   # clean envelope → unwrap
    # an NPC line inside narration is not an envelope (doesn't start with a quote) → untouched
    assert _sanitize('Der Wächter knurrt: "Halt!"') == 'Der Wächter knurrt: "Halt!"'


def test_sanitize_strips_trailing_action_prompt() -> None:
    # nemo ends almost every turn with "Was tut ihr?"/"Was tust du?" despite the persona — strip it.
    assert _sanitize("Du bemerkst einen Tech-Priester.\n\nWas tust du?") == "Du bemerkst einen Tech-Priester."
    assert _sanitize("Die Tür fällt zu. Was tut ihr jetzt?") == "Die Tür fällt zu."
    # a real mid-scene question and an NPC's question survive — only the generic closer goes
    assert _sanitize("Ihr hört einen Schrei. Was war das? Was tut ihr?") == "Ihr hört einen Schrei. Was war das?"
    assert _sanitize('Der Wächter fragt: "Wer seid ihr?"') == 'Der Wächter fragt: "Wer seid ihr?"'


# The answer of 2026-11-14, 19:29:29 (logs/debug-d1.log), lead shortened. The closer filter cut
# ", was tust du?" off its last sentence and the sentence trim then dropped the whole sentence:
# the narrator's hand-over to the second player never reached the table.
_HANDOVER = (
    "Vosk kaut auf der Unterlippe, und der Haken in seiner Hand zittert kaum merklich. "
    "<<TEST Überreden Schwierig für Fridolin>>\n\n"
    "Und du, Rektalus, der Schläger am Ufer lässt dich keinen Herzschlag lang aus den Augen und "
    "lockert schon die Kette an seinem Gürtel, was tust du?"
)


def test_a_question_that_addresses_a_player_inside_a_sentence_is_not_the_closer() -> None:
    assert _sanitize(_HANDOVER) == _HANDOVER
    answer, _markers = finalize_answer_markers(_HANDOVER, [], None)
    assert answer.endswith("lockert schon die Kette an seinem Gürtel, was tust du?")


def test_the_closer_is_only_the_bare_sentence_without_address_or_content() -> None:
    # its own sentence, but it names someone or says what the question is about — that is narration
    assert _sanitize("Die Tür fällt zu. Was tust du, Rektalus?") == "Die Tür fällt zu. Was tust du, Rektalus?"
    with_content = "Kaad wartet. Was tust du, während Fridolin die Tür erreicht?"
    assert _sanitize(with_content) == with_content
    assert _sanitize("Der Haken hebt sich. Was tut ihr gegen den Servitor?") == (
        "Der Haken hebt sich. Was tut ihr gegen den Servitor?"
    )
    # the bare closer still goes, also behind a marker and with a filler word
    assert _sanitize("Bree wartet. <<TEST Überreden für Fridolin>>\n\nWas tut ihr?") == (
        "Bree wartet. <<TEST Überreden für Fridolin>>"
    )
    assert _sanitize("Die Tür fällt zu. Was tut ihr nun?") == "Die Tür fällt zu."


def test_redo_reruns_last_turn_without_stacking_history() -> None:
    class _SeqClient:
        last_stats = None  # LLMClient surface (ADR 061)
        def __init__(self) -> None:
            self.n = 0

        async def chat(self, system, messages, options=None) -> str:
            self.n += 1
            return f"Antwort {self.n}"

        async def aclose(self) -> None:
            pass

    brain = DMBrain(_SeqClient())
    ch = 1
    brain.add_player_line(ch, "Timo", "Ich öffne die Tür.")
    assert asyncio.run(brain.respond(ch)) == "Antwort 1"
    hist_len = len(brain._session(ch).history)

    assert asyncio.run(brain.redo(ch)) == "Antwort 2"  # fresh generation, same input
    assert len(brain._session(ch).history) == hist_len  # replaced the last turn, not stacked
    assert brain._session(ch).history[-2]["content"] == "Timo: Ich öffne die Tür."
    assert brain._session(ch).history[-1]["content"] == "Antwort 2"


def test_redo_without_prior_turn_returns_none() -> None:
    assert asyncio.run(DMBrain(_FakeClient()).redo(999)) is None


class _FakeClient:
    """Captures the messages DMBrain forwards, returns a canned answer; no real Ollama call."""
    last_stats = None  # LLMClient surface (ADR 061)

    def __init__(self) -> None:
        self.last_user_content: str | None = None

    async def chat(self, system, messages, options=None) -> str:
        self.last_user_content = messages[-1]["content"]
        return "Eine knappe Antwort."

    async def aclose(self) -> None:
        pass


def test_buffer_cap_keeps_only_recent_lines() -> None:
    client = _FakeClient()
    brain = DMBrain(client, max_buffer_lines=3)
    ch = 123
    for i in range(5):
        brain.add_player_line(ch, f"P{i}", f"Zeile {i}")

    asyncio.run(brain.respond(ch))

    sent = client.last_user_content
    # only the last 3 of 5 lines reach the model
    assert "Zeile 2" in sent and "Zeile 3" in sent and "Zeile 4" in sent
    assert "Zeile 0" not in sent and "Zeile 1" not in sent


def test_buffer_unbounded_when_cap_zero() -> None:
    client = _FakeClient()
    brain = DMBrain(client, max_buffer_lines=0)  # 0 = keep everything
    ch = 7
    for i in range(5):
        brain.add_player_line(ch, f"P{i}", f"Zeile {i}")

    asyncio.run(brain.respond(ch))

    sent = client.last_user_content
    assert all(f"Zeile {i}" in sent for i in range(5))


def test_a_line_without_a_letter_or_digit_is_not_a_player_line() -> None:
    # live run 2026-11-27: background noise transcribed as "..." reached the DM (and the dice
    # classifier) as a player line. A line with no letter or digit is dropped like an empty one.
    brain = DMBrain(_FakeClient())
    for noise in ("...", "…", "?!", " - "):
        brain.add_player_line(5, "Rektalus", noise)
    assert brain._prepare_turn(5, None) is None  # nothing left to respond to

    brain.add_player_line(5, "Rektalus", "...")
    brain.add_player_line(5, "Rektalus", "Ich öffne die Tür.")
    user_msg, _labels, _history = brain._prepare_turn(5, None)
    assert "Ich öffne die Tür." in user_msg and "..." not in user_msg
    assert brain._session(5).last_action == ("Rektalus", "Ich öffne die Tür.")


def test_sanitize_strips_meta_selfcorrection() -> None:
    # nemo breaks the fiction to "correct itself" out loud (admits to being a Sprachmodell) — only
    # the real narration after "Hier ist die korrekte Antwort:" must survive.
    raw = (
        "Du öffnest die Tür. Nein, warte kurz. Das ist ein Meta-Kommentar von mir als "
        "Sprachmodell. Hier ist die korrekte Antwort: Die Tür knarrt rostig auf."
    )
    assert _sanitize(raw) == "Die Tür knarrt rostig auf."


class _CapClient:
    """Returns a puppeted multi-party script and captures the options DMBrain passes."""
    last_stats = None  # LLMClient surface (ADR 061)

    def __init__(self) -> None:
        self.options: dict | None = None

    async def chat(self, system, messages, options=None) -> str:
        self.options = options
        return "Du schlägst zu. Seskin: Ich helfe dir! Pr0degie: Ich auch!"

    async def aclose(self) -> None:
        pass


def test_known_speakers_truncate_puppeted_party_script() -> None:
    client = _CapClient()
    brain = DMBrain(client)
    ch = 42
    brain.set_known_speakers(ch, ["Seskin", "Vask", "Pr0degie"])
    brain.add_player_line(ch, "Timo", "Ich greife an.")

    answer = asyncio.run(brain.respond(ch))

    # the appended "Seskin: …/Pr0degie: …" puppet script is cut even though neither spoke this turn
    assert answer == "Du schlägst zu."
    # and the table's names also became Ollama stop sequences
    assert "\nSeskin:" in client.options["stop"] and "\nPr0degie:" in client.options["stop"]


def test_the_turn_remembers_one_action_per_speaker_not_just_the_last() -> None:
    """D111: the roll router walks every speaker's declaration, not only the last buffered line.

    Before this, a turn in which Timo declared a persuade and Sezgin then said something else
    could only ever produce a test for Sezgin's character — Timo's declaration was dropped with
    no log line, and the table saw a die roll for the wrong action.
    """
    client = _FakeClient()
    brain = DMBrain(client)
    ch = 77
    brain.add_player_line(ch, "Timo", "Ich wende mich an Kaad")
    brain.add_player_line(ch, "Timo", "und versuche ihn zu überreden.")
    brain.add_player_line(ch, "Sezgin", "Ich schaue mich in der Sakristei um.")
    asyncio.run(brain.respond(ch))

    assert brain.last_actions(ch) == [
        ("Timo", "Ich wende mich an Kaad und versuche ihn zu überreden."),
        ("Sezgin", "Ich schaue mich in der Sakristei um."),
    ]
    # the single-action accessor still answers "was there a player action at all?"
    assert brain.last_action(ch) == ("Sezgin", "Ich schaue mich in der Sakristei um.")


def test_a_results_only_turn_leaves_no_actions_for_the_router() -> None:
    """A post-roll narration must not make the router re-fire on a stale declaration."""
    client = _FakeClient()
    brain = DMBrain(client)
    ch = 78
    brain.add_player_line(ch, "Timo", "Ich überrede ihn.")
    asyncio.run(brain.respond(ch))
    assert brain.last_actions(ch) != []
    # the dice result comes back and the DM narrates it — no player line in this turn
    brain.add_test_result(ch, "Gellicus Schulz auf Überreden: 16 — Erfolg, 4 EG.")
    asyncio.run(brain.respond(ch))
    assert brain.last_actions(ch) == []
    assert brain.last_action(ch) is None


def test_reset_leaves_a_clean_session() -> None:
    """Audit T-10: every field is back at its default, except the turn counter — a turn still in
    flight across a ``!leave`` must stay older than the next session's turns."""
    brain = DMBrain(_FakeClient())
    brain.set_known_speakers(1, ["Seskin"])
    brain.add_player_line(1, "Seskin", "Ich öffne die Tür.")
    asyncio.run(brain.respond(1))
    brain._session(1).tests_narrator = "claude"
    brain.reset(1)
    left, fresh = asdict(brain._session(1)), asdict(ChannelSession())
    assert left.pop("turn_seq") == 1 and fresh.pop("turn_seq") == 0
    assert left == fresh
