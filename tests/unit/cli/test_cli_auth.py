# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for the top-level ``terok auth`` command.

Three invocation shapes to verify:

- ``terok auth``                           → interactive menu (no provider).
- ``terok auth <p>``                       → host-wide auth.
- ``terok auth <p> --project <name>``      → project-scoped auth.
"""

from __future__ import annotations

import argparse
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from terok.cli.commands.auth import (
    _parse_provider_selection,
    _run_interactive,
    _run_one,
    dispatch,
    register,
)


def _make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    register(parser.add_subparsers(dest="cmd"))
    return parser


@pytest.fixture(autouse=True)
def mock_authed_entries():
    """Keep the menu/runner auth-state lookups away from any real vault.

    Yields the mock so individual tests can reshape ``return_value`` to
    exercise the badge / already-authenticated paths.
    """
    with patch(
        "terok.lib.api.agents.authenticated_entries", return_value=frozenset()
    ) as mock_authed:
        yield mock_authed


# ── argparse registration ──────────────────────────────────────────────


def test_auth_parses_provider_only() -> None:
    """``auth claude`` (no project) — host-wide shape."""
    args = _make_parser().parse_args(["auth", "claude"])
    assert args.provider == "claude"
    assert args.project_flag is None


def test_auth_parses_no_arguments() -> None:
    """``auth`` on its own leaves provider None — interactive shape."""
    args = _make_parser().parse_args(["auth"])
    assert args.provider is None
    assert args.project_flag is None


def test_auth_parses_project_flag() -> None:
    """``auth claude --project p`` populates project_flag."""
    args = _make_parser().parse_args(["auth", "claude", "--project", "p"])
    assert args.provider == "claude"
    assert args.project_flag == "p"


def test_auth_parses_device_auth_flag() -> None:
    """``--device-auth`` flips a store_true; it defaults off."""
    assert _make_parser().parse_args(["auth", "codex"]).device_auth is False
    assert _make_parser().parse_args(["auth", "codex", "--device-auth"]).device_auth is True


def test_auth_accepts_provider_alias() -> None:
    """``auth openai`` is accepted — the LLM-provider alias of the codex entry."""
    args = _make_parser().parse_args(["auth", "openai"])
    assert args.provider == "openai"


def test_auth_accepts_current_endpoint_provider() -> None:
    """Parser registration reads endpoint providers from the current roster."""
    endpoint = SimpleNamespace(name="example", label="Example")
    with patch("terok.lib.api.agents.load_auth_providers", return_value={"example": endpoint}):
        args = _make_parser().parse_args(["auth", "example"])

    assert args.provider == "example"


def test_auth_rejects_unknown_provider() -> None:
    """argparse's choices validation still fires for unknown provider names."""
    with pytest.raises(SystemExit) as exc:
        _make_parser().parse_args(["auth", "not-a-provider"])
    assert exc.value.code == 2


def test_resolve_auth_provider_maps_provider_to_agent() -> None:
    """The LLM provider resolves to the auth entry that authenticates it."""
    from terok.lib.domain.auth import auth_provider_aliases, resolve_auth_provider

    assert auth_provider_aliases() == {
        "anthropic": "claude",
        "openai": "codex",
        "mistral": "vibe",
    }
    assert resolve_auth_provider("openai") == "codex"
    assert resolve_auth_provider("codex") == "codex"  # already an auth entry
    assert resolve_auth_provider("gh") == "gh"  # tool, no provider — unchanged


# ── dispatch wiring ────────────────────────────────────────────────────


def test_dispatch_ignores_other_commands() -> None:
    """Dispatch returns False for unrelated namespaces."""
    assert dispatch(argparse.Namespace(cmd="task")) is False


def test_dispatch_host_wide_skips_project_loading() -> None:
    """``auth <provider>`` delegates without project-specific CLI checks."""
    args = argparse.Namespace(cmd="auth", provider="claude", project_flag=None, device_auth=False)
    with patch("terok.cli.commands.auth.authenticate") as mock_auth:
        assert dispatch(args) is True

    mock_auth.assert_called_once_with("claude", None, device_auth=False)


def test_dispatch_project_flag_defers_image_check() -> None:
    """``auth <p> --project <name>`` delegates image validation to the auth flow."""
    args = argparse.Namespace(cmd="auth", provider="claude", project_flag="p1", device_auth=False)
    with patch("terok.cli.commands.auth.authenticate") as mock_auth:
        assert dispatch(args) is True

    mock_auth.assert_called_once_with("claude", "p1", device_auth=False)


def test_dispatch_no_provider_runs_interactive() -> None:
    """``auth`` with no provider routes into the chained interactive flow."""
    args = argparse.Namespace(cmd="auth", provider=None, project_flag=None, device_auth=False)
    with patch("terok.cli.commands.auth._run_interactive") as mock_inter:
        dispatch(args)
    mock_inter.assert_called_once_with(None, device_auth=False)


def test_dispatch_forwards_device_auth_flag() -> None:
    """``--device-auth`` rides through dispatch to the single-provider runner."""
    args = argparse.Namespace(cmd="auth", provider="codex", project_flag=None, device_auth=True)
    with patch("terok.cli.commands.auth._run_one") as mock_run:
        assert dispatch(args) is True
    mock_run.assert_called_once_with("codex", None, device_auth=True)


# ── interactive helpers ────────────────────────────────────────────────


def test_parse_provider_selection_accepts_mixed_numbers_and_names() -> None:
    """Numeric indices and names co-exist in one selection string."""
    names = ["claude", "codex", "gh"]
    assert _parse_provider_selection("1, gh, 2", names) == ["claude", "gh", "codex"]


def test_parse_provider_selection_resolves_provider_alias() -> None:
    """A provider alias in the pick-list resolves to its auth entry."""
    names = ["claude", "codex", "gh"]
    assert _parse_provider_selection("openai", names) == ["codex"]
    # alias + canonical name of the same entry collapse to one
    assert _parse_provider_selection("openai, codex", names) == ["codex"]


def test_parse_provider_selection_deduplicates() -> None:
    """Repeated picks collapse to a single entry, preserving first-seen order."""
    names = ["claude", "codex"]
    assert _parse_provider_selection("1, claude, 1", names) == ["claude"]


def test_parse_provider_selection_skips_unknown(capsys: pytest.CaptureFixture[str]) -> None:
    """Unknown tokens are reported on stderr and skipped; valid picks still run."""
    names = ["claude"]
    picked = _parse_provider_selection("claude, bogus, 99", names)
    assert picked == ["claude"]
    err = capsys.readouterr().err
    assert "bogus" in err
    assert "99" in err


def test_run_interactive_cancels_on_empty_answer(capsys: pytest.CaptureFixture[str]) -> None:
    """Empty input aborts without launching any auth."""
    with (
        patch("sys.stdin", new=StringIO("\n")),
        patch("terok.cli.commands.auth._run_one") as mock_run,
    ):
        _run_interactive(project_name=None)
    mock_run.assert_not_called()


def test_run_interactive_runs_each_selected_provider() -> None:
    """Selected providers are authenticated in order, sharing the same project scope."""
    with (
        patch("sys.stdin", new=StringIO("claude, codex\n")),
        patch("terok.cli.commands.auth.require_project_exists"),
        patch("terok.cli.commands.auth._run_one") as mock_run,
    ):
        _run_interactive(project_name="myproj")
    assert [call.args for call in mock_run.call_args_list] == [
        ("claude", "myproj"),
        ("codex", "myproj"),
    ]


def test_run_interactive_hides_login_when_disabled(capsys: pytest.CaptureFixture[str]) -> None:
    """Without experimental + allow_oauth, the menu only advertises api-key."""
    with (
        patch("sys.stdin", new=StringIO("\n")),
        patch("terok.lib.core.config.is_login_enabled_for", return_value=False),
        patch("terok.cli.commands.auth._run_one"),
    ):
        _run_interactive(project_name=None)
    out = capsys.readouterr().out
    assert "[login" not in out
    assert "api-key" in out


def test_run_interactive_shows_login_when_enabled(capsys: pytest.CaptureFixture[str]) -> None:
    """With the gate open, the login is surfaced alongside any API-key support."""
    with (
        patch("sys.stdin", new=StringIO("\n")),
        patch("terok.lib.core.config.is_login_enabled_for", return_value=True),
        patch("terok.cli.commands.auth._run_one"),
    ):
        _run_interactive(project_name=None)
    out = capsys.readouterr().out
    assert "[login" in out


def test_run_interactive_marks_authenticated_entries(
    mock_authed_entries: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """Entries with a stored credential get the ✓ badge; the rest stay bare."""
    mock_authed_entries.return_value = frozenset({"claude"})
    with (
        patch("sys.stdin", new=StringIO("\n")),
        patch("terok.cli.commands.auth._run_one"),
    ):
        _run_interactive(project_name=None)
    lines = capsys.readouterr().out.splitlines()
    claude_line = next(line for line in lines if " claude " in line)
    codex_line = next(line for line in lines if " codex " in line)
    assert "✓ authenticated" in claude_line
    assert "✓" not in codex_line


def test_run_interactive_notes_unreadable_vault(
    mock_authed_entries: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """When the vault can't be read, no badge is shown and stderr says why."""
    mock_authed_entries.return_value = None
    with (
        patch("sys.stdin", new=StringIO("\n")),
        patch("terok.cli.commands.auth._run_one"),
    ):
        _run_interactive(project_name=None)
    captured = capsys.readouterr()
    assert "✓" not in captured.out
    assert "vault locked" in captured.err


def test_run_interactive_scopes_auth_state_to_project(
    mock_authed_entries: MagicMock,
) -> None:
    """The badge query follows the menu's project scope."""
    with (
        patch("sys.stdin", new=StringIO("\n")),
        patch("terok.cli.commands.auth.require_project_exists"),
        patch("terok.cli.commands.auth._run_one"),
    ):
        _run_interactive(project_name="myproj")
    mock_authed_entries.assert_called_once_with("myproj")


# ── single-provider runner ─────────────────────────────────────────────


def test_run_one_skips_install_check_when_host_wide() -> None:
    """Host-wide ``_run_one`` goes straight to ``authenticate``."""
    with patch("terok.cli.commands.auth.authenticate") as mock_auth:
        _run_one("claude", project_name=None)
    mock_auth.assert_called_once_with("claude", None, device_auth=False)


def test_run_one_defers_project_image_check() -> None:
    """Project-scoped ``_run_one`` leaves lazy image validation to ``authenticate``."""
    with patch("terok.cli.commands.auth.authenticate") as mock_auth:
        _run_one("openai", project_name="p1")
    mock_auth.assert_called_once_with("openai", "p1", device_auth=False)


def test_run_one_forwards_device_auth() -> None:
    """``--device-auth`` rides through ``_run_one`` to ``authenticate``."""
    with patch("terok.cli.commands.auth.authenticate") as mock_auth:
        _run_one("codex", project_name=None, device_auth=True)
    mock_auth.assert_called_once_with("codex", None, device_auth=True)


def test_run_one_notes_existing_credential(
    mock_authed_entries: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """Re-authing an entry with a stored credential warns that it will be replaced."""
    mock_authed_entries.return_value = frozenset({"codex"})
    with patch("terok.cli.commands.auth.authenticate"):
        # The alias resolves before the check, so ``openai`` matches the codex entry.
        _run_one("openai", project_name=None)
    err = capsys.readouterr().err
    assert "codex already has a stored credential" in err
    assert "replaces it" in err


def test_run_one_stays_quiet_without_stored_credential(
    mock_authed_entries: MagicMock, capsys: pytest.CaptureFixture[str]
) -> None:
    """No stored credential — and an unreadable vault — produce no replace note."""
    for auth_state in (frozenset(), None):
        mock_authed_entries.return_value = auth_state
        with patch("terok.cli.commands.auth.authenticate"):
            _run_one("codex", project_name=None)
        assert "stored credential" not in capsys.readouterr().err


def test_run_one_warns_on_stale_image(capsys: pytest.CaptureFixture[str]) -> None:
    """A login-capable provider reports a stale project image."""
    with (
        patch("terok.lib.api.agents.available_auth_modes", return_value=["login"]),
        patch(
            "terok.cli.commands.auth.auth_image_staleness_warning",
            return_value="Warning: stale image",
        ),
        patch("terok.cli.commands.auth.authenticate"),
    ):
        _run_one("codex", project_name="p1")
    assert "Warning: stale image" in capsys.readouterr().err


def test_run_one_skips_image_warning_for_api_key_endpoint() -> None:
    """An API-key-only endpoint does not probe project image staleness."""
    with (
        patch("terok.lib.api.agents.available_auth_modes", return_value=["api_key"]),
        patch("terok.cli.commands.auth.auth_image_staleness_warning") as mock_warning,
        patch("terok.cli.commands.auth.authenticate"),
    ):
        _run_one("example", project_name="p1")

    mock_warning.assert_not_called()


# ── authenticated_entries (vault-backed auth-state query) ───────────────


def test_authenticated_entries_maps_stored_providers_to_entries() -> None:
    """Stored credential-provider keys map back to the auth entries that write them."""
    from terok.lib.domain import auth as domain_auth

    with domain_auth.vault_db() as db:
        for provider in ("anthropic", "github"):
            db.store_credential("default", provider, {"type": "api_key", "key": "test"})
    assert domain_auth.authenticated_entries(None) == {"claude", "gh"}


def test_authenticated_entries_uses_project_credential_set() -> None:
    """A project-scoped project queries its private vault set, not the host bucket."""
    from terok.lib.domain import auth as domain_auth

    with domain_auth.vault_db() as db:
        db.store_credential("default", "anthropic", {"type": "api_key", "key": "test"})
        db.store_credential("myproj", "github", {"type": "api_key", "key": "test"})
    with patch.object(domain_auth, "resolve_credential_routing", return_value=(None, "myproj")):
        assert domain_auth.authenticated_entries("myproj") == {"gh"}


def test_authenticated_entries_unreadable_vault_returns_none() -> None:
    """A sealed or unprovisioned vault yields ``None`` (unknown), not an error."""
    from terok.lib.domain import auth as domain_auth
    from terok.lib.integrations.sandbox import NoPassphraseError

    with patch.object(domain_auth, "vault_db", side_effect=NoPassphraseError("sealed")):
        assert domain_auth.authenticated_entries(None) is None


# ── available_auth_modes (shared CLI/TUI source of truth) ───────────────


def test_available_auth_modes_lists_device_code_for_codex() -> None:
    """Codex (login + device + api_key) surfaces all three, device after login."""
    from terok.lib.domain.auth import available_auth_modes

    with patch("terok.lib.core.config.is_login_enabled_for", return_value=True):
        assert available_auth_modes("codex") == ["login", "device_auth", "api_key"]
    # alias resolves to the same entry
    with patch("terok.lib.core.config.is_login_enabled_for", return_value=True):
        assert available_auth_modes("openai") == ["login", "device_auth", "api_key"]


def test_available_auth_modes_drops_login_when_gated() -> None:
    """A closed login gate removes the login *and* its device-code variant."""
    from terok.lib.domain.auth import available_auth_modes

    with patch("terok.lib.core.config.is_login_enabled_for", return_value=False):
        assert available_auth_modes("codex") == ["api_key"]


def test_available_auth_modes_unknown_provider_is_empty() -> None:
    """An unknown provider offers nothing."""
    from terok.lib.domain.auth import available_auth_modes

    assert available_auth_modes("not-a-provider") == []
