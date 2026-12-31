# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for terok-specific vault env/policy selection.

Generic vault plumbing (phantom tokens, socket transport, SSH signer) is
tested in terok-executor (test_env_builder.py).  These tests cover the
terok-only Claude OAuth env override, shared config-patch selection, and
leaked-credential scan with exposed-token filtering.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from terok.lib.core.project_model import ProjectConfig
from terok.lib.integrations.executor import CLAUDE_OAUTH_UNROUTED_ENV, CLAUDE_OAUTH_UNROUTED_ON
from tests.testfs import MOCK_BASE
from tests.testnet import VAULT_LOOPBACK_URL


@pytest.fixture(autouse=True)
def _fresh_approvals(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each test starts with no remembered answer about leaked credentials."""
    from terok.lib.orchestration import environment

    monkeypatch.setattr(environment, "_approved_leaks", {})


def _roster() -> SimpleNamespace:
    """A roster double: claude → anthropic, codex → openai, openrouter its own provider."""
    return SimpleNamespace(
        mounts=[
            SimpleNamespace(
                provider="claude", host_dir="_claude-config", credential_file=".credentials.json"
            ),
            SimpleNamespace(
                provider="codex", host_dir="_codex-config", credential_file="auth.json"
            ),
        ],
        auth_providers={
            "claude": SimpleNamespace(credential_provider="anthropic"),
            "codex": SimpleNamespace(credential_provider="openai"),
            "openrouter": SimpleNamespace(credential_provider=None),
        },
        agents={
            "claude": SimpleNamespace(provider_binding=SimpleNamespace(default="anthropic")),
            "codex": SimpleNamespace(provider_binding=SimpleNamespace(default="openai")),
            "opencode": SimpleNamespace(provider_binding=None),
        },
    )


_ANTHROPIC_HANDLE = {
    "TEROK_PROVIDER_ANTHROPIC_TOKEN": "terok-p-abc",
    "TEROK_PROVIDER_ANTHROPIC_LABEL": "Anthropic",
    "TEROK_PROVIDER_ANTHROPIC_MODELS": "{}",
    "TEROK_PROVIDER_ANTHROPIC_BASE_ANTHROPIC_MESSAGES": VAULT_LOOPBACK_URL,
}
"""The handle the executor materializes for a vault-routed anthropic login."""


class TestClaudeOAuthOverrides:
    """Verify _apply_claude_oauth_overrides mode selection."""

    def test_proxied_removes_token_keeps_base_url(self) -> None:
        """Claude OAuth proxied → remove phantom token, keep base URL."""
        from terok.lib.orchestration.environment import _apply_claude_oauth_overrides

        env = {
            "CLAUDE_CODE_OAUTH_TOKEN": "terok-p-abc",
            "ANTHROPIC_BASE_URL": "http://host.containers.internal:18731",
            "ANTHROPIC_UNIX_SOCKET": "/tmp/terok-claude-proxy.sock",
            "TEROK_TOKEN_BROKER_PORT": "18731",
            **_ANTHROPIC_HANDLE,
        }
        with patch("terok.lib.core.config.is_claude_oauth_proxied", return_value=True):
            assert _apply_claude_oauth_overrides(env) is False

        assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
        assert "ANTHROPIC_BASE_URL" in env
        # Socket and proxy port are unrelated to Claude tier — untouched
        assert "ANTHROPIC_UNIX_SOCKET" in env
        assert "TEROK_TOKEN_BROKER_PORT" in env
        # The login is routed, so the handle that says so stays — and claude
        # is told nothing is wrong
        assert _ANTHROPIC_HANDLE.items() <= env.items()
        assert CLAUDE_OAUTH_UNROUTED_ENV not in env

    def test_skipped_removes_all_claude_vars(self) -> None:
        """Claude OAuth skipped (default) → remove all Claude proxy env vars."""
        from terok.lib.orchestration.environment import _apply_claude_oauth_overrides

        env = {
            "CLAUDE_CODE_OAUTH_TOKEN": "terok-p-abc",
            "ANTHROPIC_BASE_URL": "http://host.containers.internal:18731",
            "ANTHROPIC_UNIX_SOCKET": "/tmp/terok-claude-proxy.sock",
            "TEROK_TOKEN_BROKER_PORT": "18731",
            "MISTRAL_API_KEY": "terok-p-vibe",
        }
        with (
            patch("terok.lib.core.config.is_claude_oauth_proxied", return_value=False),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
        ):
            assert _apply_claude_oauth_overrides(env) is True

        assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
        assert "ANTHROPIC_BASE_URL" not in env
        assert "ANTHROPIC_UNIX_SOCKET" not in env
        # Non-Claude vars untouched
        assert "MISTRAL_API_KEY" in env
        assert "TEROK_TOKEN_BROKER_PORT" in env
        # claude's wrapper learns that its login is not routed here
        assert env[CLAUDE_OAUTH_UNROUTED_ENV] == CLAUDE_OAUTH_UNROUTED_ON

    def test_skipped_keeps_the_tasks_provider_handle(self) -> None:
        """The handle is the whole task's, not claude's: skipping claude's routing leaves it.

        Every agent that reaches the provider through the vault reads the
        handle, so stripping it for claude's sake would take the provider from
        all of them.  claude learns of its own trouble from the claude-only
        signal instead, which no other agent reads.
        """
        from terok.lib.orchestration.environment import _apply_claude_oauth_overrides

        env = {"CLAUDE_CODE_OAUTH_TOKEN": "terok-p-abc", **_ANTHROPIC_HANDLE}
        with (
            patch("terok.lib.core.config.is_claude_oauth_proxied", return_value=False),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
        ):
            assert _apply_claude_oauth_overrides(env) is True

        assert env == {**_ANTHROPIC_HANDLE, CLAUDE_OAUTH_UNROUTED_ENV: CLAUDE_OAUTH_UNROUTED_ON}

    def test_exposed_keeps_the_handle(self) -> None:
        """Exposed mode points the handle at the real upstream on purpose — it stays."""
        from terok.lib.orchestration.environment import _apply_claude_oauth_overrides

        env = {"CLAUDE_CODE_OAUTH_TOKEN": "terok-p-abc", **_ANTHROPIC_HANDLE}
        with (
            patch("terok.lib.core.config.is_claude_oauth_proxied", return_value=False),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=True),
        ):
            assert _apply_claude_oauth_overrides(env) is False

        assert env == _ANTHROPIC_HANDLE

    def test_noop_when_no_claude_oauth(self) -> None:
        """No-op when executor didn't inject Claude OAuth token (API key or no Claude)."""
        from terok.lib.orchestration.environment import _apply_claude_oauth_overrides

        env = {
            "ANTHROPIC_API_KEY": "terok-p-abc",
            "ANTHROPIC_BASE_URL": "http://host.containers.internal:18731",
            **_ANTHROPIC_HANDLE,
        }
        original = dict(env)
        assert _apply_claude_oauth_overrides(env) is False
        assert env == original


class TestUnreadyDefaultAgentHint:
    """terok#1273: the launch says, on the host, when the default agent cannot authenticate."""

    def _project(self, **overrides: object) -> SimpleNamespace:
        """A shared-scope project defaulting to claude, with no provider override."""
        fields: dict[str, object] = {
            "name": "proj",
            "default_agent": None,
            "credentials_scope": "shared",
            "is_sealed": False,
        }
        fields.update(overrides)
        return SimpleNamespace(**fields)

    def _warn(
        self,
        env: dict[str, str],
        capsys: pytest.CaptureFixture[str],
        *,
        selected: str | None = None,
        oauth_skipped: bool = False,
        **project: object,
    ) -> str:
        """Run the hint and return what it printed to stderr."""
        from terok.lib.orchestration.environment import _warn_unready_default_agent

        _warn_unready_default_agent(
            env, _roster(), self._project(**project), selected, oauth_skipped=oauth_skipped
        )
        return capsys.readouterr().err

    def test_unauthenticated_default_agent_gets_the_auth_command(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """No anthropic handle → claude will refuse; the hint names ``terok auth claude``."""
        err = self._warn({}, capsys)

        assert "claude has no credential for its provider 'anthropic'" in err
        assert "terok auth claude" in err
        assert "egress firewall" in err

    def test_a_ready_provider_prints_nothing(self, capsys: pytest.CaptureFixture[str]) -> None:
        """The handle token is what the wrapper checks, and its presence is enough."""
        assert self._warn(dict(_ANTHROPIC_HANDLE), capsys) == ""

    def test_a_selected_provider_wins_over_the_agents_default(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """With ``default_provider`` set, that provider's credential is the one needed."""
        err = self._warn(dict(_ANTHROPIC_HANDLE), capsys, selected="openrouter")

        assert "provider 'openrouter'" in err
        assert "terok auth openrouter" in err

    @pytest.mark.parametrize("scope", ["project", "shared-login"])
    def test_own_folders_name_the_project_flag(
        self, capsys: pytest.CaptureFixture[str], scope: str
    ) -> None:
        """``--project`` fills a project's own bucket, and its own folders when exposed."""
        err = self._warn({}, capsys, credentials_scope=scope)

        assert "terok auth claude --project proj" in err

    @pytest.mark.parametrize(
        ("scope", "folders", "command"),
        [
            pytest.param(
                "shared", "the host-wide agent folders", "terok auth claude\n", id="shared"
            ),
            pytest.param(
                "project",
                "this project's agent folders",
                "terok auth claude --project proj\n",
                id="project",
            ),
            pytest.param(
                "shared-login",
                "this project's agent folders",
                "terok auth claude --project proj\n",
                id="shared-login",
            ),
        ],
    )
    def test_an_exposed_agent_without_a_login_will_ask_for_one(
        self,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        scope: str,
        folders: str,
        command: str,
    ) -> None:
        """The agent starts on its own login; the hint names the folders that hold none."""
        with patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=True):
            err = self._warn(
                {}, capsys, credentials_scope=scope, project_mounts_dir=tmp_path / "mounts"
            )

        assert f"terok finds no login for claude in {folders}." in err
        assert "asks for one" in err
        assert command in err
        assert ("credentials.scope: shared" in err) is (scope != "shared")
        # Nothing here holds for a login that is the agent's own file.
        for vault_only in ("refuse to start", "egress firewall", "needs recreating"):
            assert vault_only not in err

    @pytest.mark.parametrize("sealed", [False, True], ids=["mounted", "sealed"])
    def test_a_login_reaches_a_sealed_task_only_when_the_task_is_new(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path, sealed: bool
    ) -> None:
        """A sealed task holds a copy of the folders, so a later login never reaches it."""
        with patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=True):
            err = self._warn({}, capsys, is_sealed=sealed, project_mounts_dir=tmp_path / "mounts")

        assert ("reaches new tasks only" in err) is sealed
        assert ("in every task that mounts them" in err) is not sealed

    def test_an_exposed_agent_with_a_login_prints_nothing(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A login found at launch gives the task its handle, and there is nothing to say."""
        with patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=True):
            assert self._warn(dict(_ANTHROPIC_HANDLE), capsys) == ""

    def test_a_selected_provider_is_not_the_exposed_login(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A selection routes through the vault, so it still needs its own credential."""
        with patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=True):
            err = self._warn({}, capsys, selected="openrouter")

        assert "provider 'openrouter'" in err
        assert "refuse to start" in err

    def test_an_exposed_login_of_another_agent_does_not_speak_for_the_default(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Codex on an exposed login leaves a vault-routed claude as it was."""
        with patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=True):
            err = self._warn({}, capsys)

        assert "claude has no credential for its provider 'anthropic'" in err
        assert "refuse to start" in err

    def test_a_provider_no_auth_entry_stores_is_named_as_itself(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An agent with no auth entry, a provider no entry stores: the hint names the provider."""
        err = self._warn({}, capsys, selected="mistral", default_agent="opencode")

        assert "terok auth mistral" in err

    def test_a_harness_without_a_default_provider_is_not_checked(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An agent that picks its provider at run time has nothing to check up front."""
        assert self._warn({}, capsys, default_agent="opencode") == ""

    def test_a_skipped_oauth_login_is_named_although_the_handle_is_set(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The handle stays for the task's other agents, so it cannot speak for claude.

        claude's wrapper passes its check on that handle and a bare ``claude``
        fails to connect; the launch says why, and how to fix it on the host.
        """
        err = self._warn(dict(_ANTHROPIC_HANDLE), capsys, oauth_skipped=True)

        assert "claude cannot use the Claude OAuth login" in err
        assert "allow_oauth" in err
        assert "terok auth claude" in err
        assert "refuse to start" not in err  # the wrapper does not refuse: claude fails to connect

    @pytest.mark.parametrize(
        ("selected", "agent"),
        [
            pytest.param("anthropic", None, id="provider-selected"),
            pytest.param(None, "codex", id="another-default-agent"),
        ],
    )
    def test_a_skipped_oauth_login_concerns_claude_on_its_default_endpoint_only(
        self, capsys: pytest.CaptureFixture[str], selected: str | None, agent: str | None
    ) -> None:
        """A selected provider routes claude through the vault, and other agents are not claude."""
        env = {**_ANTHROPIC_HANDLE, "TEROK_PROVIDER_OPENAI_TOKEN": "terok-p-oai"}

        err = self._warn(env, capsys, selected=selected, oauth_skipped=True, default_agent=agent)

        assert err == ""

    def test_a_skipped_oauth_login_without_a_handle_still_names_the_login(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """No handle at all and a skipped login: the login is the likelier story, and is told."""
        err = self._warn({}, capsys, oauth_skipped=True)

        assert "Claude OAuth login" in err
        assert "terok auth claude" in err


class TestVaultPatchProviderSets:
    """Verify Codex shared-config patch selection from terok config."""

    def _roster(self) -> SimpleNamespace:
        # Post-keystone shape: auth providers are keyed by agent/tool name and
        # carry the provider they resolve to (credential_provider); vault routes
        # are keyed by provider name. The patch-provider set is the auth-provider
        # names whose resolved route carries a shared config patch.
        return SimpleNamespace(
            auth_providers={
                "codex": SimpleNamespace(credential_provider="openai"),
                "vibe": SimpleNamespace(credential_provider="mistral"),
                "gh": SimpleNamespace(credential_provider="github"),
                "claude": SimpleNamespace(credential_provider="anthropic"),
            },
            vault_routes={
                "openai": SimpleNamespace(shared_config_patch={"file": "config.toml"}),
                "mistral": SimpleNamespace(shared_config_patch={"file": "config.toml"}),
                "github": SimpleNamespace(shared_config_patch={"file": "config.yml"}),
                "anthropic": SimpleNamespace(shared_config_patch=None),
            },
        )

    def test_proxied_keeps_codex_patch(self) -> None:
        """Codex shared config patch is enabled only in proxied mode."""
        from terok.lib.orchestration.environment import _vault_patch_provider_sets

        with patch("terok.lib.core.config.is_codex_oauth_proxied", return_value=True):
            enabled, disabled = _vault_patch_provider_sets(self._roster())

        assert enabled == frozenset({"codex", "gh", "vibe"})
        assert disabled == frozenset()

    def test_skipped_omits_codex_patch(self) -> None:
        """Default/exposed modes disable Codex's shared config rewrite."""
        from terok.lib.orchestration.environment import _vault_patch_provider_sets

        with patch("terok.lib.core.config.is_codex_oauth_proxied", return_value=False):
            enabled, disabled = _vault_patch_provider_sets(self._roster())

        assert enabled == frozenset({"gh", "vibe"})
        assert disabled == frozenset({"codex"})

    def test_vault_bypass_disables_all_shared_patches(self) -> None:
        """Vault bypass removes stale managed config for every patch provider."""
        from terok.lib.orchestration.environment import _vault_patch_provider_sets

        enabled, disabled = _vault_patch_provider_sets(self._roster(), vault_bypass=True)

        assert enabled == frozenset()
        assert disabled == frozenset({"codex", "gh", "vibe"})


def test_materialize_uses_one_fresh_roster_snapshot(tmp_path: Path) -> None:
    """Fresh roster snapshot: one load supplies patch selection and assembly."""
    from terok.lib.orchestration.environment import TaskEnvironment

    project = SimpleNamespace(
        name="example",
        is_sealed=False,
        tasks_root=tmp_path / "tasks",
        services_mode="socket",
        default_agent="opencode",
        default_provider="example",
        human_name="Example User",
        human_email="user@example.com",
        git_authorship="human",
        credential_set="default",
        credentials_scope="project",
        project_mounts_dir=tmp_path / "mounts",
        task_shared_dir=tmp_path / "shared",
        timezone=None,
    )
    roster = object()
    egress = object()
    assembled = SimpleNamespace(env={}, volumes=(), egress=egress, broker_context=object())

    with (
        patch("terok.lib.orchestration.environment.make_sandbox_config"),
        patch(
            "terok.lib.orchestration.environment._security_mode_env_and_volumes",
            return_value=({}, []),
        ),
        patch("terok.lib.core.config.get_vault_bypass", return_value=True),
        patch("terok.lib.integrations.executor.AgentRoster.load", return_value=roster) as load,
        patch(
            "terok.lib.orchestration.environment._vault_patch_provider_sets",
            return_value=(frozenset(), frozenset()),
        ) as patch_sets,
        patch(
            "terok.lib.integrations.executor.assemble_container_env", return_value=assembled
        ) as assemble,
        patch(
            "terok.lib.orchestration.environment.exposed_credential_providers",
            return_value=frozenset(),
        ),
    ):
        _env, _volumes, actual_egress, actual_context = TaskEnvironment(project, "1").materialize()

    load.assert_called_once_with()
    assert patch_sets.call_args.args[0] is roster
    assert assemble.call_args.args[1] is roster
    assert actual_egress is egress
    assert actual_context is assembled.broker_context


def test_materialize_with_the_vault_on_warns_about_an_unrouted_claude_login(tmp_path: Path) -> None:
    """With the vault in use, the OAuth overrides decide whether the launch names the login."""
    from terok.lib.orchestration.environment import TaskEnvironment

    project = SimpleNamespace(
        name="example",
        is_sealed=False,
        tasks_root=tmp_path / "tasks",
        services_mode="socket",
        default_agent=None,
        default_provider=None,
        human_name="Example User",
        human_email="user@example.com",
        git_authorship="human",
        credential_set="default",
        credentials_scope="shared",
        project_mounts_dir=tmp_path / "mounts",
        task_shared_dir=tmp_path / "shared",
        timezone=None,
    )
    roster = object()
    assembled = SimpleNamespace(env={}, volumes=(), egress=object(), broker_context=object())
    env_module = "terok.lib.orchestration.environment"

    with (
        patch(f"{env_module}.make_sandbox_config"),
        patch(f"{env_module}._security_mode_env_and_volumes", return_value=({}, [])),
        patch("terok.lib.core.config.get_vault_bypass", return_value=False),
        patch(f"{env_module}._check_project_credentials_present"),
        patch("terok.lib.integrations.executor.AgentRoster.load", return_value=roster),
        patch(f"{env_module}._vault_patch_provider_sets", return_value=(frozenset(), frozenset())),
        patch("terok.lib.integrations.executor.assemble_container_env", return_value=assembled),
        patch(f"{env_module}.exposed_credential_providers", return_value=frozenset()),
        patch(f"{env_module}._apply_claude_oauth_overrides", return_value=True),
        patch(f"{env_module}._confirm_leaked_credentials") as leaked,
        patch(f"{env_module}._warn_unready_default_agent") as warn,
    ):
        TaskEnvironment(project, "1").materialize()

    leaked.assert_called_once()
    (env, warned_roster, warned_project, selected), kwargs = warn.call_args
    assert (warned_roster, warned_project, selected) == (roster, project, None)
    assert kwargs == {"oauth_skipped": True}


class TestLeakedCredentialsScan:
    """Verify _confirm_leaked_credentials with exposed-token filtering."""

    def test_reports_leaked_files_as_red_errors(
        self,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Leaked credential files print a red ERROR block to stderr; --yes lets the launch go on."""
        from terok.lib.integrations.executor import AgentRoster
        from terok.lib.orchestration.environment import _confirm_leaked_credentials

        monkeypatch.setenv("TEROK_ASSUME_YES", "1")
        mounts = Path("/tmp/terok-testing/mounts")
        roster = AgentRoster.shared().for_image({})
        with (
            caplog.at_level(logging.DEBUG, logger="terok.lib.orchestration.environment"),
            patch(
                "terok.lib.integrations.executor.scan_leaked_credentials",
                return_value=[("claude", Path("/tmp/terok-testing/m/.credentials.json"))],
            ) as mock_scan,
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=False),
        ):
            _confirm_leaked_credentials(mounts, roster)

        err = capsys.readouterr().err
        assert "ERROR" in err and "claude" in err
        assert "terok vault clean" in err
        # Full path must not appear on the console — only at DEBUG
        assert ".credentials.json" not in err
        assert any(".credentials.json" in r.message for r in caplog.records)
        # The mounts dir is forwarded verbatim — no implicit fallback to the
        # global path.  Pins the route from materialize() through to the scan.
        mock_scan.assert_called_once_with(mounts, roster=roster)

    def test_exposed_token_suppresses_claude_error(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Exposed Claude OAuth token: Claude error suppressed, other providers still red."""
        from terok.lib.orchestration.environment import _confirm_leaked_credentials

        monkeypatch.setenv("TEROK_ASSUME_YES", "1")
        with (
            patch(
                "terok.lib.integrations.executor.scan_leaked_credentials",
                return_value=[
                    ("claude", Path("/tmp/terok-testing/m/.credentials.json")),
                    ("vibe", Path("/tmp/terok-testing/m/config.toml")),
                ],
            ),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=True),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=False),
        ):
            _confirm_leaked_credentials(Path("/tmp/terok-testing/mounts"))

        # Exposed-token warning printed to stderr
        err = capsys.readouterr().err
        assert "EXPOSED" in err
        # Claude filtered out of the error block, vibe still reported
        error_block = err[err.index("ERROR") :]
        assert "claude" not in error_block
        assert "vibe" in error_block

    def test_exposed_codex_token_suppresses_codex_error(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Exposed Codex OAuth token: Codex error suppressed, banner printed."""
        from terok.lib.orchestration.environment import _confirm_leaked_credentials

        monkeypatch.setenv("TEROK_ASSUME_YES", "1")
        with (
            patch(
                "terok.lib.integrations.executor.scan_leaked_credentials",
                return_value=[
                    ("codex", Path("/tmp/terok-testing/m/_codex-config/auth.json")),
                    ("vibe", Path("/tmp/terok-testing/m/config.toml")),
                ],
            ),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=True),
        ):
            _confirm_leaked_credentials(Path("/tmp/terok-testing/mounts"))

        err = capsys.readouterr().err
        assert "Codex" in err and "EXPOSED" in err
        error_block = err[err.index("ERROR") :]
        assert "codex" not in error_block
        assert "vibe" in error_block

    def test_leaked_files_stop_an_unattended_launch(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without a terminal and without --yes, the launch stops and names the remedy."""
        from terok.lib.orchestration.environment import _confirm_leaked_credentials

        monkeypatch.delenv("TEROK_ASSUME_YES", raising=False)
        with (
            patch(
                "terok.lib.integrations.executor.scan_leaked_credentials",
                return_value=[("claude", Path("/tmp/terok-testing/m/.credentials.json"))],
            ),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=False),
            pytest.raises(SystemExit) as stop,
        ):
            _confirm_leaked_credentials(Path("/tmp/terok-testing/mounts"))

        assert "terok vault clean" in str(stop.value)
        assert "--yes" in str(stop.value)
        assert "ERROR" in capsys.readouterr().err

    @pytest.mark.parametrize("found_since", [False, True])
    def test_an_approval_covers_the_files_it_showed(
        self, capsys: pytest.CaptureFixture[str], found_since: bool
    ) -> None:
        """A preflight answer carries into the launch's check, which still rescans.

        The same files: one report, one question.  A file found since the
        answer: reported and asked about again.
        """
        from terok.lib.orchestration import environment

        mounts = MOCK_BASE / "mounts-approved"
        shown = [("claude", MOCK_BASE / "m" / ".credentials.json")]
        since = [*shown, ("codex", MOCK_BASE / "m" / "auth.json")] if found_since else shown
        with (
            patch(
                "terok.lib.integrations.executor.scan_leaked_credentials",
                side_effect=[shown, since],
            ),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=False),
            patch("terok.lib.orchestration.environment.confirm_or_exit") as ask,
        ):
            environment._confirm_leaked_credentials(mounts)
            environment._confirm_leaked_credentials(mounts)

        asked = 2 if found_since else 1
        assert ask.call_count == asked
        assert capsys.readouterr().err.count("ERROR") == asked

    def test_the_remedy_names_the_folders_that_hold_the_file(
        self, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``vault clean`` alone works on the host-wide folders, which a project may not use."""
        from terok.lib.orchestration.environment import _confirm_leaked_credentials

        monkeypatch.delenv("TEROK_ASSUME_YES", raising=False)
        own = MOCK_BASE / "my project" / "mounts"
        with (
            patch(
                "terok.lib.integrations.executor.scan_leaked_credentials",
                return_value=[("claude", own / ".credentials.json")],
            ),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=False),
            pytest.raises(SystemExit) as stop,
        ):
            _confirm_leaked_credentials(own)

        assert f"`terok vault clean --mounts '{own}'`" in str(stop.value)
        assert "Every task of this project" in capsys.readouterr().err

    def test_no_output_when_nothing_leaked(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A clean scan prints nothing — no empty ERROR block."""
        from terok.lib.orchestration.environment import _confirm_leaked_credentials

        with (
            patch(
                "terok.lib.integrations.executor.scan_leaked_credentials",
                return_value=[],
            ),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=False),
        ):
            _confirm_leaked_credentials(Path("/tmp/terok-testing/mounts"))

        assert capsys.readouterr().err == ""


@pytest.mark.parametrize("switched", [False, True])
def test_preflight_stops_when_the_mount_switches_while_asking(switched: bool) -> None:
    """A replacement launch re-reads the project; its answer must cover that mount."""
    from terok.lib.orchestration import environment

    shared = SimpleNamespace(name="proj", credentials_scope="shared")
    roster = _roster()
    scoped = SimpleNamespace(
        name="proj", credentials_scope="project", project_mounts_dir=MOCK_BASE / "proj-mounts"
    )
    with (
        patch.object(environment, "_confirm_leaked_credentials") as asked,
        patch.object(environment, "load_project", return_value=scoped if switched else shared),
    ):
        if switched:
            with pytest.raises(SystemExit, match="changed its credential mount"):
                environment.confirm_leaked_credentials(shared, roster)
        else:
            environment.confirm_leaked_credentials(shared, roster)
    asked.assert_called_once_with(environment.sandbox_live_mounts_dir(), roster)


def _wizard_project(**answers: str) -> ProjectConfig:
    """A project from the wizard: *answers*, and the first choice or the default elsewhere."""
    from terok.lib.core.projects import load_project
    from terok.lib.domain.wizards.new_project import (
        QUESTIONS,
        render_project_yaml,
        write_project_yaml,
    )

    choices = {q.key: q.resolve_choices()[0].slug for q in QUESTIONS if q.kind == "choice"}
    values = {q.key: q.default for q in QUESTIONS} | choices | {"project_name": "fresh"} | answers
    write_project_yaml("fresh", render_project_yaml(values))
    return load_project("fresh")


def test_shared_login_uses_the_host_wide_login_in_its_own_folders() -> None:
    """A project opting into its own folders can use the host-wide vault login."""
    import json

    from terok_sandbox import SandboxConfig

    from terok.lib.orchestration.environment import build_task_env_and_volumes

    project = _wizard_project(credentials_scope="shared-login")

    db = SandboxConfig().open_credential_db()
    login = {"type": "oauth", "access_token": "real-token", "subscription_type": "max"}
    db.store_credential("default", "anthropic", login)
    db.close()
    with (
        patch("terok.lib.core.config.get_vault_bypass", return_value=False),
        patch("terok.lib.core.config.is_claude_oauth_proxied", return_value=True),
    ):
        _env, volumes, _egress, _context = build_task_env_and_volumes(project, "abc12")

    mounted = {str(v.container_path): v for v in volumes}
    folder = mounted["/home/dev/.claude"].host_path
    assert folder == project.root / "mounts" / "_claude-config"
    shadow = mounted["/home/dev/.claude/.credentials.json"]
    assert json.loads(shadow.host_path.read_text())["claudeAiOauth"]["subscriptionType"] == "max"
    assert not any("real-token" in p.read_text() for p in folder.iterdir())
    assert project.shield_down_on_task_run is True


_REAL_LOGIN = '{"claudeAiOauth": {"accessToken": "real-token", "refreshToken": "real-refresh"}}'


@pytest.fixture
def exposed_claude() -> Iterator[None]:
    """``experimental`` and ``agent.claude.expose_oauth_token``, with the vault in use."""
    with (
        patch("terok.lib.core.config.get_vault_bypass", return_value=False),
        patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=True),
    ):
        yield


def _write_login(folder: Path) -> Path:
    """Put a real Claude login into the agent folders under *folder*."""
    login = folder / "_claude-config" / ".credentials.json"
    login.parent.mkdir(parents=True, exist_ok=True)
    login.write_text(_REAL_LOGIN)
    return login


@pytest.mark.usefixtures("exposed_claude")
def test_a_vault_key_does_not_need_an_exposed_file(capsys: pytest.CaptureFixture[str]) -> None:
    """Without an exposed login the agent can still use its vaulted API key."""
    from terok.lib.domain.vault import vault_db
    from terok.lib.orchestration.environment import build_task_env_and_volumes

    project = _wizard_project(credentials_scope="shared-login")
    with vault_db() as db:
        db.store_credential("default", "anthropic", {"type": "api_key", "key": "test"})
    env, *_ = build_task_env_and_volumes(project, "abc12")
    assert env["ANTHROPIC_API_KEY"]
    assert "no login" not in capsys.readouterr().err


@pytest.mark.usefixtures("exposed_claude")
@pytest.mark.parametrize("origin", ["wizard", "existing"])
def test_an_exposed_login_serves_all_projects_from_one_folder(
    origin: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """One folder and one login on the host, whatever number of projects and tasks use them.

    That is what the wizard proposes while a login is exposed, and what a
    project without the key has always had.
    """
    from terok.lib.core.config import sandbox_live_mounts_dir
    from terok.lib.core.projects import load_project
    from terok.lib.domain.wizards.new_project import write_project_yaml
    from terok.lib.orchestration.environment import build_task_env_and_volumes

    if origin == "wizard":
        project = _wizard_project()
        assert project.shield_down_on_task_run is True
    else:
        write_project_yaml("old", "project:\n  name: old\n  security_class: online\n")
        project = load_project("old")
    login = _write_login(sandbox_live_mounts_dir())

    for task_id in ("abc12", "def34"):
        env, volumes, egress, _context = build_task_env_and_volumes(project, task_id)
        mounted = {str(v.container_path): v for v in volumes}
        assert mounted["/home/dev/.claude"].host_path == login.parent
        assert not mounted["/home/dev/.claude"].read_only
        assert "/home/dev/.claude/.credentials.json" not in mounted
        assert login.read_text() == _REAL_LOGIN
        assert not {"ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN"} & env.keys()
        assert {"api.anthropic.com", "platform.claude.com"} <= set(egress.provider_allow)
    err = capsys.readouterr().err
    assert "EXPOSED" in err
    assert "no login" not in err


@pytest.mark.usefixtures("exposed_claude")
@pytest.mark.parametrize("scope", ["project", "shared-login"])
def test_an_exposed_login_works_from_a_projects_own_folder(
    scope: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Own folders stay a choice: the project's own login counts, the host-wide one does not.

    While the project has none, the launch says how to get one.  With logins of
    its own in every respect (``project``) it stops there, as it does for the vault.
    """
    from terok.lib.core.config import sandbox_live_mounts_dir
    from terok.lib.integrations import executor
    from terok.lib.orchestration.environment import build_task_env_and_volumes

    project = _wizard_project(credentials_scope=scope)
    _write_login(sandbox_live_mounts_dir())
    if scope == "project":
        with pytest.raises(SystemExit, match="terok auth claude --project fresh"):
            build_task_env_and_volumes(project, "abc12")
    else:
        build_task_env_and_volumes(project, "abc12")
        err = capsys.readouterr().err
        assert "terok auth claude --project fresh" in err
        assert "credentials.scope: shared" in err

    login = _write_login(project.root / "mounts")
    roster = executor.AgentRoster.shared().for_image({})
    with patch.object(
        executor, "scan_leaked_credentials", wraps=executor.scan_leaked_credentials
    ) as scan:
        _env, volumes, egress, _context = build_task_env_and_volumes(
            project, "def34", roster=roster
        )
    assert scan.called and all(call.kwargs.get("roster") is roster for call in scan.call_args_list)
    assert "no login" not in capsys.readouterr().err
    mounted = {str(v.container_path): v for v in volumes}
    assert mounted["/home/dev/.claude"].host_path == login.parent
    assert "/home/dev/.claude/.credentials.json" not in mounted
    assert login.read_text() == _REAL_LOGIN
    assert "api.anthropic.com" in egress.provider_allow


_HANDLE_TOKEN = "TEROK_PROVIDER_ANTHROPIC_TOKEN"

_NO_LOGIN_FILES = [
    pytest.param(None, id="no-file"),
    pytest.param("", id="empty-file"),
    pytest.param("{}", id="empty-object"),
    pytest.param('{"claudeAiOauth": {"accessToken": ""}}', id="logged-out"),
    pytest.param('{"claudeAiOauth": null}', id="no-oauth-block"),
    pytest.param("not json", id="not-json"),
]
"""What the folder of an exposed Claude holds while it holds no login."""


def _write_login_file(folder: Path, content: str | None) -> Path:
    """Put *content* where Claude keeps its login under *folder*; ``None`` leaves no file."""
    login = folder / "_claude-config" / ".credentials.json"
    login.parent.mkdir(parents=True, exist_ok=True)
    if content is not None:
        login.write_text(content)
    return login


@pytest.mark.usefixtures("exposed_claude")
@pytest.mark.parametrize("content", _NO_LOGIN_FILES)
def test_an_exposed_agent_starts_before_its_folder_holds_a_login(
    content: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A task names its exposed agent, so the agent starts and asks for the login itself.

    The launch finds no login to hand on, and says what it saw: no login
    file, or a file that it read no login from.  An empty file is the mount
    target that an earlier launch left, so it counts as no file.  A file
    that does not parse is named once, however often the launch reads it.
    The launch still mounts the folder writable and leaves the provider's
    hosts open, so the agent can make its login from the task.
    """
    from terok_executor.provider.wrappers import EXPOSED_LOGINS_ENV

    from terok.lib.core.config import sandbox_live_mounts_dir
    from terok.lib.orchestration.environment import build_task_env_and_volumes

    project = _wizard_project()
    login = _write_login_file(sandbox_live_mounts_dir(), content)

    env, volumes, egress, _context = build_task_env_and_volumes(project, "abc12")

    assert env[EXPOSED_LOGINS_ENV] == "claude"
    assert _HANDLE_TOKEN not in env
    mounted = {str(v.container_path): v for v in volumes}
    assert not mounted["/home/dev/.claude"].read_only
    assert "/home/dev/.claude/.credentials.json" not in mounted
    assert {"api.anthropic.com", "platform.claude.com"} <= set(egress.provider_allow)
    err = capsys.readouterr().err
    folders = "the host-wide agent folders"
    if not content:
        assert f"terok finds no login for claude in {folders}." in err
    else:
        assert f"terok reads no login from claude's login file in {folders} ({login})." in err
    assert err.count(f"cannot read {login}") == (content == "not json")
    assert "refuse to start" not in err


@pytest.mark.usefixtures("exposed_claude")
@pytest.mark.parametrize("content", [*_NO_LOGIN_FILES, pytest.param(_REAL_LOGIN, id="login")])
def test_the_host_lists_an_exposed_login_exactly_when_a_task_finds_one(
    content: str | None,
) -> None:
    """``terok auth`` and a launch read the folder alike, so they cannot disagree on it.

    The vault is empty here: a credential in it gives the task a handle too.
    """
    from terok.lib.core.config import sandbox_live_mounts_dir
    from terok.lib.domain.auth import authenticated_entries
    from terok.lib.orchestration.environment import build_task_env_and_volumes

    project = _wizard_project()
    _write_login_file(sandbox_live_mounts_dir(), content)

    env, *_ = build_task_env_and_volumes(project, "abc12")

    listed = "claude" in authenticated_entries(None)
    assert listed is (_HANDLE_TOKEN in env)
    assert listed is (content == _REAL_LOGIN)


@pytest.mark.usefixtures("exposed_claude")
def test_a_projects_own_login_file_lets_it_launch_whatever_the_file_holds(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The launch stops for a project that never logged in, not for a login that ran out."""
    from terok.lib.orchestration.environment import build_task_env_and_volumes

    project = _wizard_project(credentials_scope="project")
    login = _write_login_file(project.root / "mounts", "{}")

    env, *_ = build_task_env_and_volumes(project, "abc12")

    assert _HANDLE_TOKEN not in env
    finding = f"reads no login from claude's login file in this project's agent folders ({login})"
    assert finding in capsys.readouterr().err
