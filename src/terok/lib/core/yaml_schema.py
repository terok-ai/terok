# SPDX-FileCopyrightText: 2025 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Pydantic v2 models mirroring the raw YAML structure of project.yml and config.yml.

These are **Tier 1** models: they validate types, enums, and unknown-key typos
(``extra="forbid"``) but do *not* resolve paths or merge config layers.  The
companion modules [`projects`][terok.lib.core.projects] and
[`config`][terok.lib.core.config] transform these into resolved runtime objects.

Sections owned by lower-level packages live in those packages' own
``config_schema`` modules and are imported here for composition:

- [`terok_sandbox.config_schema`][terok_sandbox.config_schema] owns ``paths``, ``credentials``,
  ``vault``, ``gate_server``, ``services``, ``shield``, ``network``,
  ``ssh`` (eight sandbox-consumed sections).
- [`terok_executor.config_schema`][terok_executor.config_schema] owns ``image``.
- ``terok_clearance.config_schema`` owns ``clearance``.

terok itself owns the remaining four global sections (``tui``,
``logs``, ``tasks``-global, ``git``-global) plus every
``project.yml``-only section.  Task-lifecycle hooks (``run.hooks``)
and the shared ``run:`` settings live in sandbox. Project-only desktop
access extends that schema in ``RawProjectRunSection``.
[`RawGlobalConfig`][terok.lib.core.yaml_schema.RawGlobalConfig]
inherits from [`ExecutorConfigView`][terok_executor.config_schema.ExecutorConfigView]
and flips back to ``extra="forbid"`` because terok knows the full
ecosystem section set — a typo at the top level (``tuii:``) is
caught here.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, ClassVar, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from terok.lib.core.project_model import validate_branch_name
from terok.lib.integrations.clearance import RawClearanceSection
from terok.lib.integrations.executor import ExecutorConfigView, RawImageSection
from terok.lib.integrations.sandbox import (
    ClearanceMode,
    RawRunSection,
    RawSSHSection,
    ServicesMode,
    WaylandMode,
    validate_project_allow,
    validate_target,
)

# ---------------------------------------------------------------------------
# Shared reusable validators / annotated types
# ---------------------------------------------------------------------------


def _coerce_name_categories(v: object) -> list[str] | None:
    """Normalize ``name_categories``: single string → list, empty → None.

    Raises [`ValueError`][ValueError] for non-string, non-list inputs (e.g. ``42``).
    """
    if v is None:
        return None
    if isinstance(v, str):
        return [v.strip()] if v.strip() else None
    if isinstance(v, list):
        if not v:
            return None
        if not all(isinstance(item, str) for item in v):
            raise ValueError("name_categories items must be strings")
        return v
    raise ValueError(f"name_categories must be a string or list of strings, got {type(v).__name__}")


NameCategories = Annotated[list[str] | None, BeforeValidator(_coerce_name_categories)]
"""Reusable type: ``list[str] | str | None`` coerced to ``list[str] | None``."""


def _coerce_none_sections(data: Any, section_keys: frozenset[str]) -> Any:
    """Pre-process raw YAML: coerce ``None`` section values to ``{}``.

    Only keys listed in *section_keys* are coerced — leaf keys that are
    legitimately ``None`` (e.g. ``upstream_url``) are left untouched.
    """
    if not isinstance(data, dict):
        return data
    return {k: ({} if k in section_keys and v is None else v) for k, v in data.items()}


# ---------------------------------------------------------------------------
# Project YAML section models
# ---------------------------------------------------------------------------


class RawProjectSection(BaseModel):
    """The ``project:`` section of project.yml."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(
        default=None, description="Unique project name / slug (lowercase, ``[a-z0-9_-]``)"
    )
    description: str | None = Field(
        default=None, description="Free-text, human-readable project description (display only)"
    )
    security_class: str = Field(
        default="gatekeeping",
        description="Security mode: ``gatekeeping`` (gated mirror, default) or ``online`` (direct push)",
    )
    isolation: str = Field(
        default="shared", description="shared (bind mounts) or sealed (no mounts)"
    )

    @model_validator(mode="before")
    @classmethod
    def _accept_legacy_keys(cls, data: Any) -> Any:
        """Read pre-rename ``id`` / ``name`` keys from older ``project.yml`` files.

        Before the rename, ``id`` was the slug and ``name`` a free-text display
        label.  Now ``name`` is the slug and ``description`` the label.  When the
        legacy ``id`` key is present we treat the file as pre-rename: its ``id``
        becomes ``name`` and any old ``name`` becomes ``description``.  New files
        (no ``id`` key) pass through untouched.
        """
        if isinstance(data, dict) and "id" in data:
            data = dict(data)
            legacy_slug = data.pop("id")
            if data.get("name") is not None and data.get("description") is None:
                data["description"] = data["name"]
            data["name"] = legacy_slug
        return data

    @field_validator("security_class")
    @classmethod
    def _validate_security_class(cls, v: str) -> str:
        """Normalize and validate the security class enum."""
        v = v.strip().lower()
        if v not in ("online", "gatekeeping"):
            raise ValueError(f"must be 'online' or 'gatekeeping', got {v!r}")
        return v

    @field_validator("isolation")
    @classmethod
    def _validate_isolation(cls, v: str) -> str:
        """Normalize and validate the isolation mode enum."""
        v = v.strip().lower()
        if v not in ("shared", "sealed"):
            raise ValueError(f"must be 'shared' or 'sealed', got {v!r}")
        return v


class RawGitSection(BaseModel):
    """The ``git:`` section of project.yml."""

    model_config = ConfigDict(extra="forbid")

    upstream_url: str | None = Field(
        default=None, description="Repository URL to clone into task containers"
    )
    default_branch: str | None = Field(
        default=None, description="Default branch name (e.g. ``main``)"
    )
    human_name: str | None = Field(
        default=None, description="Human name for git committer identity"
    )

    @field_validator("default_branch")
    @classmethod
    def _branch_git_accepts(cls, value: str | None) -> str | None:
        """The branch reaches a Dockerfile ``ENV`` line and git itself; refuse what either chokes on."""
        if value:
            validate_branch_name(value)
        return value

    human_email: str | None = Field(
        default=None, description="Human email for git committer identity"
    )
    authorship: str | None = Field(
        default=None,
        description=(
            "How agent/human map to git author/committer."
            " Values: ``agent-human``, ``human-agent``, ``agent``, ``human``"
        ),
    )


class RawGlobalGitSection(BaseModel):
    """The ``git:`` section of global config.yml (identity fields only)."""

    model_config = ConfigDict(extra="forbid")

    human_name: str | None = Field(
        default=None, description="Human name for git committer identity"
    )
    human_email: str | None = Field(
        default=None, description="Human email for git committer identity"
    )
    authorship: str | None = Field(
        default=None,
        description=(
            "How agent/human map to git author/committer."
            " Values: ``agent-human``, ``human-agent``, ``agent``, ``human``"
        ),
    )


class RawTasksSection(BaseModel):
    """The ``tasks:`` section of project.yml."""

    model_config = ConfigDict(extra="forbid")

    root: str | None = Field(default=None, description="Override task workspace root directory")
    name_categories: NameCategories = Field(
        default=None,
        description="Word categories for auto-generated task names (string or list of strings)",
    )


class RawGateBackups(BaseModel):
    """Nested ``gate.backups`` settings — safety net for destructive gate ops.

    Every confirmed destructive branch change (delete, force-update) saves
    the old tip under a hidden backup ref in the gate, in the same atomic
    step.  ``enabled: false`` turns those backups off; the gate's push
    hook still backs up agent force-pushes and deletes.  ``retention_days``
    bounds how long the backups accumulate (``0`` keeps them forever).
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=True, description="Back up branch tips before destructive gate ops"
    )
    retention_days: int = Field(
        default=30, description="Days before backups expire (0 = keep forever)"
    )


class RawGateSection(BaseModel):
    """The ``gate:`` section of project.yml.

    ``enabled`` and ``upstream_url`` are orthogonal knobs.  Four combinations:

    - ``enabled=True`` + upstream set → host mirrors upstream; container
      clones from the mirror (the default; current behaviour).
    - ``enabled=True`` + no upstream → host initialises a remoteless bare
      repo; the container still gets a remote to push to.
    - ``enabled=False`` + upstream set → host never touches the remote;
      the container fetches directly from upstream.  Useful when the host
      has no path to the upstream but the container does (firewall,
      corporate proxy), or when the mirror is simply unwanted.
    - ``enabled=False`` + no upstream → no git plumbing; the container
      starts with an empty workspace.

    When upstream is absent the two classes still differ: ``gatekeeping``
    clones the workspace from the gate's local mirror, while ``online`` —
    whose purpose is exposing an upstream — has nothing to expose and the
    container starts with an empty workspace.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=True,
        description="Enable the host-side git gate mirror for this project",
    )
    path: str | None = Field(default=None, description="Override git gate (mirror) path")
    backups: RawGateBackups = Field(default_factory=lambda: RawGateBackups())

    @model_validator(mode="before")
    @classmethod
    def _coerce_none_backups(cls, data: Any) -> Any:
        """Coerce a bare ``backups:`` key (YAML None) to an empty dict."""
        if isinstance(data, dict) and data.get("backups") is None:
            data["backups"] = {}
        return data


class RawUpstreamPolling(BaseModel):
    """Nested ``gatekeeping.upstream_polling`` settings."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=True, description="Poll upstream for new commits")
    interval_minutes: int = Field(default=5, description="Polling interval in minutes")


class RawAutoSync(BaseModel):
    """Nested ``gatekeeping.auto_sync`` settings."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(default=False, description="Auto-sync branches from upstream to gate")
    branches: list[str] = Field(default_factory=list, description="Branch names to auto-sync")


class RawReviewLag(BaseModel):
    """Nested ``gatekeeping.review_lag`` settings."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(
        default=True,
        description="Warn when a gate branch is ahead of an open MR/PR on the forge",
    )
    surface_in_tasks: bool = Field(
        default=True,
        description="Write the warning into each task's ~/.terok/review-status",
    )


class RawGatekeepingSection(BaseModel):
    """The ``gatekeeping:`` section of project.yml."""

    model_config = ConfigDict(extra="forbid")

    staging_root: str | None = Field(
        default=None, description="Staging directory for gatekeeping builds"
    )
    expose_external_remote: bool = Field(
        default=False,
        description="Add upstream URL as ``external`` remote in gatekeeping containers",
    )
    upstream_polling: RawUpstreamPolling = Field(default_factory=RawUpstreamPolling)
    auto_sync: RawAutoSync = Field(default_factory=RawAutoSync)
    review_lag: RawReviewLag = Field(default_factory=RawReviewLag)

    @model_validator(mode="before")
    @classmethod
    def _coerce_none_subsections(cls, data: Any) -> Any:
        """Coerce None sub-sections to empty dicts."""
        if isinstance(data, dict):
            for key in ("upstream_polling", "auto_sync", "review_lag"):
                if data.get(key) is None:
                    data[key] = {}
        return data


def _project_allow_entry(entry: str) -> str:
    """One ``shield.allow`` entry, held to shield's own rule for the project-allow tier.

    The check runs when the project loads, so an entry shield would refuse
    names its key there, not in the launch that first meets it.
    """
    validate_project_allow(entry)
    return entry


class RawShieldOverride(BaseModel):
    """One ``shield.override`` break-glass entry (shield's t10 tier).

    A t10 override sits *above* the security-deny, so it can reach a host the
    firewall would otherwise refuse — including private (RFC 1918) addresses.
    A host, an IP, or a CIDR: opening the agent to several local services is
    a legitimate way to run, so a range is accepted, but shield logs it as a
    warning at launch because it widens a whole subnet through the firewall.
    A ``reason`` is mandatory so the punch-through is auditable.
    """

    model_config = ConfigDict(extra="forbid")

    host: str = Field(
        description=(
            "Host, IP, or CIDR to allow above the deny, on every port "
            "(a range is logged as a warning)"
        )
    )
    reason: str = Field(description="Why this break-glass override exists (audit trail)")

    expires: date | None = Field(
        default=None,
        description=(
            "Optional ISO-8601 date the override stays valid through.  The "
            "kernel ends it at the end of that day (host local time), on a "
            "running task too; a task started later never gets it"
        ),
    )

    @field_validator("host")
    @classmethod
    def _host_without_a_port(cls, host: str) -> str:
        """Refuse a host that is no bare target — one carrying a port above all.

        An override opens the whole host.  A port that was read and dropped
        would pass for one that is enforced.
        """
        try:
            validate_target(host)
        except ValueError as exc:
            raise ValueError(
                f"{exc} — an override names a host, an IP address or a CIDR alone and "
                "opens every port on it; shield.allow holds a host with its port"
            ) from None
        return host


class RawShieldProjectSection(BaseModel):
    """The ``shield:`` section of project.yml.

    ``down_on_task_run`` / ``on_task_restart`` default to ``None`` (inherit from
    global ``config.yml``); ``allow`` / ``override`` are additive project layers
    that stack on top of the global defaults.
    """

    model_config = ConfigDict(extra="forbid")

    down_on_task_run: bool | None = Field(
        default=None,
        description="Take the shield down when the task container is created",
    )
    on_task_restart: Literal["retain", "up"] | None = Field(
        default=None,
        description="Shield policy on container restart: ``retain`` or ``up``",
    )
    sets: list[str] | None = Field(
        default=None,
        description=(
            "Egress sets granted to this project's tasks: built-in sets, which "
            "reach public destinations only, and your own from "
            "``~/.config/terok/egress-sets/<name>.txt``.  "
            "``recommended`` grants every built-in set (never your own); unset "
            "or an empty list grants none.  A named user set whose file is "
            "missing or invalid fails the project's load.  "
            "See ``terok shield sets`` for the available names"
        ),
    )
    allow: list[Annotated[str, AfterValidator(_project_allow_entry)]] = Field(
        default_factory=list,
        description=(
            "Extra hosts allowed at egress (shield's t40 project-allow tier): a domain "
            "name, an IP address or a CIDR.  ``host:port`` allows that port only, TCP "
            "and UDP.  A host on your own network is reached too: shield resolves such "
            "an entry when the task starts, restarts or reloads its policy, and allows "
            "the addresses it finds"
        ),
    )
    override: list[RawShieldOverride] = Field(
        default_factory=list,
        description="Break-glass overrides above the security-deny (shield's t10 tier)",
    )


class RawServicesProjectSection(BaseModel):
    """The ``services:`` section of project.yml.

    ``mode`` defaults to ``None`` (inherit the global ``services.mode``
    from ``config.yml``); ``tcp`` or ``socket`` pins the host↔container
    IPC transport for this project's tasks regardless of the global
    choice.  Same vocabulary as the global section sandbox owns, so the
    documented opt-out snippet works at either level.

    ``clearance`` works the same way for who is asked about a refusal:
    unset inherits the global ``services.clearance`` (itself ``prompt``
    when unset).  Unlike the global key, which sandbox reads leniently so
    a typo cannot cost the rest of ``config.yml``, a value here outside
    the three modes fails the project's load and names the key — the
    project is the operator's to fix, and guessing a mode for it could
    silence prompts nobody chose to silence.
    """

    model_config = ConfigDict(extra="forbid")

    mode: ServicesMode | None = Field(
        default=None,
        description=(
            "Host↔container IPC transport for this project's tasks: "
            "``tcp`` or ``socket``; unset inherits the global ``services.mode``"
        ),
    )
    clearance: ClearanceMode | None = Field(
        default=None,
        description=(
            "Who is asked about a connection the shield refused, for this project's "
            "tasks: ``prompt`` (the operator, live), ``mute`` (nobody — the task "
            "starts muted, and can be unmuted while it runs) or ``off`` (no clearance "
            "hub at all — nothing prompts, and no prompt can allow anything).  The "
            "shield refuses either way; under ``mute`` and ``off`` the audit log is a "
            "refusal's only record.  Unset inherits the global ``services.clearance``.  "
            "A change applies at the task's next start (a restart included)"
        ),
    )


class RawCredentialsSection(BaseModel):
    """The ``credentials:`` section of project.yml.

    Two things can be the project's own: the agent folders its tasks mount
    (settings, history, skills) and the logins in the vault.  With
    ``shared-login`` the folders are, and a host-wide login still serves
    the project.  With ``project`` both are, so the project starts with no
    login and has to be authenticated via ``terok auth --project``.
    """

    model_config = ConfigDict(extra="forbid")

    scope: Literal["shared", "shared-login", "project"] = Field(
        default="shared",
        description=(
            "``shared`` (default when unset) mounts the host-wide agent folders "
            "and uses the host-wide logins.  ``shared-login``, which the "
            "new-project wizard writes, gives the project's tasks agent folders "
            "of their own under the project directory and keeps the host-wide "
            "logins.  ``project`` separates the logins too: they must be "
            "authenticated with ``terok auth --project <name>``."
        ),
    )


class RawProjectRunSection(RawRunSection):
    """Project launch settings, including an explicit desktop-access grant."""

    wayland: WaylandMode = Field(
        default=WaylandMode.NONE,
        description=(
            "Wayland desktop access for the project's tasks; both enabled modes "
            "require global experimental: true or --experimental and add host attack surface"
        ),
    )


class RawProjectImageSection(RawImageSection):
    """The ``image:`` section of project.yml — the config.yml image keys plus a Dockerfile snippet.

    The snippet is project configuration only: the project's image build
    pastes it into the L2 Dockerfile, and config.yml refuses it.
    """

    user_snippet_inline: str | None = Field(
        default=None, description="Inline Dockerfile snippet injected into the project image"
    )
    user_snippet_file: str | None = Field(
        default=None,
        description=(
            "Path to a file holding a Dockerfile snippet; ``~`` expands and a "
            "relative path resolves against the project directory"
        ),
    )


# ---------------------------------------------------------------------------
# Top-level project YAML
# ---------------------------------------------------------------------------


_DEFAULT_AGENT_DESCRIPTION = "Default agent provider (e.g. ``claude``, ``codex``)"
_DEFAULT_PROVIDER_DESCRIPTION = (
    "Default LLM endpoint provider the agent routes to (e.g. ``openrouter``)"
)
_DEFAULT_SHELL_DESCRIPTION = (
    "What the new-task dialog selects to log in to: ``bash`` or an installed "
    "agent (default: ``bash``)"
)


class RawProjectYaml(BaseModel):
    """Validated structure of a ``project.yml`` file."""

    model_config = ConfigDict(extra="forbid")

    project: RawProjectSection = Field(default_factory=RawProjectSection)
    git: RawGitSection = Field(default_factory=RawGitSection)
    ssh: RawSSHSection = Field(default_factory=RawSSHSection)
    tasks: RawTasksSection = Field(default_factory=RawTasksSection)
    gate: RawGateSection = Field(default_factory=RawGateSection)
    gatekeeping: RawGatekeepingSection = Field(default_factory=RawGatekeepingSection)
    run: RawProjectRunSection = Field(default_factory=RawProjectRunSection)
    shield: RawShieldProjectSection = Field(default_factory=RawShieldProjectSection)
    services: RawServicesProjectSection = Field(default_factory=RawServicesProjectSection)
    image: RawProjectImageSection = Field(default_factory=RawProjectImageSection)
    credentials: RawCredentialsSection = Field(default_factory=RawCredentialsSection)
    default_agent: str | None = Field(default=None, description=_DEFAULT_AGENT_DESCRIPTION)
    default_provider: str | None = Field(default=None, description=_DEFAULT_PROVIDER_DESCRIPTION)
    default_shell: str | None = Field(default=None, description=_DEFAULT_SHELL_DESCRIPTION)
    shared_dir: bool | str | None = Field(
        default=None,
        description=(
            "Writable folder shared by the host and project tasks. The wizard sets ``true`` "
            "to create it under the tasks root. An absolute path selects a host folder. "
            "Omit or set ``false`` to disable. Sealed tasks never mount it."
        ),
    )
    agent: dict[str, Any] = Field(
        default_factory=dict,
        description="Agent configuration dict (model, timeout, instructions, etc.)",
    )

    _SECTION_KEYS: ClassVar[frozenset[str]] = frozenset(
        {
            "project",
            "git",
            "ssh",
            "tasks",
            "gate",
            "gatekeeping",
            "run",
            "shield",
            "services",
            "image",
            "credentials",
            "agent",
        }
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_none_to_defaults(cls, data: Any) -> Any:
        """Coerce top-level ``None`` section values to ``{}``."""
        return _coerce_none_sections(data, cls._SECTION_KEYS)


# ---------------------------------------------------------------------------
# Global config section models — terok-owned only
#
# Sandbox-owned sections (paths, credentials, vault, gate_server, services,
# shield, network, ssh) live in [`terok_sandbox.config_schema`][terok_sandbox.config_schema]; the
# executor-owned ``image`` section lives in [`terok_executor.config_schema`][terok_executor.config_schema].
# Both are pulled in by [`RawGlobalConfig`][terok.lib.core.yaml_schema.RawGlobalConfig] via inheritance from
# [`ExecutorConfigView`][terok_executor.config_schema.ExecutorConfigView].
# ---------------------------------------------------------------------------


class RawTUISection(BaseModel):
    """Global ``tui:`` section."""

    model_config = ConfigDict(extra="forbid")

    default_tmux: bool = Field(
        default=False, description="Default to tmux mode when launching the TUI"
    )
    theme: str | None = Field(
        default=None,
        description=(
            "Textual theme applied at TUI startup (e.g. ``textual-dark``, "
            "``ansi-dark``).  Maintained automatically: picking a theme in "
            "the TUI's command palette writes the choice here so it "
            "persists across sessions.  Unset — or a name the installed "
            "Textual doesn't know — keeps the default theme."
        ),
    )
    external_editor: bool = Field(
        default=False,
        description=(
            "Open texts from the TUI — instructions, ``project.yml``, "
            "``config.yml`` and Docker snippets — straight in ``$EDITOR`` "
            "when it is set, instead of the integrated text editor.  With "
            "this off, the integrated editor offers ``$EDITOR`` on a button.  "
            "The editor gets a draft copy; a text that would not load is "
            "refused when the editor exits, and the real file stays "
            "unchanged.  ``$EDITOR`` must wait until the file is closed "
            "(e.g. ``code --wait``).  Honoured only on a local-terminal TUI "
            "— the web TUI (``terok-web`` / textual-serve) always uses the "
            "integrated editor, as there is no terminal to suspend to."
        ),
    )
    desktop_entry: Literal["auto", "skip", "install"] = Field(
        default="auto",
        description=(
            "XDG desktop-entry install policy for ``terok setup`` "
            "(default: ``auto``).  ``auto`` installs only when "
            "``xdg-utils`` is on PATH and otherwise skips with a hint.  "
            "``skip`` always skips silently — recommended for headless "
            "hosts that will never resolve the launcher.  ``install`` "
            "always installs, using the built-in fallback writer when "
            "``xdg-utils`` is missing."
        ),
    )
    container_resync_seconds: int = Field(
        default=14400,
        ge=0,
        description=(
            "Full container-state resync interval, in seconds (default: "
            "14400 = 4 hours).  The task list is driven by events — inotify on "
            "task metadata plus a podman event stream — so this periodic resync "
            "is only insurance against a missed event, and is deliberately slow "
            "(à la a Kubernetes informer resync).  Set it low (e.g. ``2``) on a "
            "monitor where inotify can't be trusted (network filesystem, or no "
            "podman event stream), trading disk activity for fault tolerance; "
            "set ``0`` to disable the resync entirely and rely purely on events."
        ),
    )


class RawLogsSection(BaseModel):
    """Global ``logs:`` section."""

    model_config = ConfigDict(extra="forbid")

    partial_streaming: bool = Field(
        default=True, description="Enable typewriter-effect streaming for log viewing"
    )


class RawTasksGlobalSection(BaseModel):
    """Global ``tasks:`` section."""

    model_config = ConfigDict(extra="forbid")

    name_categories: NameCategories = Field(
        default=None,
        description="Word categories for auto-generated task names (string or list of strings)",
    )


# ---------------------------------------------------------------------------
# Top-level global config YAML
# ---------------------------------------------------------------------------


class RawGlobalConfig(ExecutorConfigView):
    """Validated structure of the global ``config.yml`` file.

    Composed from the ecosystem's per-package schemas:

    - Sandbox-owned sections (``paths``, ``credentials``, ``vault``,
      ``gate_server``, ``services``, ``shield``, ``network``, ``ssh``)
      come from [`SandboxConfigView`][terok_sandbox.config_schema.SandboxConfigView]
      via [`ExecutorConfigView`][terok_executor.config_schema.ExecutorConfigView].
    - Executor-owned ``image`` comes from
      [`ExecutorConfigView`][terok_executor.config_schema.ExecutorConfigView].
    - Clearance-owned ``clearance`` is ``terok_clearance.RawClearanceSection``,
      added here: neither view below composes it, and both tolerate it.
    - The ``run`` section (including the nested ``hooks``) is
      inherited transparently from sandbox via the same chain — the
      shared run settings apply at both project and global level, with
      project values overriding globals per the resolver below.
    - The four terok-owned global sections (``tui``, ``logs``,
      ``tasks``-global, ``git``-global) are added explicitly.

    ``extra="forbid"`` flips back on at this top-of-stack layer because
    terok knows every legitimate section.  A typo at the top level
    (``tuii:``) is caught here, even though sandbox / executor would
    have tolerated it via their ``extra="allow"`` posture.
    """

    model_config = ConfigDict(extra="forbid")

    tui: RawTUISection = Field(default_factory=RawTUISection)
    logs: RawLogsSection = Field(default_factory=RawLogsSection)
    tasks: RawTasksGlobalSection = Field(default_factory=RawTasksGlobalSection)
    git: RawGlobalGitSection = Field(default_factory=RawGlobalGitSection)
    clearance: RawClearanceSection = Field(default_factory=RawClearanceSection)
    default_agent: str | None = Field(default=None, description=_DEFAULT_AGENT_DESCRIPTION)
    default_provider: str | None = Field(default=None, description=_DEFAULT_PROVIDER_DESCRIPTION)
    default_shell: str | None = Field(default=None, description=_DEFAULT_SHELL_DESCRIPTION)
    agent: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Agent configuration for every project (model, timeout, instructions, "
            "etc.); a project's ``agent:`` section is merged over it.  In "
            "``instructions``, a list that holds ``_inherit`` keeps the bundled "
            "default and a list without it replaces the default.  The "
            "``instructions.md`` next to this file joins this layer as its last entry."
        ),
    )

    _SECTION_KEYS: ClassVar[frozenset[str]] = frozenset(
        {
            "credentials",
            "paths",
            "tui",
            "logs",
            "shield",
            "services",
            "vault",
            "gate_server",
            "network",
            "ssh",
            "tasks",
            "git",
            "clearance",
            "run",
            "image",
            "agent",
        }
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_none_to_defaults(cls, data: Any) -> Any:
        """Coerce top-level ``None`` section values to ``{}``."""
        return _coerce_none_sections(data, cls._SECTION_KEYS)

    @field_validator("image", mode="before")
    @classmethod
    def _refuse_snippets(cls, image: Any) -> Any:
        """Refuse a Dockerfile snippet in config.yml, naming the project.yml that takes it."""
        if isinstance(image, dict) and (
            keys := [key for key in ("user_snippet_inline", "user_snippet_file") if key in image]
        ):
            raise ValueError(
                f"{', '.join(keys)}: a Dockerfile snippet is set per project, "
                "in the project's project.yml"
            )
        return image
