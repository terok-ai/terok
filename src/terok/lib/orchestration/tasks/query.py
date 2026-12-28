# SPDX-FileCopyrightText: 2025 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Task read models and queries — the ``TaskMeta`` value object plus the
functions that hydrate it from disk and live container state.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Protocol

from terok_util import sanitize_tty

from ...core.project_model import is_valid_project_name
from ...core.projects import load_project
from ...core.task_state import TaskState, container_name, effective_status
from ...core.work_status import read_work_status
from .identity import is_task_id
from .meta import (
    _is_safe_id_segment,
    iter_task_ids,
    meta_path,
    read_task_meta,
    tasks_meta_dir,
    update_task_exit_code,
)

if TYPE_CHECKING:
    from terok.lib.integrations.sandbox import DnsTier


def get_task_container_state(project_name: str, task_id: str, mode: str | None) -> str | None:
    """Get actual container state for a task (TUI helper).

    Container state queries are runtime-agnostic — ``podman inspect``
    returns the same shape regardless of OCI runtime — so this short
    cuts to ``PodmanRuntime`` rather than walking through the
    per-project resolver (which would force a ``load_project`` for a
    one-shot state probe).
    """
    if not mode:
        return None
    from terok.lib.integrations.sandbox import PodmanRuntime

    cname = container_name(project_name, mode, task_id)
    return PodmanRuntime().container(cname).state


def lookup_container_by_pt(project_name: str, task_id: str) -> str | None:
    """Resolve a `project/task` pair to the current container name, or `None`.

    Powers the slash-form identity acceptance on per-container
    ``terok executor *`` verbs (``stop``, future ``exec`` / ``logs`` /
    ``state`` / ``login``).  Reads the recorded mode from the task's
    meta file; returns ``None`` when the task is unknown or has never
    been launched (no ``mode`` recorded), or when either input would
    escape the project task store (path-traversal guard).  The caller
    decides whether to treat ``None`` as "pass the input through
    verbatim" (raw container id) or "fail with an actionable error"
    (unknown project/task).
    """
    if not is_valid_project_name(project_name) or not _is_safe_id_segment(task_id):
        return None
    meta_dir = tasks_meta_dir(project_name)
    raw = read_task_meta(meta_dir, task_id)
    if raw is None:
        return None
    mode = raw.get("mode")
    if not mode:
        return None
    return container_name(project_name, mode, task_id)


@dataclass(kw_only=True)
class TaskMeta(TaskState):
    """Lightweight metadata snapshot for a single task.

    Inherits lifecycle fields (``container_state``, ``exit_code``,
    ``deleting``, ``initialized``) from [`TaskState`][terok.lib.core.task_state.TaskState].
    """

    task_id: str
    project_name: str = ""
    """Project the task belongs to.

    Carried in the meta JSON so consumers that don't already know the
    project (e.g. terok-shield's host-side dossier resolver, which only
    has the meta-path pointer) can render full ``project/task`` identity
    without re-deriving it from the on-disk path.  Empty string for
    pre-this-release meta files; the lifecycle backfills it on the
    next mutation.
    """
    mode: str | None
    workspace: str
    web_port: int | None
    web_token: str | None = None
    backend: str | None = None
    name: str = ""
    agent: str | None = None
    unrestricted: bool | None = None
    debug: bool = False
    """Whether the task was launched with the hardening floor relaxed
    (``terok task run --debug``): its supervisor children stay ptrace-able
    so a debugger can attach.  Drives the read-only
    [`DEBUG_BADGE`][terok.lib.core.task_display.DEBUG_BADGE] in the TUI —
    there is no TUI control to toggle it (the trigger is CLI-only)."""
    work_status: str | None = None
    work_message: str | None = None
    shield_state: str | None = None
    dns_tier: DnsTier | None = None
    """The DNS tier this task launched with, or ``None`` when not yet known.
    Populated at runtime by the TUI's shield-state worker, never persisted — like
    [`shield_state`][terok.lib.orchestration.tasks.query.TaskMeta.shield_state]."""
    bypass_closes_at: datetime | None = None
    """When the task's open bypass window closes, by the local wall clock;
    ``None`` when none is open.  The kernel counts the window down and keeps
    no deadline anywhere else, so the TUI's shield-state worker reads the
    seconds left once and anchors them here — the task pane then counts down
    without asking the kernel again.  Runtime-only, like ``shield_state``."""
    prompts: str | None = None
    """Whether a refusal in this task is put to the operator: ``asking``,
    ``muted``, ``off`` (it started with clearance off and runs no hub), or
    ``unknown`` (its clearance hub did not say).  ``None`` when not read — the
    task is not running, so no hub holds a mute.  Runtime-only, like
    ``shield_state``."""
    rotation_lines: tuple[str, ...] = ()
    """The degraded-DNS-tier warning for the task — the policy names its tier
    pins to the addresses they resolved to — worded for the posture it was
    read in; empty when nothing is at risk.  Runtime-only, like
    ``shield_state``."""
    created_at: str | None = None

    @property
    def status(self) -> str:
        """Compute effective status from live container state + metadata."""
        return effective_status(self)

    def adopt_live_state(self, fresh: TaskMeta) -> None:
        """Copy disk-derived live fields from a fresher snapshot, in place.

        The TUI's container-state poll re-reads every task each tick but keeps
        the displayed row objects.  Those rows carry more than a container
        state: the ``ready_at`` init marker, work status and exit code all
        drift while a row stays put — so a container that is already
        ``running`` still needs its ``initialized`` flag synced to move from
        ``init`` to ``running``.  This refreshes exactly those fields and
        leaves identity and the TUI-local ``starting`` launch flag untouched.
        """
        self.container_state = fresh.container_state
        self.exit_code = fresh.exit_code
        self.deleting = fresh.deleting
        self.initialized = fresh.initialized
        self.work_status = fresh.work_status
        self.work_message = fresh.work_message
        self.web_port = fresh.web_port

    @classmethod
    def load(cls, project_name: str, task_id: str) -> TaskMeta:
        """Load a TaskMeta from disk, with live container state hydrated.

        Raises ``SystemExit`` if the task metadata file is not found.
        Equivalent to the free-fn
        [`get_task_meta`][terok.lib.orchestration.tasks.query.get_task_meta],
        kept as the canonical entry point so callers reach the class
        through its own factory.
        """
        return get_task_meta(project_name, task_id)


def _is_initialized(meta: dict) -> bool:
    """Return True if the task has completed first-boot initialisation."""
    return "ready_at" in meta


def get_task_meta(project_name: str, task_id: str) -> TaskMeta:
    """Return metadata for a single task with live container state.

    Hydrates ``container_state`` from the running container so that
    ``TaskMeta.status`` reflects current reality rather than stale YAML.
    Raises ``SystemExit`` if the task metadata file is not found.
    """
    meta_dir = tasks_meta_dir(project_name)
    raw = read_task_meta(meta_dir, task_id)
    if raw is None:
        raise SystemExit(f"Unknown task {task_id}")
    mode = raw.get("mode")
    # Fall back to the caller-known task_id rather than a blank identity
    # when the on-disk record predates the field.
    tid = str(raw.get("task_id") or task_id)
    # Hydrate live container state only for tasks that have actually been started
    # (state probe is runtime-agnostic — see ``get_task_container_state``).
    live_state: str | None = None
    if mode is not None:
        try:
            from terok.lib.integrations.sandbox import PodmanRuntime

            cname = container_name(project_name, mode, task_id)
            live_state = PodmanRuntime().container(cname).state
        except Exception:
            pass
    # Hydrate work status from agent-config (same logic as _get_tasks)
    ws_status: str | None = None
    ws_message: str | None = None
    if tid:
        project = load_project(project_name)
        try:
            agent_cfg = project.tasks_root / tid / "agent-config"
            ws = read_work_status(agent_cfg)
            ws_status = ws.status
            ws_message = ws.message
        except Exception:  # noqa: BLE001 - best-effort; agent-config may not exist yet
            pass
    task = TaskMeta(
        task_id=tid,
        # ``or`` (not the dict default) so a migrated record carrying an
        # empty string still falls back to the path-derived project_name.
        project_name=raw.get("project_name") or project_name,
        mode=mode,
        workspace=raw.get("workspace", ""),
        web_port=raw.get("web_port"),
        web_token=raw.get("web_token"),
        backend=raw.get("backend"),
        container_state=live_state,
        exit_code=raw.get("exit_code"),
        deleting=bool(raw.get("deleting")),
        initialized=_is_initialized(raw),
        name=raw["name"],
        agent=raw.get("agent"),
        unrestricted=raw.get("unrestricted"),
        # Strict ``is True`` (not ``bool(...)``): debug mode relaxes container
        # hardening, so a malformed/legacy persisted value must fail closed —
        # only a canonical JSON ``true`` counts.
        debug=raw.get("debug") is True,
        work_status=ws_status,
        work_message=ws_message,
        created_at=raw.get("created_at"),
    )
    settle_run_exit_code(project_name, task, live_state)
    return task


def _get_tasks(project_name: str, reverse: bool = False) -> list[TaskMeta]:
    """Return all task metadata for *project_name*, sorted by task ID."""
    meta_dir = tasks_meta_dir(project_name)
    tasks: list[TaskMeta] = []
    if not meta_dir.is_dir():
        return tasks
    try:
        project = load_project(project_name)
        tasks_root = project.tasks_root
    except SystemExit:
        tasks_root = None
    for tid_stem in iter_task_ids(meta_dir):
        if not is_task_id(tid_stem):
            continue
        try:
            meta = read_task_meta(meta_dir, tid_stem)
            if meta is None:
                continue
            # Fall back to the meta-dir-derived stem rather than a blank
            # identity when the on-disk record predates the field.
            tid = str(meta.get("task_id") or tid_stem)
            ws_status = None
            ws_message = None
            if tasks_root and tid:
                agent_cfg = tasks_root / tid / "agent-config"
                ws = read_work_status(agent_cfg)
                ws_status = ws.status
                ws_message = ws.message
            mode = meta.get("mode")
            tasks.append(
                TaskMeta(
                    task_id=tid,
                    project_name=meta.get("project_name") or project_name,
                    mode=mode,
                    workspace=meta.get("workspace", ""),
                    web_port=meta.get("web_port"),
                    web_token=meta.get("web_token"),
                    backend=meta.get("backend"),
                    exit_code=meta.get("exit_code"),
                    deleting=bool(meta.get("deleting")),
                    initialized=_is_initialized(meta),
                    name=meta["name"],
                    agent=meta.get("agent"),
                    unrestricted=meta.get("unrestricted"),
                    debug=meta.get("debug") is True,  # fail closed on malformed/legacy values
                    work_status=ws_status,
                    work_message=ws_message,
                    created_at=meta.get("created_at"),
                )
            )
        except Exception as exc:
            from ...util.logging_utils import log_warning

            log_warning(f"Skipping malformed task metadata file for {tid_stem}: {exc}")
            continue

    tasks.sort(key=lambda t: t.task_id or "", reverse=reverse)
    return tasks


def get_tasks(project_name: str, reverse: bool = False) -> list[TaskMeta]:
    """Return all task metadata for *project_name*, sorted by task ID."""
    return _get_tasks(project_name, reverse=reverse)


_EXITED_STATES = frozenset({"exited", "stopped"})
"""Podman states of a container whose process has ended (``stopped`` = not yet cleaned up)."""

_EXIT_READ_TIMEOUT_S = 5.0
"""Ceiling on reading an ended run's exit code — ``podman wait`` answers at once
for an ended container, so only one restarted meanwhile ever runs into it."""


def settle_run_exit_code(project_name: str, task: TaskMeta, state: str | None) -> None:
    """Record a headless run's exit code the first time its container is seen ended.

    Nothing waits on an unattended run: its exit code stays with the ended
    container, and the first status read that sees it copies it into the
    task metadata (a follow-up clears it again before restarting).  Sets
    ``task.exit_code`` in place.  Best-effort: an unanswered read leaves the
    code for the next one.
    """
    if task.mode != "run" or state not in _EXITED_STATES or task.exit_code is not None:
        return
    from terok.lib.integrations.sandbox import PodmanRuntime

    cname = container_name(project_name, "run", task.task_id)
    try:
        with meta_path(tasks_meta_dir(project_name), task.task_id).open("rb") as observed:
            code = PodmanRuntime().container(cname).wait(timeout=_EXIT_READ_TIMEOUT_S)
            if update_task_exit_code(
                project_name, task.task_id, code, observed_fd=observed.fileno()
            ):
                task.exit_code = code
    except (OSError, RuntimeError):  # TimeoutError and a missing podman are OSErrors
        return


def get_all_task_states(
    project_name: str,
    tasks: list[TaskMeta],
) -> dict[str, str | None] | None:
    """Map each task to its live container state via a single batch query.

    Args:
        project_name: The project whose containers to query.
        tasks: List of ``TaskMeta`` instances (must have ``task_id`` and ``mode``).

    Returns:
        ``{task_id: container_state_or_None}`` dict, or ``None`` when the
        batch query itself failed (podman missing, or ``podman ps`` erroring
        on storage-lock contention with a concurrent build).  A failure must
        stay distinguishable from "these containers don't exist", or every
        task degrades to "not found" while the runtime is busy (#1134).

    Settles the exit code of every finished headless run it sees, in place
    on *tasks* — see [`settle_run_exit_code`][terok.lib.orchestration.tasks.query.settle_run_exit_code].
    """
    # Use PodmanRuntime directly: this is a `podman ps` enumeration that
    # doesn't differ across OCI runtimes.
    from terok.lib.integrations.sandbox import PodmanRuntime

    container_states = PodmanRuntime().container_states(project_name)
    if container_states is None:
        return None
    result: dict[str, str | None] = {}
    for t in tasks:
        if t.mode:
            state = container_states.get(container_name(project_name, t.mode, str(t.task_id)))
            settle_run_exit_code(project_name, t, state)
            result[str(t.task_id)] = state
        else:
            result[str(t.task_id)] = None
    return result


class ContainerEventStream(Protocol):
    """Structural type for a podman container-event subscription.

    Matches ``terok_sandbox``'s ``PodmanEventStream``: a closable iterator of
    container lifecycle events.  Declared here so consumers (the TUI poller)
    needn't import the backend type, and so the contract is the minimum a
    consumer relies on — iterate, then ``close()`` to terminate the child.
    """

    def __iter__(self) -> Iterator[Any]:
        """Yield lifecycle events as they arrive (blocks between events)."""
        ...

    def close(self) -> None:
        """Terminate the subscription and unblock a parked consumer."""
        ...


def container_event_stream(project_name: str) -> ContainerEventStream | None:
    """Subscribe to live podman container events for *project_name*, or ``None``.

    The push-based companion to
    [`get_all_task_states`][terok.lib.orchestration.tasks.query.get_all_task_states]:
    a closable iterator of lifecycle events for the project's containers, so a
    watcher reacts to a container starting / dying instead of polling
    ``podman ps``.  Returns ``None`` when the subscription can't be opened (no
    ``podman`` on PATH, or a non-podman runtime); the caller then leans on the
    periodic resync.
    """
    from terok.lib.integrations.sandbox import PodmanRuntime

    try:
        events = getattr(PodmanRuntime(), "events", None)
        return events(project_name) if callable(events) else None
    except Exception:  # noqa: BLE001 - podman absent / subscribe failed; resync covers it
        return None


def task_list(
    project_name: str,
    *,
    status: str | None = None,
    mode: str | None = None,
) -> None:
    """List tasks for a project, optionally filtered by status or mode.

    Status is computed live from podman container state + task metadata.
    """
    tasks = get_tasks(project_name)

    # Pre-filter by mode before the podman query to reduce work
    if mode:
        tasks = [t for t in tasks if t.mode == mode]

    if not tasks:
        print("No tasks found")
        return

    # Batch-query podman for all container states in one call.  A one-shot
    # listing has no last-known state to fall back on, so a failed query is
    # an error — not a page of bogus "not found" rows.
    live_states = get_all_task_states(project_name, tasks)
    if live_states is None:
        raise SystemExit("Container runtime unavailable — cannot query container states.")
    for t in tasks:
        t.container_state = live_states.get(t.task_id)

    # Filter by effective status (computed live)
    if status:
        tasks = [t for t in tasks if effective_status(t) == status]

    if not tasks:
        print("No tasks found")
        return

    for t in tasks:
        t_status = effective_status(t)
        extra = []
        if t.mode:
            extra.append(f"mode={t.mode}")
        if t.web_port:
            extra.append(f"port={t.web_port}")
        if t.work_status:
            extra.append(f"work={sanitize_tty(t.work_status)}")
        extra_s = f" [{'; '.join(extra)}]" if extra else ""
        print(f"- {t.task_id}: {t.name} {t_status}{extra_s}")


__all__ = [
    "ContainerEventStream",
    "TaskMeta",
    "container_event_stream",
    "get_all_task_states",
    "get_task_container_state",
    "get_task_meta",
    "get_tasks",
    "lookup_container_by_pt",
    "settle_run_exit_code",
    "task_list",
]
