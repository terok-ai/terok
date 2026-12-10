# SPDX-FileCopyrightText: 2025 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""The make-it-running ladder for task containers.

Two entry points share one ladder: ``task_restart`` (stop if running,
then start) and ``ensure_task_running`` (report if running, otherwise
start).  The start itself resumes the existing container when possible
and recreates it in place through the launch-only mode runners when
not.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

from terok.lib.integrations.executor import (
    InputProtocolMismatch,
    require_image_input_protocol,
    require_task_input_protocol,
)
from terok.lib.integrations.sandbox import (
    BUNDLE_VERSION,
    WaylandRecreationRequired,
    load_sidecar,
    resolve_container_shield_version,
)

from ...core import runtime as _rt
from ...core.config import get_public_host, get_vault_bypass, is_experimental, make_sandbox_config
from ...core.images import project_cli_image
from ...core.projects import load_project
from ...core.setup import validate_host_setup
from ...util.ansi import (
    blue as _blue,
    green as _green,
    hyperlink as _hyperlink,
    supports_color as _supports_color,
    yellow as _yellow,
)
from ...util.host_cmd import WORKSPACE_DANGEROUS_DIRNAME
from ...util.net import ALLOW_CLEARTEXT_ENV, cleartext_allowed, require_cleartext_opt_in
from ..environment import confirm_leaked_credentials
from ..hooks import run_hook
from ..ports import assign_web_port, release_web_port
from ..tasks import container_name, load_task_meta
from .cli import task_run_cli
from .container import (
    _assert_running,
    _podman_start,
    _print_login_instructions,
    _repeat_startup_warnings,
    _require_wayland_experimental,
    _sandbox,
)
from .shield import _apply_shield_policy, _refresh_shield_tiers
from .toad import _rehydrate_toad_token, _toad_browser_url, task_run_toad

if TYPE_CHECKING:
    from terok.lib.integrations.sandbox import Container, ContainerInspection, ContainerRuntime

    from ...core.project_model import ProjectConfig

_WORKSPACE_MOUNT = "/workspace"


def task_restart(project_name: str, task_id: str, *, fresh: bool = False) -> None:
    """Bring a task's container back to running: stop if running, then start.

    The start is a best-effort ladder.  First rung: resume the existing
    container in place — kept as-is even when the project image was
    rebuilt underneath it, so a long-running task keeps its in-container
    state.  A stale image is only *warned* about, not acted on (see
    ``_warn_if_stale_image``).
    When the resume rung is gone — the container no longer exists or
    podman refuses to start it — recreate the container through the
    normal launch path: same task and container name, host-backed workspace reused
    as-is (never re-seeded), project config re-read, the task's
    persistent gate token reused (the workspace's origin URL embeds it,
    so it must survive the recreate), per-task settings carried over
    from the saved metadata.

    *fresh* skips straight to the recreate rung — the explicit
    "recreate + restart" that picks up a rebuilt image, upgrading a task
    that a plain restart deliberately left on its old image.

    Recreation warns when the retained workspace is not backed by the task's
    host directory: container-only changes are discarded, not exported. Sealed
    mode does not add confirmation or block the operator's restart workflow.

    Headless tasks (mode ``run``) only ever take the resume rung:
    recreating one would replay its original prompt against the
    workspace.
    """
    _make_running(project_name, task_id, bounce=True, fresh=fresh)


def ensure_task_running(
    project_name: str,
    task_id: str,
    *,
    mode: str | None = None,
    unrestricted: bool | None = None,
) -> None:
    """Bring a task to running without bouncing it.

    The attach flavor of the restart ladder: already running → report
    how to reach it; stopped → resume; container gone → launch through
    the mode runner.  *mode* overrides the task's recorded mode — an
    attach picks the interface, and a first attach on a fresh task
    records it.  *unrestricted* seeds a launch; a resume keeps the
    existing container as-is.
    """
    _make_running(
        project_name,
        task_id,
        bounce=False,
        fresh=False,
        mode_override=mode,
        unrestricted=unrestricted,
    )


def _make_running(
    project_name: str,
    task_id: str,
    *,
    bounce: bool,
    fresh: bool,
    mode_override: str | None = None,
    unrestricted: bool | None = None,
) -> None:
    """The shared ladder behind both entry points.

    *bounce* is the only fork: a restart stops a running container first,
    an ensure reports it and returns.  Everything below — resume, the
    recreate fallbacks, the headless refusal — is identical.
    """
    project = load_project(project_name)
    validate_host_setup()
    meta, meta_path = load_task_meta(project.name, task_id)

    mode = mode_override or meta.get("mode")
    if not mode:
        raise SystemExit(f"Task {task_id} has never been run (no mode set)")

    cname = container_name(project.name, mode, task_id)
    runtime = _rt.resolve_runtime(project)
    container = runtime.container(cname)
    inspection = _inspect_container(container)
    container_state = inspection.state if inspection is not None else None

    reason = _recreate_reason(container, inspection, fresh=fresh)

    if not bounce and container_state == "running" and reason is None:
        # Ensure never disturbs a live container — stale image or not.
        _validate_restart_preconditions(project, task_id, mode, meta, cname)
        print(f"Task {task_id} is already running: {_green(cname, _supports_color())}")
        _print_reach_footer(project, task_id, mode, cname, meta)
        return

    if bounce:
        print(f"Restarting task {project_name}/{task_id} ({mode})...")

    # Either rung is refused here, before anything is disturbed: a resume
    # must be able to keep its desktop grant and republish only where the
    # cleartext policy allows, a replacement needs its image.
    if reason is None:
        if mode == "toad":
            _require_retained_publication_allowed(task_id, meta)
        _preflight_retained_desktop(project, cname)
    elif mode != "run":
        _preflight_replacement_image(project, runtime)

    if container_state is not None:
        _validate_restart_preconditions(project, task_id, mode, meta, cname)
    elif isinstance(meta.get("web_port"), int):
        # Best-effort pin: keep the task's port stable across a recreate
        # when it is still free; the launch path reuses the claim.  A
        # lost port is no reason to refuse — the relaunch just moves.
        assign_web_port(project.name, task_id, preferred=meta["web_port"])

    if reason is None:
        # The resume rung replays the existing shield bundle and sidecar, so
        # it gates on the bundle version — a recreate builds a fresh bundle
        # and must never be blocked by a stale one — and refreshes both from
        # the current roster/config before anything is torn down.
        _refresh_before_resume(project, cname, project.tasks_root / str(task_id), runtime=runtime)
        if container_state == "running":
            _stop_running_container(project, task_id, mode, cname, meta_path)
        reason = _resume_failure_reason(project, task_id, mode, cname, meta, meta_path, runtime)
        if reason is None:
            return

    _recreate_in_place(
        project, task_id, mode, cname, meta, meta_path, reason, unrestricted=unrestricted
    )


def _resume_failure_reason(
    project: ProjectConfig,
    task_id: str,
    mode: str,
    cname: str,
    meta: dict,
    meta_path: Path,
    runtime: ContainerRuntime,
) -> str | None:
    """Resume the retained container or preflight its replacement after a failed start."""
    try:
        _start_and_report_restart(project, task_id, mode, cname, meta, meta_path)
    except SystemExit as exc:
        if isinstance(exc.__cause__, WaylandRecreationRequired):
            raise
        if mode != "run":
            _preflight_replacement_image(project, runtime)
        return str(exc) or "podman start failed"
    return None


def _require_retained_publication_allowed(task_id: str, meta: dict) -> None:
    """Apply the cleartext policy to the address a resumed toad container republishes.

    ``podman start`` replays the publication the container was created
    with; the task's ``web_bind`` records it.  A record from before the
    address was recorded cannot be shown to stay on loopback, so it is
    resumed only under the opt-in; a recreation publishes where the public
    host points now.
    """
    bind = meta.get("web_bind")
    if bind:
        require_cleartext_opt_in(str(bind), what="The task web link, token included,")
    elif not cleartext_allowed():
        raise SystemExit(
            f"Task {task_id}'s toad container predates the recorded publication address, so "
            "it cannot be shown to stay on loopback.  Recreate it with --recreate to publish "
            f"where TEROK_PUBLIC_HOST points now, or set {ALLOW_CLEARTEXT_ENV}=1 to resume it "
            "as published."
        )


def _inspect_container(container: Container) -> ContainerInspection | None:
    """Observe retained state without mistaking runtime failures for absence."""
    try:
        return container.inspect()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc


def _warn_container_only_workspace(
    project: ProjectConfig, task_id: str, inspection: ContainerInspection | None
) -> None:
    """Explain discarded container-only work without gating an opted-in isolation mode."""
    if inspection is None:
        return
    expected = project.tasks_root / str(task_id) / WORKSPACE_DANGEROUS_DIRNAME
    backing = [
        Path(source) for source, destination in inspection.mounts if destination == _WORKSPACE_MOUNT
    ]
    if backing != [expected]:
        print(
            _yellow(
                f"Warning: recreating task {task_id} will discard container-only workspace changes. "
                f"Its retained workspace is not backed by {expected}. "
                "Sealed workspaces are not exported automatically.",
                _supports_color(),
            ),
            file=sys.stderr,
        )


def _preflight_replacement_image(project: ProjectConfig, runtime: ContainerRuntime) -> None:
    """Reject disabled desktop access or obsolete images before recreating a task."""
    _require_wayland_experimental(project.wayland)
    try:
        require_image_input_protocol(runtime.image(project_cli_image(project.name)))
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc


def _preflight_retained_desktop(project: ProjectConfig, cname: str) -> None:
    """Refuse a resume that cannot keep its desktop grant, before anything is disturbed.

    Every path that starts an existing container runs this first, ahead of
    the steps that rewrite its inputs or stop it.  The saved mode — not the
    project's current selection — needs today's experimental opt-in, and the
    sandbox must still be able to verify the grant the container retains.
    """
    _require_saved_wayland_experimental(cname)
    try:
        _sandbox(project).wayland_preflight(cname)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc


def _require_saved_wayland_experimental(cname: str) -> None:
    """Hold a retained desktop grant to the opt-in; an unreadable one fails closed."""
    if is_experimental():
        return
    sidecar_path = make_sandbox_config().sidecar_path(cname)
    if not sidecar_path.exists():
        return
    if (sidecar := load_sidecar(sidecar_path)) is None:
        raise SystemExit(
            "Cannot verify saved Wayland mode: supervisor sidecar is invalid. "
            "Repair the sidecar or explicitly recreate the task."
        )
    _require_wayland_experimental(sidecar.wayland.mode)


def _refresh_before_resume(
    project: ProjectConfig, cname: str, task_dir: Path, *, runtime: ContainerRuntime
) -> None:
    """Bring an existing container's start-time inputs up to today's config, before it starts.

    ``podman start`` replays what the container was created with: its shield
    bundle (the tiers, the overrides and their expiry dates) and its
    supervisor sidecar (the clearance mode).  So every path that starts an
    existing container — the resume rung, a headless follow-up — runs this
    first: the bundle-version gate (a stale bundle would fail closed at
    start), the tier refresh (a shortened or deleted override must not be
    replayed from the old bundle), and the clearance-mode refresh.  Raises
    ``SystemExit`` from the gate or the tier refresh, with the container
    untouched; the clearance refresh only warns.
    """
    try:
        require_task_input_protocol(runtime.container(cname))
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc
    _validate_shield_bundle_version(cname)
    _refresh_shield_tiers(project, cname, task_dir)
    _refresh_clearance_mode(project, cname)


def _refresh_clearance_mode(project: ProjectConfig, cname: str) -> None:
    """Set the clearance mode the resumed container starts under from current config.

    ``services.clearance`` reaches the container's supervisor only through
    its sidecar, which every start re-reads but nothing else rewrites — so
    without this, a project switched to ``off`` would keep prompting, and
    keep a verdict path that can widen the firewall, until the task is
    re-created.  It sits beside the shield tier refresh for the same reason:
    a plain restart applies today's config.  A runtime mute or unmute does
    not survive it; the restart returns the task to the project's mode.

    Advisory rather than fatal: the shield refuses what it refuses under
    every mode, so a sidecar that cannot be rewritten (gone, foreign, not
    JSON) costs the change, not the restart.  The task then starts in the
    mode it last had, and the warning says how to apply the new one.
    """
    try:
        _sandbox(project).clearance_refresh(cname, clearance=project.clearance)
    except (OSError, ValueError) as exc:
        print(
            _yellow(
                f"Warning: could not apply services.clearance {project.clearance!r} to "
                f"{cname}: {exc}\n"
                f"  The task keeps the clearance mode it last started with; recreate it "
                f"to apply the new one (TUI: R;  CLI: terok task restart --recreate).",
                _supports_color(),
            ),
            file=sys.stderr,
        )


def _recreate_reason(
    container: Container, inspection: ContainerInspection | None, *, fresh: bool
) -> str | None:
    """First reason the resume rung can't be taken, or ``None`` to resume.

    Image drift is deliberately *not* a reason: a plain restart keeps a
    long-running task's container as-is and only warns about the stale
    image (see ``_warn_if_stale_image``).
    Picking up a rebuilt image is the explicit job of *fresh* — the
    "recreate + restart" the caller asked for.
    """
    if inspection is not None:
        try:
            require_task_input_protocol(container, inspection=inspection)
        except InputProtocolMismatch as exc:
            return str(exc)
        except RuntimeError as exc:
            raise SystemExit(str(exc)) from exc
    if fresh:
        return "recreate requested"
    if inspection is None:
        return "the container no longer exists"
    return None


def _warn_if_stale_image(project: ProjectConfig, task_id: str, mode: str, cname: str) -> None:
    """Print a highlighted warning when a resumed container's image is stale.

    A plain restart keeps the existing container even when the project
    image was rebuilt underneath it — long-running tasks depend on their
    in-container state and prefer stability over an upgrade.  This makes
    the reuse a *visible* choice rather than silent staleness: it names
    the drift and points at the recreate + restart that would pick up the
    new image.  Headless tasks (mode ``run``) are skipped — they have no
    recreate rung to point at.
    """
    if mode == "run":
        return
    drift = _image_drift(project, cname)
    if drift is None:
        return
    print(
        _yellow(
            f"Warning: task {task_id} restarted on an OUTDATED image ({drift}).\n"
            f"  The container was reused as-is.  Recreate + restart to upgrade it "
            f"to the rebuilt image (TUI: R;  CLI: terok task restart --recreate).",
            _supports_color(),
        )
    )


def _image_drift(project: ProjectConfig, cname: str) -> str | None:
    """Detect a container whose image no longer matches the project image.

    Compares image IDs, not tags: a rebuild moves the tag to a new ID
    while the existing container keeps pointing at the old one — exactly
    the situation where a plain start would resurrect stale tooling.
    When either ID is unavailable the probe abstains rather than block
    the resume.
    """
    runtime = _rt.resolve_runtime(project)
    current = runtime.container(cname).image
    expected = runtime.image(project_cli_image(project.name))
    if current is None or expected is None:
        return None
    current_id, expected_id = current.id, expected.id
    if current_id and expected_id and current_id != expected_id:
        return "the project image was rebuilt since this container was created"
    return None


def _validate_shield_bundle_version(cname: str) -> None:
    """Refuse to resume a container whose shield bundle doesn't match this terok.

    The shield OCI hook fails closed on a bundle-version mismatch at start;
    catching it here — *before* the running container is stopped — lets the
    operator act instead of stranding a half-torn-down service.  Only the
    paths that start an existing container call this — the resume rung and
    a headless follow-up, through ``_refresh_before_resume``: a recreate
    builds a fresh bundle, and ensure on an already-running container
    touches nothing.  An unreadable version
    (unshielded container, podman unreachable) is skipped: the hook, or the
    absence of shielding, decides.  The message stays direction-neutral —
    a *newer* bundle than this terok (a downgrade) has the opposite remedy
    of an older one.
    """
    version = resolve_container_shield_version(cname)
    if version is not None and version != BUNDLE_VERSION:
        raise SystemExit(
            f"Container {cname} carries shield bundle v{version}; this terok ships "
            f"v{BUNDLE_VERSION}, so a resumed container would fail closed at start.  "
            f"Re-create the task (terok task restart --recreate) to build a v{BUNDLE_VERSION} "
            f"bundle, or run the terok version that created it.  A running container keeps "
            f"running untouched until then."
        )


def _validate_restart_preconditions(
    project: ProjectConfig, task_id: str, mode: str, meta: dict, cname: str
) -> None:
    """Validate what would fail the restart *before* the container is stopped.

    Taking down a working service only to then error out is worse than
    refusing to stop: re-claim the saved web port and rehydrate the toad
    token here, raising ``SystemExit`` if either is no longer viable.  The
    port claim also pins the recreate rung to the saved port — the registry
    hands the same claim back to the launch path.  (The shield bundle-version
    gate is *not* here: it guards only the paths that start an existing
    container and so replay its bundle — the resume rung and a headless
    follow-up.)
    """
    web_port = meta.get("web_port")
    if isinstance(web_port, int):
        actual = assign_web_port(project.name, task_id, preferred=web_port)
        if actual != web_port:
            release_web_port(project.name, task_id)
            raise SystemExit(
                f"Port {web_port} for {project.name}/{task_id} is no longer available "
                f"(got {actual}).  Re-create the task to use the new port."
            )
    if mode == "toad":
        _rehydrate_toad_token(project, task_id, meta, cname)


def _stop_running_container(
    project: ProjectConfig,
    task_id: str,
    mode: str,
    cname: str,
    meta_path: Path,
    *,
    timeout: int | None = None,
    fatal: bool = True,
) -> None:
    """Stop the running task container, then fire its ``post_stop`` hook.

    *timeout* overrides the project's graceful-shutdown grace period.
    With *fatal* (the default) a failed stop aborts via ``SystemExit``
    — right for the resume rung, which wants this same container back.
    The recreate rung passes ``fatal=False``: the container is
    force-removed right after, so a wedged stop is worth a warning,
    not an abort.
    """
    try:
        _rt.resolve_runtime(project).container(cname).stop(
            timeout=project.shutdown_timeout if timeout is None else timeout
        )
    except FileNotFoundError:
        raise SystemExit("podman not found; please install podman")
    except RuntimeError as exc:
        if fatal:
            raise SystemExit(f"Failed to stop container: {exc}")
        print(_yellow(f"Stop did not finish cleanly ({exc}); removing anyway", _supports_color()))
    run_hook(
        "post_stop",
        project.hook_post_stop,
        project_name=project.name,
        task_id=task_id,
        mode=mode,
        cname=cname,
        task_dir=project.tasks_root / str(task_id),
        meta_path=meta_path,
    )


def _start_and_report_restart(
    project: ProjectConfig, task_id: str, mode: str, cname: str, meta: dict, meta_path: Path
) -> None:
    """Start the (stopped) container, apply shield policy, print how to reach it."""
    task_dir = project.tasks_root / str(task_id)
    startup_warnings = _podman_start(project, cname)
    _assert_running(project, cname)
    run_hook(
        "post_start",
        project.hook_post_start,
        project_name=project.name,
        task_id=task_id,
        mode=mode,
        cname=cname,
        task_dir=task_dir,
        meta_path=meta_path,
    )
    _apply_shield_policy(project, cname, task_dir, is_restart=True)

    _warn_if_stale_image(project, task_id, mode, cname)
    print(f"Restarted task {task_id}: {_green(cname, _supports_color())}")
    _print_reach_footer(project, task_id, mode, cname, meta)
    _repeat_startup_warnings(startup_warnings)


def _print_reach_footer(
    project: ProjectConfig, task_id: str, mode: str, cname: str, meta: dict
) -> None:
    """Print how to reach a running container: login command or toad URL."""
    color_enabled = _supports_color()
    if mode == "cli":
        _print_login_instructions(project.name, task_id, cname, color_enabled)
    elif mode == "toad":
        port = meta.get("web_port")
        token = meta.get("web_token")
        if isinstance(port, int) and isinstance(token, str):
            url = _toad_browser_url(get_public_host().for_task(project.name, task_id), port, token)
            print(f"Toad: {_hyperlink(_blue(url, color_enabled), url, enabled=color_enabled)}")


def _recreate_in_place(
    project: ProjectConfig,
    task_id: str,
    mode: str,
    cname: str,
    meta: dict,
    meta_path: Path,
    reason: str,
    *,
    unrestricted: bool | None = None,
) -> None:
    """Tear the old container down and relaunch the task into the same name.

    The mode runner's launch path re-reads project config and reuses the
    task's persistent gate token; a host-backed workspace is reused as-is — with no
    new-task marker the init script fetches without resetting — and the task's
    ``unrestricted`` choice (caller override, else saved metadata)
    overrides the runner's config resolution.

    The headless refusal lives here, next to the teardown it guards:
    every path that could destroy a container — pre-checked reasons and
    the resume-failure fallback alike — must refuse *before* anything
    is removed, or a headless container would be torn down with nothing
    relaunched into its place.
    """
    if mode == "run":
        raise SystemExit(
            f"Container {cname} cannot be resumed ({reason}), and a headless "
            f"container is never recreated in place — starting one replays "
            f"its original prompt.  Create a new task with:\n"
            f'  terok task run {project.name} "<prompt>" --mode headless'
        )
    # The relaunch applies the cleartext policy and asks about leaked
    # credentials; both happen here first, so a refusal cannot leave the
    # task with its container already gone.
    if mode == "toad":
        require_cleartext_opt_in(get_public_host().base, what="The task web link, token included,")
    if not get_vault_bypass():
        confirm_leaked_credentials(project)

    runtime = _rt.resolve_runtime(project)
    inspection = _inspect_container(runtime.container(cname))
    _warn_container_only_workspace(project, task_id, inspection)
    print(_yellow(f"Recreating container {cname}: {reason}", _supports_color()))
    if inspection is not None and inspection.state == "running":
        # The container is destroyed on the next line — the grace
        # period would be pure latency, so kill outright, and let the
        # force-remove clean up after a stop that failed anyway.
        _stop_running_container(project, task_id, mode, cname, meta_path, timeout=0, fatal=False)
    if inspection is not None:
        _sandbox(project).rm([cname])
    if unrestricted is None:
        unrestricted = meta.get("unrestricted")
    # Recreation rewrites the sidecar from scratch, so debug mode is not
    # inherited from the old one — carry the task's saved choice forward
    # so a recreated container keeps its relaxed hardening (and its badge).
    # Strict ``is True``: this drives real hardening on the new container, so a
    # malformed/legacy persisted value must fail closed (fully hardened).
    debug = meta.get("debug") is True
    if mode == "cli":
        task_run_cli(project.name, task_id, unrestricted=unrestricted, debug=debug)
    else:  # toad — the refusal above keeps mode binary here
        task_run_toad(project.name, task_id, unrestricted=unrestricted, debug=debug)


__all__ = [
    "ensure_task_running",
    "task_restart",
]
