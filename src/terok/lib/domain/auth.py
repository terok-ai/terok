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
from typing import TYPE_CHECKING

from terok_util import open_untrusted_directory, remove_untrusted_file

from terok.lib.integrations.executor import (
    AGENTS,
    Authenticator,
    load_auth_providers,
)

from ..core.images import project_cli_image
from ..orchestration.image import image_exists
from .vault import vault_db

if TYPE_CHECKING:
    from terok.lib.integrations.executor import ImageBuilder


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
) -> str | None:
    """Ask only if the selected method writes to a host-wide destination."""
    from ..core.config import sandbox_live_mounts_dir

    if project_name is None:
        return None
    if exposed:
        if mounts_dir != sandbox_live_mounts_dir():
            return None
        directory = load_auth_providers()[provider].host_dir_name
        target = f"host-wide folder {mounts_dir / directory}"
    elif credential_set == "default":
        target = "host-wide vault (default)"
    else:
        return None
    return f"{project_name}: replace the {provider} login in the {target}?"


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


def stored_credential_entries(
    credential_set: str, *, exposed: frozenset[str] = frozenset()
) -> frozenset[str]:
    """Auth entries whose credential is already stored in *credential_set*.

    The vault keys credentials by the provider they authenticate to
    (``anthropic``, ``github`` — terok-sandbox's v3 re-keying), while image
    labels, rosters, and listings all speak in auth-entry / agent names
    (``claude``, ``gh``).  This is the single translation point between the
    two vocabularies: any code comparing vault contents against agent names
    must go through here — intersecting raw vault keys with agent names is
    provably always empty for every renamed provider.

    For exposed providers, ignore old vault OAuth logins but keep API keys.
    Check the type in this set, not the vault-wide status across all sets.

    Vault errors (e.g. [`NoPassphraseError`][terok_sandbox.NoPassphraseError])
    propagate — callers own the unreadable-vault policy.
    """
    entries = set()
    with vault_db() as db:
        stored = set(db.list_credentials(credential_set))
        for entry, info in load_auth_providers().items():
            provider = info.credential_provider or entry
            if provider not in stored:
                continue
            if entry in exposed:
                record = db.load_credential(credential_set, provider)
                if not record or record.get("type") == "oauth":
                    continue
            entries.add(entry)
    return frozenset(entries)


@dataclass(frozen=True)
class LoginRow:
    """One project (or the host) in the login matrix. No secret values leave the vault."""

    project: str | None
    scope: str
    folders: Path
    vault: frozenset[str] | None
    exposed: frozenset[str]
    files: frozenset[str]

    def uses_file(self, entry: str) -> bool:
        """An exposed login takes precedence, but a vaulted key works without one."""
        return entry in self.exposed and (entry in self.files or entry not in (self.vault or ()))

    def shared(self, entry: str) -> bool:
        """Whether changing this login also affects other projects."""
        return self.scope == "shared" or (
            self.scope == "shared-login" and not self.uses_file(entry)
        )

    def present(self, entry: str) -> bool | None:
        """File-backed logins remain knowable even when the vault is locked."""
        source = self.files if self.uses_file(entry) else self.vault
        return None if source is None else entry in source


def _vault_entries(credential_set: str, exposed: frozenset[str]) -> frozenset[str] | None:
    """Report a locked vault as unknown, not as an empty set."""
    from ..integrations.sandbox import NoPassphraseError, WrongPassphraseError

    try:
        return stored_credential_entries(credential_set, exposed=exposed)
    except (NoPassphraseError, WrongPassphraseError):
        return None


def login_matrix() -> list[LoginRow]:
    """Read each vault set and folder tree once, even when many projects share them."""
    from ..core.config import exposed_credential_providers, sandbox_live_mounts_dir
    from ..core.projects import discover_projects
    from ..orchestration.environment import exposed_logins, project_mounts_dir

    exposed = exposed_credential_providers()
    shared = sandbox_live_mounts_dir()
    vault = _vault_entries("default", exposed)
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
                _vault_entries(project.credential_set, exposed) if scope == "project" else vault,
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
    stored = _vault_entries(credential_set, exposed_credential_providers())
    if stored is None:
        return None
    return stored | exposed_logins(mounts)


def _choose_exposed_method(provider: str) -> str:
    """Choose before asking for consent when the key and vendor login go to different stores."""
    labels = {"login": "Vendor login", "device_auth": "Device code", "api_key": "API key"}
    methods = dict(enumerate(available_auth_modes(provider), 1))
    for number, method in methods.items():
        print(f"  {number}. {labels[method]}")
    try:
        return methods[int(input("Choose method (default 1): ").strip() or "1")]
    except (ValueError, KeyError, EOFError):
        raise SystemExit("No valid login method selected.") from None


def _run_exposed_login(provider: str, project_name: str, mounts: Path, *, device: bool) -> None:
    """Run the selected vendor method directly, without a second Executor chooser."""
    import subprocess  # nosec B404 - Executor resolves the host Podman binary; no shell

    with Authenticator(provider).prepare_login(
        project_name,
        mounts_dir=mounts,
        image=_resolve_project_auth_image(project_name, provider),
        expose_token=True,
        device_auth=device,
    ) as session:
        print(session.banner)
        result = subprocess.run(session.argv, check=False)  # nosec B603 - Executor's login argv
        if result.returncode:
            raise SystemExit(result.returncode)
        session.capture()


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
    # Normally Executor chooses the method: both write to the same vault.
    # Only exposed logins split the destinations, and only the default
    # vault can require confirmation.
    method = None
    if project_name and expose and credential_set == "default" and not device_auth:
        method = _choose_exposed_method(provider)
        expose = method != "api_key"
    question = shared_auth_question(
        project_name, provider, mounts_dir, credential_set, exposed=expose
    )
    if question:
        confirm_shared_write(question)
    if project_name and mounts_dir != sandbox_live_mounts_dir():
        with open_untrusted_directory(mounts_dir, create=True):
            pass
    if project_name and method and expose:
        _run_exposed_login(provider, project_name, mounts_dir, device=method == "device_auth")
        return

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
        login_enabled=method != "api_key" and is_login_enabled_for(provider),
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
    and the provider's login needs one.  Callers then offer
    [`build_host_auth_image`][terok.lib.domain.auth.build_host_auth_image],
    each in its own way: the CLI asks on the terminal, the TUI in a dialog.

    Three images qualify, in this order: the default alias, the L1 of the
    configured agent selection under its own tag, and the L1 that holds
    *provider* alone.  A project build makes the second one without the
    alias, so a host that has built a project needs no further build.

    For API-key-only providers (``supports_login`` is False), no
    container will ever launch, so any L1 tag is fine — returns the
    default alias unconditionally.
    """
    from terok.lib.integrations.executor import ImageBuilder

    info = load_auth_providers().get(provider)
    needs_container = info is not None and info.supports_login

    builder = _host_auth_builder()
    default_alias = builder.l1_tag()

    # Both tags stand for the user's configured set; trust either iff it
    # actually contains the requested provider.
    for image in filter(None, (default_alias, _configured_l1_tag(builder))):
        if image_exists(image) and provider in ImageBuilder.image_agents(image):
            return image
    if image_exists(per_agent := builder.l1_tag((provider,))):
        return per_agent
    if not needs_container:
        # API-key-only providers never launch a container, so any tag is fine.
        return default_alias
    return None


def host_auth_image_tags(provider: str) -> tuple[str, str]:
    """Return the tags of the two images that a host-wide *provider* login can build.

    The first holds every agent of the configured selection and takes the
    default alias.  The second holds *provider* alone.
    """
    builder = _host_auth_builder()
    return builder.l1_tag(), builder.l1_tag((provider,))


def build_host_auth_image(provider: str, *, minimal: bool = False) -> str:
    """Build an L1 image for the host-wide *provider* login and return its tag.

    The default is the image with every agent of the configured selection
    (``image.agents``) on the configured base image.  It takes the default
    alias, so the login of every other provider uses it too.  An alias
    that an earlier selection left behind moves to the new image.  With
    *minimal* the image holds *provider* alone, which builds faster.

    An image that exists is not built again.  A build that cannot give
    *provider* an image ends in ``SystemExit`` with the reason: the build
    fails, or the configured selection does not include *provider*.
    """
    from terok.lib.integrations.executor import AgentRoster, BuildError

    builder = _host_auth_builder()
    try:
        if minimal:
            builder.build_base(agents=(provider,))
            return builder.l1_tag((provider,))
        agents = _configured_agents()
        if provider not in AgentRoster.shared().resolve_selection(agents):
            raise SystemExit(
                f"The configured agent selection (image.agents) does not include {provider}.  "
                f"Add it with 'terok agents set', or build the image with {provider} alone."
            )
        builder.build_base(agents=agents, tag_as_default=True)
        return builder.l1_tag()
    except (BuildError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc


def _host_auth_builder() -> ImageBuilder:
    """The image builder for the base image of the global configuration.

    A user whose projects run on Fedora must not get a stray Ubuntu L1 for
    the sake of a login.
    """
    from terok.lib.integrations.executor import (
        DEFAULT_BASE_IMAGE,
        ExecutorConfigView,
        ImageBuilder,
    )

    return ImageBuilder(ExecutorConfigView.image_base_image() or DEFAULT_BASE_IMAGE)


def _configured_l1_tag(builder: ImageBuilder) -> str | None:
    """The tag that a build of the configured agent selection gives its L1.

    ``None`` when the selection names an agent that the roster does not
    have: such a selection builds no image.
    """
    from terok.lib.integrations.executor import AgentRoster

    try:
        return builder.l1_tag(AgentRoster.shared().resolve_selection(_configured_agents()))
    except ValueError:
        return None


def _configured_agents() -> str | tuple[str, ...]:
    """The agent selection of the global configuration, as the image builder takes it."""
    from terok.lib.integrations.executor import AgentRoster, ExecutorConfigView

    return AgentRoster.parse_selection(ExecutorConfigView.image_agents() or "all")


def _resolve_host_auth_image(provider: str) -> str:
    """Pick (or build) an L1 image suitable for host-wide ``terok auth``.

    An existing image is used as it is (see
    [`find_host_auth_image`][terok.lib.domain.auth.find_host_auth_image]).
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

    existing = find_host_auth_image(provider)
    if existing is not None:
        return existing

    default_alias, per_agent = host_auth_image_tags(provider)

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
    # Anything else (including empty input) → recommended path.
    return build_host_auth_image(provider, minimal=answer == "1")


__all__ = [
    "auth_provider_aliases",
    "authenticate",
    "authenticated_entries",
    "available_auth_modes",
    "build_host_auth_image",
    "find_host_auth_image",
    "host_auth_image_tags",
    "resolve_auth_provider",
    "resolve_credential_routing",
    "stored_credential_entries",
]
