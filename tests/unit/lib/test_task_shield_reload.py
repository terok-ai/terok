# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Reloading a running task's shield policy, and reading the ruleset in force.

The project is real (``project.yml`` on disk).  The sandbox and the task's
shield manager are doubles: a reload and a ruleset listing need a container.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from terok.lib.api.shield import (
    SHIELD_COMMANDS,
    ShieldState,
    shield_reload_summary,
    task_shield_reload,
    task_shield_rules,
)
from terok.lib.core.egress_sets import EGRESS_SETS
from terok.lib.core.projects import load_project
from terok.lib.orchestration.tasks import container_name
from terok.lib.util.net import git_remote_host
from tests.test_utils import project_env
from tests.testfs import MOCK_BASE
from tests.testnet import SSH_PORT, TEST_UPSTREAM_URL

_RUNNERS = "terok.lib.orchestration.task_runners"
_NAME = "proj-reload"
_TASK = "t1"
_MODE = "cli"
_CONTAINER = container_name(_NAME, _MODE, _TASK)
_GIT_HOST = git_remote_host(TEST_UPSTREAM_URL)
_VAULT_HOST = "api.vendor.example"
_ROSTER_HOST = "telemetry.example"
_LAN_ENTRY = f"buildbox.lan.example:{SSH_PORT}"
_RULESET = "table inet terok_shield {\n\tchain output {\n\t}\n}\n"


@contextmanager
def _task(
    shield_yml: str = "", *, shielded: bool = True, mode: str | None = _MODE
) -> Iterator[SimpleNamespace]:
    """Lay out project ``_NAME`` with task ``_TASK``; yield its sandbox double and task directory.

    *shielded* gives the task the shield state a launch under the shield
    leaves; *mode* ``None`` is a task that never ran.
    """
    yml = f'project:\n  name: {_NAME}\ngit:\n  upstream_url: "{TEST_UPSTREAM_URL}"\n' + shield_yml
    roster = MagicMock()
    roster.compose_egress.return_value = SimpleNamespace(
        deny_to_vault=(_VAULT_HOST,), provider_allow=(_ROSTER_HOST,)
    )
    with (
        project_env(yml, project_name=_NAME),
        patch(
            f"{_RUNNERS}.shield.load_task_meta", return_value=({"mode": mode}, MOCK_BASE / "meta")
        ),
        patch("terok.lib.integrations.executor.AgentRoster") as roster_cls,
        patch("terok.lib.core.config.exposed_credential_providers", return_value=frozenset()),
        patch(f"{_RUNNERS}.container._sandbox") as sandbox,
    ):
        roster_cls.shared.return_value = roster
        task_dir = load_project(_NAME).tasks_root / _TASK
        if shielded:
            (task_dir / "shield").mkdir(parents=True)
        yield SimpleNamespace(sandbox=sandbox.return_value, task_dir=task_dir)


# ── Reload ─────────────────────────────────────────────────────────────


def test_reload_hands_shield_the_tiers_a_restart_would_and_returns_the_posture() -> None:
    """Today's roster and project config reach shield, filed as a launch files them."""
    shield_yml = (
        "shield:\n"
        "  sets: [python]\n"
        f'  allow:\n    - "{_LAN_ENTRY}"\n'
        f"  override:\n    - host: {_VAULT_HOST}\n      reason: testing\n"
    )
    with _task(shield_yml) as task:
        task.sandbox.shield_reload.return_value = ShieldState.DOWN

        assert task_shield_reload(_NAME, _TASK) is ShieldState.DOWN

    call = task.sandbox.shield_reload.call_args
    assert call.args == (_CONTAINER, task.task_dir)
    assert call.kwargs["security_deny"] == (_VAULT_HOST,)
    assert call.kwargs["provider_allow"] == (_ROSTER_HOST, *EGRESS_SETS["python"])
    assert call.kwargs["project_allow"] == (_GIT_HOST, _LAN_ENTRY)
    assert call.kwargs["override"] == (_VAULT_HOST,)


def test_reload_refuses_a_task_created_without_the_shield() -> None:
    """No shield state means no hook reads a bundle: writing one would pass for a reload."""
    with _task(shielded=False) as task:
        with pytest.raises(RuntimeError, match="created without the shield"):
            task_shield_reload(_NAME, _TASK)

    task.sandbox.shield_reload.assert_not_called()


def test_reload_refuses_a_task_that_never_ran() -> None:
    """A task without a container has no policy in force to replace."""
    with _task(mode=None) as task:
        with pytest.raises(SystemExit, match="has never run"):
            task_shield_reload(_NAME, _TASK)

    task.sandbox.shield_reload.assert_not_called()


@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param(RuntimeError("shield is disabled"), id="kill-switch-or-ruleset"),
        pytest.param(ValueError("a port is enforced on one host"), id="policy-entry"),
    ],
)
def test_reload_lets_a_refusal_through_as_it_is(refusal: Exception) -> None:
    """Sandbox's and shield's refusals reach the frontend unchanged: it words the failure once."""
    with _task() as task:
        task.sandbox.shield_reload.side_effect = refusal
        with pytest.raises(type(refusal)) as caught:
            task_shield_reload(_NAME, _TASK)

    assert caught.value is refusal


@pytest.mark.parametrize(
    ("posture", "words"),
    [
        pytest.param(ShieldState.UP, "the shield stays up", id="up"),
        pytest.param(ShieldState.DOWN, "the shield stays down", id="down"),
        pytest.param(ShieldState.DISENGAGED, "the shield stays disengaged", id="disengaged"),
        pytest.param(ShieldState.QUARANTINE, "its ruleset stays as it is", id="quarantine"),
        pytest.param(ShieldState.OFFLINE, "its next start applies the policy", id="stopped"),
    ],
)
def test_the_summary_says_what_the_reload_came_to(posture: ShieldState, words: str) -> None:
    """A kept posture, a quarantine left alone and a stopped task each read differently."""
    summary = shield_reload_summary(_TASK, posture)

    assert _TASK in summary
    assert words in summary


# ── Rules ──────────────────────────────────────────────────────────────


def _rules_text(posture: ShieldState, listing: str) -> tuple[str, MagicMock]:
    """What ``task_shield_rules`` returns for a task in *posture* whose table lists as *listing*."""
    manager = MagicMock()
    manager.state.return_value = posture
    manager.rules.return_value = listing
    with _task(), patch(f"{_RUNNERS}.shield.task_shield_manager", return_value=manager):
        return task_shield_rules(_NAME, _TASK), manager


def test_rules_give_the_posture_then_the_ruleset_in_force() -> None:
    """The listing is the container's own, read through the task's manager."""
    text, manager = _rules_text(ShieldState.UP, _RULESET)

    assert text == f"State: up\n{_RULESET.strip()}"
    manager.rules.assert_called_once_with(_CONTAINER)
    manager.state.assert_called_once_with(_CONTAINER)


@pytest.mark.parametrize(
    ("posture", "listing"),
    [
        pytest.param(ShieldState.UP, _RULESET, id="ruleset"),
        pytest.param(ShieldState.OFFLINE, "", id="no-ruleset"),
    ],
)
def test_rules_text_is_what_the_shield_verb_prints(
    posture: ShieldState, listing: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Drift guard: the TUI's view shows the text ``terok shield rules`` prints."""
    text, manager = _rules_text(posture, listing)
    verb = next(cmd for cmd in SHIELD_COMMANDS if cmd.name == "rules").resolve()

    verb.handler(manager, _CONTAINER)

    assert capsys.readouterr().out.rstrip() == text


def test_rules_refuse_a_task_that_never_ran() -> None:
    """Without a container there is no namespace to list a ruleset in."""
    with _task(mode=None), pytest.raises(SystemExit, match="has never run"):
        task_shield_rules(_NAME, _TASK)
