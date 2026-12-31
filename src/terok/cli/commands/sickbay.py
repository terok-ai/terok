# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Health check and reconciliation command (DS9-themed diagnostic bay).

Runs a series of checks and reports their status.  With ``--fix``,
auto-remediates issues like unfired post_stop hooks.

Scoping:
- ``terok sickbay`` — all projects
- ``terok sickbay <project>`` — single project
- ``terok sickbay <project> <task>`` — single task
- ``terok sickbay --system`` — host-wide checks only (shield, vault,
  agent credentials, recovery, ssh signer, selinux, default agents); skips
  the slow per-container walk.  Mutually exclusive with a project/task scope.

``--fix`` is orthogonal to scope and auto-remediates (e.g. unfired
post_stop hooks); it has no effect under ``--system``, which runs no
container-level checks.  Exit codes are unchanged by either flag.

Exit codes:
- 0: all checks passed
- 1: warnings present
- 2: errors present
"""

from __future__ import annotations

import argparse
import sys
from contextlib import suppress
from pathlib import Path

from terok.lib.api.setup import (
    BUNDLE_VERSION,
    SERVICES_TCP_OPTOUT_YAML,
    check_environment,
    resolve_container_annotations,
    systemd_creds_has_tpm2,
)
from terok.lib.api.shield import DnsTier
from terok.lib.api.vault import PassphraseTier, VaultState, load_vault_status

from ...lib.core import runtime as _rt
from ...lib.core.config import get_services_mode, global_config_path
from ...lib.core.project_model import ProjectConfig, is_valid_project_name
from ...lib.core.projects import list_projects, load_project
from ...lib.orchestration.container_doctor import ContainerDoctor
from ...lib.orchestration.hooks import run_hook
from ...lib.orchestration.tasks import (
    container_name,
    is_task_id,
    iter_task_ids,
    meta_path,
    read_task_meta,
    resolve_task_id,
    tasks_meta_dir,
)
from ...lib.util.check_reporter import CheckReporter

# Type alias for check results: (severity, label, detail)
_CheckResult = tuple[str, str, str]

_INSTALL_HOOKS_HINT = "run 'terok shield install-hooks'"


#: Per-invocation memo of project batch queries: ``{project_name: batch}``.
#: One sickbay run walks each project up to three times (hooks, shield
#: annotations, stale passphrases); the shared cache keeps that at one
#: batch query per project.
_StatesCache = dict[str, "dict[str, str] | None"]


def _project_container_states(project_name: str, project: ProjectConfig) -> dict[str, str] | None:
    """One batch state query over the project's containers, or ``None``.

    Feeds the per-task walks so each task costs a dict lookup instead of a
    ``podman inspect``.  Served by the project's resolved runtime so every
    backend answers for its own containers; a backend without batch support
    (the null stub) and a failed query both return ``None`` — which must
    stay distinguishable from ``{}`` (no containers): callers fall back to
    per-container probes rather than reading every task as absent (#1134).
    """
    batch = getattr(_rt.resolve_runtime(project), "container_states", None)
    return batch(project_name) if batch is not None else None


def _cached_states(
    pid: str, project: ProjectConfig, cache: _StatesCache | None
) -> dict[str, str] | None:
    """The project's state batch, fetched at most once per *cache*."""
    if cache is None:
        return _project_container_states(pid, project)
    if pid not in cache:
        cache[pid] = _project_container_states(pid, project)
    return cache[pid]


def _container_state(
    project: ProjectConfig, cname: str, states: dict[str, str] | None
) -> str | None:
    """State of *cname* from the batch when one was fetched, else one probe.

    Absence from a fetched batch means the container does not exist —
    the same ``None`` the per-container probe reports for it.
    """
    if states is not None:
        return states.get(cname)
    return _rt.resolve_runtime(project).container(cname).state


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the ``sickbay`` subcommand."""
    p = subparsers.add_parser("sickbay", help="Run health checks and reconciliation")
    # dest=project_name / task_id matches the rest of the CLI so the shared
    # completers work; metavar keeps the display ``<project>``/``<task>``.
    from ._completers import add_project_name, add_task_id

    add_project_name(p, nargs="?", metavar="project", help="Scope to a single project")
    add_task_id(p, nargs="?", metavar="task", help="Scope to a single task")
    p.add_argument("--fix", action="store_true", help="Auto-remediate issues")
    p.add_argument(
        "--system",
        action="store_true",
        help="Only host-wide checks; skip the per-container walk (fast)",
    )


def dispatch(args: argparse.Namespace) -> bool:
    """Handle the sickbay command.  Returns True if handled."""
    if args.cmd != "sickbay":
        return False
    project_name = getattr(args, "project_name", None)
    task_id = getattr(args, "task_id", None)
    system_only = getattr(args, "system", False)
    # --system runs only the host-wide checks, so a project/task scope is a
    # contradiction in terms — reject it rather than silently ignoring one.
    if system_only and (project_name or task_id):
        sys.exit("error: --system runs host-wide checks only; drop the project/task argument")
    if project_name and task_id:
        task_id = resolve_task_id(project_name, task_id)
    _cmd_sickbay(
        project_name=project_name,
        task_id=task_id,
        fix=getattr(args, "fix", False),
        system_only=system_only,
    )
    return True


def _check_shield() -> _CheckResult:
    """Check egress firewall (terok-shield) environment."""
    label = "Shield"
    try:
        ec = check_environment()
    except Exception as exc:  # noqa: BLE001
        return ("warn", label, f"check failed — {exc}")
    if ec.health == "disabled":
        return ("warn", label, "disable_firewall_no_protection is active — egress disabled")
    if ec.health == "stale-hooks":
        return ("warn", label, f"hooks outdated — {_INSTALL_HOOKS_HINT}")
    if ec.health == "setup-needed":
        hint = ec.setup_hint.splitlines()[0] if ec.setup_hint else _INSTALL_HOOKS_HINT
        return ("warn", label, f"{ec.issues[0] if ec.issues else 'setup needed'} — {hint}")
    if ec.health != "ok":
        return ("warn", label, f"unexpected health: {ec.health}")
    dns = getattr(ec, "dns_tier", "unknown")
    detail = f"active ({ec.hooks}, {dns} DNS)"
    # A degraded tier is a warning, not a pass: allowlisted names are pinned
    # to the addresses they resolved to, so a provider moving its host breaks
    # them — and on tiers without dnsmasq a vault host's new address escapes
    # the security deny.  Surface shield's own reason with it: dnsmasq missing
    # and dnsmasq AppArmor-confined need different fixes, and shield reports
    # the precise one (with any docs pointer) in ec.issues.
    tier = DnsTier.parse(dns)
    if tier is not None and not tier.live:
        detail += f" — {ec.issues[0] if ec.issues else tier.hint}"
        return ("warn", label, detail)
    return ("ok", label, detail)


def _passphrase_tier_label(source: str | None) -> str | None:
    """Render the resolved passphrase tier for the sickbay vault detail line.

    Mirrors the wording ``terok vault status`` uses (``resolved via
    systemd-creds`` etc.); adds a ``+TPM2`` suffix when the tier is
    ``systemd-creds`` and the host actually has a TPM2 device — same
    signal ``systemd-creds`` ships under, surfaced where operators are
    already looking.  ``None`` collapses to an empty annotation
    (caller drops it from the detail string).
    """
    if not source:
        return None
    label = f"passphrase via {PassphraseTier(source).display_name}"
    if source == "systemd-creds":
        # ``systemd-creds has-tpm2`` is best-effort — a missing binary
        # or a hung probe must not break the sickbay row.  Suppress
        # rather than ``try/except: pass`` so static analysers see the
        # explicit "this is intentional" annotation.
        with suppress(Exception):
            if systemd_creds_has_tpm2():
                label = f"{label} (+TPM2)"
    return label


def _check_vault() -> _CheckResult:
    """Check vault store state — classification, contents, warnings.

    Every container's supervisor embeds its own vault proxy, so the
    host-side check reduces to the shared snapshot's facts — the state
    classification, what's stored, and the warning catalog.
    Per-container proxy health is reported by
    [`ContainerDoctor`][terok.lib.orchestration.container_doctor.ContainerDoctor]
    against each running task individually.
    """
    label = "Vault"
    try:
        status = load_vault_status()
    except Exception as exc:  # noqa: BLE001
        return ("warn", label, f"check failed — {exc}")

    if status.state is VaultState.ERROR:
        return ("warn", label, f"DB error — {status.db_error}")

    if status.state is VaultState.UNPROVISIONED:
        return ("warn", label, "not set up yet — run 'terok setup' to provision a passphrase")

    if status.state is VaultState.LOCKED:
        # The reason separates "no passphrase" / "wrong passphrase" /
        # "broken tier" — three different remedies behind one word.
        reason = f" ({status.lock_reason})" if status.lock_reason else ""
        return (
            "warn",
            label,
            f"locked{reason} — run 'terok vault unlock' to make stored credentials available",
        )

    parts: list[str] = []
    tier = _passphrase_tier_label(status.source)
    if tier:
        parts.append(tier)
    parts.append(f"{len(status.providers or ())} credential(s) stored")
    # Non-info warnings ride the detail line — same catalog wording the
    # TUI pill and the CLI vault status show.
    alerts = [w.brief for w in status.warnings if w.severity != "info"]
    parts.extend(alerts)
    detail = ", ".join(parts)
    return ("warn" if alerts else "ok", label, detail)


def _task_meta_path(pid: str, tid: str) -> Path | None:
    """Resolve a task's canonical metadata path, refusing traversal in *pid* / *tid*.

    Both IDs arrive from CLI positional args (``terok sickbay <project>
    <task>``).  A hostile value like ``../../etc/passwd`` would otherwise
    escape ``tasks_meta_dir`` via ``Path`` join; reject anything that
    doesn't match the established project/task-ID grammars.

    The returned path always points at the JSON canonical name; YAML
    files from earlier installs are migrated by ``read_task_meta`` on
    the read path.
    """
    if not is_valid_project_name(pid) or not is_task_id(tid):
        return None
    return meta_path(tasks_meta_dir(pid), tid)


def _check_task_hook(
    pid: str,
    tid: str,
    project: ProjectConfig,
    *,
    fix: bool,
    states: dict[str, str] | None = None,
) -> _CheckResult | None:
    """Check a single task for unfired post_stop hook.  Returns None if ok."""
    if not is_valid_project_name(pid) or not is_task_id(tid):
        return None
    meta_dir = tasks_meta_dir(pid)
    try:
        meta = read_task_meta(meta_dir, tid)
    except Exception:
        return ("warn", f"Task {pid}/{tid}", f"bad metadata: {meta_path(meta_dir, tid)}")
    if meta is None:
        return None
    meta_file = meta_path(meta_dir, tid)

    mode = meta.get("mode")
    if not mode:
        return None

    cname = container_name(pid, mode, tid)
    if _container_state(project, cname, states) == "running":
        return None

    fired = meta.get("hooks_fired") or []
    if "post_stop" in fired:
        return None

    label = f"Task {pid}/{tid}"
    if not fix:
        return ("warn", label, "stopped without post_stop hook — run with --fix to reconcile")

    return _reconcile_post_stop(pid, tid, mode, cname, project, meta_file, label)


def _reconcile_post_stop(
    pid: str,
    tid: str,
    mode: str,
    cname: str,
    project: ProjectConfig,
    meta_path: Path,
    label: str,
) -> _CheckResult:
    """Run the missed post_stop hook and return the result."""
    try:
        run_hook(
            "post_stop",
            project.hook_post_stop,
            project_name=pid,
            task_id=tid,
            mode=mode,
            cname=cname,
            task_dir=project.tasks_root / tid,
            meta_path=meta_path,
        )
        return ("ok", label, "post_stop hook reconciled")
    except Exception as exc:
        return ("error", label, f"post_stop hook failed: {exc}")


def _check_task_shield_annotation(
    pid: str, tid: str, project: ProjectConfig, states: dict[str, str] | None = None
) -> _CheckResult | None:
    """Check a task container's shield bundle version and ``terok.shield.state_dir``.

    A bundle from a different shield generation makes restart refuse
    (fail-fast), so version drift is reported for stopped containers too —
    the operator sees every task needing re-creation before hitting the
    refusal.  State-dir drift sends a verdict dispatched from the hub or
    TUI (which only know the container name) to the wrong state dir, or to
    nothing at all — that only matters while the container runs.
    Non-shielded and absent containers are skipped.
    """
    if not is_valid_project_name(pid) or not is_task_id(tid):
        return None
    meta_dir = tasks_meta_dir(pid)
    try:
        meta = read_task_meta(meta_dir, tid)
    except Exception:  # noqa: BLE001
        return None
    if meta is None:
        return None
    mode = meta.get("mode")
    if not mode:
        return None
    cname = container_name(pid, mode, tid)
    state = _container_state(project, cname, states)
    if state is None:
        return None  # container absent (or podman unreachable) — nothing to inspect

    label = f"Task {pid}/{tid} shield"
    ann = resolve_container_annotations(cname)
    # The version check reads only the container annotation — like restart's
    # refusal gate — so it must not hide behind the shield-dir check: a task
    # whose state dir is gone is still refused on resume.
    if ann.version is not None and ann.version != BUNDLE_VERSION:
        # Direction-neutral: a bundle *newer* than this terok (a downgrade)
        # has the opposite remedy of an older one, so name both.
        return (
            "warn",
            label,
            f"{cname!r}: shield bundle v{ann.version} does not match this terok's "
            f"v{BUNDLE_VERSION} — restart refuses; re-create the task under this terok, "
            "or run the terok version that created it",
        )
    if state != "running":
        return None  # state-dir drift matters only for a live container
    expected = (project.tasks_root / tid / "shield").resolve()
    if not expected.is_dir():
        return None  # task isn't shielded — nothing to compare against
    actual = ann.state_dir
    if actual is None:
        return (
            "warn",
            label,
            f"{cname!r}: no terok.shield.state_dir annotation, expected {expected} "
            "— verdict dispatch will miss",
        )
    if actual.resolve() != expected:
        return (
            "warn",
            label,
            f"{cname!r}: annotation points at {actual}, expected {expected} "
            "— filesystem moved without re-running pre_start?",
        )
    return None


def _check_unfired_hooks(
    project_name: str | None,
    task_id: str | None,
    *,
    fix: bool,
    states_cache: _StatesCache | None = None,
) -> list[_CheckResult]:
    """Check for stopped tasks with unfired post_stop hooks."""
    results: list[_CheckResult] = []

    if project_name:
        projects = [(project_name, load_project(project_name))]
    else:
        projects = [(p.name, p) for p in list_projects()]

    for pid, project in projects:
        if not project.hook_post_stop:
            continue
        meta_dir = tasks_meta_dir(pid)
        if not meta_dir.is_dir():
            continue

        states = _cached_states(pid, project, states_cache)
        task_ids = list(iter_task_ids(meta_dir)) if task_id is None else [task_id]
        for tid in task_ids:
            result = _check_task_hook(pid, tid, project, fix=fix, states=states)
            if result:
                results.append(result)

    return results


def _check_shield_annotations(
    project_name: str | None,
    task_id: str | None,
    states_cache: _StatesCache | None = None,
) -> list[_CheckResult]:
    """Check every task container's shield bundle version and state-dir annotation."""
    results: list[_CheckResult] = []

    if project_name:
        projects = [(project_name, load_project(project_name))]
    else:
        projects = [(p.name, p) for p in list_projects()]

    for pid, project in projects:
        meta_dir = tasks_meta_dir(pid)
        if not meta_dir.is_dir():
            continue
        states = _cached_states(pid, project, states_cache)
        task_ids = list(iter_task_ids(meta_dir)) if task_id is None else [task_id]
        for tid in task_ids:
            result = _check_task_shield_annotation(pid, tid, project, states)
            if result:
                results.append(result)

    return results


def _check_stale_passphrase_tasks(
    project_name: str | None,
    task_id: str | None,
    states_cache: _StatesCache | None = None,
) -> list[_CheckResult]:
    """Flag running tasks whose container predates the last vault passphrase change.

    A supervisor keeps the passphrase it resolved at spawn, so a task
    started before ``vault passphrase change`` silently holds the OLD
    one and fails on its next vault access.  Sandbox stamps every rekey
    (``vault_rekey_stamp_file``, runtime-dir so it dies with the boot);
    comparing container start times against the stamp names exactly the
    tasks that need a restart.

    Warn-only, deliberately no ``--fix``: the remedy is restarting a
    *live agent session*, which sickbay must never do on its own.
    """
    from terok.lib.core.config import make_sandbox_config

    try:
        rekeyed_at = make_sandbox_config().vault_rekey_stamp_file.stat().st_mtime
    except OSError:
        return []  # no passphrase change since boot — nothing to flag

    results: list[_CheckResult] = []
    if project_name:
        projects = [(project_name, load_project(project_name))]
    else:
        projects = [(p.name, p) for p in list_projects()]

    for pid, project in projects:
        meta_dir = tasks_meta_dir(pid)
        if not meta_dir.is_dir():
            continue
        states = _cached_states(pid, project, states_cache)
        task_ids = list(iter_task_ids(meta_dir)) if task_id is None else [task_id]
        for tid in task_ids:
            result = _check_task_stale_passphrase(
                pid, tid, project, rekeyed_at=rekeyed_at, states=states
            )
            if result:
                results.append(result)

    return results


def _check_task_stale_passphrase(
    pid: str,
    tid: str,
    project: ProjectConfig,
    *,
    rekeyed_at: float,
    states: dict[str, str] | None = None,
) -> _CheckResult | None:
    """Check one task's container start time against the rekey stamp."""
    if not is_valid_project_name(pid) or not is_task_id(tid):
        return None
    try:
        meta = read_task_meta(tasks_meta_dir(pid), tid)
    except Exception:  # noqa: BLE001
        return None
    if meta is None:
        return None
    mode = meta.get("mode")
    if not mode:
        return None
    cname = container_name(pid, mode, tid)
    if _container_state(project, cname, states) != "running":
        return None
    started = _rt.resolve_runtime(project).container(cname).started_at
    if started is None or started >= rekeyed_at:
        return None
    return (
        "warn",
        f"Task {pid}/{tid}",
        "started before the last vault passphrase change — its supervisor still"
        " holds the OLD passphrase; restart the task to pick up the new one",
    )


def _sanitize_id(value: str) -> str:
    """Strip C0/C1 control characters from a project name for safe terminal output."""
    import unicodedata

    return "".join(
        " " if ch in "\n\r\t" else f"\\x{ord(ch):02x}" if unicodedata.category(ch)[0] == "C" else ch
        for ch in value
    )


def _abbreviate(ids: list[str], limit: int = 3) -> str:
    """Join project names with a '+N more' suffix when the list is long."""
    suffix = f" (+{len(ids) - limit} more)" if len(ids) > limit else ""
    return ", ".join(_sanitize_id(i) for i in ids[:limit]) + suffix


def _check_ssh_signer() -> _CheckResult:
    """Check SSH signer key registration against known projects."""
    from ...lib.api import vault_db

    label = "SSH signer"
    projects = list_projects()
    if not projects:
        return ("ok", label, "no projects configured")

    try:
        with vault_db() as db:
            assigned_scopes = set(db.list_scopes_with_ssh_keys())
    except Exception as exc:  # noqa: BLE001
        return ("warn", label, f"vault unreachable — {exc}")

    unregistered = [p.name for p in projects if p.name not in assigned_scopes]
    registered = len(projects) - len(unregistered)
    total = len(projects)

    if unregistered:
        return (
            "warn",
            label,
            f"{registered}/{total} project(s) have SSH keys — missing: "
            f"{_abbreviate(unregistered)}. Run 'terok project ssh-init <project>'",
        )
    return ("ok", label, f"{total}/{total} project(s) have SSH keys")


def _stream_containers(
    project_name: str | None,
    task_id: str | None,
    *,
    fix: bool,
    reporter: CheckReporter,
) -> None:
    """Stream in-container diagnostics through *reporter*, one task at a time.

    The per-task running-state check is handled inside
    [`ContainerDoctor.run`][terok.lib.orchestration.container_doctor.ContainerDoctor.run]
    — it emits an informational line for non-running containers, so we
    simply forward all tasks and let the orchestrator decide.
    """
    if project_name and task_id:
        ContainerDoctor(project_name, task_id).run(
            fix=fix,
            reporter=reporter,
            label_prefix=f"Task {project_name}/{task_id}: ",
        )
        return

    # Project or global scope — iterate all known tasks
    if project_name:
        projects = [(project_name, load_project(project_name))]
    else:
        projects = [(p.name, p) for p in list_projects()]

    for pid, _project in projects:
        meta_dir = tasks_meta_dir(pid)
        if not meta_dir.is_dir():
            continue
        for tid in iter_task_ids(meta_dir):
            ContainerDoctor(pid, tid).run(
                fix=fix,
                reporter=reporter,
                label_prefix=f"Task {pid}/{tid}: ",
            )


def _check_git_http_backend() -> _CheckResult:
    """The CGI the git gate spawns — Alpine packages it apart from git."""
    from terok.lib.api.setup import GIT_HTTP_BACKEND_HINT, git_http_backend

    label = "git http-backend"
    if backend := git_http_backend():
        return ("ok", label, str(backend))
    return ("warn", label, f"not in git's exec path ({GIT_HTTP_BACKEND_HINT})")


def _check_selinux_policy() -> _CheckResult:
    """Check SELinux policy prerequisites for socket-based services.

    The decision tree (tcp vs socket, enforcing vs permissive, policy
    installed, libselinux loadable) lives in
    [`terok_sandbox.check_selinux_status`][terok_sandbox.check_selinux_status] so sickbay and
    ``terok setup`` share one source of truth; this function only
    translates the structured result into sickbay's output shape.
    """
    from terok.lib.api.setup import (
        SelinuxStatus,
        check_selinux_status,
        selinux_install_script,
    )

    from ...lib.core.config import SETUP_INVOCATION

    label = "SELinux policy"
    # ``services.mode`` is overridable per project, so the host needs the
    # SELinux policy as soon as *any* mode in use is ``socket`` — a global
    # ``tcp`` with one socket-mode project still hits the socket denials.
    modes = {get_services_mode(), *(p.services_mode for p in list_projects())}
    result = check_selinux_status(services_mode="socket" if "socket" in modes else "tcp")

    match result.status:
        case SelinuxStatus.NOT_APPLICABLE_TCP_MODE:
            return ("ok", label, "not needed (no project uses services.mode: socket)")
        case SelinuxStatus.NOT_APPLICABLE_PERMISSIVE:
            return ("ok", label, "not needed (SELinux not enforcing)")
        case SelinuxStatus.POLICY_MISSING:
            install_cmd = f"{SETUP_INVOCATION} selinux"
            opt_out = f"or opt out: {SERVICES_TCP_OPTOUT_YAML} in {global_config_path()}"
            if result.missing_policy_tools:
                tools = ", ".join(result.missing_policy_tools)
                return (
                    "warn",
                    label,
                    f"terok_socket_t NOT installed; policy tools missing ({tools}). "
                    "Fix (pick one): sudo dnf install selinux-policy-devel policycoreutils, "
                    f"then {install_cmd}; {opt_out}",
                )
            return (
                "warn",
                label,
                "terok_socket_t NOT installed — containers cannot connect to sockets. "
                f"Fix (pick one): {install_cmd}; {opt_out}",
            )
        case SelinuxStatus.POLICY_OUTDATED:
            return (
                "warn",
                label,
                "terok_socket_t policy is outdated — it predates the per-container "
                "supervisor and lacks the rule it binds its sockets with. "
                f"Rebuild: {SETUP_INVOCATION} selinux",
            )
        case SelinuxStatus.LIBSELINUX_MISSING:
            return (
                "warn",
                label,
                "libselinux.so.1 not loadable — sockets will bind as unconfined_t "
                "and containers will be denied even with the policy installed. "
                "Fix: sudo dnf install libselinux",
            )
        case SelinuxStatus.OK:
            return (
                "ok",
                label,
                "terok_socket_t installed, binding functional "
                f"(installer: {selinux_install_script()})",
            )


def _check_recovery_acknowledged() -> _CheckResult:
    """Warn / error when the operator hasn't confirmed they saved the recovery key.

    Sandbox-side check; the marker is a zero-byte sidecar per install,
    so this is host-level (one row at the top, not per-task — terok's
    container loop deliberately excludes it from the
    [`sandbox_doctor_checks`][terok_sandbox.doctor.sandbox_doctor_checks]
    bundle).

    Two severity bands when the marker is missing: an ``error`` when
    the resolver lands on the temporary cache (kernel keyring or tmpfs
    session file): cache loss makes the vault unrecoverable without a
    saved copy. A ``warn`` applies to any durable tier (machine-bound; needs an
    off-host copy for hardware-failure DR).
    """
    label = "Recovery key acknowledged"
    try:
        from terok.lib.api.shield import RecoveryStatus

        status = RecoveryStatus.load()
    except Exception as exc:  # noqa: BLE001 - best-effort probe that never blocks sickbay
        return ("warn", label, f"check failed — {exc}")
    if status.acknowledged:
        return ("ok", label, "recovery key acknowledged")
    from terok.lib.api import bold

    reveal = bold("terok vault passphrase reveal")
    ack = bold("terok vault passphrase acknowledge")
    if status.urgent:
        return (
            "error",
            label,
            "vault recovery key UNCONFIRMED and the passphrase lives ONLY"
            " in the temporary cache (kernel keyring or tmpfs session file)"
            " — lost at reboot or earlier. Without a saved copy, cache loss"
            " makes your vault UNRECOVERABLE."
            f" Run {reveal} NOW and save the value off-host,"
            f" or {ack} if you already captured it.",
        )
    return (
        "warn",
        label,
        "vault recovery key unconfirmed — every keystore tier is"
        " machine-bound, so a hardware failure strands the vault."
        f" Run {reveal} to view and save the value off-host,"
        f" or {ack} if you already captured it.",
    )


def _check_kernel_keyring_quota() -> _CheckResult:
    """Warn when the per-uid kernel keyring is nearly full.

    A host-level gauge (the quota is per-uid, not per-task): the OCI
    runtime leaks a kernel session keyring per container, so a busy host drifts
    toward the key quota and then fails to launch with a misleading
    "Disk quota exceeded".  Sandbox owns the reading and the threshold;
    this row renders its verdict, quiet until near the edge.
    """
    label = "Kernel keyring quota"
    try:
        from terok.lib.api.setup import make_kernel_keyring_quota_check

        verdict = make_kernel_keyring_quota_check().evaluate(0, "", "")
    # Best-effort probe — a failure here must never block sickbay.
    except Exception as exc:  # noqa: BLE001
        return ("warn", label, f"check failed — {exc}")
    return (verdict.severity, label, verdict.detail)


def _check_service_confinement() -> _CheckResult:
    """Report whether this kernel confines each task's host services to their files.

    Sandbox-side, host-level check
    ([`make_service_confinement_check`][terok_sandbox.doctor.make_service_confinement_check]).
    An unconfined service otherwise says so only in its container's log.
    """
    label = "Service confinement"
    try:
        from terok.lib.api.setup import make_service_confinement_check

        from ...lib.core.config import make_sandbox_config

        verdict = make_service_confinement_check(make_sandbox_config()).evaluate(0, "", "")
    except Exception as exc:  # noqa: BLE001 - probe is best-effort; never crash sickbay
        return ("warn", label, f"check failed — {exc}")
    return (verdict.severity, label, verdict.detail)


def _check_stray_sidecars() -> _CheckResult:
    """Sweep supervisor sidecars stranded by out-of-band container removal.

    Sandbox-side, host-level check
    ([`make_stray_sidecar_check`][terok_sandbox.launch.make_stray_sidecar_check]):
    sidecars deliberately survive container stops so restarts come back
    supervised, and ``task delete`` sweeps them — a container removed
    behind terok's back (bare ``podman rm``) strands its file until
    this reconcile removes it.  The check acts on what it finds and
    reports what it swept.
    """
    label = "Stray sidecars"
    try:
        from terok.lib.integrations.sandbox import make_stray_sidecar_check

        from ...lib.core.config import make_sandbox_config

        verdict = make_stray_sidecar_check(make_sandbox_config()).evaluate(0, "", "")
    except Exception as exc:  # noqa: BLE001 - probe is best-effort; never crash sickbay
        return ("warn", label, f"check failed — {exc}")
    return (verdict.severity, label, verdict.detail)


def _check_default_agents() -> _CheckResult:
    """Warn when no global ``image.agents`` default is configured.

    Bare scope is fine on first run but noisy for fleets that want a
    deliberate roster across projects.
    """
    label = "Default agents"
    try:
        from terok.lib.integrations.executor import ExecutorConfigView

        current = ExecutorConfigView.image_agents()
    except Exception as exc:  # noqa: BLE001 - probe is best-effort; never crash sickbay
        return ("warn", label, f"check failed — {exc}")

    if current:
        return ("ok", label, f"image.agents = {current!r}")
    return (
        "warn",
        label,
        "no default selection — projects fall back to the bundled "
        "roster.  Run 'terok agents set' to pick a roster baked into "
        "L1 by default.",
    )


#: How many unauthenticated agents the credentials row names before it counts the rest.
_AGENT_CREDENTIALS_SHOWN = 3

#: The type the vault records for a credential captured by a vendor login.
_OAUTH_CREDENTIAL_TYPE = "oauth"


def _check_agent_credentials() -> _CheckResult:
    """Warn when a project's default agent has no login in its vault or exposed file.

    In-container login is no fallback: the egress firewall keeps every
    vault-relayed provider host (``api.anthropic.com`` and the like) for the
    vault, so an agent started without a stored credential cannot connect —
    the bare ConnectionRefused of terok-ai/terok#1273, which the agent's
    wrapper now turns into a refusal naming ``terok auth``.  This row finds
    it before a task does.  An exposed login is the exception: the agent
    keeps it in its own folders, and the firewall leaves its provider's
    hosts open.  The row therefore names the firewall only when no missing
    login is an exposed one.

    Checks what each project launches by default — its ``default_provider``
    when one is set, else its default agent's own credential — against the
    credential set that project reads (host-wide, or its own under
    ``credentials.scope: project``); with no project yet, the global default
    agent against the host-wide set.  Agents with no auth entry (harnesses
    that pick a provider at run time) are skipped.  A vault that cannot be
    read makes the answer unknown, reported as ``info`` — the Vault row
    already says why.  A stored Claude OAuth login that this configuration
    does not route is no credential claude can use, so it warns too.
    """
    from ...lib.core.config import exposed_credential_providers

    label = "Agent credentials"
    try:
        missing = _missing_credentials()
        unrouted = missing == [] and _claude_login_unrouted()
    except Exception as exc:  # noqa: BLE001 - a probe; never crash sickbay
        return ("warn", label, f"check failed — {exc}")

    if missing is None:
        return ("info", label, "unknown — the vault cannot be read (see Vault)")
    if unrouted:
        return (
            "warn",
            label,
            "claude's stored credential is an OAuth login this configuration does not route — "
            "set experimental: true and agent.claude.allow_oauth: true, "
            "or store an API key with 'terok auth claude'",
        )
    if not missing:
        return ("ok", label, "every default agent has a stored credential")
    names = [shown for _, _, shown in missing]
    if len(names) > _AGENT_CREDENTIALS_SHOWN:
        names = [
            *names[:_AGENT_CREDENTIALS_SHOWN],
            f"{len(missing) - _AGENT_CREDENTIALS_SHOWN} more",
        ]
    scoped, entry, _ = missing[0]
    command = f"terok auth {entry}" + (f" --project {scoped}" if scoped else "")
    behind_firewall = exposed_credential_providers().isdisjoint(entry for _, entry, _ in missing)
    reason = " (in-container login is blocked by the egress firewall)" if behind_firewall else ""
    return (
        "warn",
        label,
        f"no stored credential: {', '.join(names)} — run '{command}' on the host{reason}",
    )


def _missing_credentials() -> list[tuple[str | None, str, str]] | None:
    """Missing logins, or ``None`` when a needed vault entry cannot be checked.

    A gap comes as (scope, entry, shown): the project whose own set lacks it
    (``None`` for the host-wide set), its auth entry, and how the row names it.
    """
    from terok.lib.api.agents import (
        authenticated_entries,
        exposed_login_entries,
        load_auth_providers,
    )

    from ...lib.core.config import exposed_credential_providers

    entries = load_auth_providers()
    authed: dict[str | None, frozenset[str] | None] = {}
    missing: list[tuple[str | None, str, str]] = []
    for (scoped, entry), shown in _credential_needs().items():
        if entry not in entries:
            continue
        if scoped not in authed:
            authed[scoped] = authenticated_entries(scoped)
        stored = authed[scoped]
        if stored is None:
            if entry not in exposed_credential_providers():
                return None
            stored = exposed_login_entries(scoped)
        if entry not in stored:
            missing.append((scoped, entry, shown))
    return missing


def _claude_login_unrouted() -> bool:
    """Whether a default launch needs claude, whose stored OAuth login nothing routes to it.

    The launch's own test (``_apply_claude_oauth_overrides``): a login is
    routed under ``experimental`` with ``allow_oauth`` or ``expose_oauth_token``,
    and otherwise a bare ``claude`` refuses to start.  The vault reports one
    credential type per provider across its credential sets, so a project-scoped
    API key beside a host-wide login can raise this in error.
    """
    from terok.lib.api.agents import load_auth_providers

    from ...lib.core.config import is_claude_oauth_exposed, is_claude_oauth_proxied

    if is_claude_oauth_proxied() or is_claude_oauth_exposed():
        return False
    claude = load_auth_providers().get("claude")
    if claude is None or all(entry != "claude" for _, entry in _credential_needs()):
        return False
    types = load_vault_status().credential_types or {}
    return types.get(claude.credential_provider or "claude") == _OAUTH_CREDENTIAL_TYPE


def _credential_needs() -> dict[tuple[str | None, str], str]:
    """The credential each default launch needs, keyed by (scope, entry), as the row names it.

    With no project yet, the global default agent is what a task would run,
    against the host-wide set.
    """
    from ...lib.core.config import exposed_credential_providers, get_global_default_agent
    from ...lib.core.projects import discover_projects

    needs: dict[tuple[str | None, str], str] = {}
    # ``discover_projects``, not ``list_projects``: broken projects are
    # another row's news, and this one must not print their warnings again.
    projects, _broken = discover_projects()
    exposed = exposed_credential_providers()
    for project in projects:
        entry = _default_auth_entry(project)
        # Exposed OAuth follows the folders, not the vault namespace.
        private = project.credentials_scope == "project" or (
            project.credentials_scope == "shared-login" and entry in exposed
        )
        scoped = project.name if private else None
        needs.setdefault((scoped, entry), f"{entry} (project {scoped})" if scoped else entry)
    if not needs:
        entry = get_global_default_agent() or "claude"
        needs[(None, entry)] = entry
    return needs


def _default_auth_entry(project: ProjectConfig) -> str:
    """The auth entry *project* launches with: its provider's when one is set, else its agent's."""
    from terok.lib.api.agents import resolve_auth_provider

    if project.default_provider:
        return resolve_auth_provider(project.default_provider)
    return project.default_agent or "claude"


_GLOBAL_CHECKS = [
    ("Shield", _check_shield),
    ("Vault", _check_vault),
    ("Agent credentials", _check_agent_credentials),
    ("Recovery key acknowledged", _check_recovery_acknowledged),
    ("Kernel keyring quota", _check_kernel_keyring_quota),
    ("Service confinement", _check_service_confinement),
    ("SSH signer", _check_ssh_signer),
    ("git http-backend", _check_git_http_backend),
    ("SELinux policy", _check_selinux_policy),
    ("Stray sidecars", _check_stray_sidecars),
    ("Default agents", _check_default_agents),
]
"""Global checks paired with the label shown while they run.

The check functions return their own label inside the ``_CheckResult``
tuple, but we want to stream ``"  Shield …… "`` *before* the
check runs — so the user sees progress even on slow probes.  The
label printed up front should match the one the check returns; if it
ever drifts, the streamed line and the final marker end up on different
rows and the output looks broken.
"""


def _cmd_sickbay(
    project_name: str | None = None,
    task_id: str | None = None,
    fix: bool = False,
    system_only: bool = False,
) -> None:
    """Run health checks and report results, streaming progress line-by-line."""
    reporter = CheckReporter()

    if not task_id:
        for label, check in _GLOBAL_CHECKS:
            reporter.begin(label)
            status, _, detail = check()
            reporter.end(status, detail)
        # Visual separator between host-wide checks and per-project /
        # per-task rows that follow — same intent as ``terok setup``'s
        # blank line between stage groups.  ``--system`` prints no such
        # rows, so the separator would just dangle.
        if not system_only:
            print()

    # The per-container walk resolves podman state for every task — the slow
    # part sickbay is known for.  ``--system`` runs only the host-wide checks
    # above and falls straight through to the exit-code summary.
    if not system_only:
        states_cache: _StatesCache = {}
        for status, label, detail in _check_unfired_hooks(
            project_name, task_id, fix=fix, states_cache=states_cache
        ):
            reporter.emit(status, label, detail)
        for status, label, detail in _check_shield_annotations(project_name, task_id, states_cache):
            reporter.emit(status, label, detail)
        for status, label, detail in _check_stale_passphrase_tasks(
            project_name, task_id, states_cache
        ):
            reporter.emit(status, label, detail)

        _stream_containers(project_name, task_id, fix=fix, reporter=reporter)

        # Single-task summary: ``ok (consistent)`` iff every check for this
        # task came back clean.  Globals aren't run in the ``task_id`` scope,
        # so the reporter's worst-status at this point covers exactly the
        # three task-scoped check sets.
        if task_id and reporter.worst_status == "ok":
            reporter.emit("ok", f"Task {project_name}/{task_id}", "consistent")

    if reporter.worst_status == "error":
        sys.exit(2)
    elif reporter.worst_status == "warn":
        sys.exit(1)
