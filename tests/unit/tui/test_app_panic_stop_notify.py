# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""The panic key asks for a second press, which starts the full kill-switch without a dialog."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from textual.app import App, ComposeResult
from textual.screen import Screen

from terok.lib.api import execute_panic
from terok.tui.app import TerokTUI
from terok.tui.widgets import PanicButton


class _PanicApp(App[None]):
    """The main screen's button and key, and a record of the kill-switch."""

    BINDINGS = [("P", "panic", "PANIC")]
    action_panic = TerokTUI.action_panic
    fired = False

    def compose(self) -> ComposeResult:
        """Show the button."""
        yield PanicButton(id="panic-button")

    def on_panic_button_fired(self) -> None:
        """Take the place of the kill-switch."""
        self.fired = True


@pytest.mark.asyncio
@pytest.mark.parametrize("covered", [False, True])
async def test_the_first_press_asks_where_the_operator_sees_it(covered: bool) -> None:
    """The button asks for the second press, and a notification does where a screen covers it."""
    async with _PanicApp().run_test() as pilot:
        app = pilot.app
        if covered:
            await app.push_screen(Screen())
        await pilot.press("P")
        assert [note.message for note in app._notifications] == (
            ["Press P again to PANIC"] if covered else []
        )
        assert not app.fired

        await pilot.press("P")
        await pilot.pause()
        assert app.fired


@pytest.mark.asyncio
async def test_panic_worker_executes_the_whole_shutdown():
    """There is no separate stop phase to decline or accidentally skip."""
    stub = SimpleNamespace(run_worker=MagicMock())
    await TerokTUI._execute_panic(stub)
    assert stub.run_worker.call_args.args == (execute_panic,)
    assert stub.run_worker.call_args.kwargs["thread"] is True
