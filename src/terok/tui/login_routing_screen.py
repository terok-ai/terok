# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Manage the folders and logins each project's next task will use."""

from __future__ import annotations

import asyncio

from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Static

from terok.lib.api.agents import LoginRow, load_auth_providers, login_matrix
from terok.lib.api.project import QUESTIONS, set_project_credential_scope

from .screens import ChoiceScreen, ConfirmDestructiveScreen

_FIXED = ("Project", "Folders", "Vault")
_STATE = {True: ("✓", "green"), False: ("–", "yellow"), None: ("?", "dim")}


class LoginRoutingScreen(Screen[tuple[str, str | None] | None]):
    """Inspect provider sources by project; change sharing as a single project policy.

    A provider cell opens its login flow, not an independent routing switch.
    Exposed logins follow the folder column even when the vault is shared.
    """

    BINDINGS = [
        Binding("s", "scope", "Sharing"),
        Binding("i", "import_config", "Import OpenCode"),
        Binding("r", "reload", "Refresh"),
        Binding("escape", "dismiss", "Back"),
    ]
    DEFAULT_CSS = """
    LoginRoutingScreen #login-title { background: $primary; color: $text; text-style: bold; }
    LoginRoutingScreen Static { height: auto; padding: 0 1; }
    LoginRoutingScreen DataTable { height: 1fr; }
    LoginRoutingScreen #login-detail { background: $surface; max-height: 7; overflow-y: auto; }
    """

    def __init__(self, project_name: str | None = None) -> None:
        """Start on the requested project, or the host row."""
        super().__init__()
        self._selected = project_name
        self._rows: list[LoginRow] = []
        self._entries: list[str] = []

    def compose(self) -> ComposeResult:
        """Keep the project column visible as the provider list scrolls horizontally."""
        yield Static("Agent folders and logins  ·  New tasks", id="login-title")
        yield Static("✓ present   – missing   ? vault unavailable   ·   Enter: edit or log in")
        yield DataTable(fixed_columns=1, zebra_stripes=True)
        yield Static("Reading logins…", id="login-detail", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        """Fetch vault state away from Textual's event loop."""
        self.query_one(DataTable).focus()
        self.action_reload()

    @work(exclusive=True)
    async def action_reload(self) -> None:
        """Reload after a change, keeping the cursor on the same project."""
        table = self.query_one(DataTable)
        column = table.cursor_column
        try:
            rows = await asyncio.to_thread(login_matrix)
            entries = list(await asyncio.to_thread(load_auth_providers))
        except (OSError, RuntimeError, ValueError, SystemExit) as exc:
            self.notify(str(exc), severity="error", markup=False)
            return
        self._rows, self._entries = rows, entries
        table.clear(columns=True)
        table.add_column(_FIXED[0], width=16)
        table.add_columns(*_FIXED[1:], *entries)
        selected = 0
        for index, row in enumerate(rows):
            if row.project == self._selected:
                selected = index
            table.add_row(
                Text(row.project or "Host", overflow="ellipsis", no_wrap=True),
                "Host" if row.scope == "shared" else "Private",
                "Private" if row.scope == "project" else "Host",
                *(self._cell(row, entry) for entry in entries),
            )
        table.move_cursor(row=selected, column=column, animate=False)
        self._describe()

    @staticmethod
    def _cell(row: LoginRow, entry: str) -> Text:
        """Label the source independently of whether a login was found."""
        glyph, style = _STATE[row.present(entry)]
        owner = "Host" if row.shared(entry) else "Private"
        kind = "file" if row.uses_file(entry) else "vault"
        return Text(f"{glyph} {owner} {kind}", style=style)

    def on_data_table_cell_highlighted(self) -> None:
        """Explain the actual target and who else would use the selected login."""
        self._describe()

    def _describe(self) -> None:
        """Name shared users without displaying tokens or account identifiers."""
        if not self._rows:
            return
        table = self.query_one(DataTable)
        row = self._rows[table.cursor_row]
        self._selected = row.project
        detail = f"{row.project or 'Host'} · {row.scope} · {row.folders}"
        index = table.cursor_column - len(_FIXED)
        if index >= 0:
            entry = self._entries[index]
            users = [
                r.project
                for r in self._rows
                if r.project and r.shared(entry) and r.uses_file(entry) == row.uses_file(entry)
            ]
            audience = ", ".join(["Host", *users])
            detail += f"\n{entry} · {self._cell(row, entry).plain} · "
            detail += f"Used by: {audience}" if row.shared(entry) else "Only this project"
        elif row.project:
            detail += "\nEnter: change sharing. Exposed logins follow the folders."
        else:
            detail += "\nHost-wide defaults. Choose a project row to change sharing."
        self.query_one("#login-detail", Static).update(detail)

    def on_data_table_cell_selected(self, event: DataTable.CellSelected) -> None:
        """Enter changes a project's policy or opens auth for the selected provider."""
        index = event.coordinate.column - len(_FIXED)
        if index < 0:
            self.action_scope()
        else:
            self.dismiss((self._entries[index], self._rows[event.coordinate.row].project))

    def action_import_config(self) -> None:
        """Import OpenCode settings into the selected row's folders."""
        if self._rows:
            row = self._rows[self.query_one(DataTable).cursor_row]
            self.dismiss(("import_opencode_config", row.project))

    @work
    async def action_scope(self) -> None:
        """Preview both destinations before writing just credentials.scope."""
        if not self._rows:
            return
        row = self._rows[self.query_one(DataTable).cursor_row]
        project = row.project
        if not project:
            self.notify("Choose a project row to change sharing.")
            return
        choices = next(q for q in QUESTIONS if q.key == "credentials_scope").resolve_choices()
        labels = {c.slug: c.label for c in choices}
        scope = await self.app.push_screen_wait(
            ChoiceScreen(f"Sharing for {project}", list(labels.items()))
        )
        if not scope or scope == row.scope:
            return
        message = (
            f"{project}\nFrom: {labels[row.scope]}\nTo: {labels[scope]}\n\n"
            "Exposed OAuth logins follow the folders. No files or logins will be "
            "copied or deleted. Private stores may be empty. Recreate existing "
            "containers to switch mounts; start new headless tasks."
        )
        if not await self.app.push_screen_wait(
            ConfirmDestructiveScreen(message, "Change sharing?", "Apply")
        ):
            return
        try:
            set_project_credential_scope(project, scope, expected=row.scope)
        except (OSError, ValueError, SystemExit) as exc:
            self.notify(str(exc), severity="error", markup=False)
        self.action_reload()
