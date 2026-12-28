# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""A patchbay-style grid for wiring keys to scopes.

Rows are keys, columns are scopes, and every intersection is a
connection the operator can toggle — the same mental model as a MIDI
routing matrix or a studio patchbay.  A moving crosshair (the cursor's
whole row and column light up) keeps "which key, which scope" legible
even when the grid is sparse.

The widget is a pure view: it renders the routing it is handed and emits
an intent when the operator toggles a cell or asks to mint a key — it
never touches a vault or a backend itself.  That keeps it reusable by any
Textual app willing to supply
[`MatrixKey`][terok.tui.widgets.routing_matrix.MatrixKey] rows and persist
the [`CellToggled`][terok.tui.widgets.routing_matrix.RoutingMatrix.CellToggled]
intents it posts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rich.cells import cell_len, set_cell_size
from rich.text import Text
from textual.binding import Binding
from textual.containers import ScrollableContainer
from textual.geometry import Region
from textual.message import Message
from textual.widgets import Static

_LINKED_GLYPH = "●"
_DEFAULT_GLYPH = "*"
_EMPTY_GLYPH = "·"
_LINK_STATES = {
    _LINKED_GLYPH: "linked",
    _DEFAULT_GLYPH: "default — offered first",
    _EMPTY_GLYPH: "not linked",
}
_CELL_WIDTH = 3
"""Width each connection cell is padded to."""

_MIN_LABEL_WIDTH = 20
"""Keep this many cells for key names before scrolling horizontally."""

_CROSSHAIR_STYLE = "on grey30"
_CURSOR_STYLE = "reverse bold"
_HEADER_STYLE = "bold"
_DIM_STYLE = "dim"


@dataclass(frozen=True)
class MatrixKey:
    """One key on the row axis: a stable id and the label to show for it."""

    key_id: int
    label: str


class RoutingMatrix(ScrollableContainer):
    """An interactive keys×scopes grid that emits wiring intents."""

    DEFAULT_CSS = """
    RoutingMatrix:focus {
        background: $surface;
    }
    RoutingMatrix .matrix-grid, RoutingMatrix .matrix-status {
        text-wrap: nowrap;
        text-overflow: ellipsis;
    }
    RoutingMatrix .matrix-status {
        dock: bottom;
        height: 1;
        background: $surface;
    }
    """

    BINDINGS = [
        Binding("up,k", "move(-1, 0)", "Up", show=False),
        Binding("down,j", "move(1, 0)", "Down", show=False),
        Binding("left,h", "move(0, -1)", "Left", show=False),
        Binding("right,l", "move(0, 1)", "Right", show=False),
        Binding("space,enter", "toggle_cell", "Toggle link"),
        Binding("n", "mint", "Mint key for column"),
    ]

    class CellToggled(Message):
        """Posted when the operator toggles the cursor cell.

        ``linked`` is the cell's state *before* the toggle, so a handler
        knows whether it is wiring a new link or cutting an existing one.
        """

        def __init__(self, scope: str, key_id: int, linked: bool) -> None:
            super().__init__()
            self.scope = scope
            self.key_id = key_id
            self.linked = linked

    class MintRequested(Message):
        """Posted when the operator asks to mint a key for the cursor column."""

        def __init__(self, scope: str) -> None:
            super().__init__()
            self.scope = scope

    def __init__(self, **kwargs: Any) -> None:
        """Start empty; the screen feeds routing through ``set_routing``."""
        self._legend = Static()
        self._grid = Static(classes="matrix-grid")
        self._status = Static(classes="matrix-status")
        super().__init__(self._legend, self._grid, self._status, **kwargs)
        self._keys: list[MatrixKey] = []
        self._scopes: list[str] = []
        self._links: set[tuple[str, int]] = set()
        self._defaults: dict[str, int] = {}
        self._row = 0
        self._col = 0
        self._longest_label = 0

    # ── Data feed ──────────────────────────────────────────────────────

    def set_routing(
        self,
        keys: list[MatrixKey],
        scopes: list[str],
        links: set[tuple[str, int]],
        defaults: dict[str, int] | None = None,
    ) -> None:
        """Replace the rendered routing and clamp the cursor into the new grid."""
        self._keys = keys
        self._scopes = scopes
        self._links = links
        self._defaults = defaults or {}
        self._row = _clamp(self._row, len(keys))
        self._col = _clamp(self._col, len(scopes))
        self._longest_label = max((cell_len(key.label) for key in keys), default=0)
        if self.is_mounted:
            self._rebuild()

    def on_mount(self) -> None:
        """Display routing supplied before the widget was mounted."""
        self._rebuild()

    def _rebuild(self) -> None:
        """Let the legend wrap, but keep all scope cells on the same line."""
        self._grid.display = bool(self._scopes)
        self._grid.styles.min_width = _MIN_LABEL_WIDTH + self._scope_width
        self._update_cursor(layout=True)

    @property
    def cursor_key(self) -> MatrixKey | None:
        """The key under the cursor, or ``None`` when there are no rows."""
        return self._keys[self._row] if self._keys else None

    @property
    def cursor_scope(self) -> str | None:
        """The scope under the cursor, or ``None`` when there are no columns."""
        return self._scopes[self._col] if self._scopes else None

    # ── Navigation & intents ───────────────────────────────────────────

    def select(self, scope: str, key_id: int) -> None:
        """Move the cursor to the connection of *scope* and *key_id*."""
        self._row = [key.key_id for key in self._keys].index(key_id)
        self._col = self._scopes.index(scope)
        self._update_cursor()

    def action_move(self, drow: int, dcol: int) -> None:
        """Step the cursor, clamped to the grid edges."""
        self._row = _clamp(self._row + drow, len(self._keys))
        self._col = _clamp(self._col + dcol, len(self._scopes))
        self._update_cursor()

    def action_toggle_cell(self) -> None:
        """Emit a toggle intent for the cursor cell."""
        key, scope = self.cursor_key, self.cursor_scope
        if key is None or scope is None:
            return
        self.post_message(self.CellToggled(scope, key.key_id, (scope, key.key_id) in self._links))

    def action_mint(self) -> None:
        """Emit a mint intent for the cursor column."""
        if (scope := self.cursor_scope) is not None:
            self.post_message(self.MintRequested(scope))

    # ── Rendering ──────────────────────────────────────────────────────

    @property
    def _scope_width(self) -> int:
        """Reserve the full width of every connection column."""
        return len(self._scopes) * _CELL_WIDTH

    @property
    def _label_width(self) -> int:
        """Give names the remaining viewport, up to the longest key label."""
        available = self.scrollable_size.width - self._scope_width
        return max(_MIN_LABEL_WIDTH, min(self._longest_label, available))

    def on_resize(self) -> None:
        """Refit the labels when the viewport or its scrollbar gutters change."""
        # Textual's auto overflow can miss the last cells occupied by the other scrollbar.
        self.show_horizontal_scrollbar = self.max_scroll_x > 0
        self.show_vertical_scrollbar = self.max_scroll_y > 0
        self._update_cursor()

    def _update_cursor(self, *, layout: bool = False) -> None:
        """Repaint the crosshair and pinned selection, then reveal the selected cell."""
        self._legend.update(self._render_legend(), layout=layout)
        self._grid.update(self._render_grid(), layout=layout)
        self._status.update(self._render_status(self.scrollable_size.width), layout=False)
        self.call_after_refresh(self._reveal_cursor)

    def _reveal_cursor(self) -> None:
        """Follow the cursor below the wrapped legend and above the docked status."""
        if not self._scopes:
            return
        right = self._label_width + (self._col + 1) * _CELL_WIDTH
        bottom = self._grid.virtual_region.y + 1 + (self._row + 1 if self._keys else 0)
        viewport = self.scrollable_content_region.shrink(self._grid.dock_gutter)
        # Restore the labels and legend as soon as they fit alongside the cursor.
        left = 0 if right <= viewport.width else right - _CELL_WIDTH
        top = 0 if bottom <= viewport.height else bottom - 1
        target = Region.from_corners(left, top, right, bottom)
        self.scroll_to_region(target, spacing=self._grid.dock_gutter, animate=False, immediate=True)

    def _render_grid(self) -> Text:
        """Align every key row with the numbered header."""
        out = self._render_header()
        if self._keys:
            for index, key in enumerate(self._keys):
                out.append("\n")
                out.append_text(self._render_row(index, key))
        else:
            out.append("\nno keys yet — press n to mint one", style=_DIM_STYLE)
        return out

    def _render_header(self) -> Text:
        """The numbered column header, with the cursor column highlighted."""
        line = Text(" " * self._label_width)
        for index in range(len(self._scopes)):
            style = _CROSSHAIR_STYLE if index == self._col else _HEADER_STYLE
            line.append(str(index + 1).center(_CELL_WIDTH), style=style)
        return line

    def _render_row(self, row: int, key: MatrixKey) -> Text:
        """One key's label followed by a connection cell per scope."""
        on_row = row == self._row
        label_style = _HEADER_STYLE if on_row else ""
        line = Text(key.label, style=label_style)
        line.truncate(self._label_width, overflow="ellipsis", pad=True)
        for col, scope in enumerate(self._scopes):
            glyph = self._cell_glyph(scope, key.key_id)
            line.append(glyph.center(_CELL_WIDTH), style=self._cell_style(row, col))
        return line

    def _cell_glyph(self, scope: str, key_id: int) -> str:
        """Show the same link state in the grid and the pinned selection."""
        if self._defaults.get(scope) == key_id:
            return _DEFAULT_GLYPH
        return _LINKED_GLYPH if (scope, key_id) in self._links else _EMPTY_GLYPH

    def _cell_style(self, row: int, col: int) -> str:
        """Style a body cell: cursor wins, then the crosshair row/column."""
        if row == self._row and col == self._col:
            return _CURSOR_STYLE
        if row == self._row or col == self._col:
            return _CROSSHAIR_STYLE
        return ""

    def _render_legend(self) -> Text:
        """Name each numbered column, with the cursor column highlighted as in the header."""
        if not self._scopes:
            return Text("No projects to route keys to.", style=_DIM_STYLE)
        legend = Text()
        for index, scope in enumerate(self._scopes):
            style = _CROSSHAIR_STYLE if index == self._col else _DIM_STYLE
            legend.append(f"{index + 1}={scope}", style=style).append("  ")
        legend.append(f"  {_DEFAULT_GLYPH} default · {_LINKED_GLYPH} linked", style=_DIM_STYLE)
        return legend

    def _render_status(self, width: int) -> Text:
        """Echo what the cursor is pointing at and whether it is wired."""
        key, scope = self.cursor_key, self.cursor_scope
        if key is None or scope is None:
            return Text("", style=_DIM_STYLE)
        glyph = self._cell_glyph(scope, key.key_id)
        separator, suffix = "  ↔  ", f"   [{_LINK_STATES[glyph]}]"
        names_width = cell_len(key.label) + cell_len(scope)
        if width - cell_len(separator + suffix) < min(names_width, width // 2):
            separator, suffix = " ↔ ", f" [{glyph}]"
        available = max(2, width - cell_len(separator + suffix))
        scope = _truncate(scope, available - min(cell_len(key.label), available // 2))
        label = _truncate(key.label, available - cell_len(scope))
        return Text(f"{label}{separator}{scope}{suffix}", style=_DIM_STYLE)


def _clamp(value: int, length: int) -> int:
    """Keep *value* a valid index into a *length*-long axis (0 when empty)."""
    if length == 0:
        return 0
    return max(0, min(value, length - 1))


def _truncate(text: str, width: int) -> str:
    """Shorten *text* to *width*, marking the cut with an ellipsis."""
    return text if cell_len(text) <= width else set_cell_size(text, width - 1) + "…"
