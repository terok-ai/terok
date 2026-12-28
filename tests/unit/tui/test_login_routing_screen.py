# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Operate the login matrix with a keyboard, without a real vault or containers."""

from pathlib import Path
from unittest.mock import patch

import pytest
from textual.app import App
from textual.widgets import DataTable, Input, Static

from terok.lib.api.agents import LoginRow
from terok.tui import login_routing_screen as routing
from terok.tui.login_routing_screen import LoginRoutingScreen
from terok.tui.screens import ConfirmDestructiveScreen, OpenCodeConfigScreen


@pytest.fixture
def rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[LoginRow]:
    """Two projects share a vault login but only one shares the host's exposed login."""
    exposed = frozenset({"claude"})
    keys = frozenset({"codex"})
    entries = [
        LoginRow(None, "shared", tmp_path, keys, exposed, exposed),
        LoginRow("alpha", "shared", tmp_path, keys, exposed, exposed),
        LoginRow("beta", "shared-login", tmp_path / "beta", keys, exposed, frozenset()),
        LoginRow("gamma", "project", tmp_path / "gamma", None, exposed, exposed),
    ]
    monkeypatch.setattr(routing, "login_matrix", lambda: entries)
    monkeypatch.setattr(routing, "load_auth_providers", lambda: {"claude": None, "codex": None})
    return entries


@pytest.mark.parametrize("size", [(104, 28), (48, 16)])
async def test_matrix_navigation_and_login(rows: list[LoginRow], size: tuple[int, int]) -> None:
    """Horizontal scrolling preserves the selected project and the login destination."""
    app = App()
    results = []
    async with app.run_test(size=size) as pilot:
        screen = LoginRoutingScreen("beta")
        await app.push_screen(screen, results.append)
        await pilot.pause()
        table = screen.query_one(DataTable)
        assert table.row_count == len(rows)
        assert table.cursor_row == 2
        assert table.get_row_at(2)[3].plain == "– Private file"
        assert table.get_row_at(3)[4].plain == "? Private vault"
        await pilot.press("right", "right", "right")
        detail = screen.query_one("#login-detail", Static)
        assert "Only this project" in str(detail.content)
        await pilot.press("right")
        assert "alpha, beta" in str(detail.content)
        await pilot.press("enter")
        assert results == [("codex", "beta")]


async def test_change_scope_requires_confirmation(rows: list[LoginRow]) -> None:
    """An accidental Enter does not change policy; a deliberate Apply reloads the grid."""
    app = App()
    with patch.object(routing, "set_project_credential_scope") as write:
        async with app.run_test() as pilot:
            screen = LoginRoutingScreen("alpha")
            await app.push_screen(screen)
            await pilot.pause()
            await pilot.press("s", "down", "enter")
            assert isinstance(app.screen, ConfirmDestructiveScreen)
            await pilot.press("enter")
            write.assert_not_called()
            await pilot.press("enter", "down", "enter", "tab", "enter")
            write.assert_called_once_with("alpha", "project", expected="shared")
            assert app.screen is screen
            await pilot.press("escape")
            assert app.screen is not screen


async def test_import_uses_selected_project(rows: list[LoginRow]) -> None:
    """The import target is the matrix row, not the previously selected sidebar project."""
    app = App()
    results = []
    async with app.run_test() as pilot:
        await app.push_screen(LoginRoutingScreen(), results.append)
        await pilot.pause()
        await pilot.press("down", "down", "i")
        assert results == [("import_opencode_config", "beta")]


async def test_project_import_confirms_host_write(tmp_path: Path) -> None:
    """A project import shows the shared target and Enter cancels the write."""
    source = tmp_path / "source.json"
    source.write_text("{}")
    dest = tmp_path / "shared" / "opencode.json"
    app = App()
    with patch("terok.lib.api.agents.opencode_import_target", return_value=(dest, str(dest))):
        async with app.run_test() as pilot:
            screen = OpenCodeConfigScreen("beta")
            await app.push_screen(screen)
            screen.query_one(Input).value = str(source)
            await pilot.press("enter")
            assert isinstance(app.screen, ConfirmDestructiveScreen)
            await pilot.press("enter")
            assert not dest.exists()
            await pilot.press("enter", "tab", "enter")
            assert dest.read_text() == "{}"
