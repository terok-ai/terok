# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""From a hub's approvals to rows on the clearance screen, and from a key press back to the hub.

Everything between the two ends is real: the subscriber, its presenter, the
callback notifier, and the mounted screen.  Only the connection to the hub is
a stand-in.
"""

import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

import pytest
from terok_clearance import (
    ApprovalRefused,
    ClearanceEvent,
    DecisionOutcome,
    EventSubscriber,
    ShieldApproval,
)
from textual.widgets import ListView

from terok.tui.clearance_screen import ClearanceApp
from tests.testnet import EGRESS_DOMAIN, HTTPS_PORT, TEST_IP

_APPROVAL = ShieldApproval(
    ClearanceEvent(
        type="connection_blocked",
        container="aabbccddeeff",
        request_id="aabbccddeeff:1",
        dest=TEST_IP,
        domain=EGRESS_DOMAIN,
        port=HTTPS_PORT,
        proto=socket.IPPROTO_TCP,
    ),
    revision="first",
)


class _Hub:
    """The connection to one hub: the test says what the hub lists and how it answers."""

    def __init__(self) -> None:
        self.decide = mock.AsyncMock()
        self.stop = mock.AsyncMock()
        self.lists: Callable[[list[ShieldApproval] | None], Awaitable[None]]

    async def start(self, _on_event: object, *, on_approvals: Callable[..., Awaitable]) -> None:
        """Remember where the approvals go."""
        self.lists = on_approvals


@asynccontextmanager
async def _screen() -> AsyncIterator[SimpleNamespace]:
    """Mount the screen, subscribe it to one hub, and offer what an operator sees and does."""
    hub, discovery = _Hub(), mock.Mock(start=mock.AsyncMock(), stop=mock.AsyncMock())
    with mock.patch("terok.lib.api.clearance.MultiSocketSubscriber", return_value=discovery):
        async with ClearanceApp().run_test() as pilot:
            pending = pilot.app.screen.query_one("#pending-list", ListView)
            subscriber = EventSubscriber(pilot.app.screen._notifier, hub)
            await subscriber.start()

            async def lists(*approvals: ShieldApproval) -> None:
                await hub.lists([*approvals])
                await pilot.pause()

            yield SimpleNamespace(
                hub=hub,
                lists=lists,
                pilot=pilot,
                press=pilot.press,
                title=lambda: pending.border_title,
                rows=lambda: [str(row.query_one("Static").render()) for row in pending.children],
            )
            await subscriber.stop()
            await pilot.pause()
            assert not pending.children


@pytest.mark.asyncio
async def test_an_unanswered_verdict_stays_on_the_list_and_is_sent_once() -> None:
    """Neither a second key press nor a new list of the hub sends the verdict again."""
    async with _screen() as see:
        see.hub.decide.return_value = DecisionOutcome(False, "the reply was lost")
        await see.lists(_APPROVAL)
        assert see.title() == "Pending (1)"

        await see.press("a", "a", "x")
        await see.pilot.pause()
        see.hub.decide.assert_awaited_once_with(_APPROVAL, "allow")
        (row,) = see.rows()
        assert row.startswith(f"Allow not confirmed: {EGRESS_DOMAIN}")
        assert "the reply was lost" in row
        assert see.title() == "Pending (0), not confirmed (1)"

        await see.lists()
        await see.press("a", "x")
        see.hub.decide.assert_awaited_once()
        assert see.title() == "Pending (0), not confirmed (1)"

        await see.lists(replace(_APPROVAL, state="applied", action="allow"))
        assert (see.title(), see.rows()) == ("Pending (0)", [])


@pytest.mark.asyncio
async def test_a_refused_verdict_puts_the_question_back() -> None:
    """The reason is on the row, and the operator can answer again."""
    async with _screen() as see:
        see.hub.decide.side_effect = [ApprovalRefused("it is private"), DecisionOutcome(True)]
        await see.lists(_APPROVAL)
        await see.press("a")
        await see.pilot.pause()
        (row,) = see.rows()
        assert row.startswith(f"Blocked: {EGRESS_DOMAIN}")
        assert "it is private" in row
        assert see.title() == "Pending (1)"

        await see.press("x")
        await see.pilot.pause()
        assert see.hub.decide.await_args_list == [
            mock.call(_APPROVAL, "allow"),
            mock.call(_APPROVAL, "deny"),
        ]
        assert (see.title(), see.rows()) == ("Pending (0)", [])


@pytest.mark.asyncio
async def test_without_its_hub_a_request_takes_no_verdict() -> None:
    """The row stays, says why nothing can be decided, and answers no key."""
    async with _screen() as see:
        await see.lists(_APPROVAL)
        await see.hub.lists(None)
        await see.pilot.pause()
        await see.press("a", "x")
        see.hub.decide.assert_not_awaited()
        assert "No connection to the clearance hub" in see.rows()[0]
        assert [note.message for note in see.pilot.app._notifications] == [
            "This request takes no verdict now."
        ] * 2


@pytest.mark.asyncio
async def test_a_key_says_that_there_is_nothing_to_answer_when_no_connection_came_up() -> None:
    """A key that does nothing at all looks broken."""
    discovery = mock.Mock(start=mock.AsyncMock(side_effect=OSError), stop=mock.AsyncMock())
    with mock.patch("terok.lib.api.clearance.MultiSocketSubscriber", return_value=discovery):
        async with ClearanceApp().run_test() as pilot:
            await pilot.press("a")
            assert [note.message for note in pilot.app._notifications] == [
                "No pending request selected."
            ]
