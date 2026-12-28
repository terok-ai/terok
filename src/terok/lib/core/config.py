# SPDX-FileCopyrightText: 2025 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Global configuration, directory helpers, and image path resolution."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

if TYPE_CHECKING:
    from pydantic import BaseModel
    from terok_util import ConfigStack

    from terok.lib.core.project_model import ProjectConfig
    from terok.lib.core.yaml_schema import RawGlobalConfig
    from terok.lib.integrations.sandbox import ClearanceMode, SandboxConfig, ServicesMode

from terok_util import config_file_paths, writable_config_path

from ..util.net import PublicHost
from ..util.yaml import YAMLError, dump as _yaml_dump, load as _yaml_load
from .paths import config_root as _config_root_base

# ``ServicesMode`` / ``RawGlobalConfig`` (and pydantic's ``ValidationError``)
# are imported lazily — inside ``_load_validated`` / ``__getattr__`` below —
# because ``yaml_schema`` pulls the executor wheel and the sandbox adapter
# pulls terok-sandbox.  Importing this module (e.g. for ``declare_setup_invocation``
# on the CLI hot path) must not drag in that stack; only reading/validating the
# config does.

__all_public_reexports__ = ("ServicesMode",)
"""Re-exported from [`terok_sandbox.config_schema`][terok_sandbox.config_schema] — one SSOT for
the ``services.mode`` Literal; sandbox owns the schema, terok just
forwards the type so downstream callers can stay inside the terok
namespace if they prefer."""

# ---------- Prefix & roots ----------


#: Declares, for the sandbox layer's re-run hints, the invocation under
#: which sandbox setup is embedded in this front-end (protocol shared by
#: string with terok-sandbox — only the front-end knows its own verbs).
SETUP_INVOCATION_ENV = "TEROK_SETUP_INVOCATION"

#: This front-end's spelling of the setup invocation.
SETUP_INVOCATION = "terok setup"


def declare_setup_invocation() -> None:
    """Publish the setup spelling for sandbox-composed hints."""
    os.environ.setdefault(SETUP_INVOCATION_ENV, SETUP_INVOCATION)


def get_prefix() -> Path:
    """
    Minimal prefix helper used primarily for pip/venv installs.

    Order:
    - If TEROK_PREFIX is set, use it.
    - Otherwise, use sys.prefix.

    Note: Do not use this for config/data discovery - see the dedicated
    helpers below which follow common Linux/XDG conventions.
    """
    env = os.environ.get("TEROK_PREFIX")
    if env:
        return Path(env).expanduser().resolve()
    return Path(sys.prefix).resolve()


def projects_dir() -> Path:
    """
    System projects directory. Uses FHS/XDG via terok.lib.paths.

    Returns the ``projects`` subdirectory under the base config root.
    """
    return _config_root_base().resolve() / "projects"


def global_config_search_paths() -> list[Path]:
    """Config file merge order (lowest → highest priority).

    When ``TEROK_CONFIG_FILE`` is set, returns only that single path.
    Otherwise: ``/etc/terok`` → ``sys.prefix/etc/terok`` → ``~/.config/terok``.
    """
    return [path for _, path in config_file_paths()]


def global_config_path() -> Path:
    """User-editable global config file path.

    Returns the highest-priority writable config location — the file the
    user would edit to customise their setup.  Used for locating sibling
    files (e.g. ``instructions.md``) in the user's config directory.

    When ``TEROK_CONFIG_FILE`` is set, that path; otherwise
    ``~/.config/terok/config.yml`` (or XDG equivalent), and
    ``/etc/terok/config.yml`` for root.  The same derivation every
    sibling package uses
    (``terok_util.writable_config_path``),
    so every writer agrees.
    """
    return writable_config_path()


# ---------- Global config (cached) ----------


_validated_config_cache: RawGlobalConfig | None = None
_raw_config_cache: dict[str, Any] | None = None


def _build_config_stack(layers: list[tuple[str, Path]] | None = None) -> ConfigStack:
    """Build a `ConfigStack` from the existing files among *layers* (default: all layers).

    Loads each layer independently; unreadable or malformed files are
    skipped with a stderr warning so the remaining layers still apply.
    """
    from terok_util import ConfigStack
    from terok_util.config_stack import ConfigScope

    from ..util.logging_utils import warn_user

    stack = ConfigStack()
    for label, path in config_file_paths() if layers is None else layers:
        if not path.is_file():
            continue
        try:
            raw = _yaml_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, UnicodeDecodeError) as exc:
            warn_user("config", f"Cannot read {path} ({type(exc).__name__}). Skipping layer.")
            continue
        except YAMLError:
            # Parser diagnostics can reproduce credential values from the source.
            warn_user("config", f"Malformed YAML in {path}. Skipping layer.")
            continue
        if not isinstance(raw, dict):
            warn_user(
                "config", f"{path}: expected mapping, got {type(raw).__name__}. Skipping layer."
            )
            continue
        stack.push(ConfigScope(label, path, raw))
    return stack


def _load_validated() -> RawGlobalConfig:
    """Merge all config layers, validate, and return a typed model (cached).

    Warnings are emitted once on first load; subsequent calls return the
    cached result without re-parsing or re-warning.
    """
    from pydantic import ValidationError

    from .yaml_schema import RawGlobalConfig

    global _validated_config_cache  # noqa: PLW0603
    if _validated_config_cache is not None:
        return _validated_config_cache

    stack = _build_config_stack()
    merged = stack.resolve()
    if not merged:
        _validated_config_cache = RawGlobalConfig()
        return _validated_config_cache

    try:
        _validated_config_cache = RawGlobalConfig.model_validate(merged)
    except ValidationError as exc:
        from ..util.logging_utils import warn_user

        sources = ", ".join(str(s.source) for s in stack.scopes if s.data)
        field_errors = "; ".join(_format_config_error(error) for error in exc.errors()[:3])
        warn_user("config", f"Invalid config ({sources}): {field_errors}. Using defaults.")
        _validated_config_cache = RawGlobalConfig()
    return _validated_config_cache


def validate_global_config(text: str) -> str | None:
    """Return why *text* would not work as the user config file, or ``None`` if it would.

    *text* takes the place of the file at
    [`global_config_path`][terok.lib.core.config.global_config_path], the
    top config layer.  It is merged over the lower layers and validated
    the way startup validates the config.  At startup an invalid result
    falls back to defaults with only a stderr warning, so an editor uses
    this to refuse such a save.  Nothing is written.
    """
    from pydantic import ValidationError
    from terok_util.config_stack import ConfigScope

    from .yaml_schema import RawGlobalConfig

    *lower_layers, (label, path) = config_file_paths()
    try:
        edited = _yaml_load(text) or {}
    except YAMLError:
        return f"Malformed YAML in {path}"
    except Exception as exc:  # noqa: BLE001 - YAML parsers can raise anything; report it
        return f"Malformed YAML in {path}: {type(exc).__name__}"
    if not isinstance(edited, dict):
        return f"{path}: the top level must be a mapping of settings (key: value)"

    stack = _build_config_stack(lower_layers)
    stack.push(ConfigScope(label, path, edited))
    try:
        RawGlobalConfig.model_validate(stack.resolve())
    except ValidationError as exc:
        # A lower layer can hold the bad key, so name every merged source.
        sources = ", ".join(str(scope.source) for scope in stack.scopes if scope.data)
        errors = (f"  {_format_config_error(error)}" for error in exc.errors())
        return "\n".join((f"Invalid config (merged from {sources}):", *errors))
    return None


def _format_config_error(error: Mapping[str, Any]) -> str:
    """Describe invalid settings without exposing credential input."""
    location = error["loc"]
    if location and location[0] == "credentials":
        from .yaml_schema import RawGlobalConfig

        credentials_model = cast(
            "type[BaseModel]", RawGlobalConfig.model_fields["credentials"].annotation
        )
        if len(location) > 1 and location[1] not in credentials_model.model_fields:
            return "credentials: unsupported setting"
        # Only schema-defined locations are safe; validators may quote their input.
        return f"{'.'.join(map(str, location[:2]))}: invalid value"
    return f"{'.'.join(map(str, location))}: {error['msg']}"


def load_global_config() -> dict[str, Any]:
    """Load and return the merged global terok configuration as a dict."""
    global _raw_config_cache  # noqa: PLW0603
    if _raw_config_cache is not None:
        return _raw_config_cache
    _raw_config_cache = _build_config_stack().resolve()
    return _raw_config_cache


def get_global_section(key: str) -> dict[str, Any]:
    """Return a top-level section from the global config, defaulting to ``{}``.

    If the value under *key* is not a dict (e.g. the user wrote ``git: "oops"``),
    returns ``{}`` to avoid ``AttributeError`` in callers that expect ``.get()``.
    """
    cfg = load_global_config()
    value = cfg.get(key, {})
    return value if isinstance(value, dict) else {}


# ---------- Path resolution ----------


def _resolve_path(
    env_var: str | None,
    config_key: tuple[str, str] | None,
    default: Callable[[], Path],
) -> Path:
    """Resolve a path: env var → global config → computed default."""
    if env_var:
        env = os.environ.get(env_var)
        if env:
            return Path(env).expanduser().resolve()

    if config_key:
        try:
            section = get_global_section(config_key[0])
            val = section.get(config_key[1])
            if val:
                return Path(val).expanduser().resolve()
        except (OSError, KeyError, TypeError, ValueError, YAMLError) as exc:
            from ..util.logging_utils import log_warning

            log_warning(
                f"Config key {config_key[0]}.{config_key[1]} lookup failed: {exc}; "
                f"using default path"
            )

    return default().resolve()


def sandbox_live_dir() -> Path:
    """Container-writable runtime data (tasks, agent mounts).

    All directories that are bind-mounted into containers live under this
    tree.  For hardened installations, mount on a separate partition with
    ``noexec,nosuid,nodev``.

    Precedence:
    - ``TEROK_SANDBOX_LIVE_DIR`` environment variable.
    - Global config ``paths.sandbox_live_dir``.
    - Namespace root + ``sandbox-live/``.
    """
    from terok_util import namespace_state_dir

    return _resolve_path(
        "TEROK_SANDBOX_LIVE_DIR",
        ("paths", "sandbox_live_dir"),
        lambda: namespace_state_dir("sandbox-live"),
    )


def sandbox_live_mounts_dir() -> Path:
    """Provider config mounts directory (container-writable).

    Each agent/tool gets a subdirectory (e.g. ``_claude-config/``) that is
    bind-mounted into task containers.
    """
    return sandbox_live_dir() / "mounts"


def gate_repos_dir() -> Path:
    """Directory that holds per-project bare gate repos.

    Precedence:
    - ``gate_server.repos_dir`` in global config (explicit override).
    - Sandbox's default ``gate_base_path`` (``sandbox/gate/``).
    """
    custom = _load_validated().gate_server.repos_dir
    if custom:
        return Path(custom).expanduser().resolve()
    return make_sandbox_config().gate_base_path


def _xdg_config_subdir(subdir: str) -> Path:
    """Return ``$XDG_CONFIG_HOME/terok/<subdir>`` (or ``~/.config/…`` fallback)."""
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else Path.home() / ".config") / "terok" / subdir


def user_projects_dir() -> Path:
    """User projects directory.

    Precedence:
    - Global config: paths.user_projects_dir
    - XDG_CONFIG_HOME/terok/projects
    - ~/.config/terok/projects
    """
    return _resolve_path(
        None, ("paths", "user_projects_dir"), lambda: _xdg_config_subdir("projects")
    )


def egress_sets_dir() -> Path:
    """Directory of the operator's own egress sets — ``XDG_CONFIG_HOME/terok/egress-sets``.

    One ``<name>.txt`` per set, beside the user's projects and ``config.yml``
    (``~/.config/terok/egress-sets`` without ``XDG_CONFIG_HOME``).  The
    sets are host lists the operator authors and shares across projects,
    so they live with the rest of the user's terok configuration.
    """
    return _xdg_config_subdir("egress-sets")


def build_dir() -> Path:
    """
    Directory for build artifacts (generated Dockerfiles, etc.).

    Resolution order:
    - Global config: paths.build_dir
    - Otherwise: core_state_dir()/build
    """
    from .paths import core_state_dir

    return _resolve_path(None, ("paths", "build_dir"), lambda: core_state_dir() / "build")


def archive_dir() -> Path:
    """Namespace archive tree for project and task archives.

    All archived data lives under one discoverable location::

        archive/
            <ts>_<project>.tar.gz     # deleted-project snapshots
            <project>/tasks/          # task archives (live projects)

    The ``<project>/`` subdirectory is bundled into the project tar and
    removed on project deletion — freeing the name for reuse.
    """
    from terok_util import namespace_state_dir

    return namespace_state_dir("archive").resolve()


def vault_dir() -> Path:
    """Return the base directory for the vault (token broker DB, SSH signer keys).

    Precedence:
    - ``TEROK_VAULT_DIR`` environment variable.
    - Global config ``credentials.dir``.
    - Namespace root + ``vault/`` (honors ``paths.root``).

    The pre-0.8 ``TEROK_CREDENTIALS_DIR`` env var is gone — operators
    on pre-0.8 layouts are expected to delete the legacy
    ``credentials/`` directory and start fresh.
    """
    from terok_util import namespace_state_dir

    return _resolve_path(
        "TEROK_VAULT_DIR",
        ("credentials", "dir"),
        lambda: namespace_state_dir("vault"),
    )


def make_sandbox_config(project: ProjectConfig | None = None) -> SandboxConfig:
    """Construct a `SandboxConfig` for sandbox operations.

    *project* overlays the per-project settings a launch must honour —
    including ``services_mode``, ``clearance``, ``aslr_control`` and
    ``hosts_file``. Omit it for project-agnostic operations (vault, state
    paths, sickbay host checks), which read the global config alone.

    Bridges terok's config layer (env vars → config.yml → XDG defaults) to
    sandbox's plain dataclass.  Sandbox uses its own ``state_dir`` default
    (``~/.local/share/terok/sandbox/``) — terok no longer overrides it.

    Port fields pass ``None`` (unresolved — consumers that launch services
    call ``cfg.with_resolved_ports()`` to allocate via sandbox's shared
    port registry) or an explicit ``int`` from config.yml.  This factory
    is side-effect-free, matching sandbox's R2 contract: config inspection
    and sickbay paths must not silently bind sockets.

    This is the **single source of truth** for config bridging — every
    [`SandboxConfig`][terok_sandbox.SandboxConfig] field that terok
    controls must be set here.

    ## terok's config-equality promise

    For every field with a representation in the shared ``config.yml``
    schema that sandbox/executor own, the cfg this function constructs
    matches what standalone sandbox would have read from the same file
    — modulo user-supplied ``--flag`` / env overrides.  Runtime-only
    ambient context with no config-file representation may be added
    additively but must not shadow a schema field.  Sandbox/executor
    accept any ``SandboxConfig`` without enforcement; third-party
    orchestrators choose their own contracts.

    Diff ``terok executor show-config`` against standalone
    ``terok-executor show-config`` over the same config.yml to verify.
    """
    from terok.lib.integrations.sandbox import SandboxConfig

    return SandboxConfig(
        vault_dir=vault_dir(),
        gate_port=get_gate_server_port(),
        token_broker_port=get_vault_token_broker_port(),
        ssh_signer_port=get_vault_ssh_signer_port(),
        shield_disabled=get_shield_disable_firewall_no_protection(),
        shield_audit=get_shield_audit(),
        shield_dnsmasq_path=get_shield_dnsmasq_path(),
        shield_bypass_duration=get_shield_bypass_duration(),
        services_mode=project.services_mode if project is not None else get_services_mode(),
        clearance=project.clearance if project is not None else get_services_clearance(),
        aslr_control=project.aslr_control if project is not None else get_global_aslr_control(),
        hosts_file=project.hosts_file if project is not None else get_global_hosts_file(),
    )


def get_global_aslr_control() -> bool:
    """Return the global ``run.aslr_control`` opt-in; projects may override it."""
    return _load_validated().run.aslr_control


def get_global_hosts_file() -> str:
    """Return the global ``run.hosts_file`` value; projects may override it."""
    return _load_validated().run.hosts_file


def get_global_shm_size() -> str | None:
    """Return the default size of a task's shared memory, or leave it to Podman."""
    return _load_validated().run.shm_size


def get_global_human_name() -> str | None:
    """Return git.human_name from global config, or None if not set."""
    return _load_validated().git.human_name


def get_global_human_email() -> str | None:
    """Return git.human_email from global config, or None if not set."""
    return _load_validated().git.human_email


def get_global_default_agent() -> str | None:
    """Return default_agent from global config, or None if not set."""
    return _load_validated().default_agent


def get_global_default_provider() -> str | None:
    """Return default_provider from global config, or None if not set."""
    return _load_validated().default_provider


def get_global_default_shell() -> str | None:
    """Return ``default_shell`` from global config, or ``None`` if not set."""
    return _load_validated().default_shell


def get_tui_default_tmux() -> bool:
    """Return whether to default to tmux mode for TUI, or False if not set."""
    return _load_validated().tui.default_tmux


def get_tui_external_editor() -> bool:
    """Return whether TUI text editing goes straight to ``$EDITOR``.

    Default ``False``, as a set ``$EDITOR`` is not always the operator's
    choice: some distributions set it by default.  The integrated editor
    then offers ``$EDITOR`` on a button.  The TUI only honours this on a
    local-terminal session — the web TUI always uses the integrated editor.
    """
    return _load_validated().tui.external_editor


def get_tui_theme() -> str | None:
    """Return the Textual theme name to apply at TUI startup, or ``None`` if not set."""
    return _load_validated().tui.theme


def save_tui_theme(theme: str) -> None:
    """Persist *theme* as ``tui.theme`` in the user's global config file.

    A surgical round-trip update of
    [`global_config_path`][terok.lib.core.config.global_config_path]:
    only the one key changes — everything else in the file, comments
    included, survives via ruamel's round-trip mode.  The file is
    written as operator-owned config: in place when it exists, created
    private when it does not.  Invalidates the in-process config caches
    so subsequent reads observe the new value.

    Raises:
        OSError: The config file or its directory cannot be read or written.
        YAMLError: The existing file is malformed, or its top level is
            not a mapping — the file is left untouched rather than
            clobbered with a theme-only stump.
    """
    from terok_util import write_config_file

    global _validated_config_cache, _raw_config_cache  # noqa: PLW0603
    path = global_config_path()
    data: dict[str, Any] = {}
    if path.is_file():
        raw = _yaml_load(path.read_text(encoding="utf-8"))
        if raw is not None and not isinstance(raw, dict):
            raise YAMLError(f"{path}: expected a mapping at top level, got {type(raw).__name__}")
        data = raw or {}
    tui = data.get("tui")
    if not isinstance(tui, dict):
        tui = {}
        data["tui"] = tui
    tui["theme"] = theme
    write_config_file(path, _yaml_dump(data))
    _validated_config_cache = None
    _raw_config_cache = None


def get_tui_desktop_entry() -> str:
    """Return the XDG desktop-entry install policy for ``terok setup``.

    One of ``"auto"`` (install when ``xdg-utils`` is present, else skip
    with a hint), ``"skip"`` (always skip silently — sensible default
    for headless hosts), or ``"install"`` (always install, falling back
    to the built-in writer when ``xdg-utils`` is missing).

    Global config (config.yml)::

        tui:
          desktop_entry: skip   # auto (default) | skip | install
    """
    return _load_validated().tui.desktop_entry


def get_tui_container_resync_seconds() -> int:
    """Return the container-state resync interval in seconds (default 14400 = 4h).

    The task list updates from events (inotify + podman event stream); this
    periodic full resync is only insurance against a missed event, so it is
    slow by default.  ``0`` disables it (pure event-driven); a small value
    (e.g. ``2``) suits a monitor where inotify can't be trusted.

    Global config (config.yml)::

        tui:
          container_resync_seconds: 2   # default 14400 (4 hours); 0 disables
    """
    return _load_validated().tui.container_resync_seconds


def get_logs_partial_streaming() -> bool:
    """Return whether partial streaming is enabled for log viewing (default True).

    Global config (config.yml)::

        logs:
          partial_streaming: false  # disable typewriter effect
    """
    return _load_validated().logs.partial_streaming


def get_task_name_categories() -> list[str] | None:
    """Return ``tasks.name_categories`` from global config, or ``None`` if unset.

    The value may be a list of category strings (e.g. ``["animals", "food"]``)
    or a single string.  Returns ``None`` when the key is absent or empty.
    """
    return _load_validated().tasks.name_categories


# Presentation-layer hint appended to CLI/TUI messages when the shield is weakened.
SHIELD_SECURITY_HINT = "See: https://terok-ai.github.io/terok/shield-security/"


def get_vault_bypass() -> bool:
    """Return whether the vault is globally bypassed.

    .. danger::

        When True, real API keys and OAuth tokens are mounted directly into
        task containers via shared config directories — the same behavior as
        before the vault was implemented.  Use only for debugging or
        environments where the vault cannot run.

    Global config (config.yml)::

        vault:
          bypass_no_secret_protection: true
    """
    return _load_validated().vault.bypass_no_secret_protection


def get_services_mode() -> ServicesMode:
    """Return the service transport mode (``"tcp"`` or ``"socket"``).

    Global config (config.yml)::

        services:
          mode: tcp   # or "socket"
    """
    return _load_validated().services.mode


def get_services_clearance() -> ClearanceMode:
    """Return the global ``services.clearance``: who is asked about a refused connection.

    ``prompt`` (the default), ``mute`` or ``off``; a project's own
    ``services.clearance`` overrides it.  Sandbox owns the key, and reads it
    leniently — an unknown value warns and reads as ``prompt`` rather than
    invalidating the whole file.

    Global config (config.yml)::

        services:
          clearance: mute   # or "prompt" / "off"
    """
    return _load_validated().services.clearance


def vault_transport_for(mode: ServicesMode) -> Literal["direct", "socket"]:
    """Map a services mode to the vault transport (``"direct"`` or ``"socket"``).

    ``socket`` → ``"socket"`` (containers read the mounted Unix socket),
    anything else → ``"direct"`` (containers connect to the broker's TCP
    port).  One knob, two vocabularies — kept aligned in this single
    place so the listener and the container-side routing cannot disagree,
    whichever layer (global or per-project) the mode came from.
    """
    return "socket" if mode == "socket" else "direct"


def get_vault_token_broker_port() -> int | None:
    """Return the explicit vault token-broker port, or ``None`` for auto-allocation.

    Global config (config.yml)::

        vault:
          port: 18700   # omit for auto-allocation
    """
    return _load_validated().vault.port


def get_vault_ssh_signer_port() -> int | None:
    """Return the explicit vault SSH-signer port, or ``None`` for auto-allocation.

    Global config (config.yml)::

        vault:
          ssh_signer_port: 18701   # omit for auto-allocation
    """
    return _load_validated().vault.ssh_signer_port


def get_shield_disable_firewall_no_protection() -> bool:
    """Return whether the shield firewall is globally disabled (kill-switch).

    .. danger::

        This is a **dangerous transitional override** that disables the egress
        firewall entirely.  It exists only as an escape hatch for users whose
        podman version is incompatible with the OCI-hook-based shield.  It
        will be removed once terok-shield supports all target podman versions.

    Global config (config.yml)::

        shield:
          disable_firewall_no_protection: true
    """
    return _load_validated().shield.disable_firewall_no_protection


def get_shield_down_on_task_run() -> bool:
    """Return the global default for ``shield.down_on_task_run``."""
    return _load_validated().shield.down_on_task_run


def get_shield_on_task_restart() -> str:
    """Return the global default for ``shield.on_task_restart``."""
    return _load_validated().shield.on_task_restart


def get_shield_audit() -> bool:
    """Return the global default for ``shield.audit``."""
    return _load_validated().shield.audit


def get_shield_dnsmasq_path() -> Path | None:
    """Return the dnsmasq binary configured as ``shield.dnsmasq_path``, if any."""
    return _load_validated().shield.dnsmasq_path


def get_shield_bypass_duration() -> str:
    """Return how long ``shield.bypass_duration`` keeps the timed allow-all window open."""
    return _load_validated().shield.bypass_duration


DEFAULT_PUBLIC_HOST = ".localhost"
"""Each task at its own name under ``.localhost``, so a browser keeps one gate cookie per task."""


def get_public_host() -> PublicHost:
    """The host task web links advertise, from ``TEROK_PUBLIC_HOST``.

    A leading dot makes the value a suffix each task's container name goes
    in front of; see [`PublicHost`][terok.lib.util.net.PublicHost].
    """
    value = os.environ.get("TEROK_PUBLIC_HOST", "").strip() or DEFAULT_PUBLIC_HOST
    try:
        return PublicHost.parse(value)
    except ValueError as exc:
        raise SystemExit(f"TEROK_PUBLIC_HOST {exc}") from exc


def get_gate_server_port() -> int | None:
    """Return the explicit gate server port, or ``None`` for auto-allocation."""
    return _load_validated().gate_server.port


def get_gate_server_suppress_warning() -> bool:
    """Return whether to suppress the systemd suggestion warning."""
    return _load_validated().gate_server.suppress_systemd_warning


def get_global_hooks() -> tuple[str | None, str | None, str | None, str | None]:
    """Return ``(pre_start, post_start, post_ready, post_stop)`` from ``run.hooks``."""
    h = _load_validated().run.hooks
    return h.pre_start, h.post_start, h.post_ready, h.post_stop


def get_global_run_runtime() -> str | None:
    """Return the global ``run.runtime`` default, or ``None`` if unset.

    Source of truth for the installation-wide OCI-runtime preference —
    consulted by [`resolve_runtime`][terok.lib.core.runtime.resolve_runtime]
    when no project value (and no ``TEROK_RUNTIME`` env var) override
    is present.  ``None`` means "no opinion, take the resolver's
    fallback" (``"crun"``).
    """
    return _load_validated().run.runtime


def get_global_agent_config() -> dict[str, Any]:
    """Return the ``agent:`` section from the global config, or ``{}``."""
    return get_global_section("agent")


# ---------- Experimental feature flag ----------

_experimental: bool = False


def is_experimental() -> bool:
    """Return whether experimental features are enabled (CLI flag or config).

    Checks the runtime flag (set by ``--experimental``) first, then falls
    back to the ``experimental:`` key in ``config.yml``.
    """
    return _experimental or _load_validated().experimental


def require_experimental(feature: str) -> None:
    """Refuse *feature* without the experimental opt-in, naming both ways to give it."""
    if not is_experimental():
        raise SystemExit(
            f"{feature} requires the experimental flag.  Set "
            "`experimental: true` in your config.yml, or pass "
            "`--experimental` on the command line."
        )


def set_experimental(value: bool) -> None:
    """Enable or disable experimental features globally."""
    global _experimental  # noqa: PLW0603
    _experimental = value


# ---------- Agent-specific config (agent: section) ----------


def _claude_agent_config() -> dict:
    """Return the ``agent.claude`` sub-dict, guarding against non-dict values."""
    claude = _load_validated().agent.get("claude")
    return claude if isinstance(claude, dict) else {}


def get_claude_allow_oauth() -> bool:
    """Return ``agent.claude.allow_oauth`` from global config (default False).

    When True (and experimental is enabled), the vault handles
    Claude OAuth credentials normally.  The shield blocks
    ``api.anthropic.com`` to prevent phantom token leaks to Claude Code's
    hardcoded ``BASE_API_URL``.

    Global config (config.yml)::

        agent:
          claude:
            allow_oauth: true
    """
    return _claude_agent_config().get("allow_oauth", False) is True


def get_claude_expose_oauth_token() -> bool:
    """Return ``agent.claude.expose_oauth_token`` from global config (default False).

    When True (and experimental is enabled), the vault is
    bypassed for Claude entirely.  The real ``.credentials.json`` in the
    shared mount is exposed to the container, and Claude Code manages its
    own token refresh.  Shield must allow ``api.anthropic.com`` and
    ``platform.claude.com``.

    Global config (config.yml)::

        agent:
          claude:
            expose_oauth_token: true
    """
    return _claude_agent_config().get("expose_oauth_token", False) is True


def is_claude_oauth_proxied() -> bool:
    """Return True when Claude OAuth traffic is routed through the proxy.

    Centralises the three-mode decision so callers don't duplicate the
    flag combination logic:

    - **Skipped** (default): experimental off or allow_oauth off — Claude
      OAuth bypasses the proxy entirely.
    - **Proxied**: experimental + allow_oauth — proxy handles OAuth auth,
      shield denies ``api.anthropic.com`` to prevent direct access.
    - **Exposed**: experimental + expose_oauth_token — real OAuth token
      mounted directly for Claude Code subscription features.
    """
    return is_experimental() and get_claude_allow_oauth() and not get_claude_expose_oauth_token()


def is_claude_oauth_exposed() -> bool:
    """Return True when the real Claude OAuth token is intentionally exposed.

    Exposed mode trades token security for Claude Code subscription
    features — the real ``.credentials.json`` is mounted directly
    instead of being replaced with a phantom marker.
    """
    return is_experimental() and get_claude_expose_oauth_token()


# ---------- Codex OAuth config (agent.codex.*) ----------

CODEX_VAULTED_OAUTH_REQUIRES_EXPERIMENTAL = True
"""SSOT for whether secure vaulted Codex OAuth still requires ``experimental``.

The insecure exposed-token path intentionally remains experimental
forever.  This switch only controls the secure path where real OAuth
tokens stay in the host-side vault and task containers see synthetic
Codex auth state.
"""


def _codex_agent_config() -> dict:
    """Return the ``agent.codex`` sub-dict, guarding against non-dict values."""
    codex = _load_validated().agent.get("codex")
    return codex if isinstance(codex, dict) else {}


def get_codex_allow_oauth() -> bool:
    """Return ``agent.codex.allow_oauth`` from global config (default False).

    When True (and experimental is enabled), the vault brokers Codex
    OAuth end-to-end: the in-container ``auth.json`` carries a phantom
    access/refresh token plus a synthetic ``id_token``; shared
    ``~/.codex/config.toml`` is patched so both OpenAI API traffic and
    ChatGPT ``/backend-api`` traffic ride through the vault.  Shield
    denies ``api.openai.com`` to prevent accidental direct hits.

    Global config (config.yml)::

        agent:
          codex:
            allow_oauth: true
    """
    return _codex_agent_config().get("allow_oauth", False) is True


def get_codex_expose_oauth_token() -> bool:
    """Return ``agent.codex.expose_oauth_token`` from global config (default False).

    When True (and experimental is enabled), the real Codex ``auth.json``
    is copied into the shared mount so the in-container Codex CLI reads
    the live OAuth token directly.  The vault is bypassed for Codex.
    Shield must allow ``api.openai.com``.

    Global config (config.yml)::

        agent:
          codex:
            expose_oauth_token: true
    """
    return _codex_agent_config().get("expose_oauth_token", False) is True


def is_codex_oauth_proxied() -> bool:
    """Return True when Codex OAuth traffic is routed through the proxy.

    The proxied/vaulted path relies on the ``oauth_refresh`` block in
    ``codex.yaml`` for background token rotation, the phantom ``auth.json``
    written by `_codex_oauth_mount_writer` for in-container auth brokering,
    and the shared Codex config patch selected by terok's environment
    builder.

    Flip [`CODEX_VAULTED_OAUTH_REQUIRES_EXPERIMENTAL`][terok.lib.core.config.CODEX_VAULTED_OAUTH_REQUIRES_EXPERIMENTAL]
    to lift this secure path out of experimental without touching the
    insecure exposed mode, which remains permanently experimental.
    """
    gate_open = not CODEX_VAULTED_OAUTH_REQUIRES_EXPERIMENTAL or is_experimental()
    return gate_open and get_codex_allow_oauth() and not get_codex_expose_oauth_token()


def is_codex_oauth_exposed() -> bool:
    """Return True when the real Codex OAuth token is intentionally exposed.

    Exposed mode trades token security for direct Codex control of the
    session — the real ``auth.json`` is mounted into every task
    container instead of being replaced with the synthetic shared store.
    """
    return is_experimental() and get_codex_expose_oauth_token()


# ---------- Antigravity login config (agent.antigravity.*) ----------


def get_antigravity_expose_oauth_token() -> bool:
    """Return ``agent.antigravity.expose_oauth_token`` from global config (default False).

    When True (and experimental is enabled), the real Google login is copied
    into the shared mount and Antigravity CLI renews it itself.  There is no
    ``allow_oauth`` counterpart: Google's Antigravity terms prohibit using its
    OAuth tokens in third-party software outside the official runtime, so the
    login is never routed through the vault.  A Gemini API key is.

    Global config (config.yml)::

        agent:
          antigravity:
            expose_oauth_token: true
    """
    antigravity = _load_validated().agent.get("antigravity")
    config = antigravity if isinstance(antigravity, dict) else {}
    return config.get("expose_oauth_token", False) is True


def is_antigravity_login_exposed() -> bool:
    """Return True when the real Google login is intentionally exposed to tasks."""
    return is_experimental() and get_antigravity_expose_oauth_token()


# ---------- Cross-provider OAuth gate ----------


def exposed_credential_providers() -> frozenset[str]:
    """Providers whose real credential file is mounted writable on purpose.

    The executor mounts every shared credential file read-only by default
    (terok-ai/terok#873).  Providers in experimental ``expose_oauth_token``
    mode are the explicit opt-out: the agent intentionally manages its
    own token, so the writable bind is required.
    """
    exposed: set[str] = set()
    if is_claude_oauth_exposed():
        exposed.add("claude")
    if is_codex_oauth_exposed():
        exposed.add("codex")
    if is_antigravity_login_exposed():
        exposed.add("antigravity")
    return frozenset(exposed)


def is_login_enabled_for(provider: str) -> bool:
    """Return True when the vendor login is operationally enabled for *provider*.

    Gated providers (currently claude and codex, whose login yields an OAuth
    credential) require the experimental flag plus a per-provider
    ``allow_oauth`` or ``expose_oauth_token`` config key.  Antigravity's login
    has the exposed mode only.  Ungated providers
    fall through to True so user-facing menus continue to surface the login
    where the underlying flow does not depend on terok's experimental gate.
    """
    if provider == "claude":
        return is_claude_oauth_proxied() or is_claude_oauth_exposed()
    if provider == "codex":
        return is_codex_oauth_proxied() or is_codex_oauth_exposed()
    if provider == "antigravity":
        return is_antigravity_login_exposed()
    return True


def __getattr__(name: str) -> object:
    """Lazily resolve the ``ServicesMode`` re-export (PEP 562).

    ``ServicesMode`` is forwarded from the sandbox adapter for callers that
    prefer to stay in the terok namespace, but importing the adapter pulls
    terok-sandbox.  Serving it here — only when actually accessed — keeps a
    bare ``import terok.lib.core.config`` off that path.
    """
    if name == "ServicesMode":
        from terok.lib.integrations.sandbox import ServicesMode

        return ServicesMode
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
