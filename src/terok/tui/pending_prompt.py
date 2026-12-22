# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Requests that wait on a background action until the operator answers them.

A background action can need the operator: an SSH passphrase
([`AskpassService`][terok.tui.askpass_service.AskpassService]) or a launch
question ([`answer_questions`][terok.tui.questions.answer_questions]).
Either waits on its console action as a pending input: the action shows
*needs input*, and **Answer prompt** opens the dialog.  A request never
takes focus by itself.

[`PendingPrompts`][terok.tui.pending_prompt.PendingPrompts] runs the wait,
one dialog at a time.
[`PendingPromptModal`][terok.tui.pending_prompt.PendingPromptModal] is the
dialog frame both kinds of request share.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import uuid
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, ClassVar

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static

if TYPE_CHECKING:
    from textual.app import App

    from .console_log import ConsoleLogEntry


class PromptDisposition(enum.Enum):
    """A deferred prompt remains pending without answering or cancelling its request."""

    LATER = "later"


class PendingPromptModal[T](ModalScreen[T | None | PromptDisposition]):
    """The frame of a dialog that answers a waiting request.

    A subclass supplies the answer widgets and maps its buttons to an
    answer; ``None`` declines.  **Later** and Escape leave a request
    that waits on an action pending.  A request that goes away closes
    its dialog, without popping a screen opened over it.
    """

    BINDINGS = [
        Binding("escape", "cancel", "Close"),
    ]

    # DEFAULT_CSS, not CSS: a subclass screen keeps only the former.
    DEFAULT_CSS = """
    PendingPromptModal {
        align: center middle;
    }

    #prompt-dialog {
        width: 70;
        max-width: 100%;
        height: auto;
        border: heavy $primary;
        border-title-align: right;
        background: $surface;
        padding: 1 2;
    }

    #prompt-text {
        margin-bottom: 1;
        color: $text-muted;
    }

    #prompt-buttons {
        height: 3;
        align-horizontal: right;
        margin-top: 1;
    }

    #prompt-buttons Button {
        margin-left: 1;
    }
    """

    HEADING: ClassVar[str]
    """The dialog's border title, naming the kind of request."""

    def __init__(self, prompt: str, *, allow_defer: bool = False) -> None:
        """Show *prompt*; *allow_defer* offers **Later**."""
        super().__init__()
        self._prompt = prompt
        self._allow_defer = allow_defer
        self._expired = False

    def compose(self) -> ComposeResult:
        """Lay out the prompt, the subclass's answer widgets, and the buttons."""
        dialog = Vertical(id="prompt-dialog")
        dialog.border_title = self.HEADING
        with dialog:
            # markup=False: an OpenSSH prompt carries a key path, and Rich
            # would read any "[...]" in it as markup.  Prompts show verbatim.
            yield Static(self._prompt, id="prompt-text", markup=False)
            yield from self.compose_answer()
            with Horizontal(id="prompt-buttons"):
                if self._allow_defer:
                    yield Button("Later", id="prompt-later", variant="default")
                yield from self.compose_buttons()

    def compose_answer(self) -> ComposeResult:
        """Yield the widgets between the prompt and the buttons; none by default."""
        yield from ()

    def compose_buttons(self) -> ComposeResult:
        """Yield the answer buttons, rightmost last."""
        raise NotImplementedError

    def answer(self, button_id: str | None) -> T | None:
        """Return the answer the pressed button gives; ``None`` declines."""
        raise NotImplementedError

    def action_cancel(self) -> None:
        """Hide a reachable pending prompt; otherwise decline the request."""
        self.dismiss(PromptDisposition.LATER if self._allow_defer else None)

    def expire(self) -> None:
        """Close a request that went away without popping an unrelated screen."""
        self._expired = True
        if self.is_mounted and self.app.screen is self:
            self.dismiss(None)

    def on_screen_resume(self) -> None:
        """Discard an expired prompt when an overlaid screen closes, once it is on top."""
        if self._expired and self.app.screen is self:
            self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Postpone the request, or answer it as the pressed button says."""
        if event.button.id == "prompt-later":
            self.dismiss(PromptDisposition.LATER)
        else:
            self.dismiss(self.answer(event.button.id))


class PendingPrompts:
    """Wait for the operator's answers; one dialog at a time, opened only on request.

    A request attributed to a running console action waits there as a
    pending input that **Answer prompt** opens.  A request without one
    opens its dialog at once, because there is nowhere to reopen it later.
    """

    def __init__(self, app: App) -> None:
        """Serve requests through *app*'s notifications and screens."""
        self._app = app
        self._dialog_lock = asyncio.Lock()

    @contextlib.contextmanager
    def waiting(
        self,
        entry: ConsoleLogEntry | None,
        open_prompt: Callable[[], None],
        *,
        subject: str,
        destination: str = "Console output",
    ) -> Iterator[None]:
        """Mark *entry* waiting for input while the block runs.

        **Answer prompt** calls *open_prompt*.  The notification names
        *entry*, else *subject*, and points to *destination*.
        """
        key = uuid.uuid4().hex
        if entry is not None:
            entry.add_input(key, open_prompt)
        title = entry.title if entry is not None else subject
        self._app.notify(
            f"{title} needs input — open {destination}.", severity="warning", timeout=10
        )
        try:
            yield
        finally:
            if entry is not None:
                entry.remove_input(key)

    async def ask[T](
        self,
        entry: ConsoleLogEntry | None,
        dialog: type[PendingPromptModal[T]],
        prompt: str,
        asker_gone: asyncio.Future[Any],
        *,
        subject: str,
    ) -> T | None:
        """Return the operator's answer to *prompt*; ``None`` once declined or the asker is gone.

        *dialog* is the kind of dialog that asks.  A finished *entry*
        counts as none.
        """
        if entry is not None and not entry.running:
            entry = None
        answer: asyncio.Future[T | None] = asyncio.get_running_loop().create_future()
        shown: asyncio.Task[None] | None = None

        def open_dialog() -> None:
            """Open the dialog unless it is already open or answered."""
            nonlocal shown
            if not answer.done() and (shown is None or shown.done()):
                shown = asyncio.create_task(
                    self._show(dialog(prompt, allow_defer=entry is not None), answer)
                )

        try:
            with self.waiting(entry, open_dialog, subject=subject):
                if entry is None:
                    open_dialog()
                await asyncio.wait((answer, asker_gone), return_when=asyncio.FIRST_COMPLETED)
            return None if asker_gone.done() else answer.result()
        finally:
            answer.cancel()
            if shown is not None:
                shown.cancel()
                await asyncio.gather(shown, return_exceptions=True)

    async def _show[T](
        self, dialog: PendingPromptModal[T], answer: asyncio.Future[T | None]
    ) -> None:
        """Show *dialog* once no other is open; **Later** leaves *answer* pending."""
        async with self._dialog_lock:
            result: asyncio.Future[T | None | PromptDisposition] = (
                asyncio.get_running_loop().create_future()
            )

            def on_dismissed(value: T | None | PromptDisposition) -> None:
                """Deliver the dialog outcome unless its request went away."""
                if not result.done():
                    result.set_result(value)

            self._app.push_screen(dialog, on_dismissed)
            try:
                value = await result
                if value is not PromptDisposition.LATER and not answer.done():
                    answer.set_result(value)
            finally:
                dialog.expire()
