# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Modal that views a [`ConsoleLogEntry`][terok.tui.console_log.ConsoleLogEntry]'s output.

Retires the ``app.suspend()`` + "run it in the underlying terminal"
pattern for long-running shell-outs (podman build, git clone --mirror,
terok setup, …) so they work identically over ``terok-web`` /
textual-serve where there is no terminal to suspend *to* (issue #473).

``WorkerLogScreen`` no longer owns the subprocess — the
[`ConsoleLogRegistry`][terok.tui.console_log.ConsoleLogRegistry] pump
does.  This screen is a pure *view*: it replays the entry's captured
lines, tails new ones live, and offers a dismissal button —

* **Hide** while the action is still running: dismisses the modal but
  the action keeps going in the background (the pump worker is
  app-scoped), fires its completion toast, and stays re-openable from
  the ``Console output`` palette command.
* **Done** / **Close** once it has finished.

An **Answer prompt** button appears while the action needs input. Opening
the log never opens a pending prompt automatically.  A
[`Remedy`][terok.tui.console_log.Remedy] the action offers for its exit
code appears as a button too, taken with its Shift key; Enter and Escape
stay on the non-destructive Close.  Both come from the entry, so the log
offers them however it was opened.

Escape mirrors the button.  Because dismissing never kills the action,
Escape is safe at any time — unlike the old owns-the-process screen,
which had to refuse mid-run dismissal.

An action that everything else waits for, such as ``terok setup``, opens
its log with ``hideable=False``: no Hide button and no Escape until the
action has finished.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from rich.text import Text
from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Label, RichLog

from .widgets.ansi_log import AnsiLog

if TYPE_CHECKING:
    from .console_log import ConsoleLogEntry


class WorkerLogScreen(ModalScreen[None]):
    """Modal view over a [`ConsoleLogEntry`][terok.tui.console_log.ConsoleLogEntry].

    Example::

        entry = app.dispatch_console_action(
            "terok.lib.api:build_images",
            project_name,
            title=f"Building images for {project_name}",
        )
        app.push_screen(WorkerLogScreen(entry))

    Pushed non-blocking — the caller does not await a result; the
    entry's completion toast (and any ``on_complete`` passed to
    ``dispatch_*``) is the signal that the action finished.  A caller
    that genuinely needs the outcome awaits ``entry.wait()`` instead.
    """

    BINDINGS = [
        Binding("escape", "dismiss", "Close"),
    ]

    CSS = """
    WorkerLogScreen {
        align: center middle;
    }

    #worker-log-dialog {
        width: 90%;
        height: 80%;
        border: heavy $primary;
        border-title-align: right;
        background: $surface;
        padding: 1 2;
    }

    #worker-log-command {
        color: $text-muted;
        margin-bottom: 1;
        height: auto;
    }

    #worker-log-output {
        height: 1fr;
        border: round $primary-darken-2;
        margin-bottom: 1;
    }

    #worker-log-buttons {
        height: 3;
        align-horizontal: right;
    }

    #worker-log-buttons Button {
        margin-left: 1;
    }
    """

    def __init__(self, entry: ConsoleLogEntry, *, hideable: bool = True) -> None:
        """Create the modal as a view over an existing *entry*.

        Args:
            entry: The [`ConsoleLogEntry`][terok.tui.console_log.ConsoleLogEntry]
                to display.  It may be still running or already
                finished — both are handled on mount.
            hideable: Whether the operator may leave the log while the
                action still runs.
        """
        super().__init__()
        self._entry = entry
        self._hideable = hideable
        self._unsubscribe: Callable[[], None] | None = None
        self._unsubscribe_state: Callable[[], None] | None = None

    def compose(self) -> ComposeResult:
        """Lay out the command line, log pane, and prompt / dismissal buttons."""
        dialog = Vertical(id="worker-log-dialog")
        dialog.border_title = self._entry.title
        with dialog:
            yield Label(f"$ {self._entry.command}", id="worker-log-command")
            yield AnsiLog(id="worker-log-output", markup=False, wrap=True)
            with Horizontal(id="worker-log-buttons"):
                yield Button("Answer prompt", id="worker-log-input", variant="primary")
                yield Button("", id="worker-log-remedy", variant="warning")
                yield Button("Hide", id="worker-log-close", variant="default")

    def on_mount(self) -> None:
        """Replay captured output, then live-tail if the entry is still running."""
        log = self.query_one("#worker-log-output", RichLog)
        for line in self._entry.lines:
            log.write(Text.from_ansi(line))
        if self._entry.running:
            self._unsubscribe = self._entry.subscribe(self._append_line, self._on_entry_finished)
        else:
            self._render_finished()
        self._offer_close()
        self._update_offers()
        self._unsubscribe_state = self._entry.subscribe_state(self._update_offers)

    def on_unmount(self) -> None:
        """Drop the live subscription so a hidden entry has no dangling viewer."""
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if self._unsubscribe_state is not None:
            self._unsubscribe_state()
            self._unsubscribe_state = None

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Refuse Escape for as long as the log has to stay in front."""
        return action != "dismiss" or self._may_close

    @property
    def _may_close(self) -> bool:
        """Whether the operator may leave this log now."""
        return self._hideable or not self._entry.running

    def _offer_close(self) -> None:
        """Show the dismiss button once it may be used, focused so that Enter presses it."""
        button = self.query_one("#worker-log-close", Button)
        button.display = self._may_close
        if button.display:
            button.focus()

    def _update_offers(self) -> None:
        """Expose pending questions and the offered remedy without taking focus."""
        self.query_one("#worker-log-input", Button).display = bool(self._entry.pending_inputs)
        remedy = self._entry.remedy
        button = self.query_one("#worker-log-remedy", Button)
        button.display = remedy is not None
        if remedy is not None:
            button.label = f"{remedy.label.capitalize()} ({remedy.key_display})"

    @on(Button.Pressed, "#worker-log-input")
    def _on_input(self) -> None:
        """Open the oldest unanswered question for this action."""
        self._entry.request_input()

    @on(Button.Pressed, "#worker-log-remedy")
    def _on_remedy(self) -> None:
        """Take the offered remedy from its button."""
        self._take_remedy()

    def on_key(self, event: events.Key) -> None:
        """Take the offered remedy from its Shift key."""
        remedy = self._entry.remedy
        if remedy is not None and event.key == remedy.key:
            event.stop()
            self._take_remedy()

    def _take_remedy(self) -> None:
        """Leave the log, then run the remedy — it usually opens a log of its own."""
        self.dismiss()
        self._entry.take_remedy()

    def _append_line(self, line: str) -> None:
        """Write one live-tailed *line* into the log pane.

        Lines come from subprocess stdout and routinely carry ANSI
        colour escapes (``terok setup``, image builds, ``git`` output).
        ``Text.from_ansi`` parses those into a styled
        [`Text`][rich.text.Text] so RichLog can render them with
        colour instead of printing the raw escape sequences.
        """
        self.query_one("#worker-log-output", RichLog).write(Text.from_ansi(line))

    def _on_entry_finished(self) -> None:
        """The entry finished while this view was open — reflect it in the button."""
        self._render_finished()
        if not self._hideable:
            self._offer_close()

    def _render_finished(self) -> None:
        """Relabel the button to the entry's terminal state and spell out any remedy."""
        button = self.query_one("#worker-log-close", Button)
        if self._entry.ok:
            button.label = "Done"
            button.variant = "success"
        elif (remedy := self._entry.remedy) is not None:
            button.label = "Cancel"
            button.variant = "default"
            self._append_line(f"Press {remedy.key_display} to {remedy.label}, or Esc to cancel.")
        else:
            button.label = "Close"
            button.variant = "warning"
        if self.is_active:
            self._entry.mark_seen()

    def on_screen_resume(self) -> None:
        """An outcome reached while another screen covered this one counts once shown."""
        self._entry.mark_seen()

    @on(Button.Pressed, "#worker-log-close")
    def _on_close(self) -> None:
        """Hide (if running) or Close (if finished) — both just dismiss the view.

        The entry's pump worker is app-scoped, so dismissing never kills
        a running action: it keeps going in the background.
        """
        self.dismiss()
