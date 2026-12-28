# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Project data models — DDD Value Objects.

Pure data types with no filesystem or subprocess I/O.  These are the
**value objects** in the domain model: they carry configuration data but
have no behavior beyond computed paths.

[`ProjectConfig`][terok.lib.core.project_model.ProjectConfig] is loaded from ``project.yml`` by the companion
[`projects`][terok.lib.core.projects] module and wrapped by the rich
[`Project`][terok.lib.domain.project.Project] aggregate to provide behavior.
"""

import re
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field

from terok.lib.integrations.sandbox import WaylandMode


class ShieldOverride(BaseModel):
    """A resolved break-glass override — shield's t10 tier (above the deny).

    ``host`` is a host, an IP, or a CIDR (shield logs a range as a warning at
    launch); ``reason`` records why the punch-through exists; ``expires`` is an
    optional date the override stays valid *through*.  Shield enforces it in
    the kernel: the override's t10 element times out at the end of that day,
    host local time, on a running task too, and a task started after it is
    not given the override at all.
    """

    model_config = ConfigDict(frozen=True)

    host: str
    reason: str
    expires: date | None = None


class ProjectConfig(BaseModel):
    """Resolved project configuration loaded from ``project.yml``.

    Pure value object — holds configuration fields with no behavior beyond
    computed paths.  The rich domain object [`Project`][terok.lib.domain.project.Project]
    wraps this and provides behavior.
    """

    model_config = ConfigDict(frozen=True)

    name: str
    description: str | None = None
    """Free-text, human-readable project description (optional; display only)."""
    security_class: str  # "online" | "gatekeeping"
    isolation: str = "shared"  # "shared" | "sealed"
    upstream_url: str | None
    default_branch: str | None
    root: Path

    tasks_root: Path  # workspace dirs
    gate_path: Path  # git gate (mirror) path
    gate_enabled: bool = True  # host-side gate mirror on/off (project.yml gate.enabled)
    gate_backups_enabled: bool = True  # back up tips before destructive gate ops
    gate_backup_retention_days: int = 30  # 0 = keep gate backups forever
    staging_root: Path | None  # gatekeeping only

    ssh_use_personal: bool = False
    """Opt in to the user's ``~/.ssh`` keys for host-side gate-sync (default off)."""
    expose_external_remote: bool = False
    human_name: str | None = None
    human_email: str | None = None
    git_authorship: str = "agent-human"
    upstream_polling_enabled: bool = True
    upstream_polling_interval_minutes: int = 5
    auto_sync_enabled: bool = False
    auto_sync_branches: list[str] = Field(default_factory=list)
    review_lag_enabled: bool = True
    """Warn when a gate branch is ahead of an open MR/PR (project.yml
    ``gatekeeping.review_lag.enabled``)."""
    review_lag_surface_in_tasks: bool = True
    """Write review-lag warnings into each task's ``~/.terok/review-status``
    (project.yml ``gatekeeping.review_lag.surface_in_tasks``)."""
    default_agent: str | None = None
    default_provider: str | None = None
    default_shell: str | None = None
    agent_config: dict[str, Any] = Field(default_factory=dict)
    credentials_scope: Literal["shared", "shared-login", "project"] = "shared"
    """What the project keeps to itself: nothing (``shared``), its agent
    folders under ``<root>/mounts`` (``shared-login``), or these and its
    logins, in the vault DB under set ``<name>`` instead of ``"default"``
    (``project``).  Computed via ``credential_set`` and
    ``project_mounts_dir`` on this class."""
    shutdown_timeout: int = 10
    memory: str | None = None
    """Podman ``--memory`` value from ``run.memory`` in project.yml."""
    shm_size: str | None = None
    """Size of ``/dev/shm`` from ``run.shm_size`` (project overrides global)."""
    cpus: str | None = None
    """Podman ``--cpus`` value from ``run.cpus`` in project.yml."""
    gpus: str | bool | list[str] | None = None
    """GPU passthrough selector from ``run.gpus`` in project.yml.

    ``"all"``/``true`` passes through every vendor detected on the
    host; ``"nvidia"``, ``"amd"``, ``"intel"`` (single, comma-separated,
    or a list) select vendors explicitly, and a ``:N`` suffix
    (``"amd:1"``) grants single devices.  Kept in the raw config shape —
    terok-executor normalizes it at launch via
    [`normalize_gpus`][terok_sandbox.config_schema.normalize_gpus].
    """
    wayland: WaylandMode = WaylandMode.NONE
    """Project-only Wayland desktop access; independent of GPU passthrough.

    Both enabled modes require the global experimental opt-in at task start.
    """
    nested_containers: bool = False
    """Project runs podman/docker inside its container (see ``run.nested_containers``)."""
    perf: bool = False
    """Grant the ``perfmon`` capability from ``run.perf`` in project.yml.

    Curated alias for in-container ``perf`` sampling — travels through
    terok-executor's typed ``caps`` channel, never freeform flags.
    Rootless scope: the task samples its own processes, user-space
    only, and only when the host's ``kernel.perf_event_paranoid``
    sysctl is ≤ 2 (the launch path warns when it isn't).
    """
    aslr_control: bool = False
    """Allow processes to disable ASLR for sanitizer/debugging runs.

    Resolved from ``run.aslr_control`` (project overrides global); sandbox owns
    the narrow seccomp policy and receives this through ``SandboxConfig``.
    """
    hosts_file: str = "none"
    """Base of the task's ``/etc/hosts``, passed to podman as ``--hosts-file``.

    Resolved from ``run.hosts_file`` (project overrides global).
    """
    podman_args: list[str] = Field(default_factory=list)
    """Freeform extra ``podman run`` flags from ``run.podman_args``.

    Expert escape hatch, appended verbatim after the flags terok
    derives.  Sandbox validates the list twice — at project.yml parse
    time and again at flag assembly — rejecting sandbox-managed flags,
    mounts that shadow sandbox targets, and isolation-weakening flags
    (``--privileged``, ``--security-opt``).
    """
    runtime: Literal["crun", "krun"] | None = None
    """OCI runtime selector from ``run.runtime``.

    ``None`` (default) means "use the global default", which itself
    falls through to ``"crun"`` — the OCI runtime podman drives by
    default on every supported distro.  ``"krun"`` selects KVM-microVM
    isolation; gated on the global ``experimental: true`` flag at
    runtime selection time so a typo never silently boots the
    experimental backend.

    Sizing reuses the standard ``memory`` / ``cpus`` knobs — podman
    writes them into the OCI spec and the runtime reads them there;
    no krun-specific knob.
    """
    timezone: str | None = None
    """IANA timezone for task containers (from ``run.timezone``).

    ``None`` lets terok-executor fall back to the host's timezone; pass an
    explicit string (``"UTC"``, ``"Europe/Prague"``) to override — including
    to pin containers to UTC for reproducible runs.
    """
    services_mode: Literal["tcp", "socket"] = "socket"
    """Effective host↔container IPC transport for this project's tasks.

    Resolved at load time from the project's ``services.mode`` override,
    falling back to the global ``services.mode`` in ``config.yml``.  The
    vocabulary mirrors sandbox's
    [`ServicesMode`][terok_sandbox.config_schema.ServicesMode]; the
    per-container supervisor makes mixed modes on one host safe, so a
    ``krun`` project can pin ``tcp`` while the rest stay on ``socket``.
    """
    clearance: Literal["prompt", "mute", "off"] = "prompt"
    """Who is asked about a connection the shield refused, for this project's tasks.

    Resolved at load time from the project's ``services.clearance``,
    falling back to the global ``services.clearance`` in ``config.yml``,
    which is ``prompt`` when unset.  The vocabulary mirrors sandbox's
    ``ClearanceMode``: ``prompt`` puts each refusal to the operator,
    ``mute`` starts the task's clearance hub with the task muted, ``off``
    starts no hub (nor verdict server) at all.  The value reaches the
    container's supervisor through its sidecar, written at creation and
    rewritten by every restart, so a change applies at the task's next
    start.
    """
    task_name_categories: list[str] | None = None
    shield_down_on_task_run: bool = True
    shield_on_task_restart: str = "retain"
    shield_sets: tuple[str, ...] | None = None
    """Egress sets granted to tasks (t40) — built-in sets and the operator's own, by name.

    ``None`` (unset) and an empty tuple grant no set;
    [`RECOMMENDED_SET`][terok.lib.core.egress_sets.RECOMMENDED_SET] grants
    every built-in set in [`EGRESS_SETS`][terok.lib.core.egress_sets.EGRESS_SETS]
    — never a user set, which is granted only by naming it."""
    shield_allow: tuple[str, ...] = ()
    """Extra hosts allowed at egress — shield's t40 project-allow tier."""
    shield_override: tuple[ShieldOverride, ...] = ()
    """Break-glass overrides above the security-deny — shield's t10 tier."""
    # Lifecycle hooks (host-side commands)
    hook_pre_start: str | None = None
    hook_post_start: str | None = None
    hook_post_ready: str | None = None
    hook_post_stop: str | None = None
    # Image configuration (flattened from image: section)
    base_image: str = "ubuntu:24.04"
    family: Literal["deb", "rpm"] | None = None
    """Package family override for L0/L1 builds.

    ``None`` lets terok-executor auto-detect from *base_image*; set
    explicitly when the auto-detect allowlist doesn't recognise the
    image (rocky, alma, suse, …).
    """
    agents: str = "all"
    """Comma-separated roster entries to install in L1 (or ``"all"``)."""
    snippet_inline: str | None = None
    snippet_path: Path | None = None
    """The file ``image.user_snippet_file`` names — ``~`` expanded, relative to the project directory."""
    # Shared task directory (multi-agent IPC)
    shared_dir: Path | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def is_sealed(self) -> bool:
        """Whether this project copies task data, retaining only narrow live IPC/input mounts."""
        return self.isolation == "sealed"

    # Plain ``@property`` (not ``@computed_field``) so model_dump() does NOT
    # serialise these derived values back into project.yml — round-tripping
    # them would fail validation under ``extra="forbid"``.
    @property
    def task_shared_dir(self) -> Path | None:
        """Host directory shared by tasks, suppressed for sealed projects."""
        return None if self.is_sealed else self.shared_dir

    @property
    def credential_set(self) -> str:
        """Vault DB namespace for this project's stored credentials.

        ``"default"`` is the host-wide bucket every project sees unless it
        keeps its own logins.  When ``credentials_scope`` is
        ``"project"``, the project's name is used as the set name so its
        logins live in their own row keyed by ``(project.name, provider)``
        and never collide with another project's tokens.
        """
        return self.name if self.credentials_scope == "project" else "default"

    @property
    def known_family(self) -> str | None:
        """Package family of the task image, when recognizable.

        The explicit ``family:`` override when set, else detected from
        ``base_image`` by terok-executor's lenient ``known_family`` —
        ``None`` for unrecognized images.  Used to render family-aware
        agent instructions (``apt`` vs ``dnf``); image builds use the
        strict variant instead.
        """
        from terok.lib.integrations.executor import known_family

        return known_family(self.base_image, self.family)

    @property
    def project_mounts_dir(self) -> Path:
        """Per-project agent-config mount tree (``_claude-config/`` etc.).

        Not consulted when ``credentials_scope`` is ``"shared"``.  That
        case is resolved separately via
        [`sandbox_live_mounts_dir`][terok.lib.core.config.sandbox_live_mounts_dir]
        — keeping the global path off the value object avoids a domain →
        config import cycle.
        """
        return self.root / "mounts"


_PROJECT_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")

#: Reserved names that would collide with vault namespace conventions.
#: ``"default"`` is the shared credential bucket every project starts on;
#: a project literally named ``default`` with ``credentials_scope: project``
#: would silently overwrite the host-wide row.
_RESERVED_PROJECT_NAMES: frozenset[str] = frozenset({"default"})


def is_valid_project_name(project_name: str) -> bool:
    """Return whether *project_name* matches the ``[a-z0-9][a-z0-9_-]*`` contract.

    Pattern-only — this is the structural/path-safety predicate used by
    discovery and task-path guards.  Reserved-name policy (e.g.
    ``"default"``) lives in [`validate_project_name`][terok.lib.core.project_model.validate_project_name]
    instead: a legacy on-disk project named ``default`` must still be
    *discoverable* so [`discover_projects`][terok.lib.core.projects.discover_projects]
    can surface it as broken (with a rename hint) rather than silently
    dropping it from the listing.
    """
    return bool(project_name) and _PROJECT_NAME_RE.fullmatch(project_name) is not None


_BRANCH_FORBIDDEN_CHARS = frozenset(' ~^:?*[\\"$`')
"""Characters git refuses in a ref name, plus the quote, dollar and backtick
that would break the quoted YAML scalar and the Dockerfile ``ENV`` line a
branch name is written into."""


def validate_branch_name(branch: str) -> None:
    """Refuse a branch name git would refuse, or one the project templates cannot carry.

    Mirrors ``git check-ref-format --branch``: not ``HEAD`` or ``@``, no
    control or invisible format characters, no ``..`` or ``@{``, no leading
    ``-``, no trailing ``.``, and no path component that is empty, starts
    with ``.`` or ends in ``.lock``.  Invisible characters are refused on
    purpose: git tolerates them, but a name an operator cannot see whole
    has no place in a project file.  Raises ValueError naming the value.
    """
    components = branch.split("/")
    offending = (
        not branch
        or branch in ("@", "HEAD")
        or any(
            ch in _BRANCH_FORBIDDEN_CHARS or unicodedata.category(ch).startswith("C")
            for ch in branch
        )
        or ".." in branch
        or "@{" in branch
        or branch.startswith("-")
        or branch.endswith(".")
        or any(not part or part.startswith(".") or part.endswith(".lock") for part in components)
    )
    if offending:
        raise ValueError(
            f"Invalid branch name {branch!r}: use the characters git accepts in a ref name, "
            "without quotes, '$' or '`'"
        )


def validate_project_name(project_name: str) -> None:
    """Ensure a project name is safe for use as a directory and OCI image name.

    Raises SystemExit if the name is empty, contains uppercase letters, path
    separators or traversal sequences, uses characters outside
    ``[a-z0-9_-]``, or collides with a reserved name (currently only
    ``"default"`` — the shared vault credential bucket).
    """
    if not project_name or _PROJECT_NAME_RE.fullmatch(project_name) is None:
        raise SystemExit(
            f"Invalid project name '{project_name}': "
            "must start with a lowercase letter or digit, followed by lowercase letters, "
            "digits, hyphens, or underscores"
        )
    if project_name in _RESERVED_PROJECT_NAMES:
        raise SystemExit(
            f"Project name '{project_name}' is reserved (it collides with the shared "
            "credential bucket).  Pick a different name."
        )
