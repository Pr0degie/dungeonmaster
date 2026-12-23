"""One-shot buttons run their callback once, however fast they are clicked (audit 2026-12-23).

Setting ``button.disabled = True`` only reaches Discord with the message edit that follows. A
second click that is already on its way — two players tapping the same 🎲, a double tap on a
phone — arrives as its own interaction and ran the callback a second time: two rolls for one
test, damage booked twice, a clock ticked twice. Each view now claims the click before it awaits.
"""

from __future__ import annotations

import asyncio

from dmbot.discord_ui.clock import ClockView
from dmbot.discord_ui.dice import DiceTestView
from dmbot.discord_ui.flag import FlagView
from dmbot.discord_ui.scene import SceneChangeView
from dmbot.discord_ui.target import TargetSelectView
from dmbot.discord_ui.undo import SceneUndoView
from dmbot.discord_ui.zeit import ZeitView


class _Response:
    def __init__(self) -> None:
        self.edits = 0
        self.defers = 0

    async def edit_message(self, **kwargs) -> None:
        self.edits += 1
        await asyncio.sleep(0)  # the round trip to Discord: the second click runs meanwhile

    async def defer(self) -> None:
        self.defers += 1


class _Interaction:
    def __init__(self) -> None:
        self.response = _Response()


def _click_twice(make):
    """Build the view inside a running loop, fire two clicks at once, return (calls, a, b)."""
    calls: list[object] = []

    async def run():
        first, second = make(calls)
        a, b = _Interaction(), _Interaction()
        await asyncio.gather(first(a), second(b))
        return a, b

    a, b = asyncio.run(run())
    return calls, a, b


def _confirm(calls):
    async def on_confirm(interaction) -> None:
        calls.append(interaction)
    return on_confirm


def test_dice_button_rolls_once() -> None:
    def make(calls):
        view = DiceTestView("Probe", _confirm(calls))
        return view._on_click, view._on_click

    calls, a, b = _click_twice(make)
    assert len(calls) == 1
    assert (a.response.edits, b.response.edits, b.response.defers) == (1, 0, 1)


def test_confirm_views_apply_once() -> None:
    for build in (
        lambda cb: ClockView("uhr", "Uhr", cb),
        lambda cb: FlagView("opp-1", "Text", cb),
        lambda cb: ZeitView(30, cb),
        lambda cb: SceneChangeView("Titel", 1, cb),
    ):
        def make(calls, build=build):
            view = build(_confirm(calls))
            return view._on_confirm_click, view._on_confirm_click

        calls, _a, b = _click_twice(make)
        assert len(calls) == 1, build
        assert b.response.defers == 1


def test_cancel_racing_a_confirm_does_not_overwrite_it() -> None:
    def make(calls):
        view = ClockView("uhr", "Uhr", _confirm(calls))
        return view._on_confirm_click, view._on_cancel_click

    calls, _a, b = _click_twice(make)
    assert len(calls) == 1
    assert (b.response.edits, b.response.defers) == (0, 1)  # no "Kein Tick." after the tick


def test_target_picker_books_one_target() -> None:
    def make(calls):
        async def on_pick(interaction, name) -> None:
            calls.append(name)

        view = TargetSelectView(["Kultist", "Wache"], on_pick)
        view._select._values = ["Kultist"]  # what discord.py fills in from the interaction
        return view._on_select, view._on_select

    calls, _a, b = _click_twice(make)
    assert calls == ["Kultist"]
    assert b.response.defers == 1


def test_scene_undo_runs_once() -> None:
    def make(calls):
        view = SceneUndoView(_confirm(calls), timeout=60.0)
        return view._on_click, view._on_click

    calls, _a, b = _click_twice(make)
    assert len(calls) == 1
    assert b.response.defers == 1


def test_a_failed_lock_leaves_the_button_usable() -> None:
    """If the acknowledging edit never reaches Discord the button still looks active there, so
    the next click must work — the claim is given back."""
    calls: list[object] = []

    class _Failing(_Response):
        async def edit_message(self, **kwargs) -> None:
            raise RuntimeError("Unknown interaction")

    async def run() -> None:
        view = DiceTestView("Probe", _confirm(calls))
        broken = _Interaction()
        broken.response = _Failing()
        try:
            await view._on_click(broken)
        except RuntimeError:
            pass
        await view._on_click(_Interaction())

    asyncio.run(run())
    assert len(calls) == 1
