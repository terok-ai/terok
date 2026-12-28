# SPDX-FileCopyrightText: 2025 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Resume retained containers without implicitly authorizing replacement."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from terok_util import sanitize_tty

from terok.lib.integrations.executor import (
    InputProtocolMismatch,
    require_task_input_protocol,
)
from terok.lib.integrations.sandbox import (
    BUNDLE_VERSION,
    RuntimeInspectionError,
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
from .cli import _launch_cli, task_run_cli
from .container import (
    StartFailed,
    _assert_running,
    _launch_lock,
    _podman_start,
    _preflight_launch_image,
    _print_login_instructions,
    _protocol_remedy,
    _repeat_startup_warnings,
    _require_wayland_experimental,
    _sandbox,
)
from .shield import _apply_shield_policy, _refresh_shield_tiers
from .toad import _launch_toad, _rehydrate_toad_token, _toad_browser_url, task_run_toad

if TYPE_CHECKING:
    from terok.lib.integrations.sandbox import Container, ContainerInspection, ContainerRuntime

    from ...core.project_model import ProjectConfig
    from .container import _LaunchImage

_WORKSPACE_MOUNT = "/workspace"


class RecreationRequired(SystemExit):
    """The requested resume cannot proceed without replacing the container."""


class _RestartTarget(NamedTuple):
    """A retained container, an interrupted removal, or confirmed absence."""

    inspection: ContainerInspection | None
    removing_id: str | None = None

    @property
    def id(self) -> str | None:
        """Pin the identity across preflight even when the writable layer is gone."""
        return self.inspection.id if self.inspection else self.removing_id


def task_restart(
    project_name: str, task_id: str, *, fresh: bool = False, recreate_if_needed: bool = False
) -> None:
    """Restart in place unless the operator explicitly allows container replacement.

    *fresh* requests replacement even when resume is possible. Only this
    explicit request may finish a confirmed, interrupted removal.
    *recreate_if_needed* allows replacement only for a missing container,
    an obsolete protocol or a failed start. Neither can replay a headless
    prompt. Container-only state does not survive replacement.
    """
    _make_running(
        project_name, task_id, bounce=True, fresh=fresh, recreate_if_needed=recreate_if_needed
    )


def ensure_task_running(
    project_name: str,
    task_id: str,
    *,
    mode: str | None = None,
    unrestricted: bool | None = None,
    recreate_if_needed: bool = False,
) -> None:
    """Bring a task to running without bouncing it.

    The attach flavor of the restart ladder: already running → report
    how to reach it; stopped → resume; never launched → first launch.
    A lost container requires explicit recreation: *recreate_if_needed*
    allows it, as in [`task_restart`][terok.lib.orchestration.task_runners.restart.task_restart].
    A first attach selects *mode*; later attaches must match the recorded
    mode. *unrestricted* seeds a launch; a resume keeps the existing
    container as-is.
    """
    _make_running(
        project_name,
        task_id,
        bounce=False,
        fresh=False,
        recreate_if_needed=recreate_if_needed,
        mode_override=mode,
        unrestricted=unrestricted,
    )


def _make_running(
    project_name: str,
    task_id: str,
    *,
    bounce: bool,
    fresh: bool,
    recreate_if_needed: bool = False,
    mode_override: str | None = None,
    unrestricted: bool | None = None,
) -> None:
    """Check replacement authority before disturbing a retained container."""
    project = load_project(project_name)
    validate_host_setup()
    meta, meta_path = load_task_meta(project.name, task_id, mode_override)

    mode = mode_override or meta.get("mode")
    if not mode:
        raise SystemExit(f"Task {task_id} has never been run (no mode set)")

    cname = container_name(project.name, mode, task_id)
    runtime = _rt.resolve_runtime(project)
    container = runtime.container(cname)
    target = _restart_target(container, recover_removal=fresh and mode in ("cli", "toad"))
    inspection = target.inspection
    container_state = inspection.state if inspection is not None else None

    if not bounce and mode in ("cli", "toad") and inspection is None and not meta.get("mode"):
        # A first launch records its mode on success. A previous attempt
        # may already have spent the checkout grant; never reissue it.
        runner = task_run_cli if mode == "cli" else task_run_toad
        runner(project.name, task_id, unrestricted=unrestricted)
        return

    reason: str | StartFailed | None = _recreate_reason(
        project.name, container, target, fresh=fresh
    )
    allow_recreation = fresh or recreate_if_needed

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
    else:
        image = _preflight_recreation(project, task_id, mode, reason, allow_recreation, runtime)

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
        if inspection is not None and inspection.state == "running":
            _stop_running_container(
                project, task_id, mode, cname, meta_path, container_id=inspection.id
            )
        try:
            _start_and_report_restart(project, task_id, mode, cname, meta, meta_path)
            return
        except StartFailed as exc:
            reason = exc
            image = _preflight_recreation(project, task_id, mode, reason, allow_recreation, runtime)

    with _launch_lock(project, task_id):
        _recreate_in_place(
            project,
            task_id,
            mode,
            cname,
            meta,
            meta_path,
            reason,
            image=image,
            expected=target,
            unrestricted=unrestricted,
        )


def _preflight_recreation(
    project: ProjectConfig,
    task_id: str,
    mode: str,
    reason: str | StartFailed,
    allowed: bool,
    runtime: ContainerRuntime,
) -> _LaunchImage:
    """Refuse before teardown unless replacement is both authorized and possible."""
    if mode == "run":
        raise SystemExit(
            f"Task {project.name}/{task_id} cannot be resumed ({reason}), and a headless "
            f"container is never recreated — starting one replays its original prompt. "
            f'Create a new task with: terok task run {project.name} "<prompt>" --mode headless'
        )
    if not allowed:
        raise RecreationRequired(
            f"Cannot resume {project.name}/{task_id}: {reason}\n"
            "Recreation keeps the host workspace but discards container-only changes.\n"
            f"To replace the container: terok task restart {project.name} {task_id} --recreate"
        )
    image = _preflight_launch_image(project, runtime)
    if not get_vault_bypass():
        confirm_leaked_credentials(project, image.roster)
    return image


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


def _restart_target(container: Container, *, recover_removal: bool = False) -> _RestartTarget:
    """Only explicit recreation may finish a removal that has already started."""
    try:
        inspection = container.inspect()
    except RuntimeError as exc:
        if (
            recover_removal
            and isinstance(exc, RuntimeInspectionError)
            and (removing_id := container.removing_id())
        ):
            return _RestartTarget(None, removing_id)
        raise SystemExit(str(exc)) from exc
    if inspection is not None and inspection.state == "removing":
        if not recover_removal:
            raise SystemExit(
                f"Container {container.name} is being removed. Check its status and retry."
            )
        return _RestartTarget(None, inspection.id)
    return _RestartTarget(inspection)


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
    project_name: str, container: Container, target: _RestartTarget, *, fresh: bool
) -> str | None:
    """First reason the resume rung can't be taken, or ``None`` to resume.

    Image drift is deliberately *not* a reason: a plain restart keeps a
    long-running task's container as-is and only warns about the stale
    image (see ``_warn_if_stale_image``).
    Picking up a rebuilt image is the explicit job of *fresh* — the
    "recreate + restart" the caller asked for.
    """
    if target.removing_id:
        return "finishing interrupted removal"
    inspection = target.inspection
    if inspection is not None:
        try:
            require_task_input_protocol(container, inspection=inspection)
        except InputProtocolMismatch as exc:
            return _protocol_remedy(project_name, exc)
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
    container_id: str,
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
        _rt.resolve_runtime(project).container(container_id).stop(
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
    reason: str | StartFailed,
    *,
    image: _LaunchImage,
    expected: _RestartTarget,
    unrestricted: bool | None = None,
) -> None:
    """Tear the old container down and relaunch the task into the same name.

    Keep the confirmed image and roster even if the project tag moved during the prompt.
    Only the original seed grant, never recreation, can request a checkout.
    """
    # Apply the relaunch's cleartext policy before removing the old container.
    if mode == "toad":
        require_cleartext_opt_in(get_public_host().base, what="The task web link, token included,")
    runtime = _rt.resolve_runtime(project)
    container = runtime.container(cname)
    current = (
        _RestartTarget(None, container.removing_id())
        if expected.removing_id
        else _restart_target(container)
    )
    inspection = current.inspection
    # A name may have been reused while the operator answered a prompt.
    # Nor does a failed start justify removing a now-running container.
    if current.id != expected.id or (
        isinstance(reason, StartFailed) and inspection is not None and inspection.state == "running"
    ):
        raise SystemExit(f"Container {cname} changed during restart. Check its status and retry.")
    _warn_container_only_workspace(project, task_id, inspection)
    print(_yellow(f"Recreating container {cname}: {reason}", _supports_color()))
    if inspection is not None and inspection.state == "running":
        # The container is destroyed on the next line — the grace
        # period would be pure latency, so kill outright, and let the
        # force-remove clean up after a stop that failed anyway.
        _stop_running_container(
            project,
            task_id,
            mode,
            cname,
            meta_path,
            container_id=inspection.id,
            timeout=0,
            fatal=False,
        )
    if inspection is not None and isinstance(reason, StartFailed):
        # A concurrent start can win even after the last inspection. Let
        # the runtime enforce the stopped condition at removal itself.
        try:
            runtime.container(inspection.id).remove_stopped()
        except RuntimeError as exc:
            raise SystemExit(f"Cannot safely replace {cname}: {exc}") from exc
    elif current.id is not None:
        _remove_for_recreation(project, task_id, current.id)
    if unrestricted is None:
        unrestricted = meta.get("unrestricted")
    # Recreation rewrites the sidecar from scratch, so debug mode is not
    # inherited from the old one — carry the task's saved choice forward
    # so a recreated container keeps its relaxed hardening (and its badge).
    # Strict ``is True``: this drives real hardening on the new container, so a
    # malformed/legacy persisted value must fail closed (fully hardened).
    debug = meta.get("debug") is True
    launch = _launch_cli if mode == "cli" else _launch_toad
    launch(project, task_id, unrestricted=unrestricted, debug=debug, image=image)


def _remove_for_recreation(project: ProjectConfig, task_id: str, container_id: str) -> None:
    """Retry interrupted teardown once by immutable ID, never by the reusable name."""
    sandbox = _sandbox(project)
    [result] = sandbox.rm([container_id])
    if not result.removed and result.timed_out:
        print(f"Removal of {container_id} timed out. Retrying once...", file=sys.stderr)
        [result] = sandbox.rm([container_id])
    if not result.removed:
        raise SystemExit(
            f"Cannot remove container {container_id}: {sanitize_tty(result.error or 'unknown error')}\n"
            "No replacement was launched. Check the container status, then retry with:\n"
            f"  terok task restart {project.name} {task_id} --recreate"
        )


__all__ = [
    "RecreationRequired",
    "ensure_task_running",
    "task_restart",
]
