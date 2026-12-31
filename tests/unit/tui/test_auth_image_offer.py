# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Exercise the image build offer of a host-wide login in a live app.

A host-wide vendor login runs in an agent image.  On a host that has none,
the login offers the build, shows its log, and then starts on the new image.
The dialogs here are the real ones, driven by key presses; the build is a
child process that stands in for the image build.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from unittest import mock

import pytest
from textual import work
from textual.app import App
from textual.pilot import Pilot
from textual.widgets import OptionList

from terok.tui.console_log import ConsoleLogEntry, ConsoleLogMixin, ConsoleLogRegistry
from terok.tui.pending_prompt import PendingPrompts
from terok.tui.project_actions import ProjectActionsMixin
from terok.tui.screens import ChoiceScreen
from terok.tui.worker_log_screen import WorkerLogScreen

_IMAGE_TAGS = ("terok-l1-cli:test", "terok-l1-cli:test-claude")
_BUILT_IMAGE = "terok-l1-cli:built"


class _LoginHost(ProjectActionsMixin, ConsoleLogMixin, App[None]):
    """An app that runs the host-wide claude login and records what it starts."""

    def __init__(self, build_exit_code: int = 0) -> None:
        super().__init__()
        self.console_logs = ConsoleLogRegistry()
        self.pending_prompts = PendingPrompts(self)
        self.build_exit_code = build_exit_code
        self.build: tuple[object, ...] | None = None
        self.login_session: object | None = None
        self.finished = False

    def dispatch_console_action(
        self, ref: str, *args: object, title: str, **_options: object
    ) -> ConsoleLogEntry:
        """Record the requested build and run a child that ends as the build would."""
        self.build = (ref, *args)
        return self.dispatch_console_command(
            [sys.executable, "-c", f"raise SystemExit({self.build_exit_code})"], title=title
        )

    async def _launch_login_container(self, session: object) -> None:
        """Record the login session instead of opening a terminal."""
        self.login_session = session

    @work
    async def log_in(self) -> None:
        """Run the host-wide vendor login for claude to its end."""
        await self._auth_via_login("claude", project_name=None)
        self.finished = True


@pytest.fixture
def authenticator() -> mock.Mock:
    """The login preparation; its session stands for a prepared login container."""
    return mock.Mock()


@pytest.fixture
def host_without_image(authenticator: mock.Mock):
    """A host with no image for the claude login until a build has made one."""
    built: list[str] = []

    def find_host_auth_image(_provider: str) -> str | None:
        """Report the image only after a build has finished."""
        return built[0] if built else None

    with (
        mock.patch("terok.lib.api.find_host_auth_image", side_effect=find_host_auth_image),
        mock.patch("terok.lib.api.agents.host_auth_image_tags", return_value=_IMAGE_TAGS),
        mock.patch("terok.lib.api.Authenticator", return_value=authenticator),
    ):
        yield built


async def _until(pilot: Pilot, condition: Callable[[], bool], timeout: float = 10.0) -> None:
    """Let the app run until *condition* holds."""
    async with asyncio.timeout(timeout):
        while not condition():
            await pilot.pause(0.02)


async def _build_and_close_the_log(app: _LoginHost, pilot: Pilot, built: list[str]) -> None:
    """Wait for the build that the operator chose, then close its log."""
    await _until(pilot, lambda: isinstance(app.screen, WorkerLogScreen))
    entry = app.console_logs.entries[0]
    await asyncio.wait_for(entry.wait(), timeout=10.0)
    if entry.ok:
        built.append(_BUILT_IMAGE)
    await pilot.pause()
    await pilot.press("enter")


@pytest.mark.parametrize(
    ("keys", "minimal"), [(("enter",), False), (("down", "enter"), True)], ids=["full", "minimal"]
)
async def test_login_builds_the_chosen_image_and_starts_on_it(
    host_without_image: list[str], authenticator: mock.Mock, keys: tuple[str, ...], minimal: bool
) -> None:
    """The operator picks an image, the build runs, and the login starts on the result."""
    app = _LoginHost()
    async with app.run_test() as pilot:
        app.log_in()
        await _until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
        await pilot.press(*keys)
        await _build_and_close_the_log(app, pilot, host_without_image)
        await _until(pilot, lambda: app.finished)
    assert app.build == ("terok.tui.worker_actions:build_auth_image", "claude", minimal)
    assert authenticator.prepare_login.call_args.kwargs["image"] == _BUILT_IMAGE
    assert app.login_session is authenticator.prepare_login.return_value


async def test_the_build_log_stays_in_front_until_the_build_ends(
    host_without_image: list[str],
) -> None:
    """Escape does not leave a running build: the login waits for its image."""
    app = _LoginHost()
    with mock.patch.object(_LoginHost, "dispatch_console_action") as dispatch:
        entry = ConsoleLogRegistry().create("build", ["build"], "build", None)
        dispatch.return_value = entry
        async with app.run_test() as pilot:
            app.log_in()
            await _until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
            await pilot.press("enter")
            await _until(pilot, lambda: isinstance(app.screen, WorkerLogScreen))
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, WorkerLogScreen)
            host_without_image.append(_BUILT_IMAGE)
            entry.finish(0)
            await pilot.pause()
            await pilot.press("enter")
            await _until(pilot, lambda: app.finished)
    assert app.login_session is not None


async def test_declining_the_offer_starts_no_build_and_no_login(
    host_without_image: list[str], authenticator: mock.Mock
) -> None:
    """The offer names both images; Escape on it leaves the host as it was."""
    app = _LoginHost()
    async with app.run_test() as pilot:
        app.log_in()
        await _until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
        offered = [str(option.prompt) for option in app.screen.query_one(OptionList).options]
        await pilot.press("escape")
        await _until(pilot, lambda: app.finished)
    assert [tag in label for tag, label in zip(_IMAGE_TAGS, offered, strict=True)] == [True, True]
    assert app.build is None
    authenticator.prepare_login.assert_not_called()
    assert app.login_session is None


async def test_a_failed_build_starts_no_login(
    host_without_image: list[str], authenticator: mock.Mock
) -> None:
    """The login does not start on a build that failed; the log names the failure."""
    app = _LoginHost(build_exit_code=3)
    async with app.run_test() as pilot:
        app.log_in()
        await _until(pilot, lambda: isinstance(app.screen, ChoiceScreen))
        await pilot.press("enter")
        await _build_and_close_the_log(app, pilot, host_without_image)
        await _until(pilot, lambda: app.finished)
    assert app.console_logs.entries[0].exit_code == 3
    authenticator.prepare_login.assert_not_called()
    assert app.login_session is None
