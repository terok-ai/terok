# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""A launch question is the asking action's alone, and No is the answer Enter gives."""

from __future__ import annotations

import asyncio
import socket
from collections.abc import AsyncIterator

import pytest
from textual.app import App
from textual.pilot import Pilot
from textual.screen import ModalScreen

from terok.lib.util.confirm import encode_question, parse_answer
from terok.tui.console_log import ConsoleLogEntry, ConsoleLogRegistry, LogStatus
from terok.tui.pending_prompt import PendingPrompts
from terok.tui.questions import QuestionModal, answer_questions


class _Host(App):
    """Host one running action and the prompts waiting on it."""

    def __init__(self) -> None:
        super().__init__()
        self.console_logs = ConsoleLogRegistry()
        self.pending_prompts = PendingPrompts(self)


type _Asking = tuple[_Host, Pilot, ConsoleLogEntry, socket.socket, asyncio.Task[None]]


@pytest.fixture
async def asking() -> AsyncIterator[_Asking]:
    """Serve an action's connection; the test holds the action's end."""
    app = _Host()
    entry = app.console_logs.create("Starting CLI container", [], "start")
    action, tui = socket.socketpair()
    action.setblocking(False)  # the loop's sock_recv must never block the app
    async with app.run_test() as pilot:
        served = asyncio.create_task(answer_questions(app.pending_prompts, entry, tui))
        try:
            yield app, pilot, entry, action, served
        finally:
            action.close()
            await asyncio.wait_for(served, timeout=5)


async def _answer_of(action: socket.socket) -> bool:
    """Read the TUI's reply as the action would."""
    loop = asyncio.get_running_loop()
    return parse_answer(await asyncio.wait_for(loop.sock_recv(action, 1024), timeout=5))


async def test_enter_declines(asking: _Asking) -> None:
    """No is focused, so a reflexive Enter never launches."""
    app, pilot, entry, action, _ = asking
    action.sendall(encode_question("Launch anyway?"))
    await pilot.pause()
    assert entry.status is LogStatus.WAITING
    entry.request_input()
    await pilot.pause()
    assert isinstance(app.screen, QuestionModal)
    assert app.focused is not None and app.focused.id == "question-no"
    await pilot.press("enter")
    assert await _answer_of(action) is False
    await pilot.pause()
    assert entry.status is LogStatus.RUNNING


async def test_later_keeps_the_question_waiting(asking: _Asking) -> None:
    """Escape hides the dialog; the action still waits for its answer."""
    app, pilot, entry, action, _ = asking
    action.sendall(encode_question("Launch anyway?"))
    await pilot.pause()
    entry.request_input()
    await pilot.pause()
    await pilot.press("escape")
    await pilot.pause()
    assert not isinstance(app.screen, QuestionModal)
    assert entry.pending_inputs == 1
    entry.request_input()
    await pilot.pause()
    await pilot.click("#question-yes")
    assert await _answer_of(action) is True


async def test_an_unreadable_question_ends_the_conversation(
    asking: _Asking, caplog: pytest.LogCaptureFixture
) -> None:
    """Nothing but a question is shown; the action then reads no answer, which is a no."""
    _, pilot, entry, action, served = asking
    action.sendall(b'{"yes": true}\n')
    await asyncio.wait_for(served, timeout=5)
    assert "unreadable question" in caplog.text
    assert entry.pending_inputs == 0
    assert await asyncio.get_running_loop().sock_recv(action, 1024) == b""


def test_only_yes_answers_yes() -> None:
    """No and any other way out decline."""
    assert QuestionModal("Q?").answer("question-yes") is True
    assert QuestionModal("Q?").answer("question-no") is None
    assert QuestionModal("Q?").answer(None) is None


async def test_a_late_resume_never_closes_another_screen() -> None:
    """An expired dialog closes itself only once it is on top again."""
    app = _Host()
    async with app.run_test() as pilot:
        background = app.screen
        dialog = QuestionModal("Launch anyway?")
        app.push_screen(dialog)
        overlay = ModalScreen()
        app.push_screen(overlay)
        await pilot.pause()
        dialog.expire()
        dialog.on_screen_resume()  # a resume queued before the overlay arrived
        await pilot.pause()
        assert app.screen is overlay
        overlay.dismiss()
        await pilot.pause()
        assert app.screen is background
