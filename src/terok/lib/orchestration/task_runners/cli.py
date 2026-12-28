# SPDX-FileCopyrightText: 2025 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Interactive CLI task runner.

``task_run_cli`` launches a detached CLI-mode container and waits for
its readiness marker before printing login instructions.  It only ever
creates: bringing an existing container back is ``task restart``'s job
([`ensure_task_running`][terok.lib.orchestration.task_runners.restart.ensure_task_running]).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ...core import runtime as _rt
from ...core.projects import load_project
from ...core.setup import validate_host_setup
from ...util.ansi import green as _green, red as _red, supports_color as _supports_color
from ...util.logging_utils import _log_debug, timed_phase
from ..environment import build_task_env_and_volumes
from ..hooks import run_hook
from ..tasks import (
    container_name,
    load_task_meta,
    write_task_state,
)
from .config import _apply_unrestricted_env, _launch_unrestricted, _prepare_agent_config
from .container import (
    _assert_running,
    _launch_lock,
    _preflight_launch_image,
    _print_login_instructions,
    _refuse_existing_container,
    _repeat_startup_warnings,
    _run_container,
)
from .shield import _apply_shield_policy

if TYPE_CHECKING:
    from ...core.project_model import ProjectConfig
    from .container import _LaunchImage


def task_run_cli(
    project_name: str,
    task_id: str,
    unrestricted: bool | None = None,
    debug: bool = False,
) -> None:
    """Launch a CLI-mode task container and wait for its readiness marker.

    Record the container mode on creation, then readiness separately.
    """
    project = load_project(project_name)
    validate_host_setup()
    with _launch_lock(project, task_id):
        _launch_cli(project, task_id, unrestricted, debug)


def _launch_cli(
    project: ProjectConfig,
    task_id: str,
    unrestricted: bool | None,
    debug: bool,
    *,
    image: _LaunchImage | None = None,
) -> None:
    """Prepare and start a CLI container while holding the task's launch reservation."""
    project_name = project.name
    _, meta_path = load_task_meta(project.name, task_id, "cli")

    cname = container_name(project.name, "cli", task_id)
    _log_debug(f"cli run: start project={project.name} task={task_id} cname={cname}")
    # One resolve per launch — vault-expensive under krun.
    runtime = _rt.resolve_runtime(project)
    _refuse_existing_container(runtime, project.name, cname, task_id)
    image_id, roster = image or _preflight_launch_image(project, runtime)

    # Resolve layered agent config (global → project → CLI overrides)
    agent_config_dir = _prepare_agent_config(project, project_name, task_id, roster=roster)
    env, volumes, egress, broker_context = build_task_env_and_volumes(
        project, task_id, agent_config_dir=agent_config_dir, roster=roster
    )

    meta, _ = load_task_meta(project.name, task_id, "cli")
    unrestricted = _launch_unrestricted(project, meta, unrestricted)
    meta["unrestricted"] = unrestricted
    meta["debug"] = debug
    write_task_state(meta_path, meta)
    if unrestricted:
        _apply_unrestricted_env(env)

    # Run detached and keep the container alive so users can exec into it later
    # Note: We intentionally do NOT use --rm so containers persist after stopping.
    # This allows `task restart` to quickly resume stopped containers.
    task_dir = project.tasks_root / str(task_id)
    run_hook(
        "pre_start",
        project.hook_pre_start,
        project_name=project.name,
        task_id=task_id,
        mode="cli",
        cname=cname,
        task_dir=task_dir,
        meta_path=meta_path,
    )
    startup_warnings = _run_container(
        cname=cname,
        image=image_id,
        env=env,
        volumes=volumes,
        project=project,
        task_id=task_id,
        task_dir=task_dir,
        # Ensure init runs and then keep the container alive even without a TTY
        # init-ssh-and-repo.sh now prints a readiness marker we can watch for
        command=["bash", "-lc", "init-ssh-and-repo.sh && echo __CLI_READY__ && tail -f /dev/null"],
        allow_debugger=debug,
        egress=egress,
        broker_context=broker_context,
    )
    # Even if initialization exits immediately, restart must know the
    # mode of the retained container. Readiness is a separate milestone.
    meta, _ = load_task_meta(project.name, task_id, "cli")
    meta["mode"] = "cli"
    write_task_state(meta_path, meta)
    _apply_shield_policy(project, cname, task_dir, is_restart=False)
    run_hook(
        "post_start",
        project.hook_post_start,
        project_name=project.name,
        task_id=task_id,
        mode="cli",
        cname=cname,
        task_dir=task_dir,
        meta_path=meta_path,
    )

    # Stream initial logs until ready marker is seen (or timeout), then detach
    with timed_phase(f"launch[{cname}]: stream init logs"):
        runtime.container(cname).stream_initial_logs(
            ready_check=lambda line: "__CLI_READY__" in line or ">> init complete" in line,
            timeout_sec=60.0,
        )

    # Verify the container is still alive after log streaming
    _assert_running(project, cname)
    run_hook(
        "post_ready",
        project.hook_post_ready,
        project_name=project.name,
        task_id=task_id,
        mode="cli",
        cname=cname,
        task_dir=task_dir,
        meta_path=meta_path,
    )

    meta, _ = load_task_meta(project.name, task_id, "cli")
    meta["ready_at"] = datetime.now(UTC).isoformat()
    write_task_state(meta_path, meta)

    color_enabled = _supports_color()
    print(
        f"\nCLI container is running in the background.\n- Name:     {_green(cname, color_enabled)}"
    )
    _print_login_instructions(project.name, task_id, cname, color_enabled)
    print(f"- To stop:  {_red(f'podman stop {cname}', color_enabled)}\n")
    _repeat_startup_warnings(startup_warnings)


__all__ = [
    "task_run_cli",
]
