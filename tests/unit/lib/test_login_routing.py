# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Login and config destinations shared by the wizard, CLI and TUI."""

from pathlib import Path
from unittest.mock import patch

import pytest

from terok.lib.core.projects import ProjectConfig
from terok.lib.domain import auth
from terok.lib.domain.wizards.new_project import write_project_yaml
from terok.lib.orchestration.environment import project_mounts_dir


def project(scope: str) -> ProjectConfig:
    """Make a project using the real config and isolated state paths."""
    from terok.lib.core.projects import load_project

    write_project_yaml("demo", f"project:\n  name: demo\ncredentials:\n  scope: {scope}\n")
    return load_project("demo")


@pytest.mark.parametrize("scope", ["shared", "shared-login"])
def test_project_auth_needs_explicit_host_consent(
    scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A general launch --yes must never authorize replacing a shared login."""
    project(scope)
    monkeypatch.setenv("TEROK_ASSUME_YES", "1")
    with (
        patch.object(auth.Authenticator, "run") as run,
        pytest.raises(SystemExit, match="host-wide"),
    ):
        auth.authenticate("claude", "demo")
    run.assert_not_called()


@pytest.mark.parametrize("scope", ["project", "shared-login"])
def test_private_exposed_login_uses_the_folder_not_the_vault(scope: str) -> None:
    """A missing file can't be replaced by an old vault entry and vice versa."""
    config = project(scope)
    with (
        patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=True),
        patch.object(auth, "list_authenticated_agents", return_value=["anthropic"]),
    ):
        assert auth.authenticated_entries("demo") == frozenset()
        login = project_mounts_dir(config) / "_claude-config" / ".credentials.json"
        login.parent.mkdir(parents=True, exist_ok=True)
        login.write_text('{"claudeAiOauth":{"accessToken":"test"}}')
        with patch.object(auth, "list_authenticated_agents", return_value=[]):
            assert auth.authenticated_entries("demo") == {"claude"}


@pytest.mark.parametrize("scope", ["project", "shared-login"])
def test_import_to_private_project(scope: str, tmp_path: Path) -> None:
    """A project import does not populate the host mount."""
    from tests.testcli import run_cli

    config = project(scope)
    source = tmp_path / "input.json"
    source.write_text('{"model":"demo"}')
    run_cli("config", "import-opencode", str(source), "--project", "demo")
    relative = Path("_opencode-config.g1") / "opencode.json"
    assert (project_mounts_dir(config) / relative).read_text() == source.read_text()
    assert not (auth.resolve_credential_routing(None)[0] / relative).exists()


def test_empty_project_is_not_a_host_import(tmp_path: Path) -> None:
    """An empty shell variable passed to --project must not select the host."""
    from terok.lib.orchestration.agent_config import opencode_import_target
    from tests.testcli import run_cli

    source = tmp_path / "input.json"
    source.write_text("{}")
    with pytest.raises(SystemExit, match="not found"):
        run_cli("config", "import-opencode", str(source), "--project", "")
    assert not opencode_import_target(None)[0].exists()


def test_clean_preserves_deliberate_login_in_mixed_folder(tmp_path: Path) -> None:
    """All terok spellings of vault clean protect exposed logins."""
    from terok.cli.main import _build_wired_tree

    tree = _build_wired_tree()
    for prefix in ((), ("sandbox",), ("executor",), ("executor", "sandbox")):
        keep = tmp_path / "_claude-config" / ".credentials.json"
        remove = tmp_path / "_codex-config" / "auth.json"
        for path in (keep, remove):
            path.parent.mkdir(exist_ok=True)
            path.write_text('{"example": true}')
        with patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=True):
            tree.find_at((*prefix, "vault", "clean")).handler(mounts=tmp_path)
        assert keep.exists()
        assert not remove.exists()


def test_matrix_shows_folders_and_logins_after_scope_changes() -> None:
    """Changing scope relinks existing stores; it does not migrate files or logins."""
    from terok.lib.core.projects import project_config_path, set_project_credential_scope

    config = project("shared")
    path = project_config_path("demo")
    path.write_text("# preserve me\n" + path.read_text())
    own = config.project_mounts_dir
    host = auth.resolve_credential_routing(None)[0]
    with patch.object(
        auth,
        "list_authenticated_agents",
        side_effect=lambda scope: ["github"] if scope == "default" else [],
    ):
        default, shared = auth.login_matrix()
        assert shared.folders == default.folders == host
        assert shared.present("gh")
        set_project_credential_scope("demo", "shared-login", expected="shared")
        _, hybrid = auth.login_matrix()
        assert hybrid.present("gh") and hybrid.folders == own
        assert hybrid.shared("gh")
        with pytest.raises(ValueError, match="changed"):
            set_project_credential_scope("demo", "project", expected="shared")
        set_project_credential_scope("demo", "project", expected="shared-login")
        _, private = auth.login_matrix()
        assert not private.present("gh") and private.folders == own
        assert not private.shared("gh")
    assert not own.exists()
    assert "# preserve me" in path.read_text()


def test_exposed_file_is_visible_even_with_vault_locked() -> None:
    """The matrix can distinguish a present file from an unknown vaulted login."""
    from terok.lib.integrations.sandbox import NoPassphraseError

    config = project("shared-login")
    folder = project_mounts_dir(config) / "_claude-config"
    folder.mkdir(parents=True)
    (folder / ".credentials.json").write_text('{"claudeAiOauth":{"accessToken":"test"}}')
    with (
        patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=True),
        patch.object(auth, "list_authenticated_agents", side_effect=NoPassphraseError("locked")),
    ):
        host, private = auth.login_matrix()
        assert private.present("claude")
        assert not private.shared("claude")
        assert not host.present("claude")
        assert host.present("codex") is private.present("codex") is None


def test_sickbay_checks_the_project_file_instead_of_the_default_vault() -> None:
    """A stored login cannot mask a missing exposed file or vice versa."""
    from terok.cli.commands.sickbay import _check_agent_credentials

    config = project("shared-login")
    folder = project_mounts_dir(config) / "_claude-config"
    with (
        patch("terok.lib.core.config.is_claude_oauth_exposed", return_value=True),
        patch.object(auth, "list_authenticated_agents", return_value=["anthropic"]),
    ):
        level, _, hint = _check_agent_credentials()
        assert level == "warn"
        assert "terok auth claude --project demo" in hint
        folder.mkdir(parents=True)
        (folder / ".credentials.json").write_text('{"claudeAiOauth":{"accessToken":"test"}}')
        with patch.object(auth, "list_authenticated_agents", return_value=[]):
            assert _check_agent_credentials()[0] == "ok"
        with patch.object(auth, "_vault_entries", return_value=None):
            assert _check_agent_credentials()[0] == "ok"


def test_project_import_requires_explicit_consent_to_write_shared_file(tmp_path: Path) -> None:
    """The resolved path is shown before writing; decline leaves the old file intact."""
    from terok.lib.orchestration.agent_config import opencode_import_target
    from tests.testcli import run_cli

    project("shared")
    source = tmp_path / "input.json"
    source.write_text('{"model":"demo"}')
    dest, _ = opencode_import_target(None)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("{}")
    args = ("config", "import-opencode", str(source), "--project", "demo")
    with patch("terok.lib.util.confirm._answered_yes", return_value=False) as consent:
        with pytest.raises(SystemExit, match="host-wide"):
            run_cli(*args)
        assert str(dest) in consent.call_args.args[0]
    assert dest.read_text() == "{}"
    with patch("terok.lib.util.confirm._answered_yes", return_value=True):
        run_cli(*args)
    assert dest.read_text() == source.read_text()


def test_exposed_login_confirmation_follows_the_folders(tmp_path: Path) -> None:
    """For shared-login, an exposed login file is private, but an API key is not."""
    host, _ = auth.resolve_credential_routing(None)
    question = auth.shared_auth_question(
        "demo", "codex", host, "default", exposed=True, api_key=False
    )
    assert str(host) in question
    assert (
        auth.shared_auth_question("demo", "codex", tmp_path, "default", exposed=True, api_key=False)
        is None
    )
    assert "host-wide vault" in auth.shared_auth_question(
        "demo", "codex", tmp_path, "default", exposed=True, api_key=True
    )


def test_clean_handles_absent_and_empty_directories(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reject typos rather than falling back to the host folder."""
    with pytest.raises(SystemExit, match="No such directory"):
        auth.clean_leaked_credentials(mounts=tmp_path / "absent")
    auth.clean_leaked_credentials(mounts=tmp_path)
    assert "No leaked credential files" in capsys.readouterr().out
