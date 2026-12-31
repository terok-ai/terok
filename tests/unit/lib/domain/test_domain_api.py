# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for the domain workflows exposed via ``terok.lib.api``.

The functions live in ``terok.lib.domain.{project,ssh,auth}`` and
``terok.lib.api`` re-exports them as the single public boundary.
These tests patch each function's *defining* module, since that is
where ``mock.patch`` resolves the names actually referenced at call
time.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from tests.test_utils import patch_vault_db as _patch_vault_db

# ---------------------------------------------------------------------------
# Project factory functions (defined in terok.lib.domain.project)
# ---------------------------------------------------------------------------


class TestGetProject:
    """get_project loads config and wraps it in a Project aggregate."""

    def test_returns_project_wrapping_loaded_config(self) -> None:
        from terok.lib import api
        from terok.lib.domain.project import Project

        fake_cfg = MagicMock()
        fake_cfg.id = "myproj"
        with patch("terok.lib.domain.project.load_project", return_value=fake_cfg) as loader:
            result = api.get_project("myproj")
        loader.assert_called_once_with("myproj")
        assert isinstance(result, Project)


class TestListProjects:
    """list_projects lifts every core config into a Project aggregate."""

    def test_wraps_each_core_config(self) -> None:
        from terok.lib import api
        from terok.lib.domain.project import Project

        a, b = MagicMock(), MagicMock()
        a.name, b.name = "a", "b"
        with patch("terok.lib.domain.project._list_projects", return_value=[a, b]) as lister:
            result = api.list_projects()
        lister.assert_called_once()
        assert len(result) == 2
        assert all(isinstance(p, Project) for p in result)

    def test_empty_list_returns_empty(self) -> None:
        from terok.lib import api

        with patch("terok.lib.domain.project._list_projects", return_value=[]):
            assert api.list_projects() == []


class TestDeriveProject:
    """derive_project composes the three domain steps and returns a Project."""

    def test_delegates_and_wraps_result(self) -> None:
        from terok.lib import api
        from terok.lib.domain.project import Project

        derived_cfg = MagicMock()
        derived_cfg.name = "derived"
        with (
            patch("terok.lib.domain.project._derive_project") as derive,
            patch("terok.lib.domain.project._share_ssh_key_assignments") as share,
            patch("terok.lib.domain.project.load_project", return_value=derived_cfg) as loader,
        ):
            result = api.derive_project("source", "derived")
        derive.assert_called_once_with("source", "derived")
        share.assert_called_once_with("source", "derived")
        loader.assert_called_once_with("derived")
        assert isinstance(result, Project)


# ---------------------------------------------------------------------------
# SSH workflow (defined in terok.lib.domain.ssh)
# ---------------------------------------------------------------------------


class TestShareSshKeyAssignments:
    """Copy every SSH key assignment from the source scope to the new scope."""

    def test_delegates_to_db_assign_for_each_row(self) -> None:
        from terok.lib.domain import project

        row_a = MagicMock(id=1)
        row_b = MagicMock(id=2)
        db = MagicMock()
        db.list_ssh_keys_for_scope.return_value = [row_a, row_b]
        with _patch_vault_db(db, module="project"):
            project._share_ssh_key_assignments("src", "new")
        db.list_ssh_keys_for_scope.assert_called_once_with("src")
        assert db.assign_ssh_key.call_args_list == [
            (("new", 1),),
            (("new", 2),),
        ]

    def test_silent_noop_when_source_has_no_keys(self) -> None:
        from terok.lib.domain import project

        db = MagicMock()
        db.list_ssh_keys_for_scope.return_value = []
        with _patch_vault_db(db, module="project"):
            project._share_ssh_key_assignments("src", "new")
        db.assign_ssh_key.assert_not_called()


def _project_with_id(project_name: str, **extra: object) -> object:
    """Build a minimal ``Project`` exposing just ``self._config.name`` (+overrides)."""
    from terok.lib.domain.project import Project

    config = MagicMock(**extra)
    config.name = project_name
    return Project(config)


class TestRegisterSshKey:
    """Project.register_ssh_key assigns a key_id to its scope via the vault DB."""

    def test_assigns_key_to_scope(self) -> None:
        db = MagicMock()
        with _patch_vault_db(db, module="project"):
            _project_with_id("myproj").register_ssh_key(42)
        db.assign_ssh_key.assert_called_once_with("myproj", 42)


class TestProvisionSshKey:
    """Project.provision_ssh_key mints via SSHManager and binds the fresh key_id."""

    def test_mints_and_binds(self) -> None:
        init_result = {
            "key_id": 7,
            "key_type": "ed25519",
            "fingerprint": "deadbeef",
            "comment": "tk-main:myproj",
            "public_line": "ssh-ed25519 AAAA… tk-main:myproj",
        }
        ssh_manager = MagicMock()
        ssh_manager.__enter__ = MagicMock(return_value=ssh_manager)
        ssh_manager.__exit__ = MagicMock(return_value=False)
        ssh_manager.init.return_value = init_result

        db = MagicMock()
        with (
            patch("terok.lib.domain.project.make_ssh_manager", return_value=ssh_manager),
            _patch_vault_db(db, module="project"),
        ):
            result = _project_with_id("myproj").provision_ssh_key(key_type="ed25519", force=True)

        ssh_manager.init.assert_called_once_with(key_type="ed25519", comment=None, force=True)
        db.assign_ssh_key.assert_called_once_with("myproj", 7)
        assert result is init_result

    @pytest.mark.parametrize(
        "existing, force, expected",
        [(False, False, "myproj-1"), (True, False, None), (True, True, "myproj-1")],
    )
    @pytest.mark.parametrize("prompt_on_tty", [False, True])
    def test_comment_suggestion_only_when_creating(
        self, existing, force, expected, prompt_on_tty
    ) -> None:
        """Reusing a default does not prompt; first creation and rotation offer a name."""
        db = MagicMock()
        db.list_ssh_keys_for_scope.return_value = [MagicMock()] if existing else []
        with (
            patch("terok.lib.domain.project.vault_db") as vault,
            patch("terok.lib.domain.project.SSHManager") as manager,
        ):
            vault.return_value.__enter__.return_value = db
            manager.return_value.suggested_comment.return_value = "myproj-1"
            result = _project_with_id("myproj").suggested_ssh_key_comment(
                force=force, prompt_on_tty=prompt_on_tty
            )
            assert result == expected
        vault.assert_called_once_with(prompt_on_tty=prompt_on_tty)
        if expected is None:
            manager.assert_not_called()
        else:
            manager.assert_called_once_with(scope="myproj", db=db)


class TestSummarizeSshInit:
    """summarize_ssh_init prints every field from the SSHInitResult."""

    def test_prints_all_metadata_and_public_line(self, capsys: pytest.CaptureFixture[str]) -> None:
        from terok.lib import api

        api.summarize_ssh_init(
            {
                "key_id": 3,
                "key_type": "rsa",
                "fingerprint": "SHA256:abc123",
                "comment": "tk-main:proj",
                "public_line": "ssh-rsa AAAA… tk-main:proj",
            }
        )
        out = capsys.readouterr().out
        assert "id:          3" in out
        assert "type:        rsa" in out
        assert "fingerprint: SHA256:abc123" in out
        assert "comment:     tk-main:proj" in out
        assert "ssh-rsa AAAA… tk-main:proj" in out


class TestMaybePauseForSshKeyRegistration:
    """Project.pause_for_ssh_key_registration_if_needed only pauses for SSH upstreams."""

    def test_pauses_for_git_at_upstream(self, capsys: pytest.CaptureFixture[str]) -> None:
        project = _project_with_id("myproj", upstream_url="git@example.com:org/repo.git")
        with patch("builtins.input", return_value=""):
            project.pause_for_ssh_key_registration_if_needed()
        assert "ACTION REQUIRED" in capsys.readouterr().out

    def test_pauses_for_ssh_scheme_upstream(self, capsys: pytest.CaptureFixture[str]) -> None:
        project = _project_with_id("myproj", upstream_url="ssh://git@example.com/org/repo.git")
        with patch("builtins.input", return_value=""):
            project.pause_for_ssh_key_registration_if_needed()
        assert "ACTION REQUIRED" in capsys.readouterr().out

    def test_noop_for_https_upstream(self, capsys: pytest.CaptureFixture[str]) -> None:
        project = _project_with_id("myproj", upstream_url="https://github.com/org/repo.git")
        project.pause_for_ssh_key_registration_if_needed()
        assert "ACTION REQUIRED" not in capsys.readouterr().out

    def test_noop_for_empty_upstream(self, capsys: pytest.CaptureFixture[str]) -> None:
        project = _project_with_id("myproj", upstream_url=None)
        project.pause_for_ssh_key_registration_if_needed()
        assert "ACTION REQUIRED" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Auth flow (defined in terok.lib.domain.auth)
# ---------------------------------------------------------------------------


class TestAuthenticate:
    """authenticate dispatches to the raw executor call with the right image+scope."""

    def test_project_scoped_uses_l2_image(self) -> None:
        """``authenticate(provider, project_name)`` reuses the project's L2 image."""
        from terok.lib import api

        # Shared-default project: scope-aware routing returns the same
        # mounts_dir / credential_set the host-wide path would, so the
        # legacy assertions still hold.
        fake_project = MagicMock(
            credentials_scope="shared",
            credential_set="default",
        )
        # sandbox_live_mounts_dir and the expose-token predicates are
        # lazy-imported inside the function body, so patching happens
        # at their definition modules rather than on the auth module.
        with (
            patch(
                "terok.lib.domain.auth._resolve_project_auth_image",
                return_value="terok-p1:latest",
            ) as mock_l2,
            patch("terok.lib.core.config.sandbox_live_mounts_dir", return_value="/mnt"),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=False),
            patch("terok.lib.core.projects.load_project", return_value=fake_project),
            patch("terok.lib.util.confirm._answered_yes", return_value=True),
            patch("terok.lib.domain.auth.Authenticator.run") as mock_auth,
        ):
            api.authenticate("claude", project_name="p1")
            image = mock_auth.call_args.kwargs["image"]
            assert callable(image)
            resolved_image = image()

        assert resolved_image == "terok-p1:latest"
        mock_l2.assert_called_once_with("p1", "claude")
        mock_auth.assert_called_once()
        # Positional call arg 0 is the container-scope string: the project name.
        assert mock_auth.call_args.args[0] == "p1"
        assert mock_auth.call_args.kwargs["expose_token"] is False
        assert mock_auth.call_args.kwargs["credential_set"] == "default"
        # Shared-scope routes the host-wide mount tree.  The helper imports
        # sandbox_live_mounts_dir into the orchestration namespace, so we
        # compare against the helper's own resolution rather than the patched
        # core.config attribute — the route is what we're locking down.
        from terok.lib.orchestration.environment import project_mounts_dir

        assert mock_auth.call_args.kwargs["mounts_dir"] == project_mounts_dir(fake_project)

    def test_project_endpoint_api_key_does_not_validate_image(self) -> None:
        """Project-scoped endpoint API-key auth does not require an image entry."""
        from terok.lib import api

        fake_project = MagicMock(credentials_scope="shared", credential_set="default")
        with (
            patch("terok.lib.domain.auth._resolve_project_auth_image") as mock_resolve_image,
            patch("terok.lib.domain.auth.load_auth_providers", return_value={"example": object()}),
            patch("terok.lib.util.confirm._answered_yes", return_value=True),
            patch("terok.lib.core.config.sandbox_live_mounts_dir", return_value="/mnt"),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=False),
            patch("terok.lib.core.projects.load_project", return_value=fake_project),
            patch("terok.lib.domain.auth.Authenticator.run") as mock_auth,
        ):
            api.authenticate("example", project_name="p1")

        mock_resolve_image.assert_not_called()
        assert callable(mock_auth.call_args.kwargs["image"])

    def test_project_oauth_image_validates_installed_entry(self) -> None:
        """Resolving a project login image still validates its auth command."""
        from terok.lib.domain import auth

        fake_project = MagicMock()
        fake_project.name = "p1"
        with (
            patch("terok.lib.core.projects.load_project", return_value=fake_project),
            patch("terok.lib.core.images.require_agent_installed") as mock_require,
        ):
            image = auth._resolve_project_auth_image("p1", "claude")

        assert image == "p1:l2-cli"
        mock_require.assert_called_once_with(fake_project, "claude", noun="Provider")

    @pytest.mark.parametrize(
        ("scope", "credential_set"), [("project", "p1"), ("shared-login", "default")]
    )
    def test_a_project_with_its_own_folders_captures_into_them(
        self, tmp_path: Path, scope: str, credential_set: str
    ) -> None:
        """The files go to the project's mount tree, the login to the set the project uses."""
        from terok.lib import api

        project_root = tmp_path / "proj-root"
        project_root.mkdir()
        fake_project = MagicMock(
            credentials_scope=scope,
            credential_set=credential_set,
            project_mounts_dir=project_root / "mounts",
        )
        with (
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=False),
            patch("terok.lib.core.projects.load_project", return_value=fake_project),
            patch("terok.lib.util.confirm._answered_yes", return_value=True) as consent,
            patch("terok.lib.domain.auth.Authenticator.run") as mock_auth,
        ):
            api.authenticate("claude", project_name="p1")

        assert consent.called == (scope == "shared-login")
        assert mock_auth.call_args.kwargs["mounts_dir"] == project_root / "mounts"
        assert mock_auth.call_args.kwargs["credential_set"] == credential_set
        # The per-project mounts dir is created on demand so podman doesn't
        # have to materialise it under the container's user namespace.
        assert (project_root / "mounts").is_dir()

    def test_host_wide_passes_lazy_resolver_as_image(self) -> None:
        """``authenticate(provider)`` passes a callable so the L1 build defers
        past the login-vs-API-key prompt — picking API key never triggers it."""
        from terok.lib import api

        with (
            patch(
                "terok.lib.domain.auth._resolve_host_auth_image",
                return_value="terok-l1-cli:ubuntu-24.04",
            ) as mock_resolve,
            patch("terok.lib.core.config.sandbox_live_mounts_dir", return_value="/mnt"),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=False),
            patch("terok.lib.domain.auth.Authenticator.run") as mock_auth,
        ):
            api.authenticate("claude")

            # Resolver isn't invoked here — `_authenticate_raw` is patched, so
            # the executor never reaches the OAuth branch that would call the
            # lambda.
            mock_resolve.assert_not_called()
            assert mock_auth.call_args.args[0] is None
            passed_image = mock_auth.call_args.kwargs["image"]
            assert callable(passed_image), "host-wide auth must pass a lazy callable"
            # Calling it threads the provider into _resolve_host_auth_image —
            # done inside the patch context so the mock is still in effect.
            assert passed_image() == "terok-l1-cli:ubuntu-24.04"
            mock_resolve.assert_called_once_with("claude")

    def test_codex_expose_flag_forwards_expose_token(self) -> None:
        """``is_codex_oauth_exposed()`` True → ``expose_token=True`` for codex."""
        from terok.lib import api

        with (
            patch(
                "terok.lib.domain.auth._resolve_host_auth_image",
                return_value="terok-l1-cli:ubuntu-24.04",
            ),
            patch("terok.lib.core.config.sandbox_live_mounts_dir", return_value="/mnt"),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=True),
            patch("terok.lib.domain.auth.Authenticator.run") as mock_auth,
        ):
            api.authenticate("codex")

        assert mock_auth.call_args.kwargs["expose_token"] is True

    def test_codex_expose_flag_does_not_leak_to_claude(self) -> None:
        """Codex expose flag must not flip expose_token for a Claude auth flow."""
        from terok.lib import api

        with (
            patch(
                "terok.lib.domain.auth._resolve_host_auth_image",
                return_value="terok-l1-cli:ubuntu-24.04",
            ),
            patch("terok.lib.core.config.sandbox_live_mounts_dir", return_value="/mnt"),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=True),
            patch("terok.lib.domain.auth.Authenticator.run") as mock_auth,
        ):
            api.authenticate("claude")

        assert mock_auth.call_args.kwargs["expose_token"] is False

    def test_oauth_gate_is_passed_to_executor(self) -> None:
        """``is_login_enabled_for`` is forwarded as ``login_enabled`` so the
        per-provider prompt agrees with the listing screen's filter."""
        from terok.lib import api

        with (
            patch(
                "terok.lib.domain.auth._resolve_host_auth_image",
                return_value="terok-l1-cli:ubuntu-24.04",
            ),
            patch("terok.lib.core.config.sandbox_live_mounts_dir", return_value="/mnt"),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_login_enabled_for", return_value=False) as mock_gate,
            patch("terok.lib.domain.auth.Authenticator.run") as mock_auth,
        ):
            api.authenticate("codex")

        mock_gate.assert_called_once_with("codex")
        assert mock_auth.call_args.kwargs["login_enabled"] is False

    def test_oauth_gate_open_passes_true(self) -> None:
        """When the gate is open, ``login_enabled=True`` reaches the executor."""
        from terok.lib import api

        with (
            patch(
                "terok.lib.domain.auth._resolve_host_auth_image",
                return_value="terok-l1-cli:ubuntu-24.04",
            ),
            patch("terok.lib.core.config.sandbox_live_mounts_dir", return_value="/mnt"),
            patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_codex_oauth_exposed", return_value=False),
            patch("terok.lib.core.config.is_login_enabled_for", return_value=True),
            patch("terok.lib.domain.auth.Authenticator.run") as mock_auth,
        ):
            api.authenticate("claude")

        assert mock_auth.call_args.kwargs["login_enabled"] is True


class TestResolveHostAuthImage:
    """_resolve_host_auth_image prefers an existing L1 and builds on demand."""

    def test_prefers_default_alias_when_provider_label_present(self) -> None:
        """Default alias wins iff the OCI label confirms it has the provider."""
        from terok.lib.domain import auth

        def exists(tag: str) -> bool:
            return tag == "terok-l1-cli:ubuntu-24.04"

        with (
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_base_image",
                return_value="ubuntu:24.04",
            ),
            patch("terok.lib.domain.auth.image_exists", side_effect=exists),
            patch(
                "terok.lib.integrations.executor.ImageBuilder.image_agents",
                return_value={"claude", "codex", "gh"},
            ),
        ):
            image = auth._resolve_host_auth_image("claude")
        assert image == "terok-l1-cli:ubuntu-24.04"

    def test_alias_present_but_label_missing_provider_falls_through(self) -> None:
        """Stale alias from a partial build must not silently route auth at it."""
        from terok.lib.domain import auth

        # Stale alias points at a claude-only image; per-agent for codex
        # was previously built too.  Asking for codex must skip the alias
        # (label says "claude" only) and pick up the per-agent codex tag.
        def exists(tag: str) -> bool:
            return tag in {
                "terok-l1-cli:ubuntu-24.04",
                "terok-l1-cli:ubuntu-24.04-codex",
            }

        with (
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_base_image",
                return_value="ubuntu:24.04",
            ),
            patch("terok.lib.domain.auth.image_exists", side_effect=exists),
            patch(
                "terok.lib.integrations.executor.ImageBuilder.image_agents", return_value={"claude"}
            ),
        ):
            image = auth._resolve_host_auth_image("codex")
        assert image == "terok-l1-cli:ubuntu-24.04-codex"

    def test_falls_back_to_per_agent_l1(self) -> None:
        from terok.lib.domain import auth

        def exists(tag: str) -> bool:
            return tag == "terok-l1-cli:ubuntu-24.04-claude"

        with (
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_base_image",
                return_value="ubuntu:24.04",
            ),
            patch("terok.lib.domain.auth.image_exists", side_effect=exists),
            patch("terok.lib.integrations.executor.ImageBuilder.image_agents", return_value=set()),
        ):
            image = auth._resolve_host_auth_image("claude")
        assert image == "terok-l1-cli:ubuntu-24.04-claude"

    def test_api_key_only_provider_skips_build_when_missing(self) -> None:
        """API-key-only providers never launch a container; any tag is fine."""
        from terok.lib.domain import auth

        with (
            patch("terok.lib.domain.auth.image_exists", return_value=False),
            patch("terok.lib.integrations.executor.ImageBuilder.image_agents", return_value=set()),
        ):
            # sonar is api-key-only — no prompt, no build, just a tag.
            image = auth._resolve_host_auth_image("sonar")
        assert image.startswith("terok-l1-cli:")

    def test_oauth_provider_exits_on_non_tty_without_image(self) -> None:
        """Non-TTY OAuth run with no image exits with a build hint, no prompt."""
        from terok.lib.domain import auth

        with (
            patch("terok.lib.domain.auth.image_exists", return_value=False),
            patch("terok.lib.integrations.executor.ImageBuilder.image_agents", return_value=set()),
            patch("sys.stdin.isatty", return_value=False),
            patch("sys.stdout.isatty", return_value=False),
            pytest.raises(SystemExit) as exc,
        ):
            auth._resolve_host_auth_image("claude")
        assert "terok project build" in str(exc.value) or "terok executor" in str(exc.value)

    @pytest.mark.parametrize(
        ("configured", "built"),
        [("all", "all"), ("claude,codex", ("claude", "codex"))],
        ids=["all", "comma-list"],
    )
    def test_y_choice_builds_full_default(
        self, configured: str, built: str | tuple[str, ...]
    ) -> None:
        """[Y] (default) builds the user's agent set and gives it the default alias."""
        from terok.lib.domain import auth

        with (
            patch("terok.lib.domain.auth.image_exists", return_value=False),
            patch("terok.lib.integrations.executor.ImageBuilder.image_agents", return_value=set()),
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_agents",
                return_value=configured,
            ),
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_base_image",
                return_value="ubuntu:24.04",
            ),
            patch("builtins.input", return_value=""),  # empty → default Y
            patch("terok_executor.container.build.build_base_images") as mock_build,
        ):
            tag = auth._resolve_host_auth_image("claude")
        assert tag == "terok-l1-cli:ubuntu-24.04"
        mock_build.assert_called_once()
        assert mock_build.call_args.kwargs["agents"] == built
        assert mock_build.call_args.kwargs["tag_as_default"] is True

    def test_one_choice_builds_minimal_per_agent(self) -> None:
        """[1] builds only the per-agent L1, not the full default."""
        from terok.lib.domain import auth

        with (
            patch("terok.lib.domain.auth.image_exists", return_value=False),
            patch("terok.lib.integrations.executor.ImageBuilder.image_agents", return_value=set()),
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_agents",
                return_value="all",
            ),
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_base_image",
                return_value="ubuntu:24.04",
            ),
            patch("builtins.input", return_value="1"),
            patch("terok_executor.container.build.build_base_images") as mock_per_agent,
        ):
            tag = auth._resolve_host_auth_image("codex")
        assert tag == "terok-l1-cli:ubuntu-24.04-codex"
        mock_per_agent.assert_called_once()
        # Per-agent build with just the requested provider, no alias retag
        kwargs = mock_per_agent.call_args.kwargs
        assert kwargs.get("agents") == ("codex",) or mock_per_agent.call_args.args[1:] == (
            ("codex",),
        )
        assert not kwargs.get("tag_as_default")

    def test_n_choice_aborts(self) -> None:
        """[n] exits with the build-hint message."""
        from terok.lib.domain import auth

        with (
            patch("terok.lib.domain.auth.image_exists", return_value=False),
            patch("terok.lib.integrations.executor.ImageBuilder.image_agents", return_value=set()),
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_agents",
                return_value="all",
            ),
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_base_image",
                return_value="ubuntu:24.04",
            ),
            patch("builtins.input", return_value="n"),
            pytest.raises(SystemExit) as exc,
        ):
            auth._resolve_host_auth_image("codex")
        assert "terok project build" in str(exc.value) or "terok executor" in str(exc.value)

    @staticmethod
    def _configured_l1(agents: tuple[str, ...]) -> str:
        """The tag a build of *agents* gives its L1 — a project build makes no other."""
        from terok.lib.integrations.executor import AgentRoster, ImageBuilder

        return ImageBuilder("ubuntu:24.04").l1_tag(AgentRoster.shared().resolve_selection(agents))

    def test_uses_the_configured_selection_under_its_own_tag(self) -> None:
        """A host that has built a project has the configured L1, without the alias."""
        from terok.lib.domain import auth

        built = self._configured_l1(("claude", "codex"))
        with (
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_base_image",
                return_value="ubuntu:24.04",
            ),
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_agents",
                return_value="claude,codex",
            ),
            patch("terok.lib.domain.auth.image_exists", side_effect=lambda tag: tag == built),
            patch(
                "terok.lib.integrations.executor.ImageBuilder.image_agents",
                return_value={"claude", "codex"},
            ),
        ):
            assert auth.find_host_auth_image("codex") == built

    def test_configured_selection_without_the_provider_is_not_used(self) -> None:
        """The configured L1 serves a login only when its label names the provider."""
        from terok.lib.domain import auth

        built = self._configured_l1(("codex",))
        with (
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_base_image",
                return_value="ubuntu:24.04",
            ),
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_agents",
                return_value="codex",
            ),
            patch("terok.lib.domain.auth.image_exists", side_effect=lambda tag: tag == built),
            patch(
                "terok.lib.integrations.executor.ImageBuilder.image_agents",
                return_value={"codex"},
            ),
        ):
            assert auth.find_host_auth_image("claude") is None

    def test_unknown_agent_in_the_selection_does_not_break_the_lookup(self) -> None:
        """A selection that builds no image leaves the other two images in the search."""
        from terok.lib.domain import auth

        with (
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_base_image",
                return_value="ubuntu:24.04",
            ),
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_agents",
                return_value="claude,nonesuch",
            ),
            patch(
                "terok.lib.domain.auth.image_exists",
                side_effect=lambda tag: tag == "terok-l1-cli:ubuntu-24.04-claude",
            ),
            patch("terok.lib.integrations.executor.ImageBuilder.image_agents", return_value=set()),
        ):
            assert auth.find_host_auth_image("claude") == "terok-l1-cli:ubuntu-24.04-claude"

    def test_full_image_refuses_a_selection_without_the_provider(self) -> None:
        """No build starts for an image that could not run the provider's login."""
        from terok.lib.domain import auth

        with (
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_agents",
                return_value="codex",
            ),
            patch("terok_executor.container.build.build_base_images") as mock_build,
            pytest.raises(SystemExit, match="image.agents"),
        ):
            auth.build_host_auth_image("claude")
        mock_build.assert_not_called()

    def test_build_failure_ends_with_its_reason(self) -> None:
        """A failed build reaches the operator as its message, not as a traceback."""
        from terok.lib.domain import auth
        from terok.lib.integrations.executor import BuildError

        with (
            patch(
                "terok_executor.container.build.build_base_images",
                side_effect=BuildError("podman build failed"),
            ),
            pytest.raises(SystemExit, match="podman build failed"),
        ):
            auth.build_host_auth_image("claude", minimal=True)

    def test_uses_configured_base_image(self) -> None:
        """Honors ``image.base_image`` from config — not hardcoded ubuntu."""
        from terok.lib.domain import auth

        def exists(tag: str) -> bool:
            return tag == "terok-l1-cli:fedora-43"

        with (
            patch("terok.lib.domain.auth.image_exists", side_effect=exists),
            patch(
                "terok.lib.integrations.executor.ImageBuilder.image_agents",
                return_value={"claude", "codex", "gh"},
            ),
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_base_image",
                return_value="fedora:43",
            ),
            patch(
                "terok.lib.integrations.executor.ExecutorConfigView.image_agents",
                return_value="all",
            ),
        ):
            image = auth._resolve_host_auth_image("claude")
        assert image == "terok-l1-cli:fedora-43"


# ---------------------------------------------------------------------------
# Project / Task aggregate methods (W4.C OO refactor)
# ---------------------------------------------------------------------------


class TestProjectState:
    """Project.state() delegates to get_project_state with the cached config."""

    def test_delegates_with_loaded_config(self) -> None:
        from terok.lib.domain.project import Project

        cfg = MagicMock()
        cfg.name = "myproj"
        with patch(
            "terok.lib.domain.project_state.get_project_state",
            return_value={"gate": True},
        ) as fn:
            result = Project(cfg).state()
        fn.assert_called_once_with(
            "myproj", gate_commit_provider=None, gate_pending_provider=None, project=cfg
        )
        assert result == {"gate": True}

    def test_threads_gate_commit_provider(self) -> None:
        from terok.lib.domain.project import Project

        cfg = MagicMock()
        cfg.name = "myproj"
        provider = MagicMock()
        with patch(
            "terok.lib.domain.project_state.get_project_state",
            return_value={"gate": True},
        ) as fn:
            Project(cfg).state(gate_commit_provider=provider)
        fn.assert_called_once_with(
            "myproj", gate_commit_provider=provider, gate_pending_provider=None, project=cfg
        )


class TestProjectStorageDetail:
    """Project.storage_detail() delegates to get_project_storage_detail."""

    def test_delegates_with_project_name(self) -> None:
        from terok.lib.domain.project import Project

        cfg = MagicMock()
        cfg.name = "myproj"
        sentinel = MagicMock()
        with patch(
            "terok.lib.domain.storage.get_project_storage_detail",
            return_value=sentinel,
        ) as fn:
            result = Project(cfg).storage_detail()
        fn.assert_called_once_with("myproj")
        assert result is sentinel


class TestTaskImageIsOld:
    """Task.image_is_old() preserves the tri-state (True/False/None) from the helper."""

    @pytest.mark.parametrize("value", [True, False, None])
    def test_passes_through_helper_result(self, value: bool | None) -> None:
        from terok.lib.domain.task import Task

        cfg = MagicMock()
        cfg.name = "myproj"
        meta = MagicMock()
        with patch(
            "terok.lib.domain.project_state.is_task_image_old",
            return_value=value,
        ) as fn:
            assert Task(cfg, meta).image_is_old() is value
        fn.assert_called_once_with("myproj", meta)


# ---------------------------------------------------------------------------
# wait_for_container_exit (moved from orchestration.unattended → tasks.lifecycle)
# ---------------------------------------------------------------------------


class TestWaitForContainerExit:
    """wait_for_container_exit owns AgentRunner.wait_for_exit + meta persistence."""

    def test_happy_path_persists_exit_code(self) -> None:
        from terok.lib.orchestration.tasks import lifecycle

        runner = MagicMock()
        runner.wait_for_exit.return_value = 0
        with (
            patch.object(lifecycle, "AgentRunner", return_value=runner),
            patch("terok.lib.orchestration.tasks.meta.update_task_exit_code") as updater,
        ):
            code, err = lifecycle.wait_for_container_exit("ctr", "proj", "tk-001", timeout=42)
        runner.wait_for_exit.assert_called_once_with("ctr", timeout=42.0)
        updater.assert_called_once_with("proj", "tk-001", 0)
        assert (code, err) == (0, None)

    def test_timeout_returns_watcher_timed_out(self) -> None:
        from terok.lib.orchestration.tasks import lifecycle

        runner = MagicMock()
        runner.wait_for_exit.side_effect = TimeoutError("slow")
        with (
            patch.object(lifecycle, "AgentRunner", return_value=runner),
            patch("terok.lib.orchestration.tasks.meta.update_task_exit_code") as updater,
        ):
            code, err = lifecycle.wait_for_container_exit("ctr", "proj", "tk-001")
        updater.assert_not_called()
        assert code is None
        assert err == "Watcher timed out"

    def test_generic_exception_returns_message(self) -> None:
        from terok.lib.orchestration.tasks import lifecycle

        runner = MagicMock()
        runner.wait_for_exit.side_effect = RuntimeError("podman is dead")
        with (
            patch.object(lifecycle, "AgentRunner", return_value=runner),
            patch("terok.lib.orchestration.tasks.meta.update_task_exit_code") as updater,
        ):
            code, err = lifecycle.wait_for_container_exit("ctr", "proj", "tk-001")
        updater.assert_not_called()
        assert code is None
        assert err == "podman is dead"
