# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""terok's method table: what clients see, and the version rule that guards it."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from terok_util.api import call

from terok.lib.api import methods
from terok.lib.api.methods import API_VERSION, METHODS
from terok.lib.core.errors import (
    ContainerRuntimeUnavailableError,
    ProjectNotFoundError,
    TaskNotFoundError,
)
from tests.test_utils import project_env

#: The committed ``terok api describe`` output.  It changes only with ``API_VERSION``.
SNAPSHOT = Path(__file__).with_name("api_methods_snapshot.json")
#: Set to rewrite the snapshot after a deliberate change (``make api-snapshot``).
UPDATE_ENV = "TEROK_UPDATE_API_SNAPSHOT"

PROJECT = "demo"
PROJECT_YAML = (
    "project:\n  name: demo\n  security_class: online\n"
    "git:\n  upstream_url: https://example.invalid/demo.git\n  default_branch: main\n"
)
STATES = "terok.lib.orchestration.tasks.get_all_task_states"


@pytest.fixture
def demo():
    """A project ``demo`` on disk with podman reporting no containers."""
    with project_env(PROJECT_YAML, project_name=PROJECT) as ctx, patch(STATES, return_value={}):
        yield ctx


# ── The version rule ───────────────────────────────────────────────


def test_the_table_matches_its_snapshot() -> None:
    """Any change to the table shows here, and needs a new API version to land.

    Until 1.0.0 a breaking change bumps the minor and an addition bumps the
    patch.  ``make api-snapshot`` rewrites the snapshot, and refuses while
    the version still names the old table.
    """
    described = json.loads(json.dumps(METHODS.describe()))
    recorded = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    if os.environ.get(UPDATE_ENV):
        if described != recorded and described["version"] == recorded["version"]:
            pytest.fail(f"the table changed: bump API_VERSION from {API_VERSION} first")
        SNAPSHOT.write_text(json.dumps(described, indent=2) + "\n", encoding="utf-8")
        return
    assert described == recorded, (
        "the method table changed: bump API_VERSION (minor for a break, patch for an "
        "addition), then run `make api-snapshot`"
    )


# ── Projects ───────────────────────────────────────────────────────


def test_list_and_get_project(demo) -> None:
    (listed,) = methods.list_projects()
    assert listed == methods.get_project(PROJECT)
    assert (listed.name, listed.security_class, listed.default_branch) == (
        PROJECT,
        "online",
        "main",
    )


@pytest.mark.parametrize("name", ["nope", "../etc"])
def test_an_unknown_project_is_not_found(demo, name: str) -> None:
    with pytest.raises(ProjectNotFoundError) as caught:
        methods.get_project(name)
    assert caught.value.parameters == {"project": name}


# ── Tasks ──────────────────────────────────────────────────────────


def test_a_created_task_is_listed_and_found(demo) -> None:
    created = methods.create_task(PROJECT, name="first")
    assert (created.name, created.status, created.mode, created.container) == (
        "first",
        "created",
        None,
        None,
    )
    assert methods.list_tasks(PROJECT) == [created]
    assert methods.get_task(PROJECT, created.task_id) == created


def test_a_task_that_ran_names_its_container(demo) -> None:
    from terok.lib.orchestration.tasks import (
        dossier_path,
        read_task_meta,
        task_new,
        tasks_meta_dir,
        write_task_meta,
    )

    task_id = task_new(PROJECT, name="ran")
    meta_dir = tasks_meta_dir(PROJECT)
    meta = read_task_meta(meta_dir, task_id) or {}
    write_task_meta(dossier_path(meta_dir, task_id), {**meta, "mode": "cli"})
    with patch(STATES, return_value={task_id: "running"}):
        (task,) = methods.list_tasks(PROJECT)
    assert (task.mode, task.container, task.status) == ("cli", f"{PROJECT}-cli-{task_id}", "init")


@pytest.mark.parametrize("task", ["zzzzz", "../x", ""])
def test_an_unknown_task_is_not_found(demo, task: str) -> None:
    with pytest.raises(TaskNotFoundError) as caught:
        methods.get_task(PROJECT, task)
    assert caught.value.parameters == {"project": PROJECT, "task": task}


def test_list_tasks_says_when_podman_does_not_answer(demo) -> None:
    methods.create_task(PROJECT)
    with patch(STATES, return_value=None), pytest.raises(ContainerRuntimeUnavailableError):
        methods.list_tasks(PROJECT)


def test_watch_replies_with_the_whole_list_on_each_change(demo) -> None:
    with patch("terok.lib.api.methods.time.sleep"):
        watch = methods.watch_tasks(PROJECT)
        assert next(watch) == []
        created = methods.create_task(PROJECT, name="later")
        assert next(watch) == [created]


def test_watch_fails_when_podman_never_answers(demo) -> None:
    methods.create_task(PROJECT)
    with patch(STATES, return_value=None), pytest.raises(ContainerRuntimeUnavailableError):
        next(methods.watch_tasks())


@pytest.mark.parametrize(
    ("recorded", "asked", "launched"),
    [(None, None, "cli"), ("toad", None, "toad"), (None, "toad", "toad")],
)
def test_start_picks_the_mode(demo, recorded: str | None, asked: str | None, launched: str) -> None:
    created = methods.create_task(PROJECT)
    as_recorded = replace(created, mode=recorded)
    with (
        patch("terok.lib.api.methods.get_task", return_value=as_recorded),
        patch("terok.lib.orchestration.task_runners.ensure_task_running") as launch,
    ):
        methods.start_task(PROJECT, created.task_id, mode=asked, unrestricted=True)
    launch.assert_called_once_with(PROJECT, created.task_id, mode=launched, unrestricted=True)


@pytest.mark.parametrize(
    ("method", "target", "kwargs", "expected"),
    [
        ("stop_task", "terok.lib.orchestration.tasks.task_stop", {"timeout": 3}, {"timeout": 3}),
        (
            "restart_task",
            "terok.lib.orchestration.task_runners.task_restart",
            {"fresh": True},
            {"fresh": True},
        ),
    ],
)
def test_stop_and_restart_reach_the_library(demo, method, target, kwargs, expected) -> None:
    created = methods.create_task(PROJECT)
    with patch(target) as library:
        assert getattr(methods, method)(PROJECT, created.task_id, **kwargs) == created
    library.assert_called_once_with(PROJECT, created.task_id, **expected)


def test_delete_reports_its_warnings(demo) -> None:
    from terok.lib.orchestration.tasks import TaskDeleteResult

    created = methods.create_task(PROJECT)
    result = TaskDeleteResult(task_id=created.task_id, warnings=["gate token kept"])
    with patch("terok.lib.orchestration.tasks.task_delete", return_value=result):
        deletion = methods.delete_task(PROJECT, created.task_id)
    assert deletion == methods.TaskDeletion(task_id=created.task_id, warnings=("gate token kept",))


def test_every_task_method_refuses_an_unknown_task_before_acting(demo) -> None:
    for name in ("start_task", "stop_task", "restart_task", "delete_task"):
        with pytest.raises(TaskNotFoundError):
            getattr(methods, name)(PROJECT, "zzzzz")


# ── Through the command-line transport ─────────────────────────────


def test_a_call_answers_with_json(demo, capfd: pytest.CaptureFixture[str]) -> None:
    assert call(METHODS, "GetProject", json.dumps({"project": PROJECT})) == 0
    assert json.loads(capfd.readouterr().out)["result"]["name"] == PROJECT


def test_a_call_reports_a_typed_error(demo, capfd: pytest.CaptureFixture[str]) -> None:
    assert call(METHODS, "GetTask", json.dumps({"project": PROJECT, "task": "zzzzz"})) == 1
    assert json.loads(capfd.readouterr().out)["error"] == "TaskNotFound"
