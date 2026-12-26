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
from pathlib import Path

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

    Side effect: a per-project mount tree is created (mode ``0o700``) if
    absent — the OAuth post-capture writer needs it to exist, and other
    users on the host must not be able to enumerate the project's
    credential file paths.  The ``chmod`` is explicit because ``mkdir(mode=…)`` only applies on creation.
    """
    from ..core.config import sandbox_live_mounts_dir
    from ..core.projects import load_project
    from ..orchestration.environment import project_mounts_dir

    if project_name is None:
        return sandbox_live_mounts_dir(), "default"

    project = load_project(project_name)
    mounts_dir = project_mounts_dir(project)
    if project.credentials_scope != "shared":
        mounts_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        mounts_dir.chmod(0o700)
    return mounts_dir, project.credential_set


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


def authenticated_entries(project_name: str | None = None) -> frozenset[str] | None:
    """Auth entries that already hold a stored credential, or ``None`` when unknowable.

    Resolves the credential set with the same routing as
    [`authenticate`][terok.lib.domain.auth.authenticate] — the host-wide bucket
    for ``project_name=None`` and shared-scope projects, the project's private
    set for ``credentials.scope: project`` — then maps the stored vault keys
    back to entry names via
    [`stored_credential_entries`][terok.lib.domain.auth.stored_credential_entries].

    Returns ``None`` when the vault cannot be read — not yet provisioned,
    sealed, or unlocking with a stale passphrase.  ``terok auth`` is often the
    first command run on a fresh install, so an unreadable vault is a normal
    state here, not an error; callers should present the auth state as unknown
    rather than as "nothing authenticated".
    """
    from terok.lib.integrations.sandbox import NoPassphraseError, WrongPassphraseError

    _, credential_set = resolve_credential_routing(project_name)
    try:
        return stored_credential_entries(credential_set)
    except (NoPassphraseError, WrongPassphraseError):
        return None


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
        is_claude_oauth_exposed,
        is_codex_oauth_exposed,
        is_login_enabled_for,
    )

    provider = resolve_auth_provider(provider)

    expose = (provider == "claude" and is_claude_oauth_exposed()) or (
        provider == "codex" and is_codex_oauth_exposed()
    )

    image: str | Callable[[], str]
    if project_name is None:
        image = lambda: _resolve_host_auth_image(provider)  # noqa: E731 - lazy by design
    else:
        image = lambda: _resolve_project_auth_image(  # noqa: E731 - lazy by design
            project_name, provider
        )

    mounts_dir, credential_set = resolve_credential_routing(project_name)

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
