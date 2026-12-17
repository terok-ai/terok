# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""terok's API for programs: the method table.

terok offers two API surfaces, as podman offers its REST API beside libpod:

- **This table** is the promise to clients in any environment.  Each method
  is one typed function here; ``terok api call <Method> '<json>'`` runs it
  from any process, and a socket transport will serve the same table.  The
  table carries its own version, [`API_VERSION`][terok.lib.api.methods.API_VERSION]:
  until 1.0.0 a breaking change bumps the minor and an addition bumps the
  patch, and the version changes only when the table does.  A client checks
  it through ``terok api describe`` and stops on a mismatch.
- **The rest of [`terok.lib.api`][terok.lib.api]** serves terok's own
  frontends and programs that share terok's environment.  It may change in
  a minor release of terok, never in a patch.

Results are frozen dataclasses of plain values: a client gets data, never a
live object.  A task names its podman container, so a client may carry on
with plain podman — ``podman exec`` into a task is part of terok's design.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import Field
from terok_util import ApiError, SetupDowngradeError, SetupRequiredError
from terok_util.api import Method, MethodTable

from terok.lib.core.errors import (
    ContainerRuntimeUnavailableError,
    ProjectNotFoundError,
    TaskNotFoundError,
)

if TYPE_CHECKING:
    from terok.lib.core.project_model import ProjectConfig
    from terok.lib.orchestration.tasks import TaskMeta

#: The version of the method table — its own number, not terok's.
API_VERSION = "0.1.0"

#: A task's status, as [`effective_status`][terok.lib.core.task_state.effective_status] computes it.
TaskStatus = Literal[
    "created",
    "starting",
    "init",
    "running",
    "stopped",
    "completed",
    "failed",
    "deleting",
    "not found",
]

#: The interfaces a task's container can run.
TaskMode = Literal["cli", "toad"]


@dataclass(frozen=True)
class ProjectInfo:
    """A project, as clients see it.

    Attributes:
        name: The project's name, which is also its id.
        description: Free text for people, if the project has one.
        security_class: ``online`` (tasks reach the upstream themselves) or
            ``gatekeeping`` (tasks reach only the gate).
        upstream_url: The repository the project works on.
        default_branch: The branch tasks start from.
    """

    name: str
    description: str | None
    security_class: str
    upstream_url: str | None
    default_branch: str | None


@dataclass(frozen=True)
class TaskInfo:
    """A task, as clients see it.

    Attributes:
        project: The project the task belongs to.
        task_id: The task's id.
        name: The task's name for people.
        status: The task's status, computed from its container and metadata.
        mode: The interface the container runs; ``None`` before the first start.
        container: The podman container's name, once the task has a mode.
        agent: The agent the task runs, if one is recorded.
        workspace: The host directory of the task's repository checkout.
        unrestricted: Whether the agent runs without its permission prompts;
            ``None`` when not yet decided.
        work_status: What the agent reported doing, if anything.
        work_message: The agent's own words about it.
        exit_code: The container's exit code, once it exited.
        created_at: When the task was created (ISO 8601).
    """

    project: str
    task_id: str
    name: str
    status: TaskStatus
    mode: str | None
    container: str | None
    agent: str | None
    workspace: str
    unrestricted: bool | None
    work_status: str | None
    work_message: str | None
    exit_code: int | None
    created_at: str | None


@dataclass(frozen=True)
class TaskDeletion:
    """What deleting a task did.

    Attributes:
        task_id: The deleted task.
        warnings: Cleanup steps that did not complete; the task is gone either way.
    """

    task_id: str
    warnings: tuple[str, ...]


# ── Projects ───────────────────────────────────────────────────────


def list_projects() -> list[ProjectInfo]:
    """Every project terok can load; a broken one is skipped with a warning."""
    from terok.lib.core.projects import list_projects as load_all

    return [_project_info(config) for config in load_all()]


def get_project(project: str) -> ProjectInfo:
    """One project."""
    return _project_info(_load_project(project))


# ── Tasks ──────────────────────────────────────────────────────────


def list_tasks(project: str) -> list[TaskInfo]:
    """Every task of a project, with its live status."""
    _require_project(project)
    tasks = _task_snapshot(project)
    if tasks is None:
        raise ContainerRuntimeUnavailableError(
            "podman did not answer; the tasks' states are unknown", project=project
        )
    return tasks


def get_task(project: str, task: str) -> TaskInfo:
    """One task, with its live status."""
    from terok.lib.orchestration.tasks import get_task_meta

    _require_task(project, task)
    return _task_info(get_task_meta(project, task))


def watch_tasks(
    project: str | None = None,
    interval: Annotated[float, Field(ge=0.5, le=60)] = 2.0,
) -> Iterator[list[TaskInfo]]:
    """Every task of a project, or of all projects, and again whenever one changes.

    The first reply lists the tasks as they are.  Each later reply is the
    whole list again after something changed: a container started or
    stopped, a task came or went, an agent reported its work.  terok looks
    every *interval* seconds.  When podman does not answer the first look,
    the call fails; a later look podman does not answer is skipped, since
    podman refuses queries while a build holds its storage lock.
    """
    from terok.lib.core.projects import project_names

    if project is not None:
        _require_project(project)
    last: list[TaskInfo] | None = None
    while True:
        snapshots = [_task_snapshot(name) for name in ([project] if project else project_names())]
        if None not in snapshots:
            current = [task for tasks in snapshots for task in tasks or ()]
            if current != last:
                yield current
                last = current
        elif last is None:
            raise ContainerRuntimeUnavailableError(
                "podman did not answer; the tasks' states are unknown", project=project
            )
        time.sleep(interval)


def create_task(project: str, name: str | None = None) -> TaskInfo:
    """A new task with a fresh workspace; *name* is generated when omitted."""
    from terok.lib.orchestration.tasks import task_new

    _require_project(project)
    return get_task(project, task_new(project, name=name))


def start_task(
    project: str,
    task: str,
    mode: TaskMode | None = None,
    unrestricted: bool | None = None,
) -> TaskInfo:
    """Bring a task to running: resume its container, or launch one.

    *mode* picks the container's interface on the first start and defaults
    to the recorded one, or ``cli``.  *unrestricted* applies to a launch; a
    resumed container keeps its settings.
    """
    from terok.lib.orchestration.task_runners import ensure_task_running

    current = get_task(project, task)
    ensure_task_running(
        project, task, mode=mode or current.mode or "cli", unrestricted=unrestricted
    )
    return get_task(project, task)


def stop_task(project: str, task: str, timeout: int | None = None) -> TaskInfo:
    """Stop a task's container; *timeout* overrides the project's shutdown grace."""
    from terok.lib.orchestration.tasks import task_stop

    _require_task(project, task)
    task_stop(project, task, timeout=timeout)
    return get_task(project, task)


def restart_task(project: str, task: str, fresh: bool = False) -> TaskInfo:
    """Stop a task's container if it runs, then start it again.

    With *fresh*, terok creates a new container for the same task, so
    changed project settings such as ``run.podman_args`` apply.
    """
    from terok.lib.orchestration.task_runners import task_restart

    _require_task(project, task)
    task_restart(project, task, fresh=fresh)
    return get_task(project, task)


def delete_task(project: str, task: str) -> TaskDeletion:
    """Delete a task: its container, workspace and metadata."""
    from terok.lib.orchestration.tasks import task_delete

    _require_task(project, task)
    result = task_delete(project, task)
    return TaskDeletion(task_id=result.task_id, warnings=tuple(result.warnings))


# ── The table ──────────────────────────────────────────────────────


def _launch_errors() -> tuple[type[ApiError], ...]:
    """The errors a container launch may raise, from the sandbox adapter."""
    from terok.lib.integrations.sandbox import (
        CredentialsConfigError,
        NoPassphraseError,
        ShieldSetupError,
    )

    return (
        SetupRequiredError,
        SetupDowngradeError,
        NoPassphraseError,
        CredentialsConfigError,
        ShieldSetupError,
    )


_PROJECT_ERRORS = (ProjectNotFoundError,)
_TASK_ERRORS = (ProjectNotFoundError, TaskNotFoundError)

#: terok's method table, as ``terok api describe`` prints it.
METHODS = MethodTable(
    interface="terok",
    version=API_VERSION,
    methods=(
        Method("ListProjects", list_projects),
        Method("GetProject", get_project, errors=_PROJECT_ERRORS),
        Method(
            "ListTasks",
            list_tasks,
            errors=(*_PROJECT_ERRORS, ContainerRuntimeUnavailableError),
        ),
        Method("GetTask", get_task, errors=_TASK_ERRORS),
        Method(
            "WatchTasks",
            watch_tasks,
            errors=(*_PROJECT_ERRORS, ContainerRuntimeUnavailableError),
            streams=True,
        ),
        Method("CreateTask", create_task, errors=_PROJECT_ERRORS),
        Method("StartTask", start_task, errors=(*_TASK_ERRORS, *_launch_errors())),
        Method("StopTask", stop_task, errors=_TASK_ERRORS),
        Method("RestartTask", restart_task, errors=(*_TASK_ERRORS, *_launch_errors())),
        Method("DeleteTask", delete_task, errors=_TASK_ERRORS),
    ),
)


# ── Module-private helpers ─────────────────────────────────────────


def _require_project(project: str) -> None:
    """Raise [`ProjectNotFoundError`][terok.lib.core.errors.ProjectNotFoundError] unless *project* exists."""
    from terok.lib.core.projects import project_exists

    if not project_exists(project):
        raise ProjectNotFoundError(f"no project {project!r}", project=project)


def _require_task(project: str, task: str) -> None:
    """Raise a not-found error unless *project* has a task *task*."""
    from terok.lib.orchestration.tasks import is_task_id, task_exists

    _require_project(project)
    if not is_task_id(task) or not task_exists(project, task):
        raise TaskNotFoundError(
            f"project {project!r} has no task {task!r}", project=project, task=task
        )


def _load_project(project: str) -> ProjectConfig:
    """The project's resolved configuration, or a not-found error."""
    from terok.lib.core.projects import load_project

    _require_project(project)
    return load_project(project)


def _project_info(config: ProjectConfig) -> ProjectInfo:
    """The client's view of a project configuration."""
    return ProjectInfo(
        name=config.name,
        description=config.description,
        security_class=config.security_class,
        upstream_url=config.upstream_url,
        default_branch=config.default_branch,
    )


def _task_snapshot(project: str) -> list[TaskInfo] | None:
    """Every task of *project* with live states; ``None`` when podman did not answer."""
    from terok.lib.orchestration.tasks import get_all_task_states, get_tasks

    tasks = get_tasks(project)
    states = get_all_task_states(project, tasks) if tasks else {}
    if states is None:
        return None
    for meta in tasks:
        meta.container_state = states.get(meta.task_id)
    return [_task_info(meta) for meta in tasks]


def _task_info(meta: TaskMeta) -> TaskInfo:
    """The client's view of a task's metadata."""
    from terok.lib.core.task_state import container_name, effective_status

    return TaskInfo(
        project=meta.project_name,
        task_id=meta.task_id,
        name=meta.name,
        status=effective_status(meta),  # type: ignore[arg-type]  # its documented values
        mode=meta.mode,
        container=container_name(meta.project_name, meta.mode, meta.task_id) if meta.mode else None,
        agent=meta.agent,
        workspace=meta.workspace,
        unrestricted=meta.unrestricted,
        work_status=meta.work_status,
        work_message=meta.work_message,
        exit_code=meta.exit_code,
        created_at=meta.created_at,
    )
