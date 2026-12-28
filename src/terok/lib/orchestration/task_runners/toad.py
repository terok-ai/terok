# SPDX-FileCopyrightText: 2025 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Toad web-TUI task runner.

``task_run_toad`` launches the Toad multi-agent TUI behind Caddy for
token-gated browser access.  It only ever creates — an existing toad
container comes back through ``task restart``'s ladder, which consumes
the token/URL helpers here (``_ensure_toad_token``, ``_toad_browser_url``,
``_rehydrate_toad_token``).
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from terok_util import write_untrusted_text

from terok.lib.integrations.executor import agent_input_dir

from ...core import runtime as _rt
from ...core.config import get_public_host
from ...core.projects import load_project
from ...core.setup import validate_host_setup
from ...util.ansi import (
    blue as _blue,
    green as _green,
    hyperlink as _hyperlink,
    red as _red,
    supports_color as _supports_color,
    yellow as _yellow,
)
from ...util.logging_utils import timed_phase
from ...util.net import is_loopback_host, require_cleartext_opt_in, url_host
from ..environment import build_task_env_and_volumes
from ..hooks import run_hook
from ..ports import assign_web_port
from ..tasks import (
    container_name,
    load_task_meta,
    write_task_state,
)
from .config import _apply_unrestricted_env, _launch_unrestricted, _prepare_agent_config
from .container import (
    _launch_lock,
    _preflight_launch_image,
    _refuse_existing_container,
    _repeat_startup_warnings,
    _run_container,
)
from .shield import _apply_shield_policy

if TYPE_CHECKING:
    from pathlib import Path

    from ...core.project_model import ProjectConfig
    from .container import _LaunchImage

_LOCALHOST = "127.0.0.1"
_TOAD_PUBLIC_PORT = 8080
"""Port that Caddy binds inside the container — the one podman publishes."""
_TOAD_INTERNAL_PORT = 8081
"""Loopback port that toad binds inside the container — reached only via Caddy."""
_TOAD_TOKEN_FILE_NAME = "toad.token"  # nosec B105 - filename, not a credential


def _ensure_toad_token(agent_config_dir: Path, existing: str | None = None) -> str:
    """Publish Caddy's host-authored token in the task's read-only input directory."""
    token = existing or secrets.token_urlsafe(32)
    write_untrusted_text(agent_input_dir(agent_config_dir.parent) / _TOAD_TOKEN_FILE_NAME, token)
    return token


def _toad_browser_url(public_host: str, port: int, token: str) -> str:
    """Return the first-hit URL that seeds the Caddy-set auth cookie."""
    return f"http://{url_host(public_host)}:{port}/?token={token}"


def _agent_config_dir(project: ProjectConfig, task_id: str) -> Path:
    """Return the agent-config mount path for *task_id* under *project*."""
    return project.tasks_root / str(task_id) / "agent-config"


def _rehydrate_toad_token(project: ProjectConfig, task_id: str, meta: dict, cname: str) -> str:
    """Saved toad token from *meta*, rewritten to ``agent-inputs/toad.token``.

    The file may have been cleaned up between runs even when the token
    persists in metadata; rewriting on every reuse is cheap insurance.
    """
    saved_token = meta.get("web_token")
    if not isinstance(saved_token, str):
        raise SystemExit(
            f"Existing toad container {cname} has no saved web_token in metadata "
            f"(created before the Caddy auth gate landed).  Re-create the task."
        )
    _ensure_toad_token(_agent_config_dir(project, task_id), existing=saved_token)
    return saved_token


def task_run_toad(
    project_name: str,
    task_id: str,
    unrestricted: bool | None = None,
    debug: bool = False,
) -> None:
    """Launch the Toad multi-agent TUI behind Caddy for token-gated browser access.

    Same CLI image as interactive tasks, but the container entrypoint is
    ``terok-toad-entry``: it starts Caddy on the published port, toad on
    an internal loopback port, and emits ``TEROK_READY`` once both are
    listening.  Caddy enforces the per-task token (see
    `_ensure_toad_token`) on every request.
    """
    project = load_project(project_name)
    validate_host_setup()
    with _launch_lock(project, task_id):
        _launch_toad(project, task_id, unrestricted, debug)


def _launch_toad(
    project: ProjectConfig,
    task_id: str,
    unrestricted: bool | None,
    debug: bool,
    *,
    image: _LaunchImage | None = None,
) -> None:
    """Prepare the token and launch Toad while holding the task's launch reservation."""
    project_name = project.name
    _, meta_path = load_task_meta(project.name, task_id, "toad")

    cname = container_name(project.name, "toad", task_id)
    # One resolve per launch — vault-expensive under krun.
    runtime = _rt.resolve_runtime(project)
    _refuse_existing_container(runtime, project.name, cname, task_id)
    image_id, roster = image or _preflight_launch_image(project, runtime)

    public = get_public_host()
    require_cleartext_opt_in(public.base, what="The task web link, token included,")
    host = public.for_task(project.name, task_id)

    # New container — allocate a fresh port.
    port = assign_web_port(project.name, task_id)

    agent_config_dir = _prepare_agent_config(project, project_name, task_id, roster=roster)
    env, volumes, egress, broker_context = build_task_env_and_volumes(
        project, task_id, agent_config_dir=agent_config_dir, roster=roster
    )

    # Environment assembly may have persisted the first gate token.
    meta, _ = load_task_meta(project.name, task_id, "toad")
    meta["web_port"] = port
    token = _ensure_toad_token(agent_config_dir)
    meta["web_token"] = token

    env["TOAD_PUBLIC_PORT"] = str(_TOAD_PUBLIC_PORT)
    env["TOAD_INTERNAL_PORT"] = str(_TOAD_INTERNAL_PORT)

    unrestricted = _launch_unrestricted(project, meta, unrestricted)
    if unrestricted:
        _apply_unrestricted_env(env)

    # Publish on the loopback address behind the link, so the URL we print
    # reaches the container (``::1`` stays ``[::1]``, ``127.0.0.2`` stays
    # itself, a name under ``.localhost`` resolves to ``127.0.0.1``).  LAN
    # exposure goes to ``0.0.0.0``.  The address is recorded with the task:
    # ``podman start`` replays it, so a restart has to apply the same
    # cleartext policy to it.
    if not is_loopback_host(public.base):
        bind_addr = "0.0.0.0"  # nosec B104
    elif public.base.lower() == "localhost":
        bind_addr = _LOCALHOST
    else:
        bind_addr = url_host(public.base.strip("[]"))

    meta["unrestricted"] = unrestricted
    meta["debug"] = debug
    meta["web_bind"] = bind_addr
    write_task_state(meta_path, meta)

    task_dir = project.tasks_root / str(task_id)
    # ``terok-toad-entry`` (from the caddy/toad roster entries) owns the
    # in-container choreography: it starts Caddy on ``_TOAD_PUBLIC_PORT``,
    # launches toad on loopback ``_TOAD_INTERNAL_PORT``, waits for both to
    # bind, and emits the ``TEROK_READY`` readiness marker.
    toad_cmd = f"terok-toad-entry --public-url http://{url_host(host)}:{port} /workspace"
    run_hook(
        "pre_start",
        project.hook_pre_start,
        project_name=project.name,
        task_id=task_id,
        mode="toad",
        cname=cname,
        web_port=port,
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
        extra_args=["-p", f"{bind_addr}:{port}:{_TOAD_PUBLIC_PORT}"],
        command=["bash", "-lc", toad_cmd],
        allow_debugger=debug,
        egress=egress,
        broker_context=broker_context,
    )
    # The token must precede launch. The mode records that a container
    # actually launched, so an interrupted first attach can still retry.
    meta, _ = load_task_meta(project.name, task_id, "toad")
    meta["mode"] = "toad"
    write_task_state(meta_path, meta)
    _apply_shield_policy(project, cname, task_dir, is_restart=False)
    run_hook(
        "post_start",
        project.hook_post_start,
        project_name=project.name,
        task_id=task_id,
        mode="toad",
        cname=cname,
        web_port=port,
        task_dir=task_dir,
        meta_path=meta_path,
    )

    def _toad_ready(line: str) -> bool:
        """Return True when the supervisor wrapper reports both listeners are up."""
        return "TEROK_READY" in line

    with timed_phase(f"launch[{cname}]: stream init logs"):
        ready = runtime.container(cname).stream_initial_logs(
            ready_check=_toad_ready,
            timeout_sec=None,
        )

    if not ready or not runtime.container(cname).running:
        print(f"Toad failed to start. Check logs: podman logs {cname}")
        raise SystemExit(1)

    run_hook(
        "post_ready",
        project.hook_post_ready,
        project_name=project.name,
        task_id=task_id,
        mode="toad",
        cname=cname,
        web_port=port,
        task_dir=task_dir,
        meta_path=meta_path,
    )

    meta, _ = load_task_meta(project.name, task_id, "toad")
    meta["ready_at"] = datetime.now(UTC).isoformat()
    write_task_state(meta_path, meta)

    color_enabled = _supports_color()
    url = _toad_browser_url(host, port, token)
    print(
        f"\n>> Toad is serving."
        f"\n- Name: {_green(cname, color_enabled)}"
        f"\n- URL:  {_hyperlink(_blue(url, color_enabled), url, enabled=color_enabled)}"
        f"\n- Logs: {_yellow(f'podman logs -f {cname}', color_enabled)}"
        f"\n- Stop: {_red(f'podman stop {cname}', color_enabled)}"
    )
    _repeat_startup_warnings(startup_warnings)


__all__ = [
    "task_run_toad",
]
