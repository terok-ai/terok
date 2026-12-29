# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for the TUI clearance screen and CLI/TUI integration."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest import mock

import pytest

from terok.cli.commands.clearance import dispatch, register
from tests.testfs import MOCK_BASE
from tests.unit.tui.tui_test_helpers import (
    _import_with_stubs,
    import_app,
    import_screens,
    make_key_event,
)


def _import_clearance():
    """Import clearance_screen module with Textual stubs."""
    return _import_with_stubs(None, "terok.tui.clearance_screen")[0]


# ---------------------------------------------------------------------------
# CallbackNotifier integration (on_notify bridge)
# ---------------------------------------------------------------------------


class TestNotifyBridge:
    """Tests for the ClearanceScreen._on_notify → post_message bridge."""

    def test_on_notify_posts_message(self) -> None:
        """_on_notify posts a NotificationPosted message to the screen."""
        mod = _import_clearance()
        screen = mod.ClearanceScreen()
        screen.post_message = mock.Mock()

        from terok_clearance import Notification

        n = Notification(nid=1, summary="S", body="B", actions=[], replaces_id=0, timeout_ms=-1)
        screen._on_notify(n)
        screen.post_message.assert_called_once()
        msg = screen.post_message.call_args[0][0]
        assert msg.nid == 1
        assert msg.summary == "S"
        assert msg.body == "B"

    def test_on_notify_with_actions(self) -> None:
        """_on_notify preserves action tuples."""
        mod = _import_clearance()
        screen = mod.ClearanceScreen()
        screen.post_message = mock.Mock()

        from terok_clearance import Notification

        n = Notification(
            nid=2,
            summary="Blocked",
            body="c1",
            actions=[("allow", "Allow")],
            replaces_id=0,
            timeout_ms=0,
            state="pending",
        )
        screen._on_notify(n)
        msg = screen.post_message.call_args[0][0]
        assert msg.actions == [("allow", "Allow")]
        assert msg.state == "pending"

    def test_on_notify_replaces_id(self) -> None:
        """_on_notify forwards replaces_id for verdict updates."""
        mod = _import_clearance()
        screen = mod.ClearanceScreen()
        screen.post_message = mock.Mock()

        from terok_clearance import Notification

        n = Notification(
            nid=1, summary="Allowed", body="", actions=[], replaces_id=1, timeout_ms=5000
        )
        screen._on_notify(n)
        msg = screen.post_message.call_args[0][0]
        assert msg.replaces_id == 1

    def test_callback_notifier_wired_to_on_notify(self) -> None:
        """CallbackNotifier's on_notify hook invokes _on_notify."""
        from terok_clearance import CallbackNotifier

        mod = _import_clearance()
        screen = mod.ClearanceScreen()
        screen.post_message = mock.Mock()
        notifier = CallbackNotifier(on_notify=screen._on_notify)
        asyncio.run(notifier.notify("Test", "Body"))
        screen.post_message.assert_called_once()


class TestLifecycleBridge:
    """Container lifecycle signals land on the event log, not the pending list."""

    def test_on_container_started_posts_lifecycle_message(self) -> None:
        mod = _import_clearance()
        screen = mod.ClearanceScreen()
        screen.post_message = mock.Mock()
        screen._on_container_started("abc123")
        screen.post_message.assert_called_once()
        msg = screen.post_message.call_args[0][0]
        assert msg.event == "started"
        assert msg.container == "abc123"
        assert msg.reason == ""

    def test_on_container_exited_posts_lifecycle_message(self) -> None:
        mod = _import_clearance()
        screen = mod.ClearanceScreen()
        screen.post_message = mock.Mock()
        screen._on_container_exited("abc123", "poststop")
        msg = screen.post_message.call_args[0][0]
        assert msg.event == "exited"
        assert msg.container == "abc123"
        assert msg.reason == "poststop"

    def test_callback_notifier_wires_lifecycle_hooks(self) -> None:
        """CallbackNotifier forwards both lifecycle hooks back into the screen."""
        from terok_clearance import CallbackNotifier

        mod = _import_clearance()
        screen = mod.ClearanceScreen()
        screen.post_message = mock.Mock()
        notifier = CallbackNotifier(
            on_container_started=screen._on_container_started,
            on_container_exited=screen._on_container_exited,
        )
        notifier.on_container_started("abc123")
        notifier.on_container_exited("abc123", "poststop")
        assert screen.post_message.call_count == 2


class TestMultiSocketWiring:
    """``ClearanceScreen.on_mount`` wires a ``MultiSocketSubscriber``.

    Per-container supervisors expose one varlink hub socket each under
    ``$XDG_RUNTIME_DIR/terok/clearance/<id>.sock``; the screen must
    multiplex across that set rather than open a single global socket
    (which no longer exists).
    """

    def test_on_mount_builds_multi_socket_subscriber(self) -> None:
        """``on_mount`` constructs ``MultiSocketSubscriber`` over the per-container glob."""
        mod = _import_clearance()
        screen = mod.ClearanceScreen()
        rich_log = mock.Mock()
        screen.query_one = mock.Mock(return_value=rich_log)

        with mock.patch("terok.lib.api.clearance.MultiSocketSubscriber") as mock_subscriber_cls:
            mock_subscriber = mock.Mock()
            mock_subscriber.start = mock.AsyncMock()
            mock_subscriber_cls.return_value = mock_subscriber
            asyncio.run(screen.on_mount())

        mock_subscriber_cls.assert_called_once()
        mock_subscriber.start.assert_awaited_once()


class TestRenderNotification:
    """``_render_notification`` is a one-liner that joins ``summary`` + subscriber body.

    The subscriber's body already does dossier-aware identity rendering —
    ``Task: project/task · name`` for orchestrator-managed containers,
    ``Container: <slug>`` otherwise — so the TUI must not recompose its
    own identity string.  An earlier iteration here built ``Container:
    {name} ({id})`` from the typed kwargs and silently diverged from the
    desktop popup.  These tests pin the no-divergence contract: whatever
    the subscriber wrote in ``body`` is what the operator sees.
    """

    def test_passes_subscriber_body_through_verbatim(self) -> None:
        """The dossier-aware body the subscriber composed lands in the log unchanged."""
        mod = _import_clearance()
        msg = mod.NotificationPosted(
            nid=1,
            summary="Blocked: seznam.cz:80",
            body="Task: terok/abc · diligent-octopus\nProtocol: TCP",
            actions=[("allow", "Allow"), ("deny", "Deny")],
            replaces_id=0,
            container_id="fa0905d97a1c",
            container_name="terok-cli-abc",
            project="terok",
            task_id="abc",
            task_name="diligent-octopus",
        )
        assert (
            mod._render_notification(msg)
            == "Blocked: seznam.cz:80  Task: terok/abc · diligent-octopus\nProtocol: TCP"
        )

    def test_bare_container_body_passes_through_too(self) -> None:
        """Standalone container path: the subscriber's bare-name body reaches the log as-is."""
        mod = _import_clearance()
        msg = mod.NotificationPosted(
            nid=1,
            summary="Blocked: 1.2.3.4:443",
            body="Container: fa0905d97a1c\nProtocol: TCP",
            actions=[("allow", "Allow")],
            replaces_id=0,
            container_id="fa0905d97a1c",
            container_name="",
        )
        assert (
            mod._render_notification(msg)
            == "Blocked: 1.2.3.4:443  Container: fa0905d97a1c\nProtocol: TCP"
        )


class TestOnNotificationPosted:
    """``on_notification_posted`` routes new blocks vs verdict updates vs info."""

    def _screen_with_mocked_queries(self, mod: Any) -> tuple[Any, mock.Mock, mock.Mock]:
        """Return a screen whose query_one returns (log, pending_list) mocks.

        Unknown selectors are a test error — a production-code typo must
        fail loudly rather than silently receive ``pending_list`` and
        appear to work.
        """
        screen = mod.ClearanceScreen()
        log = mock.Mock()
        pending_list = mock.Mock()
        pending_list.border_title = ""

        def _query_one(sel: str, *_args: Any, **_kwargs: Any) -> mock.Mock:
            if sel == "#event-log":
                return log
            if sel == "#pending-list":
                return pending_list
            raise AssertionError(f"unexpected selector: {sel!r}")

        screen.query_one = mock.Mock(side_effect=_query_one)
        return screen, log, pending_list

    def test_new_block_writes_to_log_and_pending_list(self) -> None:
        """A notification with actions queues onto the pending list and logs once."""
        mod = _import_clearance()
        screen, log, pending_list = self._screen_with_mocked_queries(mod)
        msg = mod.NotificationPosted(
            nid=42,
            summary="Blocked: seznam.cz:80",
            body="Container: my-task\nProtocol: TCP",
            actions=[("allow", "Allow"), ("deny", "Deny")],
            replaces_id=0,
            container_id="fa0905d97a1c",
            container_name="my-task",
            state="pending",
        )
        asyncio.run(screen.on_notification_posted(msg))
        assert 42 in screen._pending
        pending_list.append.assert_called_once()
        log.write.assert_called_once()
        assert "Pending (1)" in pending_list.border_title

    def _blocked(self, mod: Any, nid: int = 42) -> Any:
        """One blocked-connection notification, the kind that queues a request."""
        return mod.NotificationPosted(
            nid=nid,
            summary="Blocked: seznam.cz:80",
            body="Container: my-task\nProtocol: TCP",
            actions=[("allow", "Allow"), ("deny", "Deny")],
            replaces_id=0,
            container_id="fa0905d97a1c",
            container_name="my-task",
            state="pending",
        )

    def test_the_verdict_keys_reach_the_footer(self) -> None:
        """A ``Footer`` renders only ``show=True`` bindings, and these keys are the screen.

        Every binding here used to be built with ``_modal_binding``
        (``show=False``), so the bar came up empty and the operator was
        left to guess that a verdict is given with ``a`` or ``x``.
        """
        mod = _import_clearance()
        shown = {
            binding._stub_args[0]: binding._stub_args[2]
            for binding in mod.ClearanceScreen.BINDINGS
            if binding._stub_kwargs.get("show")
        }
        assert shown == {"q": "Back", "a": "Allow", "x": "Deny", "m": "Mute task"}

    def test_first_pending_request_is_highlighted(self) -> None:
        """A verdict goes to the highlighted request, so something must be highlighted.

        ``ListView.append`` leaves ``index`` at ``None``.  Without this the
        operator sees a request, presses Allow, and is told that nothing is
        selected — with no cue that a selection was ever needed.
        """
        mod = _import_clearance()
        screen, _log, pending_list = self._screen_with_mocked_queries(mod)
        pending_list.index = None

        asyncio.run(screen.on_notification_posted(self._blocked(mod)))

        assert pending_list.index == 0

    def test_a_standing_highlight_survives_a_new_request(self) -> None:
        """A request arriving must not move the selection out from under a keypress."""
        mod = _import_clearance()
        screen, _log, pending_list = self._screen_with_mocked_queries(mod)
        pending_list.index = 3

        asyncio.run(screen.on_notification_posted(self._blocked(mod, nid=43)))

        assert pending_list.index == 3

    def test_verdict_applied_clears_pending_and_logs(self) -> None:
        """A notification with ``replaces_id`` matching a pending entry resolves it."""
        mod = _import_clearance()
        screen, log, pending_list = self._screen_with_mocked_queries(mod)
        row = mock.Mock()
        screen._pending[42] = mod._PendingRequest(42, row, mock.Mock(), "pending", frozenset())
        pending_list.children = [row]
        pending_list.pop = mock.AsyncMock()
        msg = mod.NotificationPosted(
            nid=42,
            summary="Allowed: seznam.cz",
            body="Container: my-task",
            actions=[],
            replaces_id=42,
            container_id="fa0905d97a1c",
            container_name="my-task",
            state="allowed",
        )
        asyncio.run(screen.on_notification_posted(msg))
        assert 42 not in screen._pending
        pending_list.pop.assert_awaited_once_with(0)
        log.write.assert_called_once()

    def test_terminal_style_comes_from_state_not_summary(self) -> None:
        """A label containing Allowed cannot turn a denied verdict green."""
        mod = _import_clearance()
        screen, log, _ = self._screen_with_mocked_queries(mod)
        message = mod.NotificationPosted(
            nid=42,
            summary="Allowed appears in this name",
            body="",
            actions=[],
            replaces_id=42,
            state="denied",
        )
        asyncio.run(screen.on_notification_posted(message))
        assert log.write.call_args.args[0].style == mod._STYLE_DENIED

    def test_informational_message_only_logs(self) -> None:
        """No actions + no replaces_id → informational line in the log only."""
        mod = _import_clearance()
        screen, log, pending_list = self._screen_with_mocked_queries(mod)
        msg = mod.NotificationPosted(
            nid=1, summary="Info", body="Details", actions=[], replaces_id=0
        )
        asyncio.run(screen.on_notification_posted(msg))
        pending_list.append.assert_not_called()
        log.write.assert_called_once()


@pytest.mark.asyncio
async def test_a_row_follows_its_request() -> None:
    """One request has one row, whatever becomes of it, and the title counts the open ones."""
    from terok.tui.clearance_screen import NotificationClosed

    async with _mounted_screen() as (screen, pending, pilot):

        async def tell(message: Any) -> None:
            screen.post_message(message)
            await pilot.pause()

        await tell(_request(1, "pending", "Blocked"))
        (row,) = pending.children
        for state, summary, title in (
            ("pending", "Blocked again", "Pending (1)"),
            ("applying", "Allowing", "Pending (1)"),
            ("unknown", "Allow not confirmed", "Pending (0), not confirmed (1)"),
        ):
            await tell(_request(1, state, summary))
            assert [*pending.children] == [row]
            assert str(row.query_one("Static").render()).startswith(summary)
            assert pending.border_title == title
        await tell(NotificationClosed(1))
        assert not pending.children
        assert pending.border_title == "Pending (0)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("moves", "gone", "expected"),
    [
        pytest.param(2, [1], 3, id="one above"),
        pytest.param(2, [1, 2], 3, id="two above"),
        pytest.param(1, [4], 2, id="one below"),
        pytest.param(1, [2], 3, id="the highlighted one"),
        pytest.param(3, [4], 3, id="the highlighted last one"),
    ],
)
async def test_the_verdict_goes_to_the_highlighted_row(
    moves: int, gone: list[int], expected: int
) -> None:
    """Rows go away on their own, and the row that is highlighted then takes the verdict."""
    from terok.tui.clearance_screen import NotificationClosed

    async with _mounted_screen() as (screen, pending, pilot):
        for nid in (1, 2, 3, 4):
            screen.post_message(_request(nid, "pending", f"Blocked {nid}"))
        await pilot.pause()
        await pilot.press(*["down"] * moves)
        for nid in gone:
            screen.post_message(NotificationClosed(nid))
        await pilot.pause()

        with mock.patch.object(screen._notifier, "invoke_action") as invoke:
            await pilot.press("a")
        invoke.assert_called_once_with(expected, "allow")
        (lit,) = [row for row in pending.children if row.highlighted]
        assert str(lit.query_one("Static").render()).startswith(f"Blocked {expected}")


def _request(nid: int, state: str, summary: str) -> Any:
    """What the notifier hands on about one request."""
    from terok.tui.clearance_screen import NotificationPosted

    actions = [("allow", "Allow"), ("deny", "Deny")] if state == "pending" else []
    return NotificationPosted(nid, summary, "", actions, replaces_id=0, state=state)


@asynccontextmanager
async def _mounted_screen() -> AsyncIterator[tuple[Any, Any, Any]]:
    """The real screen on real widgets, without a hub: the screen, its list, and the pilot."""
    from terok.tui.clearance_screen import ClearanceApp

    subscriber = mock.Mock(start=mock.AsyncMock(), stop=mock.AsyncMock())
    with mock.patch("terok.lib.api.clearance.MultiSocketSubscriber", return_value=subscriber):
        async with ClearanceApp().run_test() as pilot:
            screen = pilot.app.screen
            yield screen, screen.query_one("#pending-list"), pilot


class TestClearanceAppFooter:
    """The operator sees what the keys do, and no command palette."""

    @pytest.mark.asyncio
    async def test_the_footer_on_the_screen_names_the_keys(self) -> None:
        """A footer of the app is on the screen below, which this one covers."""
        async with _mounted_screen() as (screen, _pending, _pilot):
            keys = {
                key.key_display: key.description
                for key in screen.query("FooterKey")
                if key.is_on_screen
            }
        assert keys == {"q": "Back", "a": "Allow", "x": "Deny", "m": "Mute task"}

    def test_command_palette_disabled(self) -> None:
        """The clearance app turns off the ``^p`` palette binding entirely."""
        mod = _import_clearance()
        assert mod.ClearanceApp.ENABLE_COMMAND_PALETTE is False


# ---------------------------------------------------------------------------
# CLI integration
# ---------------------------------------------------------------------------


class TestClearanceCLI:
    """Tests for the terok clearance CLI command."""

    def test_register_creates_subparser(self) -> None:
        """The clearance subcommand registers without error."""
        parser = argparse.ArgumentParser()
        register(parser.add_subparsers(dest="cmd"))
        args = parser.parse_args(["clearance"])
        assert args.cmd == "clearance"

    def test_dispatch_returns_false_for_other_commands(self) -> None:
        """Dispatch ignores non-clearance commands."""
        assert not dispatch(argparse.Namespace(cmd="project"))

    def test_dispatch_execs_terok_clearance(self) -> None:
        """Dispatch execs the terok-clearance entry point."""
        binary = str(MOCK_BASE / "host-bin" / "terok-clearance")
        with (
            mock.patch("terok_util.require_host_tool", return_value=binary),
            mock.patch("os.execlp") as execlp,
        ):
            dispatch(argparse.Namespace(cmd="clearance"))
            execlp.assert_called_once_with(binary, "terok-clearance")


# ---------------------------------------------------------------------------
# TUI integration
# ---------------------------------------------------------------------------


class TestClearanceTUIIntegration:
    """Tests for clearance wiring into the existing TUI."""

    def test_task_action_handlers_includes_show_clearance(self) -> None:
        """TASK_ACTION_HANDLERS maps show_clearance to the correct method."""
        app_mod, _ = import_app()
        assert "show_clearance" in app_mod.TASK_ACTION_HANDLERS
        assert app_mod.TASK_ACTION_HANDLERS["show_clearance"] == "action_show_clearance"

    def test_task_details_shift_c_dismisses_show_clearance(self) -> None:
        """Pressing C on TaskDetailsScreen dismisses with show_clearance."""
        screens, widgets = import_screens()
        task = widgets.TaskMeta(
            task_id="1", mode="cli", workspace="/w", web_port=None, container_state="running"
        )
        screen = screens.TaskDetailsScreen(task=task, has_tasks=True, project_name="p")
        screen.dismiss = mock.Mock()
        screen.on_key(make_key_event("C"))
        screen.dismiss.assert_called_once_with("show_clearance")

    def test_task_details_shift_c_noop_without_tasks(self) -> None:
        """Pressing C without tasks does nothing."""
        screens, _ = import_screens()
        screen = screens.TaskDetailsScreen(task=None, has_tasks=False, project_name="p")
        screen.dismiss = mock.Mock()
        screen.on_key(make_key_event("C"))
        screen.dismiss.assert_not_called()
