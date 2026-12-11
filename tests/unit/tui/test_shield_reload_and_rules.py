# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""The policy reload and the rules view in the TUI: two actions on the task's list.

Driven unbound on a ``SimpleNamespace`` app double, the way
``test_shield_bypass_window`` drives the window — no Textual app boots.
"""

from __future__ import annotations

from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock, MagicMock

import pytest

from terok.lib.api.shield import ShieldState
from terok.tui import task_actions as task_actions_mod
from terok.tui.task_actions import TaskActionsMixin
from terok.tui.text_screens import TextViewScreen
from tests.testfs import MOCK_BASE
from tests.unit.tui.tui_test_helpers import import_app

_API = "terok.lib.api.shield"
_PROJECT = "proj"
_TASK = "task1"
_CONTAINER = "terok-proj-cli-task1"
_TASK_DIR = Path(MOCK_BASE) / "tasks" / _TASK
_RULES = "State: up\ntable inet terok_shield {\n}"


def _app_stub(monkeypatch: pytest.MonkeyPatch, *, disabled: bool = False) -> SimpleNamespace:
    """App double with ``_TASK`` selected, recording the worker launch and the screens pushed."""
    cfg = SimpleNamespace(
        shield_disable_firewall_no_protection=disabled, shield_security_hint="see the docs"
    )
    monkeypatch.setattr(task_actions_mod, "get_config", lambda: cfg)
    stub = SimpleNamespace(
        notify=MagicMock(),
        push_screen=AsyncMock(),
        _action_shield_toggle=MagicMock(),
        current_project_name=_PROJECT,
        current_task=SimpleNamespace(task_id=_TASK),
    )
    stub._notify_shield_disabled = MethodType(TaskActionsMixin._notify_shield_disabled, stub)
    stub._report_shield_action = MethodType(TaskActionsMixin._report_shield_action, stub)
    return stub


def test_the_app_routes_both_entries_of_the_action_list_to_their_actions() -> None:
    """An entry the task screen offers does nothing unless the app maps it to its action."""
    app_mod, app_class = import_app()
    handlers = {
        "shield_reload": "_action_shield_reload",
        "shield_rules": "_action_shield_rules",
    }

    assert {entry: app_mod.TASK_ACTION_HANDLERS.get(entry) for entry in handlers} == handlers
    assert all(callable(getattr(app_class, handler)) for handler in handlers.values())


# ── Reload ─────────────────────────────────────────────────────────────


def test_reload_applies_the_selected_tasks_policy_and_returns_what_it_did(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker asks the library for this task, and hands back the summary of its posture."""
    stub = _app_stub(monkeypatch)

    TaskActionsMixin._action_shield_reload(stub)

    action, shield_fn = stub._action_shield_toggle.call_args.args
    assert action == "reload"
    with mock.patch(f"{_API}.task_shield_reload", return_value=ShieldState.DOWN) as reload:
        summary = shield_fn(_CONTAINER, _TASK_DIR)
    reload.assert_called_once_with(_PROJECT, _TASK)
    assert f"task {_TASK}" in summary
    assert "the shield stays down" in summary


def test_reload_refuses_while_the_kill_switch_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the firewall disabled there is no policy to reload, and the TUI says so."""
    stub = _app_stub(monkeypatch, disabled=True)

    TaskActionsMixin._action_shield_reload(stub)

    stub._action_shield_toggle.assert_not_called()
    stub.notify.assert_called_once()


def test_reload_needs_a_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """With nothing selected the action says so instead of starting a worker."""
    stub = _app_stub(monkeypatch)
    stub.current_task = None

    TaskActionsMixin._action_shield_reload(stub)

    stub._action_shield_toggle.assert_not_called()
    stub.notify.assert_called_once_with("No task selected.")


def test_a_reload_is_announced_with_the_posture_it_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """The notice is the library's summary: one wording, on the CLI and here."""
    stub = _app_stub(monkeypatch)

    stub._report_shield_action("reload", _TASK, None, "Shield policy reloaded: stays up")

    stub.notify.assert_called_once_with("Shield policy reloaded: stays up")


def test_a_failed_reload_is_announced_as_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shield's refusal is shown once, under the action that failed."""
    stub = _app_stub(monkeypatch)

    stub._report_shield_action("reload", _TASK, "a port is enforced on one host", None)

    message = stub.notify.call_args.args[0]
    assert "reload the shield policy" in message
    assert "a port is enforced on one host" in message
    assert stub.notify.call_args.kwargs["severity"] == "error"


# ── Rules ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_rules_open_a_text_view_of_what_the_verb_prints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The view holds the library's text for the selected task, titled with the task."""
    stub = _app_stub(monkeypatch)

    with mock.patch(f"{_API}.task_shield_rules", return_value=_RULES) as rules:
        await TaskActionsMixin._action_shield_rules(stub)

    rules.assert_called_once_with(_PROJECT, _TASK)
    screen = stub.push_screen.call_args.args[0]
    assert isinstance(screen, TextViewScreen)
    assert screen._text == _RULES
    assert _TASK in screen._title


@pytest.mark.asyncio
async def test_rules_read_under_the_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A read: a container started before the switch was thrown keeps its rules."""
    stub = _app_stub(monkeypatch, disabled=True)

    with mock.patch(f"{_API}.task_shield_rules", return_value=_RULES):
        await TaskActionsMixin._action_shield_rules(stub)

    stub.push_screen.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(SystemExit("Task task1 of project proj has never run"), id="no-container"),
        pytest.param(RuntimeError("podman inspect failed"), id="read-failed"),
    ],
)
async def test_rules_that_cannot_be_read_are_an_error_notice(
    monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    """No view opens on nothing: the notice says why the rules could not be read."""
    stub = _app_stub(monkeypatch)

    with mock.patch(f"{_API}.task_shield_rules", side_effect=failure):
        await TaskActionsMixin._action_shield_rules(stub)

    stub.push_screen.assert_not_called()
    assert str(failure) in stub.notify.call_args.args[0]
    assert stub.notify.call_args.kwargs["severity"] == "error"


@pytest.mark.asyncio
async def test_rules_need_a_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """With nothing selected there is no ruleset to show."""
    stub = _app_stub(monkeypatch)
    stub.current_project_name = None

    await TaskActionsMixin._action_shield_rules(stub)

    stub.push_screen.assert_not_called()
    stub.notify.assert_called_once_with("No task selected.")
