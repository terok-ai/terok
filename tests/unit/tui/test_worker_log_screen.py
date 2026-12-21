# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for [`WorkerLogScreen`][terok.tui.worker_log_screen.WorkerLogScreen].

``WorkerLogScreen`` is a pure *view* over a
[`ConsoleLogEntry`][terok.tui.console_log.ConsoleLogEntry] — it owns no
subprocess.  These tests hand-construct entries and drive their
``append`` / ``finish`` directly (standing in for the registry pump),
so the screen's replay / live-tail / button behaviour is exercised
without spawning processes.  The pump itself is covered in
``test_console_log.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from textual.app import App
from textual.widgets import Button, RichLog

from terok.tui.console_log import ConsoleLogEntry
from terok.tui.task_actions import TaskActionsMixin
from terok.tui.worker_actions import RECREATE_REQUIRED_EXIT
from terok.tui.worker_log_screen import RestartLogScreen, WorkerLogScreen

_SENTINEL_PENDING = object()


def _entry(*, lines: list[str] | None = None, finished: int | None = None) -> ConsoleLogEntry:
    """Build an entry, optionally pre-seeded with *lines* and a *finished* exit code."""
    entry = ConsoleLogEntry(id=1, title="Building images for proj", argv=["x"], command="terok x")
    for line in lines or []:
        entry.append(line)
    if finished is not None:
        entry.finish(finished)
    return entry


class _ViewerHost(App):
    """Minimal app that pushes a [`WorkerLogScreen`][terok.tui.worker_log_screen.WorkerLogScreen] over an entry."""

    def __init__(self, entry: ConsoleLogEntry) -> None:
        """Stash the entry to view and a pending-result sentinel."""
        super().__init__()
        self._entry = entry
        self.result: object = _SENTINEL_PENDING

    def on_mount(self) -> None:
        """Push the viewer and capture its dismissal."""
        self.push_screen(WorkerLogScreen(self._entry), self._capture)

    def _capture(self, result: object) -> None:
        self.result = result


def _rendered(screen: WorkerLogScreen) -> str:
    """Join the screen's RichLog visible text for substring assertions.

    Uses ``Strip.text`` (the concatenated visible characters across the
    line's segments) rather than ``str(strip)`` (which returns a
    debug repr) so substring checks survive ANSI-induced segmentation
    — ``hello world`` written from ``\\x1b[31mhello\\x1b[0m world``
    is two segments, and the repr would split the words across them.
    """
    log = screen.query_one("#worker-log-output", RichLog)
    return "\n".join(strip.text for strip in log.lines)


# ── Finished entries ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_finished_ok_entry_replays_lines_and_shows_done() -> None:
    """A viewer over a clean finished entry replays its output and shows a green Done."""
    entry = _entry(lines=["compiled step 1", "compiled step 2"], finished=0)
    app = _ViewerHost(entry)
    async with app.run_test() as pilot:
        screen = pilot.app.screen
        assert isinstance(screen, WorkerLogScreen)
        rendered = _rendered(screen)
        assert "compiled step 1" in rendered and "compiled step 2" in rendered
        button = screen.query_one("#worker-log-close", Button)
        assert str(button.label) == "Done" and button.variant == "success"
        await pilot.click("#worker-log-close")
        await pilot.pause()
    assert app.result is None, "the viewer dismisses with None — the entry holds the outcome"


@pytest.mark.asyncio
async def test_finished_failed_entry_shows_close_warning() -> None:
    """A viewer over a failed finished entry shows a warning-styled Close."""
    entry = _entry(lines=["boom"], finished=3)
    app = _ViewerHost(entry)
    async with app.run_test() as pilot:
        screen = pilot.app.screen
        assert isinstance(screen, WorkerLogScreen)
        button = screen.query_one("#worker-log-close", Button)
        assert str(button.label) == "Close" and button.variant == "warning"


# ── Restart refusal ───────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["escape", "enter", "R"])
async def test_restart_requires_explicit_recreation(key: str) -> None:
    """Only R after a specific refusal can authorize a replacement."""
    entry = _entry()
    replacements = []
    screen = RestartLogScreen(entry, lambda: replacements.append(entry.id))
    async with App().run_test() as pilot:
        await pilot.app.push_screen(screen)
        await pilot.press("R")
        assert not replacements
        entry.finish(RECREATE_REQUIRED_EXIT)
        assert "Press R" in _rendered(screen)
        assert str(screen.query_one("#worker-log-close", Button).label) == "Cancel"
        await pilot.press(key)
        await pilot.pause()
        assert pilot.app.screen is not screen
        assert replacements == ([entry.id] if key == "R" else [])


@pytest.mark.asyncio
async def test_restart_does_not_offer_replacement_for_other_errors() -> None:
    """Inspection and policy failures must not be bypassed with R."""
    screen = RestartLogScreen(_entry(finished=1), lambda: pytest.fail("unexpected recreation"))
    async with App().run_test() as pilot:
        await pilot.app.push_screen(screen)
        await pilot.press("R")
        assert pilot.app.screen is screen
        assert "Press R" not in _rendered(screen)


@pytest.mark.asyncio
async def test_restart_remedy_targets_the_original_task() -> None:
    """A selection refresh while the worker runs must not redirect the remedy."""
    app = TaskActionsMixin()
    app.current_project_name = "project"
    app.current_task = SimpleNamespace(task_id="first")
    entry = _entry()
    app.dispatch_console_action = Mock(return_value=entry)
    app._run_console_action = Mock()
    app.refresh_tasks = Mock(return_value=None)
    app.run_worker = Mock()
    async with App().run_test() as pilot:
        app.push_screen = pilot.app.push_screen
        await app._action_restart_task()
        await pilot.pause()
        app.current_task = SimpleNamespace(task_id="other")
        entry.finish(RECREATE_REQUIRED_EXIT)
        app.dispatch_console_action.call_args.kwargs["on_complete"](entry)
        app.refresh_tasks.assert_called_once()
        app._run_console_action.assert_not_called()
        await pilot.press("R")
        app._run_console_action.assert_called_once_with(
            "terok.tui.worker_actions:task_recreate",
            "project",
            "first",
            title="Recreating task first",
            refresh="tasks",
        )


# ── Running entries ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_running_entry_shows_hide_and_live_tails() -> None:
    """A viewer over a running entry shows Hide and tails lines appended after mount."""
    entry = _entry(lines=["initial line"])
    app = _ViewerHost(entry)
    async with app.run_test() as pilot:
        screen = pilot.app.screen
        assert isinstance(screen, WorkerLogScreen)
        button = screen.query_one("#worker-log-close", Button)
        assert str(button.label) == "Hide"
        assert "initial line" in _rendered(screen)

        # Stand in for the registry pump appending more output live.
        entry.append("streamed after mount")
        await pilot.pause()
        assert "streamed after mount" in _rendered(screen)


@pytest.mark.asyncio
async def test_entry_finishing_while_open_relabels_button() -> None:
    """When the entry finishes while the viewer is open, Hide becomes Done."""
    entry = _entry()
    app = _ViewerHost(entry)
    async with app.run_test() as pilot:
        screen = pilot.app.screen
        assert isinstance(screen, WorkerLogScreen)
        assert str(screen.query_one("#worker-log-close", Button).label) == "Hide"

        entry.finish(0)
        await pilot.pause()
        button = screen.query_one("#worker-log-close", Button)
        assert str(button.label) == "Done" and button.variant == "success"


@pytest.mark.asyncio
async def test_hiding_a_running_entry_dismisses_without_killing_it() -> None:
    """Hide dismisses the viewer but leaves the entry running — backgrounding it."""
    entry = _entry(lines=["in progress"])
    app = _ViewerHost(entry)
    async with app.run_test() as pilot:
        assert isinstance(pilot.app.screen, WorkerLogScreen)
        await pilot.click("#worker-log-close")
        await pilot.pause()
        assert not isinstance(pilot.app.screen, WorkerLogScreen), "viewer dismissed"
    assert entry.running, "hiding the viewer must not finish the entry"


@pytest.mark.asyncio
async def test_escape_dismisses_running_viewer() -> None:
    """Escape mirrors Hide — safe at any time since dismissing never kills the action."""
    entry = _entry(lines=["working"])
    app = _ViewerHost(entry)
    async with app.run_test() as pilot:
        assert isinstance(pilot.app.screen, WorkerLogScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(pilot.app.screen, WorkerLogScreen)
    assert entry.running, "escape backgrounds the entry, it keeps running"


# ── ANSI rendering + initial focus ────────────────────────────────────


@pytest.mark.asyncio
async def test_ansi_escapes_render_as_styled_text_not_raw_sequences() -> None:
    """Lines carrying ANSI colour escapes (``terok setup``, git, podman build…)
    render as styled Rich [`Text`][rich.text.Text], not as printed escape
    sequences.  The substring assertion checks the visible text comes through
    *without* the ``\\x1b[…m`` framing — the styling itself is in the line's
    spans, but we don't pin those here (Textual's RichLog handles the
    pixel-level rendering)."""
    # ``\x1b[31mhello\x1b[0m world`` → "hello world" visible, "31m" gone.
    entry = _entry(lines=["\x1b[31mhello\x1b[0m world"], finished=0)
    app = _ViewerHost(entry)
    async with app.run_test() as pilot:
        screen = pilot.app.screen
        assert isinstance(screen, WorkerLogScreen)
        rendered = _rendered(screen)
        assert "hello world" in rendered
        # Raw escape sequence and ANSI prefix must NOT bleed through.
        assert "\x1b" not in rendered
        assert "[31m" not in rendered


@pytest.mark.asyncio
async def test_dismiss_button_is_focused_on_mount() -> None:
    """The viewer is read-only — there's no other useful focus target —
    so the dismiss button gets focus on mount so Enter dismisses
    immediately, no Tab dance required."""
    entry = _entry(lines=["any"], finished=0)
    app = _ViewerHost(entry)
    async with app.run_test() as pilot:
        screen = pilot.app.screen
        assert isinstance(screen, WorkerLogScreen)
        button = screen.query_one("#worker-log-close", Button)
        assert screen.focused is button
        # And: pressing Enter on that focus dismisses the screen.
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(pilot.app.screen, WorkerLogScreen)


@pytest.mark.asyncio
async def test_question_button_tracks_requests_without_stealing_focus() -> None:
    """A prompt arriving with a log open remains reachable without closing the viewer."""
    entry = _entry()
    opened: list[bool] = []
    app = _ViewerHost(entry)
    async with app.run_test() as pilot:
        button = app.screen.query_one("#worker-log-input", Button)
        assert not button.display
        focused = app.focused
        entry.add_input("key", lambda: opened.append(True))
        await pilot.pause()
        assert button.display
        assert app.focused is focused
        await pilot.click("#worker-log-input")
        assert opened == [True]
        entry.remove_input("key")
        await pilot.pause()
        assert not button.display
