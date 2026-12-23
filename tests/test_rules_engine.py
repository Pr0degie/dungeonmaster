"""Rules engine — deterministic dice + roll-under resolution (golden rule #2, ADR 005).

The engine takes an explicit RNG, so these assert exact outcomes: dice parsing, success/failure
boundaries, success-level (tens-difference), criticals/fumbles on doubles, and the auto-success/
auto-fail bands. No Discord, no LLM.
"""

from __future__ import annotations

import random

import pytest

from dmbot.rules import engine
from dmbot.rules.profile import SystemProfile

# A minimal IM-shaped profile so the engine tests don't depend on the data file.
_IM = SystemProfile.from_dict(
    {
        "name": "test",
        "dice": "1d100",
        "resolution": "roll_under",
        "degrees": "tens_difference",
        "crit": "doubles",
        "auto_success_max": 5,
        "auto_fail_min": 96,
    }
)


class _Seq:
    """An RNG stub that returns queued ``randint`` values, so a roll is fully determined."""

    def __init__(self, *values: int) -> None:
        self._values = list(values)

    def randint(self, a: int, b: int) -> int:
        return self._values.pop(0)


# -- dice parsing ---------------------------------------------------------------------------

def test_roll_parses_count_sides_and_modifier() -> None:
    r = engine.roll("2d10+3", random.Random(0))
    assert len(r.dice) == 2 and all(1 <= d <= 10 for d in r.dice)
    assert r.modifier == 3 and r.total == sum(r.dice) + 3


def test_roll_defaults_count_to_one_and_handles_d5() -> None:
    assert all(1 <= engine.roll("d100", random.Random(i)).total <= 100 for i in range(5))
    assert all(1 <= engine.roll("1d5", random.Random(i)).total <= 5 for i in range(20))


def test_roll_is_deterministic_for_a_seed() -> None:
    assert engine.roll("1d100", random.Random(42)).total == engine.roll("1d100", random.Random(42)).total


def test_roll_constant_and_bad_notation() -> None:
    assert engine.roll("5").total == 5
    with pytest.raises(engine.DiceError):
        engine.roll("nonsense")


# -- roll-under resolution ------------------------------------------------------------------

def test_success_with_positive_sl() -> None:
    r = engine.resolve_test(_IM, 45, _Seq(23))  # 23 <= 45 → success; SL = 4 − 2 = 2
    assert r.success and r.degrees == 2 and not r.critical and not r.fumble and not r.auto


def test_failure_with_zero_sl() -> None:
    r = engine.resolve_test(_IM, 45, _Seq(47))  # 47 > 45 → fail; SL = 4 − 4 = 0
    assert not r.success and r.degrees == 0 and not r.fumble


def test_double_on_success_is_a_critical() -> None:
    r = engine.resolve_test(_IM, 45, _Seq(11))  # success + double → critical; SL = 4 − 1 = 3
    assert r.success and r.critical and not r.fumble and r.degrees == 3


def test_double_on_failure_is_a_fumble() -> None:
    r = engine.resolve_test(_IM, 20, _Seq(33))  # 33 > 20 fail + double → fumble; SL = 2 − 3 = −1
    assert not r.success and r.fumble and not r.critical and r.degrees == -1


def test_auto_success_band_is_marginal() -> None:
    r = engine.resolve_test(_IM, 1, _Seq(3))  # 3 > 1 would fail, but 3 ≤ 5 → forced Marginal success
    assert r.success and r.auto and r.degrees == 0 and not r.critical


def test_auto_fail_band_is_marginal() -> None:
    r = engine.resolve_test(_IM, 99, _Seq(98))  # 98 ≤ 99 would pass, but 98 ≥ 96 → forced Marginal fail
    assert not r.success and r.auto and r.degrees == 0 and not r.fumble


def test_hundred_renders_as_00_and_is_marginal_auto_fail() -> None:
    # 100 ("00") is always in the auto-fail band, so it's a Marginal Failure — no fumble (IM p.188).
    r = engine.resolve_test(_IM, 50, _Seq(100))
    assert not r.success and r.auto and not r.fumble and r.degrees == 0
    assert "00" in engine.describe_result_de(r, skill="Wahrnehmung", character="Tobi")


def test_unknown_resolution_raises() -> None:
    pool = SystemProfile.from_dict({"name": "x", "dice": "5d6", "resolution": "pool"})
    with pytest.raises(NotImplementedError):
        engine.resolve_test(pool, 10, _Seq(3))


# --- Crit/fumble scope (2026-10-25 run: "Patzer" on a stealth test) --------------------------------
# IM only reads doubles as Critical/Fumble on a combat attack (p.213). A profile can say so with
# ``crit_scope: "attack"``; the engine still rolls the same face, it just stops calling a failed
# stealth 66 a fumble — the DM narrated that label as a catastrophe the rules never grant.

_IM_ATTACK_CRITS = SystemProfile.from_dict(
    {
        "name": "test",
        "dice": "1d100",
        "resolution": "roll_under",
        "degrees": "tens_difference",
        "crit": "doubles",
        "crit_scope": "attack",
        "auto_success_max": 5,
        "auto_fail_min": 96,
        "combat": {"attack_skills": ["Nahkampf", "Fernkampf"]},
    }
)


def test_crit_scope_defaults_to_every_test() -> None:
    assert _IM.crit_applies("Heimlichkeit") and _IM.crit_applies(None)


def test_crit_scope_attack_only_counts_attack_skills() -> None:
    assert _IM_ATTACK_CRITS.crit_applies("Nahkampf")
    assert _IM_ATTACK_CRITS.crit_applies("fernkampf")
    assert not _IM_ATTACK_CRITS.crit_applies("Heimlichkeit")
    assert not _IM_ATTACK_CRITS.crit_applies(None)


def test_scoped_doubles_drop_the_fumble_outside_combat() -> None:
    raw = engine.resolve_test(_IM_ATTACK_CRITS, 38, _Seq(66))
    assert raw.fumble  # the raw roll still sees the double
    r = engine.scope_doubles(_IM_ATTACK_CRITS, raw, "Heimlichkeit")
    assert not r.success and not r.fumble and not r.critical and r.degrees == -3 and r.roll == 66
    line = engine.describe_result_de(r, skill="Heimlichkeit", character="Fridolin")
    assert "Patzer" not in line and "Fehlschlag, 3 EG" in line


def test_scoped_doubles_drop_the_critical_outside_combat() -> None:
    r = engine.scope_doubles(_IM_ATTACK_CRITS, engine.resolve_test(_IM_ATTACK_CRITS, 45, _Seq(22)), "Wahrnehmung")
    assert r.success and not r.critical and r.degrees == 2


def test_scoped_doubles_keep_the_fumble_on_an_attack() -> None:
    r = engine.scope_doubles(_IM_ATTACK_CRITS, engine.resolve_test(_IM_ATTACK_CRITS, 20, _Seq(33)), "Nahkampf")
    assert r.fumble


def test_scoped_doubles_is_a_no_op_for_an_unscoped_profile() -> None:
    raw = engine.resolve_test(_IM, 20, _Seq(33))
    assert engine.scope_doubles(_IM, raw, "Heimlichkeit") is raw


def test_roll_refuses_more_dice_or_sides_than_the_limit() -> None:
    """`!roll` takes its notation from a Discord message and rolls on the event loop: an
    unbounded count would stall the bot (audit 2026-12-23). The limit is its own error, so the
    command can say what is wrong; it stays a DiceError for every other caller."""
    rng = random.Random(1)
    assert len(engine.roll(f"{engine.MAX_DICE}d6", rng).dice) == engine.MAX_DICE
    assert engine.roll(f"1d{engine.MAX_SIDES}", rng).total >= 1
    for notation in (f"{engine.MAX_DICE + 1}d6", "999999999999d6", f"1d{engine.MAX_SIDES + 1}"):
        with pytest.raises(engine.DiceLimitError):
            engine.roll(notation, rng)
    assert issubclass(engine.DiceLimitError, engine.DiceError)
