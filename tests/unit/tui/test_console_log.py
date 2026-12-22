# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for the ConsoleLog registry, dispatch pump, and _worker_entry.

The registry / entry layer is pure data + callbacks and is tested
directly.  The dispatch pump is driven through a minimal
[`ConsoleLogMixin`][terok.tui.console_log.ConsoleLogMixin] host app under
Textual's ``run_test`` harness so the real ``asyncio.subprocess`` /
pipe plumbing gets exercised end-to-end.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from textual.app import App
from textual.pilot import Pilot

from terok.lib.util.confirm import ASSUME_YES_ENV
from terok.lib.util.subprocess_env import child_process_env
from terok.tui import _worker_entry, console_log
from terok.tui.console_log import (
    ConsoleLogEntry,
    ConsoleLogMixin,
    ConsoleLogRegistry,
    LogStatus,
    Remedy,
    worker_argv,
)
from terok.tui.pending_prompt import PendingPrompts
from terok.tui.questions import QuestionModal

# ── ConsoleLogEntry ───────────────────────────────────────────────────


def _entry(**overrides: object) -> ConsoleLogEntry:
    """Build a RUNNING entry with sane defaults for focused assertions."""
    base: dict[str, object] = {"id": 1, "title": "t", "argv": ["x"], "command": "x"}
    base.update(overrides)
    return ConsoleLogEntry(**base)


def test_append_notifies_line_subscribers_and_records() -> None:
    """``append`` both records the line and fans it out to live subscribers."""
    entry = _entry()
    seen: list[str] = []
    entry.subscribe(seen.append)
    entry.append("one")
    entry.append("two")
    assert seen == ["one", "two"]
    assert entry.lines == ["one", "two"]


def test_finish_flips_state_notifies_and_drops_subscribers() -> None:
    """``finish`` sets terminal state, fires on_finish, then ignores later lines."""
    entry = _entry()
    lines: list[str] = []
    finished: list[bool] = []
    entry.subscribe(lines.append, lambda: finished.append(True))

    entry.finish(0)
    assert entry.status is LogStatus.DONE
    assert entry.ok and not entry.running
    assert entry.ended_at is not None
    assert finished == [True]

    entry.append("after finish")
    assert lines == [], "subscribers must be dropped once finished"
    assert entry.lines == ["after finish"], "line is still recorded"


def test_finish_nonzero_is_failed_not_ok() -> None:
    """A non-zero exit code lands the entry in FAILED / not-ok."""
    entry = _entry()
    entry.finish(7)
    assert entry.status is LogStatus.FAILED
    assert entry.exit_code == 7 and not entry.ok


def test_unsubscribe_stops_delivery() -> None:
    """The handle returned by ``subscribe`` removes both callbacks."""
    entry = _entry()
    seen: list[str] = []
    unsubscribe = entry.subscribe(seen.append)
    entry.append("kept")
    unsubscribe()
    entry.append("dropped")
    assert seen == ["kept"]


def test_subscribe_finished_entry_is_noop() -> None:
    """Subscribing an already-finished entry never fires — caller checks ``running``."""
    entry = _entry()
    entry.finish(0)
    seen: list[str] = []
    fired: list[bool] = []
    entry.subscribe(seen.append, lambda: fired.append(True))
    entry.append("x")
    assert seen == [] and fired == []


@pytest.mark.asyncio
async def test_wait_resolves_on_finish() -> None:
    """``wait`` blocks until ``finish`` is called, then returns immediately after."""
    entry = _entry()

    async def _finish_soon() -> None:
        await asyncio.sleep(0)
        entry.finish(0)

    await asyncio.gather(entry.wait(), _finish_soon())
    # Already-finished: a second wait returns without blocking.
    await asyncio.wait_for(entry.wait(), timeout=1.0)


# ── ConsoleLogRegistry ────────────────────────────────────────────────


def test_registry_allocates_ids_and_orders_recent_first() -> None:
    """``create`` hands out monotonically increasing ids; ``entries`` is newest-first."""
    registry = ConsoleLogRegistry()
    first = registry.create("a", ["x"], "x")
    second = registry.create("b", ["y"], "y")
    assert (first.id, second.id) == (1, 2)
    assert [e.id for e in registry.entries] == [2, 1]


def test_registry_running_filters_finished() -> None:
    """``running`` excludes entries whose child process has exited."""
    registry = ConsoleLogRegistry()
    done = registry.create("done", ["x"], "x")
    live = registry.create("live", ["y"], "y")
    done.finish(0)
    assert [e.id for e in registry.running] == [live.id]


# ── worker_argv ───────────────────────────────────────────────────────


def test_worker_argv_structure() -> None:
    """``worker_argv`` produces an unbuffered ``-m _worker_entry`` invocation."""
    argv = worker_argv("terok.lib.api:build_images", ["proj", True])
    assert argv[0] == sys.executable
    assert argv[1:5] == ["-P", "-u", "-m", "terok.tui._worker_entry"]
    assert argv[5] == "terok.lib.api:build_images"
    assert argv[6] == '["proj", true]'


def test_worker_does_not_import_cwd_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real worker imports installed terok, not a matching package in its cwd."""
    package = tmp_path / "terok"
    package.mkdir()
    (package / "__init__.py").write_text("raise RuntimeError('untrusted cwd package')\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    result = subprocess.run(
        worker_argv("builtins:print", ["installed worker"]),
        env=child_process_env(),
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert result.stdout.strip() == "installed worker"


# ── child_process_env (Nix #717 shim) ─────────────────────────────────


def test_child_process_env_threads_sys_path_as_pythonpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child env carries parent package paths but excludes cwd and relative entries."""
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    packages = tmp_path / "packages"
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(sys, "path", ["", ".", str(cwd), str(packages)])
    env = child_process_env()
    assert env["PYTHONPATH"] == str(packages)
    # And it still inherits the parent environment.
    assert "PATH" in env


def test_child_process_env_pythonpath_wins_over_overrides() -> None:
    """An ambient/override ``PYTHONPATH`` can never shadow the parent's real path."""
    env = child_process_env({"FOO": "bar", "PYTHONPATH": "ambient-junk"})
    assert env["FOO"] == "bar"
    assert env["PYTHONPATH"] == child_process_env()["PYTHONPATH"]


# ── _worker_entry.main ────────────────────────────────────────────────


def test_worker_entry_success() -> None:
    """A resolvable callable with valid JSON args runs and exits 0."""
    assert _worker_entry.main(["builtins:print", '["hi"]']) == 0


def test_worker_entry_bad_ref_exits_2() -> None:
    """An unresolvable reference exits 2 (malformed invocation)."""
    assert _worker_entry.main(["builtins:does_not_exist", "[]"]) == 2


def test_worker_entry_colonless_ref_exits_2() -> None:
    """A ref without a 'module:function' colon is rejected as a malformed invocation."""
    assert _worker_entry.main(["no-colon-here", "[]"]) == 2


def test_worker_entry_non_callable_ref_exits_2() -> None:
    """A ref that resolves to a non-callable is rejected at resolve time, not at call time."""
    # sys.version is a str — resolvable, but not callable.
    assert _worker_entry.main(["sys:version", "[]"]) == 2


def test_worker_entry_malformed_argv_exits_2() -> None:
    """Wrong argument count exits 2 with a usage line."""
    assert _worker_entry.main(["only-one"]) == 2
    assert _worker_entry.main(["a", "b", "c"]) == 2


def test_worker_entry_non_list_json_exits_2() -> None:
    """JSON args that are not an array exit 2."""
    assert _worker_entry.main(["builtins:print", '{"not": "a list"}']) == 2


def test_worker_entry_systemexit_int_propagates() -> None:
    """A ``SystemExit`` from the callable propagates — the child exits with its code."""
    with pytest.raises(SystemExit) as exc:
        _worker_entry.main(["sys:exit", "[5]"])
    assert exc.value.code == 5
    with pytest.raises(SystemExit) as exc_zero:
        _worker_entry.main(["sys:exit", "[0]"])
    assert exc_zero.value.code == 0


def test_worker_entry_systemexit_str_propagates() -> None:
    """A string ``SystemExit`` code propagates — the interpreter prints it and exits 1."""
    with pytest.raises(SystemExit) as exc:
        _worker_entry.main(["sys:exit", '["something broke"]'])
    assert exc.value.code == "something broke"


def test_worker_entry_exception_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    """An unhandled exception exits 1 with the traceback in the captured output."""
    # int("nope") raises ValueError — a stand-in for any facade-level crash.
    assert _worker_entry.main(["builtins:int", '["nope"]']) == 1
    assert "ValueError" in capsys.readouterr().err


# ── ConsoleLogMixin dispatch pump (end-to-end) ────────────────────────


class _DispatchHost(ConsoleLogMixin, App):
    """Minimal app exercising the dispatch pump against real subprocesses."""

    def __init__(self) -> None:
        """Start with an empty registry."""
        super().__init__()
        self.console_logs = ConsoleLogRegistry()
        self.pending_prompts = PendingPrompts(self)


#: A child that asks once, as a launch does, and reports going on.
_ASKS = (
    "from terok.lib.util.confirm import confirm_or_exit\n"
    "confirm_or_exit('Launch anyway?', hint='stopped')\n"
    "print('launched')"
)


async def _until(pilot: Pilot, condition: Callable[[], bool], timeout: float = 10.0) -> None:
    """Let the app run until *condition* holds."""
    async with asyncio.timeout(timeout):
        while not condition():
            await pilot.pause(0.02)


@pytest.mark.parametrize(("button", "exit_code"), [("#question-yes", 0), ("#question-no", 1)])
async def test_a_background_action_asks_its_operator(
    monkeypatch: pytest.MonkeyPatch, button: str, exit_code: int
) -> None:
    """The question waits for **Answer prompt** without taking focus; only the answer decides."""
    monkeypatch.delenv(ASSUME_YES_ENV, raising=False)
    app = _DispatchHost()
    async with app.run_test() as pilot:
        background = app.screen
        entry = app.dispatch_console_command([sys.executable, "-c", _ASKS], title="launch")
        await _until(pilot, lambda: entry.pending_inputs == 1)
        assert entry.status is LogStatus.WAITING
        assert app.screen is background
        entry.request_input()
        await pilot.pause()
        assert isinstance(app.screen, QuestionModal)
        await pilot.click(button)
        await asyncio.wait_for(entry.wait(), timeout=10.0)
    assert entry.exit_code == exit_code
    assert "Launch anyway?" in entry.lines
    assert ("launched" in entry.lines) is (exit_code == 0)


async def test_a_question_closes_with_its_action(tmp_path: Path) -> None:
    """An action that stops waiting takes its question and its open dialog with it."""
    app = _DispatchHost()
    release = tmp_path / "release"
    stops = (
        "import os, socket, sys, time\n"
        "from terok.lib.util.confirm import QUESTION_FD_ENV, encode_question\n"
        "tui = socket.fromfd(int(os.environ[QUESTION_FD_ENV]), socket.AF_UNIX, socket.SOCK_STREAM)\n"
        "tui.sendall(encode_question('Launch anyway?'))\n"
        "while not os.path.exists(sys.argv[1]):\n"
        "    time.sleep(0.01)"
    )
    async with app.run_test() as pilot:
        background = app.screen
        entry = app.dispatch_console_command(
            [sys.executable, "-c", stops, str(release)], title="launch"
        )
        try:
            await _until(pilot, lambda: entry.pending_inputs == 1)
            entry.request_input()
            await pilot.pause()
            assert isinstance(app.screen, QuestionModal)
        finally:
            release.touch()  # never leave the child polling
            await asyncio.wait_for(entry.wait(), timeout=10.0)
        await _until(pilot, lambda: app.screen is background)
    assert entry.ok
    assert entry.pending_inputs == 0


async def test_no_question_connection_fails_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without its question connection the child never starts, and the entry says so."""
    app = _DispatchHost()

    def exhausted() -> None:
        raise OSError("Too many open files")

    monkeypatch.setattr(console_log.socket, "socketpair", exhausted)
    completed: list[ConsoleLogEntry] = []
    async with app.run_test():
        entry = app.dispatch_console_command(
            [sys.executable, "-c", "print('ran')"], title="start", on_complete=completed.append
        )
        await asyncio.wait_for(entry.wait(), timeout=10.0)
    assert entry.exit_code == 127
    assert "[failed to launch] Too many open files" in entry.lines
    assert completed == [entry]


@pytest.mark.asyncio
async def test_dispatch_command_captures_output_and_finishes() -> None:
    """``dispatch_console_command`` streams a child's stdout into the entry and finishes ok."""
    app = _DispatchHost()
    completed: list[ConsoleLogEntry] = []
    async with app.run_test():
        entry = app.dispatch_console_command(
            [sys.executable, "-c", "print('line one'); print('line two')"],
            title="echo test",
            on_complete=completed.append,
        )
        await asyncio.wait_for(entry.wait(), timeout=10.0)
    assert entry.ok and entry.status is LogStatus.DONE
    assert "line one" in entry.lines and "line two" in entry.lines
    assert entry.lines[-1] == "— exited 0 —"
    assert completed == [entry], "on_complete must fire for the finished entry"


@pytest.mark.asyncio
async def test_dispatch_nonzero_marks_failed() -> None:
    """A child that exits non-zero leaves the entry FAILED with the code recorded."""
    app = _DispatchHost()
    async with app.run_test():
        entry = app.dispatch_console_command(
            [sys.executable, "-c", "import sys; print('boom'); sys.exit(3)"],
            title="failing test",
        )
        await asyncio.wait_for(entry.wait(), timeout=10.0)
    assert not entry.ok and entry.exit_code == 3
    assert entry.status is LogStatus.FAILED
    assert "boom" in entry.lines
    assert entry.lines[-1] == "— exited with code 3 —"


@pytest.mark.asyncio
async def test_dispatch_missing_executable_surfaces_as_127() -> None:
    """A command that cannot be launched is reported in the log, not silently lost."""
    app = _DispatchHost()
    async with app.run_test():
        entry = app.dispatch_console_command(
            ["/nonexistent/terok-never-existed"], title="missing exe"
        )
        await asyncio.wait_for(entry.wait(), timeout=10.0)
    assert entry.exit_code == 127 and not entry.ok
    assert any("failed to launch" in line for line in entry.lines)


@pytest.mark.asyncio
async def test_dispatch_action_runs_referenced_callable() -> None:
    """``dispatch_console_action`` resolves a ``module:function`` ref in a child process."""
    app = _DispatchHost()
    async with app.run_test():
        # builtins:print is a safe, dependency-free stand-in for a facade call.
        entry = app.dispatch_console_action(
            "builtins:print", "from the worker", title="action test"
        )
        await asyncio.wait_for(entry.wait(), timeout=10.0)
    assert entry.ok
    assert "from the worker" in entry.lines
    assert entry.command == "builtins:print from the worker"


@pytest.mark.asyncio
async def test_dispatch_action_threads_env_to_child() -> None:
    """``dispatch_console_action(env=...)`` layers the extra vars onto the child's env."""
    app = _DispatchHost()
    async with app.run_test():
        entry = app.dispatch_console_action(
            "os:system",
            "echo marker=$TEROK_DISPATCH_ENV_TEST",
            title="env passthrough",
            env={"TEROK_DISPATCH_ENV_TEST": "threaded-through"},
        )
        await asyncio.wait_for(entry.wait(), timeout=10.0)
    assert entry.ok
    assert any("marker=threaded-through" in line for line in entry.lines)


@pytest.mark.asyncio
async def test_pump_forces_colour_for_child_so_log_viewer_shows_ansi() -> None:
    """``stdout=PIPE`` makes the child's ``isatty()`` return False, which
    flips Rich/click-style CLIs to plain-text mode.  The pump compensates
    by setting ``FORCE_COLOR=1`` + ``CLICOLOR_FORCE=1`` so colourised
    output reaches the worker log viewer (which already parses ANSI)."""
    app = _DispatchHost()
    async with app.run_test():
        entry = app.dispatch_console_command(
            [
                sys.executable,
                "-c",
                "import os; "
                "print('FC=' + os.environ.get('FORCE_COLOR', 'unset')); "
                "print('CCF=' + os.environ.get('CLICOLOR_FORCE', 'unset'))",
            ],
            title="color env probe",
        )
        await asyncio.wait_for(entry.wait(), timeout=10.0)
    assert entry.ok
    assert "FC=1" in entry.lines
    assert "CCF=1" in entry.lines


@pytest.mark.asyncio
async def test_caller_supplied_force_color_wins_over_default() -> None:
    """A caller that explicitly passes ``FORCE_COLOR=0`` (e.g. to suppress
    a noisy CLI's colour in tests) overrides the pump's default."""
    app = _DispatchHost()
    async with app.run_test():
        entry = app.dispatch_console_action(
            "os:system",
            "echo FC=$FORCE_COLOR",
            title="caller wins",
            env={"FORCE_COLOR": "0"},
        )
        await asyncio.wait_for(entry.wait(), timeout=10.0)
    assert "FC=0" in entry.lines


def test_pending_requests_keep_action_active_until_all_answered() -> None:
    """Two simultaneous questions share one active action, not two task counts."""
    registry = ConsoleLogRegistry()
    entry = registry.create("setup", ["x"], "x")
    opened: list[str] = []
    entry.add_input("first", lambda: opened.append("first"))
    entry.add_input("second", lambda: opened.append("second"))
    assert entry.status is LogStatus.WAITING
    assert entry.pending_inputs == 2
    assert registry.running == [entry]
    entry.request_input()
    assert opened == ["first"]
    entry.remove_input("first")
    assert entry.status is LogStatus.WAITING
    entry.request_input()
    assert opened == ["first", "second"]
    entry.remove_input("second")
    assert entry.status is LogStatus.RUNNING
    assert entry.pending_inputs == 0
    entry.request_input()
    assert opened == ["first", "second"]


def test_registry_notifies_creation_and_lifecycle_but_not_output() -> None:
    """Counters update on meaningful transitions and can safely unsubscribe twice."""
    registry = ConsoleLogRegistry()
    counts: list[int] = []
    unsubscribe = registry.subscribe(lambda: counts.append(len(registry.running)))
    entry = registry.create("setup", ["x"], "x")
    assert registry.get(entry.id) is entry
    assert registry.get(entry.id + 1) is None
    entry.append("output does not repaint every status view")
    entry.add_input("key", lambda: None)
    entry.remove_input("key")
    entry.finish(0)
    assert counts == [1, 1, 1, 0]
    unsubscribe()
    unsubscribe()
    registry.create("another", ["x"], "x")
    assert counts == [1, 1, 1, 0]


def test_finishing_clears_questions_without_reviving_the_action() -> None:
    """Late request cleanup never changes a completed action back to running."""
    entry = _entry()
    entry.add_input("key", lambda: pytest.fail("stale question opened"))
    entry.finish(1)
    assert entry.pending_inputs == 0
    entry.remove_input("key")
    entry.add_input("late", lambda: None)
    entry.request_input()
    assert entry.status is LogStatus.FAILED
    assert entry.pending_inputs == 0


@pytest.mark.asyncio
async def test_dispatch_assigns_action_identity_to_child(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each process gets its registry ID, overriding an inherited dispatch identity."""
    monkeypatch.setenv("TEROK_CONSOLE_ACTION_ID", "stale")
    app = _DispatchHost()
    async with app.run_test():
        entry = app.dispatch_console_command(
            [sys.executable, "-c", "import os; print(os.environ['TEROK_CONSOLE_ACTION_ID'])"],
            title="action identity",
        )
        await asyncio.wait_for(entry.wait(), timeout=10)
    assert entry.ok
    assert str(entry.id) in entry.lines


# ── Remedies and attention ────────────────────────────────────────────


def test_remedy_is_offered_for_its_exit_code_and_taken_once() -> None:
    """The exit code selects the offer; taking it spends it and answers the failure."""
    taken: list[str] = []
    remedies = {75: Remedy("recreate the container", "R", lambda: taken.append("R"))}
    entry = ConsoleLogRegistry().create("restart", ["x"], "x", remedies)
    remedies.clear()
    assert entry.remedy is None, "nothing is offered while the action runs"
    entry.take_remedy()
    entry.finish(75)
    assert entry.remedy is not None
    assert entry.remedy.key_display == "Shift+R"
    assert entry.unseen_failure
    entry.take_remedy()
    entry.take_remedy()
    assert taken == ["R"]
    assert entry.remedy is None
    assert not entry.unseen_failure


def test_no_remedy_for_another_exit_code() -> None:
    """A different failure must not be bypassed with an unrelated remedy."""
    entry = _entry(remedies={75: Remedy("recreate the container", "R", pytest.fail)})
    entry.finish(1)
    assert entry.remedy is None
    entry.take_remedy()


def test_failures_stay_unseen_until_a_view_shows_them() -> None:
    """Observers hear about a failure and about it being seen, after the action ended."""
    registry = ConsoleLogRegistry()
    unseen: list[int] = []
    registry.subscribe(lambda: unseen.append(len(registry.unseen_failures)))
    done = registry.create("done", ["x"], "x")
    failed = registry.create("failed", ["x"], "x")
    failed.mark_seen()
    done.finish(0)
    failed.finish(1)
    assert registry.unseen_failures == [failed]
    failed.mark_seen()
    failed.mark_seen()
    assert registry.unseen_failures == []
    assert unseen == [0, 0, 0, 1, 0]
