# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for the RoutingMatrix widget's cursor, intents, and rendering."""

from __future__ import annotations

from unittest import mock

import pytest
from rich.cells import cell_len
from rich.style import Style
from textual.app import App

from terok.tui.widgets.routing_matrix import (
    _CROSSHAIR_STYLE,
    MatrixKey,
    RoutingMatrix,
    _clamp,
    _truncate,
)


@pytest.fixture()
def matrix():
    """A matrix pre-loaded with two keys, three scopes, and one link."""
    m = RoutingMatrix()
    m._update_cursor = mock.Mock()
    m.post_message = mock.Mock()

    m.set_routing(
        [MatrixKey(1, "tk-main:foo"), MatrixKey(2, "tk-main:bar")],
        ["foo", "bar", "quux"],
        {("bar", 2)},
    )
    return m


class TestHelpers:
    """The pure padding/clamping helpers underpinning alignment."""

    @pytest.mark.parametrize(
        ("value", "length", "expected"),
        [(-1, 3, 0), (5, 3, 2), (1, 3, 1), (0, 0, 0)],
    )
    def test_clamp(self, value, length, expected):
        """Clamp keeps an index inside the axis, collapsing to 0 when empty."""
        assert _clamp(value, length) == expected

    def test_truncate_marks_the_cut(self):
        """Over-long labels end in an ellipsis at the exact width."""
        assert _truncate("abcdefgh", 4) == "abc…"

    def test_truncate_leaves_short_text(self):
        """Short-enough labels pass through untouched."""
        assert _truncate("ab", 4) == "ab"


class TestCursor:
    """Cursor movement stays within the grid and repaints."""

    def test_move_right(self, matrix):
        """Stepping right advances the column."""
        matrix.action_move(0, 1)
        assert (matrix._row, matrix._col) == (0, 1)

    def test_move_clamps_at_edges(self, matrix):
        """Moving past the last row clamps instead of overflowing."""
        matrix.action_move(99, 99)
        assert (matrix._row, matrix._col) == (1, 2)

    def test_move_refreshes(self, matrix):
        """Every move triggers a repaint."""
        matrix.action_move(1, 0)
        matrix._update_cursor.assert_called_once()


class TestIntents:
    """Toggling and minting post intents rather than mutating state."""

    def test_toggle_reports_current_state(self, matrix):
        """Toggling an unlinked cell reports linked=False for that (scope, key)."""
        matrix._row, matrix._col = 0, 0  # (foo, key 1) — not linked
        matrix.action_toggle_cell()
        msg = matrix.post_message.call_args[0][0]
        assert (msg.scope, msg.key_id, msg.linked) == ("foo", 1, False)

    def test_toggle_reads_existing_link(self, matrix):
        """Toggling a wired cell reports linked=True."""
        matrix._row, matrix._col = 1, 1  # (bar, key 2) — linked
        matrix.action_toggle_cell()
        msg = matrix.post_message.call_args[0][0]
        assert (msg.scope, msg.key_id, msg.linked) == ("bar", 2, True)

    def test_mint_targets_cursor_column(self, matrix):
        """Minting names the scope under the cursor column."""
        matrix._col = 2
        matrix.action_mint()
        msg = matrix.post_message.call_args[0][0]
        assert msg.scope == "quux"

    def test_toggle_noop_without_keys(self, matrix):
        """With no rows there is nothing to toggle."""
        matrix.set_routing([], ["foo"], set())
        matrix.post_message.reset_mock()
        matrix.action_toggle_cell()
        matrix.post_message.assert_not_called()


class TestRender:
    """The rendered grid shows the right glyphs and labels."""

    def test_wide_key_labels_align_with_the_header(self, matrix):
        """A double-width character takes two of the available terminal cells."""
        label = "界" * 11
        matrix.set_routing([MatrixKey(1, label)], ["foo"], set())
        header, row = matrix._render_grid().plain.splitlines()
        assert cell_len(row.split("·")[0]) == header.index("1")
        assert "…" in row

    def test_shows_linked_and_empty_glyphs(self, matrix):
        """A wired cell renders ●; the rest render ·."""
        plain = matrix._render_grid().plain
        assert "●" in plain
        assert "·" in plain

    def test_lists_key_labels_and_legend(self, matrix):
        """Key labels and the numbered scope legend both appear."""
        assert "tk-main:foo" in matrix._render_grid().plain
        assert "1=foo" in matrix._render_legend().plain

    @pytest.mark.asyncio
    async def test_legend_sits_above_the_numeric_header(self):
        """Scope names lead; the numeric header follows them."""
        app = App()
        matrix = RoutingMatrix()
        matrix.set_routing([], ["foo"], set())
        async with app.run_test() as pilot:
            await app.mount(matrix)
            await pilot.pause()
            assert "1=foo" in matrix._legend.render_line(0).text
            assert matrix._legend.region.bottom == matrix._grid.region.y
            assert matrix._grid.render_line(0).text.strip() == "1"

    @pytest.mark.asyncio
    async def test_legend_highlights_the_cursor_column(self):
        """The name of the cursor column wears the background of its number."""
        app = App()
        matrix = RoutingMatrix()
        matrix.set_routing([MatrixKey(1, "key")], ["foo", "bar"], set())

        def highlighted(widget) -> str:
            """The text of the first line that has the background of the crosshair."""
            background = Style.parse(_CROSSHAIR_STYLE).bgcolor.get_truecolor()
            return "".join(
                segment.text
                for segment in widget.render_line(0)
                if segment.style.bgcolor.get_truecolor() == background
            ).strip()

        async with app.run_test() as pilot:
            await app.mount(matrix)
            for name in ("1=foo", "2=bar"):
                await pilot.pause()
                assert highlighted(matrix._legend) == name
                assert highlighted(matrix._grid) == name[0]
                matrix.action_move(0, 1)

    def test_status_line_echoes_cursor(self, matrix):
        """The status line names the cursor cell and its link state."""
        matrix._row, matrix._col = 1, 1
        assert matrix._render_status(80).plain == "tk-main:bar  ↔  bar   [linked]"

    def test_long_names_share_the_status_line(self, matrix):
        """Neither name pushes the other or the link state out of view."""
        matrix.set_routing([MatrixKey(1, "key" * 20)], ["scope" * 20], set())
        status = matrix._render_status(40)
        assert status.cell_len == 40
        assert "…  ↔  scope" in status.plain
        assert status.plain.endswith("[not linked]")

    def test_default_link_has_distinct_marker_and_status(self, matrix):
        """Default routing is shown independently of the key's label."""
        matrix.set_routing(matrix._keys, matrix._scopes, matrix._links, {"bar": 2})
        matrix._row, matrix._col = 1, 1
        assert "*" in matrix._render_row(1, matrix._keys[1]).plain
        assert "default — offered first" in matrix._render_status(80).plain
        assert "* default" in matrix._render_legend().plain

    def test_empty_projects_message(self, matrix):
        """With no columns the widget says so instead of rendering a grid."""
        matrix.set_routing([], [], set())
        assert "No projects" in matrix._render_legend().plain
