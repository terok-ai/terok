# SPDX-FileCopyrightText: 2025 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Podman container launch + lifecycle primitives shared by every task runner.

``_run_container`` is the single launch path; ``_podman_start`` /
``_assert_running`` handle resuming a stopped container; ``_agent_runner``
and ``_project_runtime_flags`` assemble the podman invocation.
``_print_login_instructions`` is the shared "how to get a shell" footer.
"""

from __future__ import annotations

import fcntl
import math
import shlex
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from terok_util import SetupRequiredError, open_untrusted_directory

from terok.lib.core.config import require_experimental
from terok.lib.integrations.executor import (
    AgentRoster,
    AgentRunner,
    BuildError,
    EgressProjection,
    InputProtocolMismatch,
    KrunHost,
    require_image_input_protocol,
)
from terok.lib.integrations.sandbox import (
    DEFAULT_GUEST_SSHD_PORT,
    DEFAULT_SSH_HOST,
    BrokerContext,
    LifecycleHooks,
    PodmanRuntime,
    RuntimeInspectionError,
    Sandbox,
    VolumeSpec,
    WaylandMode,
    WaylandRecreationRequired,
    emit_warning,
    validate_passthrough_args,
)

from ...core import runtime as _rt
from ...core.config import make_sandbox_config
from ...core.egress_sets import BUILT_IN_ORIGIN, USER_ORIGIN, resolve_egress_sets
from ...core.images import project_cli_image
from ...core.projects import load_project
from ...util.ansi import blue as _blue, supports_color as _supports_color, yellow as _yellow
from ...util.logging_utils import timed_phase
from ...util.net import git_remote_host
from ..tasks import dossier_path, task_exists, tasks_meta_dir

if TYPE_CHECKING:
    from terok.lib.integrations.sandbox import ContainerRuntime

    from ...core.project_model import ProjectConfig, ShieldOverride


_NO_EGRESS = EgressProjection()
"""No roster projection — the launch paths that take no t20/t30 entry from the roster."""


_EXPIRES_MARKER = "%expires="
"""Shield's policy marker for the day a t10 override stops being valid.

Its grammar (``terok_shield.policy``): a date keeps the entry valid *through*
that day, until the host's local midnight that ends it."""


_SELINUX_ENFORCE_PATH = Path("/sys/fs/selinux/enforce")
"""Kernel sysfs node present only when SELinux is enabled on the host."""


def _selinux_enabled() -> bool:
    """Return ``True`` when the host has SELinux enabled."""
    return _SELINUX_ENFORCE_PATH.is_file()


def _compose_shield_tiers(project: ProjectConfig) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Author the two tiers the operator wrote: t40 (project-allow) and t10 (override).

    t40 = the upstream git host (so the agent can reach its own remote once
    the shield is UP), the operator's own egress sets among ``shield.sets``,
    and the ``shield.allow`` entries, de-duplicated and order-preserving.
    Shield pins a t40 entry that is a private address, resolves to one or
    carries a port: it reaches a host on the operator's network, and holds a
    port to that port.  So only what the operator wrote is filed here; the
    built-in sets go to t30
    ([`_shipped_allow`][terok.lib.orchestration.task_runners.container._shipped_allow]).
    t10 = the project's break-glass ``shield.override`` entries, one line per
    host, each carrying its expiry for shield to enforce (``_override_lines``).
    """
    allow: list[str] = []
    if project.upstream_url and (host := git_remote_host(project.upstream_url)):
        allow.append(host)
    allow.extend(resolve_egress_sets(project.shield_sets, project.known_family, origin=USER_ORIGIN))
    allow.extend(project.shield_allow)
    return tuple(dict.fromkeys(allow)), _override_lines(project.shield_override)


def _shipped_allow(project: ProjectConfig, egress: EgressProjection) -> tuple[str, ...]:
    """Author t30: the allows that ship with the software, for public destinations only.

    The roster's provider allows in *egress*, then the built-in egress sets
    the project selects (none unless it selects them; ``os-packages``
    resolves by the image's package family), de-duplicated and
    order-preserving.  Shield never pins a t30 entry, so a shipped name that
    comes to answer with a private address opens nothing on the operator's
    network.
    """
    built_in = resolve_egress_sets(
        project.shield_sets, project.known_family, origin=BUILT_IN_ORIGIN
    )
    return tuple(dict.fromkeys((*egress.provider_allow, *built_in)))


def _override_lines(overrides: Iterable[ShieldOverride]) -> tuple[str, ...]:
    """The t10 lines handed to shield: one per host, each carrying its expiry.

    An entry with an ``expires`` date goes out as ``<host> %expires=<date>``,
    so the expiry is shield's to enforce, and shield enforces it in the
    kernel: the t10 element carries a timeout that runs out at the end of
    that day, host local time, on a task that keeps running past it — not
    only when the task next starts.  An entry already past its date goes out
    too: shield leaves it out of the tier and records it as
    ``override_expired``, so a break-glass that lapsed while the task was
    stopped says why it is gone.  An entry without ``expires`` holds until
    it is removed, as it always has.

    A host listed twice keeps its first position and the longer-lived of
    its expiries (none outlives any date): two lines for one host would ask
    the kernel for one element with two timeouts.  Host names compare
    case-insensitively, as DNS and terok's own override writer do.
    """
    kept: dict[str, ShieldOverride] = {}
    for override in overrides:
        host = override.host.lower()
        current = kept.get(host)
        if current is None or _outlives(override, current):
            kept[host] = override  # a dict keeps the first insertion's position
    return tuple(_override_line(override) for override in kept.values())


def _outlives(candidate: ShieldOverride, current: ShieldOverride) -> bool:
    """Whether *candidate* stays valid longer than *current* — no expiry outlives every date."""
    if current.expires is None:
        return False
    return candidate.expires is None or candidate.expires > current.expires


def _override_line(override: ShieldOverride) -> str:
    """One override as shield's t10 line: the host, plus its ``%expires`` marker when it has one."""
    if override.expires is None:
        return override.host
    return f"{override.host} {_EXPIRES_MARKER}{override.expires.isoformat()}"


class StartFailed(SystemExit):
    """The runtime refused to start a retained container."""


def _podman_start(project: ProjectConfig, cname: str) -> list[str]:
    """Start an existing container, raising SystemExit on failure.

    Routes through [`Sandbox.start`][terok_sandbox.Sandbox.start] so the
    sandbox re-establishes the container's host-side scaffolding — the
    ``/run/terok`` bind-mount source that a reboot wipes — as part of the
    start.  terok stays ignorant of that precondition; "start an existing
    container" is one sandbox call.

    Returns the warnings the start printed, for
    [`_repeat_startup_warnings`][terok.lib.orchestration.task_runners.container._repeat_startup_warnings]
    once the caller's own output has scrolled them away.
    """
    warnings: list[str] = []
    try:
        _sandbox(project).start(cname, hooks=LifecycleHooks(warning=warnings.append))
    except FileNotFoundError:
        raise SystemExit("podman not found; please install podman")
    except SetupRequiredError:
        raise
    except (WaylandRecreationRequired, RuntimeInspectionError) as exc:
        raise SystemExit(str(exc)) from exc
    except RuntimeError as exc:
        raise StartFailed(f"Failed to start container:\n{exc}") from exc
    return warnings


@contextmanager
def _launch_lock(project: ProjectConfig, task_id: str) -> Iterator[None]:
    """Reserve both interactive modes before reading mode or publishing tokens.

    The task directory, unlike its metadata, isn't replaced on each write.
    Closing the descriptor releases the reservation even on interruption.
    """
    if not task_exists(project.name, task_id):
        raise SystemExit(f"Unknown task {task_id}")
    with open_untrusted_directory(project.tasks_root / task_id, create=True) as directory:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SystemExit(f"Task {project.name}/{task_id}: launch already in progress") from exc
        yield


class _LaunchImage(NamedTuple):
    """The immutable image ID and the agent storage layout read from that image."""

    id: str
    roster: AgentRoster


def _preflight_launch_image(project: ProjectConfig, runtime: ContainerRuntime) -> _LaunchImage:
    """Validate before teardown and select storage and launch by the same immutable image."""
    _require_wayland_experimental(project.wayland)
    try:
        image = require_image_input_protocol(runtime.image(project_cli_image(project.name)))
        return _LaunchImage(image.id, AgentRoster.load().for_image(image.labels))
    except InputProtocolMismatch as exc:
        raise SystemExit(_protocol_remedy(project.name, exc)) from exc
    except (RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc


def _protocol_remedy(project_name: str, error: InputProtocolMismatch) -> str:
    """Include the exact rebuild command for an obsolete container or image."""
    return f"{error} Run: terok project build {project_name} --refresh-agents"


def _refuse_existing_container(
    runtime: ContainerRuntime, project_name: str, cname: str, task_id: str
) -> None:
    """Guard a launch-only runner against a name that is already taken.

    The run/launch verbs only ever create; bringing an existing
    container back — running, stopped, or stale — is ``task restart``'s
    ladder.  Failing loudly here keeps the two verbs from silently
    overlapping.  Takes the caller's already-resolved *runtime* —
    resolving is vault-expensive under krun, so one launch resolves
    once.
    """
    if runtime.container(cname).state is not None:
        raise SystemExit(
            f"Container {cname} already exists.  Bring it back with:\n"
            f"  terok task restart {project_name} {task_id}"
        )


def _assert_running(project: ProjectConfig, cname: str) -> None:
    """Verify a container is running after start, or raise SystemExit."""
    post_state = _rt.resolve_runtime(project).container(cname).state
    if post_state != "running":
        error = StartFailed if post_state in {"exited", "stopped", "dead"} else SystemExit
        raise error(
            f"Container {cname} failed to start (state: {post_state}). "
            f"Check logs with: podman logs {cname}"
        )


def _print_login_instructions(project_name: str, task_id: str, cname: str, color: bool) -> None:
    """Print how to log into a CLI container; warn if the vault recovery key is unconfirmed.

    Resolves the runtime per *project_name* so the printed raw-command
    line matches what the operator's about to invoke — under crun
    that's ``podman exec``; under krun it's
    ``ssh -p <host_port> -i <key> … dev@127.0.0.1``.
    """
    project = load_project(project_name)
    login_cmd = f"terok login {project_name} {task_id}"
    raw_cmd = shlex.join(
        _rt.resolve_runtime(project).container(cname).login_command(command=("bash",))
    )
    print(f"Login with: {_blue(login_cmd, color)}")
    print(f"  (or:      {_blue(raw_cmd, color)})")
    _maybe_warn_recovery_unconfirmed(color)


def _repeat_startup_warnings(warnings: Iterable[str]) -> None:
    """Repeat launch warnings after initialization output, presented as the launch showed them."""
    sys.stdout.flush()
    for warning in warnings:
        emit_warning(warning)


def _maybe_warn_recovery_unconfirmed(color: bool) -> None:
    """One-line nudge after every CLI task launch when no recovery ack is on disk.

    Cheap probe: bundled marker+source lookup via
    [`RecoveryStatus.load`][terok_sandbox.RecoveryStatus.load].  Failures
    (missing wheel symbol on an old sandbox pin, transient I/O) are
    swallowed so the launch-time message never blocks the operator
    from getting their login command.

    Escalates from yellow ``warn`` to red ``error`` text when the
    resolver landed on the temporary session cache (kernel keyring or
    tmpfs session file) and the marker is missing — the cache is lost
    at reboot or earlier, leaving the vault unrecoverable without a saved copy.
    """
    from terok.lib.integrations.sandbox import RecoveryStatus

    try:
        status = RecoveryStatus.load()
    except Exception:  # noqa: BLE001 - a best-effort hint and never the source of truth
        return
    if status.acknowledged:
        return
    if status.urgent:
        from ...util.ansi import red as _red

        print(
            _red(
                "Vault recovery key UNCONFIRMED and the passphrase lives ONLY"
                " in the temporary session cache (kernel keyring or tmpfs session file)"
                " — it WILL be lost at reboot or earlier, and your vault becomes"
                " UNRECOVERABLE if the cache is lost.\n"
                "  Save it NOW off-host: terok vault passphrase reveal",
                color,
            )
        )
        return
    msg = (
        "Vault recovery key unconfirmed — every keystore tier is"
        " machine-bound, so a hardware failure strands the vault.\n"
        "  Save it off-host: terok vault passphrase reveal"
    )
    print(_yellow(msg, color))


PERF_EVENT_PARANOID_PATH = "/proc/sys/kernel/perf_event_paranoid"
"""Host sysctl gating unprivileged ``perf_event_open``.

``run.perf`` can only grant the seccomp side (the ``perfmon``
capability); the kernel check needs CAP_PERFMON in the *initial* user
namespace, which a rootless container never has, so this sysctl is the
remaining lever.  ≤ 2 (the mainline default) allows own-process
user-space sampling; hardened kernels (Ubuntu) ship 4, which disables
unprivileged perf entirely.
"""

_PERF_PARANOID_MAX_USABLE = 2
"""Highest ``perf_event_paranoid`` value at which ``run.perf`` still works."""

_SYSCTL_PERSIST_DIR = "/etc/sysctl.d/"
"""Where the perf-paranoid warning tells the operator to persist the sysctl."""


def _maybe_warn_perf_restricted() -> None:
    """Warn (never fail) when ``run.perf`` is on but the host sysctl blocks it.

    Mirrors the GPU preflight posture: the launch proceeds — the grant
    is harmless without the sysctl — but the operator learns *why*
    ``perf record`` will return EACCES and which host-side switch fixes
    it.  Unreadable/missing sysctl (non-Linux CI, sandboxed tests) is
    silently skipped: absence of evidence is not a misconfiguration.
    """
    try:
        paranoid = int(Path(PERF_EVENT_PARANOID_PATH).read_text().strip())
    except (OSError, ValueError):
        return
    if paranoid <= _PERF_PARANOID_MAX_USABLE:
        return
    print(
        _yellow(
            f"run.perf is enabled but the host has kernel.perf_event_paranoid={paranoid} —"
            " unprivileged perf is disabled and in-container sampling will fail.\n"
            f"  Fix on the host: sudo sysctl kernel.perf_event_paranoid={_PERF_PARANOID_MAX_USABLE}"
            f" (persist via {_SYSCTL_PERSIST_DIR})",
            _supports_color(),
        )
    )


def _run_container(
    *,
    cname: str,
    image: str,
    env: dict[str, str],
    volumes: list[VolumeSpec],
    project: ProjectConfig,
    task_id: str,
    task_dir: Path,
    broker_context: BrokerContext,
    extra_args: list[str] | None = None,
    command: list[str] | None = None,
    hooks: LifecycleHooks | None = None,
    allow_debugger: bool = False,
    egress: EgressProjection = _NO_EGRESS,
) -> list[str]:
    """Launch a detached task container, annotated for clearance enrichment.

    A single ``dossier.meta_path`` OCI annotation binds the container
    to its task identity: it points at the wire-dossier JSON file
    terok writes per task (``{project, task, name}`` in wire shape).
    Shield rereads that file on every event emit, so a task rename
    mid-run surfaces the fresh label in the next popup without touching
    the annotation.  Project/task IDs lived as separate annotations in
    earlier iterations; the JSON file made them redundant.

    The same dossier path also flows through
    [`AgentRunner.launch_prepared`][terok_executor.AgentRunner.launch_prepared]'s
    ``dossier_path`` kwarg into the per-container supervisor sidecar
    written before ``podman run`` — the supervisor's OCI prestart hook
    reads it back at container start, so the in-container vault proxy
    and clearance hub identify themselves with the correct project /
    task identity from the first event.

    Podman command assembly (userns, shield/unshielded, GPU, env redaction,
    CDI detection) is delegated to `AgentRunner.launch_prepared`.
    In sealed isolation mode (``project.is_sealed``) the sandbox splits
    into create → copy → start instead of a single ``podman run -d``.

    Args:
        cname: Container name (``--name``).
        image: Container image to run.
        env: Environment variables to pass via ``-e``.
        volumes: Typed volume specs (sandbox decides mount vs inject).
        project: The resolved [`ProjectConfig`][terok.lib.core.project_model.ProjectConfig] (used for the GPU selector).
        task_id: Task identifier — the second component of the clearance
            annotation triple.
        task_dir: Per-task directory (used for per-task shield state).
        extra_args: Additional ``podman run`` flags inserted after the GPU
            args (e.g. ``["-p", "127.0.0.1:8080:7860"]``).
        command: Optional command + args appended after the image name.
        hooks: Optional lifecycle callbacks fired around the launch.  Its
            warning observer is replaced by the collector behind the
            return value.
        allow_debugger: Launch in debug mode — the supervisor children
            stay ptrace-able so a debugger can attach (only the
            ``PR_SET_DUMPABLE`` clear is skipped; core-limit + mlockall
            still apply).  Forwarded to
            [`AgentRunner.launch_prepared`][terok_executor.AgentRunner.launch_prepared]'s
            ``allow_debugger`` kwarg, which writes it into the sidecar.

    Returns:
        The warnings the launch printed, for
        [`_repeat_startup_warnings`][terok.lib.orchestration.task_runners.container._repeat_startup_warnings]
        once the caller's own output has scrolled them away.
    """
    _require_wayland_experimental(project.wayland)
    warnings: list[str] = []
    hooks = replace(hooks or LifecycleHooks(), warning=warnings.append)
    # OCI annotation under the ``dossier.*`` namespace flows through to
    # the shield reader, which picks it up at hook spawn time and uses
    # the pointed-at JSON file as ``ClearanceEvent.dossier`` on every
    # event.  The JSON file IS the wire dossier — wire-shape keys, no
    # projection, no snapshot — so one annotation is enough.
    task_dossier_path = dossier_path(tasks_meta_dir(project.name), task_id)
    annotations = {"dossier.meta_path": str(task_dossier_path)}
    runtime_name = _rt.resolve_runtime_name(project)
    merged_args = list(extra_args or ()) + _project_runtime_flags(project, cname=cname)
    if runtime_name == "krun":
        # ``--cpus`` is only a cgroup CFS quota — crun-krun does not
        # read it to size the microVM and defaults to host CPU
        # affinity instead (so ``nproc`` reports all host cores even
        # when ``run.cpus`` is set lower).  Forward ``run.cpus`` via
        # the explicit ``krun.cpus`` annotation crun-krun documents,
        # rounding up to a whole vCPU and capped at 16 (krun's
        # documented max).  Memory has an OCI fallback in crun-krun
        # so no analogous annotation is needed for ``run.memory``.
        if project.cpus is not None:
            vcpus = max(1, min(16, math.ceil(float(project.cpus))))
            annotations["krun.cpus"] = str(vcpus)
    if project.perf:
        _maybe_warn_perf_restricted()
    project_allow, override = _compose_shield_tiers(project)
    try:
        with timed_phase(f"launch[{cname}]: podman run"):
            _agent_runner(project).launch_prepared(
                env=env,
                volumes=volumes,
                image=image,
                command=list(command or ()),
                name=cname,
                task_dir=task_dir,
                gpus=project.gpus,
                wayland=project.wayland,
                memory=project.memory,
                shm_size=project.shm_size,
                cpus=project.cpus,
                caps=("perfmon",) if project.perf else None,
                unrestricted="TEROK_UNRESTRICTED" in env,
                sealed=project.is_sealed,
                hooks=hooks,
                extra_args=merged_args,
                runtime=_rt.launch_runtime_arg(project),
                hostname=cname,
                annotations=annotations,
                project_id=project.name,  # executor API kwarg is ``project_id``; value is the project name
                task_id=task_id,
                dossier_path=task_dossier_path,
                allow_debugger=allow_debugger,
                egress=replace(egress, provider_allow=_shipped_allow(project, egress)),
                broker_context=broker_context,
                project_allow=project_allow,
                override=override,
            )
    except FileNotFoundError as exc:
        raise SystemExit(f"podman not found; please install podman ({exc})") from exc
    except BuildError as exc:
        raise SystemExit(str(exc)) from exc
    return warnings


def _require_wayland_experimental(mode: WaylandMode) -> None:
    """Refuse experimental desktop access without the existing global opt-in."""
    if mode != WaylandMode.NONE:
        require_experimental(f"Wayland ({mode})")


def _sandbox(project: ProjectConfig) -> Sandbox:
    """Return a `Sandbox` bound to *project*'s resolved runtime.

    Resolving the runtime here (rather than letting `Sandbox` default to
    crun) is what makes ``run.runtime: krun`` take effect — the facade
    then routes every podman invocation through the matching backend.
    Shared by [`_agent_runner`][terok.lib.orchestration.task_runners.container._agent_runner]
    (launch) and [`_podman_start`][terok.lib.orchestration.task_runners.container._podman_start]
    (restart) so both speak to the same backend the same way.
    """
    return Sandbox(make_sandbox_config(project), runtime=_rt.resolve_runtime(project))


def _agent_runner(project: ProjectConfig) -> AgentRunner:
    """Return an `AgentRunner` whose `Sandbox` is bound to *project*'s runtime."""
    return AgentRunner(sandbox=_sandbox(project))


def _project_runtime_flags(project: ProjectConfig, *, cname: str) -> list[str]:
    """Return extra ``podman run`` flags derived from project-level capabilities.

    ``run.podman_args`` → appended verbatim, re-gated through
    [`validate_passthrough_args`][terok_sandbox.podman_args.validate_passthrough_args]
    so a programmatically-built
    [`ProjectConfig`][terok.lib.core.project_model.ProjectConfig] can't
    sidestep the parse-time check.  (``run.perf`` is *not* a flag here —
    it rides executor's typed ``caps`` channel in ``_run_container``.)

    ``run.nested_containers`` → ``--device /dev/fuse`` plus, on
    SELinux-enabled hosts, ``--security-opt label=nested``.  ``label=nested``
    confines the outer container to the SELinux type that permits nested
    container operations (devpts mount, rootless overlay setup) without
    disabling labelling; hosts without selinuxfs reject it with
    ``statfs /sys/fs/selinux: no such file or directory``, so it is only
    emitted when SELinux is enabled.  ``/dev/fuse`` is required by rootless
    podman's fuse-overlayfs driver.  Available on podman v4.5.0+ (April
    2023); older podmans error with "unknown label option: nested" and the
    user is expected to upgrade.

    Effective runtime ``krun`` → a per-container
    ``-p 127.0.0.1:<host>:22`` port forward bridging into the guest's
    sshd via podman's passt, **and** a bind-mount of the live host SSH
    public key into the guest's ``/etc/ssh/authorized_keys.d/terok``.
    The L0 image ships an empty placeholder there; the mount overlays
    it so the guest's sshd accepts our private key.  Validates the
    krun-incompatible combinations before emitting any flag so the
    operator sees a clear error rather than a podman launch failure.

    Sizing under krun is asymmetric: ``run.memory`` rides on podman's
    ``--memory`` (crun-krun reads the OCI memory limit as a fallback),
    but ``run.cpus`` does **not** size the VM — it only sets the
    cgroup CFS quota.  The vCPU annotation is emitted in
    ``_run_container`` where the typed ``annotations=`` channel lives.
    """
    del cname  # signature kept for caller stability; no longer read here
    runtime_name = _rt.resolve_runtime_name(project)
    flags: list[str] = []
    if project.nested_containers:
        if _selinux_enabled():
            flags += ["--security-opt", "label=nested"]
        flags += ["--device", "/dev/fuse"]
    if project.podman_args:
        # Revalidated here even though project.yml parsing already ran the
        # same gate — a ProjectConfig can be built programmatically, and
        # the launch is the last stop before podman.
        flags += validate_passthrough_args(project.podman_args)
    if runtime_name == "krun":
        _validate_krun_compatibility(project)
        # Reserve a free loopback TCP port and forward it to the guest's
        # sshd.  ``reserve_port`` binds-then-releases, so there's a
        # small race window before podman picks the port back up — same
        # pattern the executor uses for toad's web port; tolerated as a
        # rare-by-construction failure that fails loud rather than
        # silently mis-binding.  The bind is pinned to ``127.0.0.1`` so
        # the forward isn't reachable from external interfaces — pasta's
        # default binds ``*``, which would otherwise expose the krun
        # task's sshd to any host on the network.  No annotation: podman
        # already records the mapping, and ``podman_port_resolver`` on
        # the host side reads it back via ``podman port`` at exec time.
        with PodmanRuntime().reserve_port() as reservation:
            host_port = reservation.port
        flags += [
            "-p",
            f"{DEFAULT_SSH_HOST}:{host_port}:{DEFAULT_GUEST_SSHD_PORT}",
        ]
        flags += KrunHost(cfg=make_sandbox_config(project)).launch_args()
    return flags


def _validate_krun_compatibility(project: ProjectConfig) -> None:
    """Reject combinations that can't be honoured under krun.

    Both the env-var path
    ([`resolve_runtime`][terok.lib.core.runtime.resolve_runtime]) and
    the project-config path (this function) must gate on the global
    ``experimental`` flag — otherwise a typo or accidental config edit
    silently switches the workload to the less-audited experimental
    backend.

    - ``experimental``: required for krun selection by any path.
    - ``nested_containers``: krun guests can't host nested podman/docker
      with our current image; ask the operator to drop one of the two.
    - ``services.mode``: krun needs ``tcp``.  socket mode relies on
      host-side unix sockets that the microVM's kernel can't see (no
      shared mount namespace), so token-broker and ssh-signer bridges
      silently fail to establish.
    """
    require_experimental("run.runtime: krun")

    if project.nested_containers:
        raise SystemExit(
            "run.runtime: krun is incompatible with run.nested_containers: true — "
            "the krun guest's hardened sshd doesn't host a nested-container stack.  "
            "Pick one or move the nested workload to a crun task."
        )

    if project.services_mode == "socket":
        raise SystemExit(
            "run.runtime: krun is incompatible with services.mode: socket — "
            "the microVM's kernel doesn't see the host's unix sockets, so the "
            "token-broker and ssh-signer bridges can't establish.  Set "
            "``services: {mode: tcp}`` in this project's project.yml (other "
            "projects keep socket mode), or globally in your config.yml, "
            "before launching krun tasks."
        )


__all__ = [
    "_agent_runner",
    "_assert_running",
    "_podman_start",
    "_print_login_instructions",
    "_project_runtime_flags",
    "_run_container",
]
