# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for unattended CLI: ``terok task run --mode headless``."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from terok.lib.orchestration.task_runners import HeadlessRunRequest
from tests.testcli import run_cli
from tests.testfs import NONEXISTENT_MARKDOWN_PATH


@pytest.fixture(autouse=True)
def _bypass_setup_verdict_gate():
    """Skip the stamp-based gate in task-CLI unit tests — covered separately.

    ``_cmd_task_run`` now calls `terok.cli.commands.task._setup_verdict_or_exit`
    at entry which raises exit 3 when the setup stamp is absent.  These
    tests run in a stamp-free tmp env and assert behaviour downstream
    of that gate; the gate's own behaviour is pinned by
    ``test_cli_task_verdict_gate.py``.
    """
    with (
        patch("terok.cli.commands.task._setup_verdict_or_exit"),
        patch("terok.cli.commands.task.require_project_exists"),
    ):
        yield


def capture_headless_request(project: str, prompt: str, *extra_args: str) -> HeadlessRunRequest:
    """Run ``terok task run --mode headless`` and capture the forwarded request."""
    with (
        patch("terok.cli.commands.task.project_image_exists", return_value=True),
        patch("terok.cli.commands.task.task_run_headless") as mock_run,
    ):
        run_cli("task", "run", project, "--mode", "headless", "--prompt", prompt, *extra_args)

    mock_run.assert_called_once()
    request = mock_run.call_args.args[0]
    assert isinstance(request, HeadlessRunRequest)
    return request


def assert_cli_exit(*argv: str, code: int | None = None, message: str | None = None) -> None:
    """Assert that invoking the CLI exits, optionally checking code or message."""
    with pytest.raises(SystemExit) as exc_info:
        run_cli(*argv)

    if code is not None:
        assert exc_info.value.code == code
    if message is not None:
        assert message in str(exc_info.value)


def test_run_dispatches_to_task_run_headless() -> None:
    """``terok task run --mode headless`` builds the expected headless request."""
    request = capture_headless_request(
        "myproject",
        "Fix the auth bug",
        "--model",
        "opus",
        "--timeout",
        "3600",
    )

    assert request.project_name == "myproject"
    assert request.prompt == "Fix the auth bug"
    assert request.config_path is None
    assert request.model == "opus"
    assert request.timeout == 3600
    assert request.follow is True
    assert request.name is None
    assert request.provider is None
    assert request.instructions is None
    assert request.debug is False


def test_headless_debug_flag_sets_request_debug() -> None:
    """``--debug`` on a headless run sets ``HeadlessRunRequest.debug``."""
    assert capture_headless_request("myproject", "Fix it").debug is False
    assert capture_headless_request("myproject", "Fix it", "--debug").debug is True


def test_headless_without_prompt_exits() -> None:
    """``--mode headless`` with no ``--prompt`` exits with a clear message."""
    assert_cli_exit("task", "run", "myproject", "--mode", "headless", message="--prompt")


@pytest.mark.parametrize(
    ("argv", "code", "message"),
    [
        pytest.param(("task", "run"), 2, None, id="missing-project"),
        pytest.param(
            ("task", "run", "myproject", "--mode", "headless", "--prompt", "t", "--agent", "x"),
            2,
            None,
            id="bad-agent",
        ),
        pytest.param(
            (
                "task",
                "run",
                "myproject",
                "--mode",
                "headless",
                "--prompt",
                "t",
                "--instructions",
                str(NONEXISTENT_MARKDOWN_PATH),
            ),
            None,
            "not found",
            id="missing-instructions-file",
        ),
    ],
)
def test_run_rejects_invalid_invocations(
    argv: tuple[str, ...],
    code: int | None,
    message: str | None,
) -> None:
    """Invalid CLI invocations fail with parser or validation errors."""
    assert_cli_exit(*argv, code=code, message=message)


@pytest.mark.parametrize(
    ("extra_args", "field", "expected"),
    [
        pytest.param(["--no-follow"], "follow", False, id="no-follow"),
        pytest.param(
            ["--config", "/path/to/agent.yml"],
            "config_path",
            "/path/to/agent.yml",
            id="config",
        ),
        pytest.param(["--agent", "codex"], "agent", "codex", id="agent"),
        pytest.param([], "agent", None, id="agent-default"),
        pytest.param(["--provider", "openrouter"], "provider", "openrouter", id="provider"),
    ],
)
def test_run_forwards_optional_flags(
    extra_args: list[str],
    field: str,
    expected: object,
) -> None:
    """Optional unattended flags are forwarded into the headless request."""
    assert getattr(capture_headless_request("myproject", "test", *extra_args), field) == expected


def test_instructions_file_unicode_error_exits_cleanly(tmp_path: Path) -> None:
    """Non-UTF-8 instructions file raises SystemExit with an actionable hint."""
    bad = tmp_path / "binary.md"
    bad.write_bytes(b"\xff\xfe\x00\x00\xff\xfe")  # UTF-16 BOM — not UTF-8

    assert_cli_exit(
        "task",
        "run",
        "myproject",
        "--mode",
        "headless",
        "--prompt",
        "test",
        "--instructions",
        str(bad),
        message="UTF-8",
    )


def test_instructions_file_read_error_exits_cleanly(tmp_path: Path) -> None:
    """OSError while reading instructions raises SystemExit with context."""
    instructions_path = tmp_path / "unreadable.md"
    instructions_path.write_text("x", encoding="utf-8")

    with patch("pathlib.Path.read_text", side_effect=OSError("permission denied")):
        assert_cli_exit(
            "task",
            "run",
            "myproject",
            "--mode",
            "headless",
            "--prompt",
            "test",
            "--instructions",
            str(instructions_path),
            message="Failed to read",
        )


def test_run_with_instructions_flag(tmp_path: Path) -> None:
    """The ``--instructions`` flag loads the referenced file contents."""
    instructions_path = tmp_path / "instructions.md"
    instructions_path.write_text("Custom agent instructions here.", encoding="utf-8")

    request = capture_headless_request(
        "myproject",
        "test",
        "--instructions",
        str(instructions_path),
    )
    assert request.instructions == "Custom agent instructions here."


# ---------------------------------------------------------------------------
# ``task run --mode cli|toad`` (interactive modes: create a new task and run it)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "runner_target"),
    [
        ("cli", "terok.cli.commands.task.task_run_cli"),
        ("toad", "terok.cli.commands.task.task_run_toad"),
    ],
)
def test_run_interactive_mode_creates_and_runs(mode: str, runner_target: str) -> None:
    """``task run --mode cli|toad`` creates a new task and delegates to the runner."""
    with (
        patch("terok.cli.commands.task.project_image_exists", return_value=True),
        patch("terok.cli.commands.task.task_new", return_value="42") as mock_new,
        patch("terok.cli.commands.task.task_login") as mock_login,
        patch(runner_target) as mock_runner,
    ):
        # --no-attach keeps the CLI test path quiet regardless of TTY state
        # in the harness; toad mode never attaches.
        run_cli("task", "run", "myproj", "--mode", mode, "--no-attach")

    mock_new.assert_called_once_with("myproj", name=None)
    mock_runner.assert_called_once_with("myproj", "42", unrestricted=None, debug=False)
    mock_login.assert_not_called()


def test_run_cli_mode_attaches_by_default_on_tty() -> None:
    """With no flag, TTY stdio triggers ``task_login`` via ``_resolve_attach``."""
    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("terok.cli.commands.task.project_image_exists", return_value=True),
        patch("terok.cli.commands.task.task_new", return_value="42"),
        patch("terok.cli.commands.task.task_run_cli"),
        patch("terok.cli.commands.task.task_login") as mock_login,
    ):
        # No --attach / --no-attach — exercise the default-on-TTY branch.
        run_cli("task", "run", "myproj")

    mock_login.assert_called_once_with("myproj", "42")


def test_run_missing_image_exits_on_non_tty(capsys: pytest.CaptureFixture[str]) -> None:
    """Preflight refuses to build silently when stdout is not a TTY."""
    with (
        patch("terok.cli.commands.task.project_image_exists", return_value=False),
        patch("terok.cli.commands.task.task_new") as mock_new,
        patch("terok.cli.commands.task.task_run_cli") as mock_runner,
        pytest.raises(SystemExit) as exc,
    ):
        run_cli("task", "run", "myproj", "--no-attach")

    assert "terok project build myproj" in str(exc.value)
    mock_new.assert_not_called()
    mock_runner.assert_not_called()


# ---------------------------------------------------------------------------
# ``terokctl task attach`` (scripting: run an existing task)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["cli", "toad"])
def test_task_attach_forwards_to_ensure_running(mode: str) -> None:
    """``terokctl task attach <p> <t> --mode cli|toad`` routes to the ensure ladder."""
    with (
        patch("terok.cli.commands.task.resolve_task_id", side_effect=lambda _pid, tid: tid),
        patch("terok.cli.commands.task.ensure_task_running") as mock_ensure,
    ):
        run_cli(
            "task",
            "attach",
            "myproject",
            "1",
            "--mode",
            mode,
            prog="terokctl",
        )

    mock_ensure.assert_called_once_with("myproject", "1", mode=mode, unrestricted=None)


def test_task_attach_not_in_terok() -> None:
    """``terok task attach`` is not registered on the human-facing surface."""
    with pytest.raises(SystemExit):
        run_cli("task", "attach", "myproject", "1", "--mode", "cli")


@pytest.mark.parametrize("flag", ["--yes", "--recreate", "--recreate-if-needed"])
def test_restart_requires_explicit_replacement_policy(flag: str) -> None:
    """An unattended answer does not imply consent to replace a container."""
    with (
        patch("terok.cli.commands.task.resolve_task_id", return_value="1"),
        patch("terok.cli.commands.task.task_restart") as restart,
    ):
        run_cli("task", "restart", "myproject", "1", flag)
    restart.assert_called_once_with(
        "myproject",
        "1",
        fresh=flag == "--recreate",
        recreate_if_needed=flag == "--recreate-if-needed",
    )


def test_restart_rejects_conflicting_policies() -> None:
    """Forced and conditional replacement cannot be combined."""
    with pytest.raises(SystemExit) as error:
        run_cli("task", "restart", "myproject", "1", "--recreate", "--recreate-if-needed")
    assert error.value.code == 2
