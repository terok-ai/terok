# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Auth flow — host-wide or project-scoped credential acquisition.

The terok-side wrapper around [`Authenticator`][terok_executor.Authenticator].
Resolves which image to use (deferred for the host-wide path so picking
API key never triggers an L1 build), applies the login-vs-API-key gates
from the user's config, and prompts the user when an L1 image needs
building.

The image-resolution logic lives in the module-private host and project
helpers.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from terok_util import open_untrusted_directory, remove_untrusted_file

from terok.lib.integrations.executor import (
    AGENTS,
    Authenticator,
    list_authenticated_agents,
    load_auth_providers,
)

from ..core.images import project_cli_image
from ..orchestration.image import image_exists


def auth_provider_aliases() -> dict[str, str]:
    """Map an LLM-provider name to the auth entry that authenticates it.

    A native agent is reached for auth under its own name (``terok auth codex``)
    yet authenticates a differently-named provider — codex → ``openai``, claude →
    ``anthropic``, vibe → ``mistral`` — so the user should be able to type either.
    Built from the ``AGENTS`` entries whose ``provider_binding.default`` differs
    from their name; tools (``gh``, ``sonar``) and the collapsed harness-providers
    (``blablador``, …) aren't in ``AGENTS``, so they yield no alias — each is
    already reached under its own name.
    """
    auth_providers = load_auth_providers()
    return {
        agent.provider_binding.default: name
        for name, agent in AGENTS.items()
        if agent.provider_binding
        and agent.provider_binding.default
        and agent.provider_binding.default != name
        and name in auth_providers
    }


def resolve_auth_provider(name: str) -> str:
    """Resolve an LLM-provider alias (``openai``) to its auth entry (``codex``).

    Returns *name* unchanged when it is already an auth entry (or unknown).
    """
    return auth_provider_aliases().get(name, name)


def available_auth_modes(provider: str) -> list[str]:
    """Ordered auth methods *provider* effectively offers.

    The single source of truth for "which login methods does this provider
    expose", honoring both the roster's declared capabilities and terok's
    login gate (the ``experimental`` flag plus the per-provider
    ``allow_oauth``).  Returns mode ids drawn from ``"login"``,
    ``"device_auth"``, and ``"api_key"``: the device-code variant appears
    only alongside ``"login"`` — it is the same credential obtained
    headlessly — and only for providers that declare it.  Shared by the CLI
    listing, the CLI/TUI method choosers, and the TUI's direct-vs-chooser
    gating so the two frontends can't drift.

    *provider* is resolved from its LLM-provider alias (``openai`` → ``codex``)
    first.  An unknown provider yields an empty list.
    """
    from ..core.config import is_login_enabled_for

    provider = resolve_auth_provider(provider)
    info = load_auth_providers().get(provider)
    if info is None:
        return []
    modes: list[str] = []
    if info.supports_login and is_login_enabled_for(provider):
        modes.append("login")
        if info.supports_device_auth:
            modes.append("device_auth")
    if info.supports_api_key:
        modes.append("api_key")
    return modes


def resolve_credential_routing(project_name: str | None) -> tuple[Path, str]:
    """Resolve ``(mounts_dir, credential_set)`` for an auth flow.

    The single source of truth for credential routing, shared by the CLI
    [`authenticate`][terok.lib.domain.auth.authenticate] flow and the
    TUI's native auth path so the two can't drift.

    Host-wide auth (``project_name is None``) and ``shared``-scope projects
    land in the host-wide mount tree + the ``"default"`` vault set.  A
    ``shared-login`` project gets its private subtree + the same set, a
    ``project``-scoped one its private subtree + a set keyed by its name.

    Queries must not create directories or change their permissions.
    """
    from ..core.config import sandbox_live_mounts_dir
    from ..core.projects import load_project
    from ..orchestration.environment import project_mounts_dir

    if project_name is None:
        return sandbox_live_mounts_dir(), "default"

    project = load_project(project_name)
    return project_mounts_dir(project), project.credential_set


def shared_auth_question(
    project_name: str | None,
    provider: str,
    mounts_dir: Path,
    credential_set: str,
    *,
    exposed: bool,
    api_key: bool,
) -> str | None:
    """Name all shared destinations a project login can change before collecting secrets."""
    from ..core.config import sandbox_live_mounts_dir

    if project_name is None:
        return None
    targets = []
    if credential_set == "default" and (api_key or not exposed):
        targets.append("host-wide vault (default)" + (" for API keys" if exposed else ""))
    if exposed and mounts_dir == sandbox_live_mounts_dir():
        directory = load_auth_providers()[provider].host_dir_name
        targets.append(f"host-wide OAuth login in {mounts_dir / directory}")
    if not targets:
        return None
    return (
        f"Authenticating {provider} for {project_name} can replace the {' and '.join(targets)}. "
        "This affects all projects using that login. Continue?"
    )


def clean_leaked_credentials(*, mounts: Path | None = None) -> None:
    """Clean accidental leaks, preserving the providers intentionally exposed by terok."""
    from ..core.config import exposed_credential_providers, sandbox_live_mounts_dir
    from ..integrations.executor import scan_leaked_credentials

    if mounts is not None and not mounts.is_dir():
        raise SystemExit(f"No such directory: {mounts}")
    exposed = exposed_credential_providers()
    leaked = scan_leaked_credentials(mounts or sandbox_live_mounts_dir())
    if not leaked:
        print("No leaked credential files found.")
    for provider, path in leaked:
        if provider in exposed:
            print(f"Kept exposed {provider} login: {path}")
            continue
        remove_untrusted_file(path)
        print(f"Removed {provider}: {path}")


def stored_credential_entries(credential_set: str) -> frozenset[str]:
    """Auth entries whose credential is already stored in *credential_set*.

    The vault keys credentials by the provider they authenticate to
    (``anthropic``, ``github`` — terok-sandbox's v3 re-keying), while image
    labels, rosters, and listings all speak in auth-entry / agent names
    (``claude``, ``gh``).  This is the single translation point between the
    two vocabularies: any code comparing vault contents against agent names
    must go through here — intersecting raw vault keys with agent names is
    provably always empty for every renamed provider.

    Vault errors (e.g. [`NoPassphraseError`][terok_sandbox.NoPassphraseError])
    propagate — callers own the unreadable-vault policy.
    """
    stored = set(list_authenticated_agents(scope=credential_set))
    auth_providers = load_auth_providers()
    return frozenset(
        entry
        for entry, info in auth_providers.items()
        if (info.credential_provider or entry) in stored
    )


@dataclass(frozen=True)
class LoginRow:
    """One project (or the host) in the login matrix. No secret values leave the vault."""

    project: str | None
    scope: str
    folders: Path
    vault: frozenset[str] | None
    exposed: frozenset[str]
    files: frozenset[str]

    def shared(self, entry: str) -> bool:
        """Whether changing this login also affects other projects."""
        return self.scope == "shared" or (
            self.scope == "shared-login" and entry not in self.exposed
        )

    def present(self, entry: str) -> bool | None:
        """File-backed logins remain knowable even when the vault is locked."""
        source = self.files if entry in self.exposed else self.vault
        return None if source is None else entry in source


def _vault_entries(credential_set: str) -> frozenset[str] | None:
    """Report a locked vault as unknown, not as an empty set."""
    from ..integrations.sandbox import NoPassphraseError, WrongPassphraseError

    try:
        return stored_credential_entries(credential_set)
    except (NoPassphraseError, WrongPassphraseError):
        return None


def login_matrix() -> list[LoginRow]:
    """Read each vault set and folder tree once, even when many projects share them."""
    from ..core.config import exposed_credential_providers, sandbox_live_mounts_dir
    from ..core.projects import discover_projects
    from ..orchestration.environment import exposed_logins, project_mounts_dir

    exposed = exposed_credential_providers()
    shared = sandbox_live_mounts_dir()
    vault = _vault_entries("default")
    files = exposed_logins(shared)
    rows = [LoginRow(None, "shared", shared, vault, exposed, files)]
    projects, _broken = discover_projects()
    for project in sorted(projects, key=lambda p: p.name):
        scope = project.credentials_scope
        folders = project_mounts_dir(project)
        rows.append(
            LoginRow(
                project.name,
                scope,
                folders,
                _vault_entries(project.credential_set) if scope == "project" else vault,
                exposed,
                files if scope == "shared" else exposed_logins(folders),
            )
        )
    return rows


def exposed_login_entries(project_name: str | None) -> frozenset[str]:
    """Report file-backed logins even if the vault is locked."""
    from ..orchestration.environment import exposed_logins

    mounts, _ = resolve_credential_routing(project_name)
    return exposed_logins(mounts)


def authenticated_entries(project_name: str | None = None) -> frozenset[str] | None:
    """Return effective logins, not stale vault entries for file-backed providers."""
    from ..core.config import exposed_credential_providers
    from ..orchestration.environment import exposed_logins

    mounts, credential_set = resolve_credential_routing(project_name)
    stored = _vault_entries(credential_set)
    if stored is None:
        return None
    return (stored - exposed_credential_providers()) | exposed_logins(mounts)


def authenticate(
    provider: str, project_name: str | None = None, *, device_auth: bool = False
) -> None:
    """Run the auth flow for *provider*, host-wide by default.

    When *project_name* is given, the vendor login uses the project's L2 CLI
    image. Credentials follow the project's configured scope. Without a
    project, the login uses an L1 image that projects can share. Terok offers to build the
    L1 image if it does not exist.

    Image resolution is **deferred**: the executor only invokes the
    resolver after the user has chosen the login from the
    login-vs-API-key prompt, so picking API key never triggers an L1
    build.

    Credential routing follows the named project's
    [`credentials_scope`][terok.lib.core.project_model.ProjectConfig.credentials_scope]:
    ``"shared"`` (default) writes to the host-wide bucket every project
    sees, ``"project"`` carves out a private set under the project's name.
    Both ``"project"`` and ``"shared-login"`` store the agent-config files
    under the project's own mount tree.  When *project_name* is ``None``,
    both default to the host-wide bucket — no project context exists to
    override them.

    Providers that declare a headless device-code login (``device_auth`` in
    the roster, e.g. codex) offer it as a method in the auth flow's prompt.
    Pass *device_auth* to force that variant non-interactively — the
    ``terok auth <provider> --device-auth`` path for remote or headless hosts
    where the browser callback can't open.

    *provider* accepts either an auth-entry name (``codex``) or the LLM provider
    it authenticates (``openai``); the latter is resolved to the former.
    """
    from ..core.config import (
        exposed_credential_providers,
        is_login_enabled_for,
        sandbox_live_mounts_dir,
    )
    from ..util.confirm import confirm_shared_write

    provider = resolve_auth_provider(provider)
    expose = provider in exposed_credential_providers()

    image: str | Callable[[], str]
    if project_name is None:
        image = lambda: _resolve_host_auth_image(provider)  # noqa: E731 - lazy by design
    else:
        image = lambda: _resolve_project_auth_image(  # noqa: E731 - lazy by design
            project_name, provider
        )

    mounts_dir, credential_set = resolve_credential_routing(project_name)
    # Executor offers its method chooser after this point. Name both possible
    # targets if an API key and a directly exposed vendor login differ.
    question = shared_auth_question(
        project_name,
        provider,
        mounts_dir,
        credential_set,
        exposed=expose,
        api_key=expose and not device_auth and "api_key" in available_auth_modes(provider),
    )
    if question:
        confirm_shared_write(question)
    if project_name and mounts_dir != sandbox_live_mounts_dir():
        with open_untrusted_directory(mounts_dir, create=True):
            pass

    # The roster declares which auth modes a provider supports; terok's
    # config can disable the login (experimental flag + per-provider
    # ``allow_oauth``).  The listing screen already filters on this; pass
    # the same gate into the executor's auth flow so the per-provider
    # prompt agrees.
    Authenticator(provider).run(
        project_name,
        mounts_dir=mounts_dir,
        image=image,
        expose_token=expose,
        login_enabled=is_login_enabled_for(provider),
        credential_set=credential_set,
        device_auth=device_auth,
    )


def _resolve_project_auth_image(project_name: str, provider: str) -> str:
    """Validate project image support for container-based auth and return its tag."""
    from ..core.images import require_agent_installed
    from ..core.projects import load_project

    project = load_project(project_name)
    require_agent_installed(project, provider, noun="Provider")
    return project_cli_image(project.name)


def find_host_auth_image(provider: str) -> str | None:
    """Return an existing L1 image suitable for host-wide *provider* auth.

    Non-interactive: returns ``None`` when no matching L1 image exists
    and the provider's login needs one.  TUI callers handle the
    missing-image case themselves (notify, push a build screen, etc.)
    rather than going through the CLI's interactive build prompt in
    ``_resolve_host_auth_image``.

    For API-key-only providers (``supports_login`` is False), no
    container will ever launch, so any L1 tag is fine — returns the
    default alias unconditionally.
    """
    from terok.lib.integrations.executor import (
        DEFAULT_BASE_IMAGE,
        ExecutorConfigView,
        ImageBuilder,
    )

    info = load_auth_providers().get(provider)
    needs_container = info is not None and info.supports_login

    base = ExecutorConfigView.image_base_image() or DEFAULT_BASE_IMAGE
    builder = ImageBuilder(base)
    default_alias = builder.l1_tag()
    per_agent = builder.l1_tag((provider,))

    # Default alias is reserved for the user's configured set; trust it
    # iff it actually contains the requested provider.
    if image_exists(default_alias) and provider in ImageBuilder.image_agents(default_alias):
        return default_alias
    if image_exists(per_agent):
        return per_agent
    if not needs_container:
        # API-key-only providers never launch a container, so any tag is fine.
        return default_alias
    return None


def _resolve_host_auth_image(provider: str) -> str:
    """Pick (or build) an L1 image suitable for host-wide ``terok auth``.

    Reads ``image.base_image`` and ``image.agents`` from the user's
    global config so a Fedora-projects user doesn't end up with a stray
    ``terok-l1-cli:ubuntu-24.04`` just for auth.  The L1 default-alias
    is *only* set by builds invoked with ``tag_as_default=True``, so if
    it exists we know it contains the user's configured agent set —
    we still verify via the ``ai.terok.agents`` OCI label and fall
    through to a build if the alias is stale.

    When a build is required, the user gets a three-way prompt:

    - **[Y]** (default, recommended) — build the full default L1 with
      every agent the user has enabled.  Subsequent ``terok auth``
      calls for any other provider share this image.
    - **[1]** — build a minimal per-agent L1.  Cheaper if the user
      truly only needs one provider authenticated.
    - **[n]** — abort with a hint about how to build manually.
    """
    import sys

    from rich.console import Console

    from terok.lib.integrations.executor import (
        DEFAULT_BASE_IMAGE,
        ExecutorConfigView,
        ImageBuilder,
    )

    existing = find_host_auth_image(provider)
    if existing is not None:
        return existing

    base = ExecutorConfigView.image_base_image() or DEFAULT_BASE_IMAGE
    agents = ExecutorConfigView.image_agents() or "all"
    builder = ImageBuilder(base)
    default_alias = builder.l1_tag()
    per_agent = builder.l1_tag((provider,))

    hint = (
        "No agent image present.  Build one with: terok image build "
        "(or terok project build <project>), "
        "or pass --project <name> to reuse an existing project's image."
    )
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise SystemExit(hint)

    # ``highlight=False`` keeps Rich's default highlighter from auto-styling
    # the parentheses, version numbers, and brackets in our literal text —
    # we already mark up exactly what we want emphasized.
    err = Console(stderr=True, highlight=False)
    err.print(f"\nAuth for [bold]{provider}[/bold] needs an agent image.  Build now?")
    err.print(
        f"  [bold green]\\[Y][/bold green] (default, recommended) "
        f"full L1 with every configured agent — [dim]{default_alias}[/dim]"
    )
    err.print(
        f"  [bold yellow]\\[1][/bold yellow] minimal L1 with just "
        f"[bold]{provider}[/bold] — [dim]{per_agent}[/dim]"
    )
    err.print("  [bold red]\\[n][/bold red] abort")
    try:
        answer = input("[Y/1/n]: ").strip().lower()
    except EOFError:
        print()
        raise SystemExit(hint) from None
    except KeyboardInterrupt:
        print()
        raise SystemExit(130) from None

    if answer in ("n", "no"):
        raise SystemExit(hint)
    if answer == "1":
        ImageBuilder(base).build_base(agents=(provider,))
        return per_agent
    # Anything else (including empty input) → recommended path.
    return ImageBuilder(base).ensure_default_l1(agents)


__all__ = [
    "auth_provider_aliases",
    "authenticate",
    "authenticated_entries",
    "available_auth_modes",
    "find_host_auth_image",
    "resolve_auth_provider",
    "resolve_credential_routing",
    "stored_credential_entries",
]
