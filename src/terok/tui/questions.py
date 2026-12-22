# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Launch questions a background action puts to the operator.

Every background action gets a private connection to the TUI, named in
its environment by [`QUESTION_FD_ENV`][terok.lib.util.confirm.QUESTION_FD_ENV].
[`confirm_or_exit`][terok.lib.util.confirm.confirm_or_exit] asks there.
The question waits on the action like any pending input and is answered
Yes or No in a [`QuestionModal`][terok.tui.questions.QuestionModal].
Only the action that asks holds the connection, and only the operator
answers it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
from typing import TYPE_CHECKING

from textual.app import ComposeResult
from textual.widgets import Button

from ..lib.util.confirm import encode_answer, parse_question
from .pending_prompt import PendingPromptModal

if TYPE_CHECKING:
    from .console_log import ConsoleLogEntry
    from .pending_prompt import PendingPrompts

logger = logging.getLogger(__name__)


class QuestionModal(PendingPromptModal[bool]):
    """Answer a launch question Yes or No; No is focused, so Enter declines."""

    HEADING = "Question"

    def compose_buttons(self) -> ComposeResult:
        """No, then Yes."""
        yield Button("No", id="question-no", variant="default")
        yield Button("Yes", id="question-yes", variant="primary")

    def on_mount(self) -> None:
        """Focus No: proceeding takes a deliberate choice."""
        self.query_one("#question-no", Button).focus()

    def answer(self, button_id: str | None) -> bool | None:
        """Yes answers yes; No declines."""
        return True if button_id == "question-yes" else None


async def answer_questions(
    prompts: PendingPrompts, entry: ConsoleLogEntry, channel: socket.socket
) -> None:
    """Answer *entry*'s questions on *channel* until the action closes it.

    The action waits for each answer before it asks again, so anything
    it sends meanwhile, end of file included, means it is gone.
    """
    reader, writer = await asyncio.open_unix_connection(sock=channel)
    try:
        while line := await reader.readline():
            question = parse_question(line)
            gone = asyncio.create_task(reader.read(1))
            try:
                yes = await prompts.ask(entry, QuestionModal, question, gone, subject=entry.title)
                if gone.done():
                    return
            finally:
                gone.cancel()
                await asyncio.gather(gone, return_exceptions=True)
            writer.write(encode_answer(yes is True))
            await writer.drain()
    except ValueError as exc:
        logger.warning("%s: unreadable question: %s", entry.title, exc)
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        writer.close()
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            await writer.wait_closed()
