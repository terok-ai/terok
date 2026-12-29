# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for container lifecycle helpers: state, stop, restart, and status."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

import pytest
from terok_sandbox import ContainerInspection, ImageInspection, PodmanRuntime

from terok.lib.core.projects import load_project
from terok.lib.orchestration.task_runners import ensure_task_running, task_restart
from terok.lib.orchestration.tasks import (
    get_task_container_state,
    read_task_meta,
    task_new,
    task_status,
    task_stop,
    write_task_meta,
)
from terok.lib.util.host_cmd import WORKSPACE_DANGEROUS_DIRNAME, WORKSPACE_SEED_PENDING
from tests.test_utils import mock_git_config, project_env
from tests.testfs import CURRENT_CONTAINER_PROTOCOL, CURRENT_INPUT_LABELS, MOCK_BASE, WORKSPACE_ROOT


def project_config(project_name: str, *, shutdown_timeout: int | None = None) -> str:
    """Build a minimal project config, optionally overriding shutdown timeout."""
    lines = [f"project:\n  id: {project_name}"]
    if shutdown_timeout is not None:
        lines.append(f"run:\n  shutdown_timeout: {shutdown_timeout}")
    return "\n".join(lines) + "\n"


def task_meta_path(ctx: SimpleNamespace, project_name: str, task_id: str) -> Path:
    """Return the metadata path for *task_id* inside the temporary project env."""
    return ctx.state_dir / "projects" / project_name / "tasks" / f"{task_id}_dossier.json"


def update_task_meta(
    ctx: SimpleNamespace, project_name: str, task_id: str, **changes: object
) -> None:
    """Patch selected metadata keys for a generated task."""
    dossier_handle = task_meta_path(ctx, project_name, task_id)
    meta = read_task_meta(dossier_handle.parent, task_id) or {}
    meta.update(changes)
    write_task_meta(dossier_handle, meta)


def create_task_with_mode(ctx: SimpleNamespace, project_name: str, *, mode: str = "cli") -> str:
    """Create a new task and persist the requested mode in its metadata."""
    task_id = task_new(project_name)
    update_task_meta(ctx, project_name, task_id, mode=mode)
    return task_id


def capture_stdout(func: Callable[..., object], /, *args: object, **kwargs: object) -> str:
    """Run *func* and return its captured stdout."""
    output = StringIO()
    with redirect_stdout(output):
        func(*args, **kwargs)
    return output.getvalue()


def run_podman_args(run_mock: Mock, *, call_index: int = 0) -> list[str]:
    """Return the Podman argv for a mocked ``subprocess.run`` invocation."""
    return run_mock.call_args_list[call_index].args[0]


def _mock_image(image_id: str = "img-current") -> Mock:
    """Return image metadata and strict inspection from the same mutable fixture."""
    image = Mock()
    image.id = image_id
    image.ref = image_id
    image.labels.return_value = dict(CURRENT_INPUT_LABELS)
    image.inspect.side_effect = lambda: (
        None if image.id is None else ImageInspection(image.id, dict(image.labels()))
    )
    return image


def _mock_container(state: str | None = None, **method_overrides: object) -> Mock:
    """Return a Mock that quacks like a `Container` handle."""
    container = Mock()
    container.id = "container-current"
    container.state = state
    container.running = state == "running"
    container.env = {"TEROK_CONTAINER_PROTOCOL": CURRENT_CONTAINER_PROTOCOL}
    container.image = _mock_image()
    container.mounts = []

    def inspect_container() -> ContainerInspection | None:
        """Capture mutable container metadata with one state observation."""
        observed_state = container.state
        if observed_state is None:
            return None
        return ContainerInspection(
            container.id,
            observed_state,
            container.image,
            dict(container.env),
            tuple(container.mounts),
        )

    container.inspect.side_effect = inspect_container
    for method, value in method_overrides.items():
        getattr(container, method).return_value = value
    return container


def _mock_runtime(
    container: Mock, *, image_id: str = "img-current", workspace: Path | None = None
) -> Mock:
    """Runtime mock whose container and project image share *image_id*.

    Restart's image-drift probe compares the two IDs; auto-created Mock
    attributes would never compare equal, so every restart test must
    model image identity explicitly (diverge it to exercise the
    recreate rung).
    """
    image = _mock_image(image_id)
    container.image = image
    if workspace is not None:
        container.mounts = [(str(workspace), str(WORKSPACE_ROOT))]
    runtime = Mock(spec=PodmanRuntime)
    runtime.container.return_value = container
    runtime.image.return_value = image
    return runtime


@pytest.mark.parametrize(
    ("output", "error", "expected"),
    [
        pytest.param("running\n", None, "running", id="running"),
        pytest.param("exited\n", None, "exited", id="exited"),
        pytest.param(None, subprocess.CalledProcessError(1, "podman"), None, id="not-found"),
        pytest.param(None, FileNotFoundError("podman"), None, id="podman-missing"),
    ],
)
def test_container_state_handles_success_and_errors(
    output: str | None,
    error: Exception | None,
    expected: str | None,
) -> None:
    """Container state lookup lowercases successful output and ignores Podman errors."""
    patch_kwargs = {"side_effect": error} if error else {"return_value": output}
    with (
        patch(
            "terok_sandbox.runtime.podman.require_host_tool",
            return_value=str(MOCK_BASE / "host-bin" / "podman"),
        ),
        patch("terok_sandbox.runtime.podman.subprocess.check_output", **patch_kwargs),
    ):
        assert PodmanRuntime().container("test-container").state == expected


@pytest.mark.parametrize(
    ("project_name", "shutdown_timeout", "timeout_override", "expected_timeout"),
    [
        pytest.param("proj_stop", None, None, 10, id="default-timeout"),
        pytest.param("proj_stop_cfg", 30, None, 30, id="config-timeout"),
        pytest.param("proj_stop_ovr", 30, 60, 60, id="cli-timeout-override"),
    ],
)
def test_task_stop_uses_expected_timeout(
    project_name: str,
    shutdown_timeout: int | None,
    timeout_override: int | None,
    expected_timeout: int,
) -> None:
    """Stopping a task uses the default, configured, or explicit timeout."""
    with project_env(
        project_config(project_name, shutdown_timeout=shutdown_timeout),
        project_name=project_name,
    ) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        container = _mock_container(state="running")
        runtime_mock = Mock(spec=PodmanRuntime)
        runtime_mock.container.return_value = container
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
        ):
            capture_stdout(
                task_stop,
                project_name,
                task_id,
                **({"timeout": timeout_override} if timeout_override is not None else {}),
            )

        # One call for state lookup, one call for stop
        runtime_mock.container.assert_any_call(f"{project_name}-cli-{task_id}")
        container.stop.assert_called_once_with(timeout=expected_timeout)


def test_task_stop_unknown_task_raises_system_exit() -> None:
    """Stopping a missing task raises a user-facing ``SystemExit``."""
    project_name = "proj_stop_missing"
    with project_env(project_config(project_name), project_name=project_name):
        with mock_git_config(), pytest.raises(SystemExit, match="Unknown task"):
            task_stop(project_name, "999")


def test_task_restart_starts_exited_container() -> None:
    """Restarting an exited task uses ``Container.start``."""
    project_name = "proj_restart"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)
        container_name = f"{project_name}-cli-{task_id}"

        # Exited until start is called, then running.
        container = _mock_container(state="exited")
        container.login_command.return_value = ["podman", "exec", "-it", container_name, "bash"]
        container.start.side_effect = lambda: setattr(container, "state", "running")
        runtime_mock = _mock_runtime(container)
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
        ):
            capture_stdout(task_restart, project_name, task_id)

        runtime_mock.container.assert_any_call(container_name)
        container.start.assert_called_once()
        container.stop.assert_not_called()


def test_task_restart_running_container_stops_then_starts() -> None:
    """Restarting a running task stops it first and then starts it again."""
    project_name = "proj_restart_running"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)
        container_name = f"{project_name}-cli-{task_id}"

        # Every state query returns "running"
        shared_container = _mock_container(state="running")
        shared_container.login_command.return_value = [
            "podman",
            "exec",
            "-it",
            container_name,
            "bash",
        ]
        runtime_mock = _mock_runtime(shared_container)
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
        ):
            output = capture_stdout(task_restart, project_name, task_id)

        runtime_mock.container.assert_any_call(container_name)
        shared_container.stop.assert_called_once_with(timeout=10)
        shared_container.start.assert_called_once_with()
        assert "Restarted" in output


def test_task_status_reports_live_container_state() -> None:
    """Task status shows both live container state and derived effective status."""
    project_name = "proj_status"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        runtime_mock = Mock(spec=PodmanRuntime)
        runtime_mock.container.return_value = _mock_container(state="exited")
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
        ):
            output = capture_stdout(task_status, project_name, task_id)

    assert "exited" in output
    assert "stopped" in output


def test_task_status_verbose_shows_debug_locations() -> None:
    """``status --verbose`` appends container ID, mounts, and supervisor paths."""
    project_name = "proj_status_v"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        container = _mock_container(state="exited")
        container.id = "abc123def456"
        container.mounts = [("/host/work", "/workspace")]
        runtime_mock = Mock(spec=PodmanRuntime)
        runtime_mock.container.return_value = container
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
        ):
            output = capture_stdout(task_status, project_name, task_id, verbose=True)

    assert "Debug locations" in output
    assert "abc123def456" in output  # full container ID
    assert "/host/work → /workspace" in output  # mount projection
    assert f"supervisor-{'abc123def456'}.pid" in output  # PID file keyed on ID
    assert f"terok task logs {project_name} {task_id}" in output  # the logs hint


def test_task_status_verbose_handles_removed_container() -> None:
    """With no live container ID, ID-keyed paths degrade but name-keyed ones resolve."""
    project_name = "proj_status_gone"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        container = _mock_container(state=None)
        container.id = None  # container removed — no ID to inspect
        container.mounts = []
        runtime_mock = Mock(spec=PodmanRuntime)
        runtime_mock.container.return_value = container
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
        ):
            output = capture_stdout(task_status, project_name, task_id, verbose=True)

    assert "container removed" in output
    assert "Sidecar:" in output  # name-keyed → still resolvable
    assert "needs a live or exited container" in output  # ID-keyed log unavailable


def test_get_task_container_state_returns_none_without_mode() -> None:
    """Task container lookup is skipped when no mode is configured."""
    assert get_task_container_state("proj", "1", None) is None


def test_get_task_container_state_uses_project_name_and_mode() -> None:
    """Task container lookup resolves the canonical container name.

    State queries are runtime-agnostic — ``podman inspect`` is the same
    under crun and krun — so the helper short-cuts through
    ``PodmanRuntime`` directly rather than the per-project resolver
    (which would force a ``load_project`` for every one-shot probe).
    """
    runtime_mock = Mock(spec=PodmanRuntime)
    runtime_mock.container.return_value = _mock_container(state="running")
    with patch("terok.lib.integrations.sandbox.PodmanRuntime", return_value=runtime_mock):
        assert get_task_container_state("proj", "1", "cli") == "running"
        runtime_mock.container.assert_called_once_with("proj-cli-1")


def test_task_restart_no_mode_raises() -> None:
    """Restarting a task that never ran (no mode set) raises a user-facing SystemExit."""
    project_name = "proj_restart_nomode"
    with project_env(project_config(project_name), project_name=project_name):
        with mock_git_config():
            task_id = task_new(project_name)  # fresh task — mode is None
            with pytest.raises(SystemExit, match="never been run"):
                task_restart(project_name, task_id)


def test_task_restart_missing_headless_container_raises() -> None:
    """A gone headless container is never recreated — that would replay its prompt."""
    project_name = "proj_restart_gone"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name, mode="run")

        runtime_mock = _mock_runtime(_mock_container(state=None))
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
        ):
            with pytest.raises(SystemExit, match="never recreated"):
                task_restart(project_name, task_id)


def test_task_restart_missing_container_recreates_in_place() -> None:
    """A gone cli container takes the recreate rung: rm-if-present + relaunch."""
    project_name = "proj_restart_recreate"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)
        update_task_meta(ctx, project_name, task_id, unrestricted=False)

        runtime_mock = _mock_runtime(_mock_container(state=None))
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox,
            patch("terok.lib.orchestration.task_runners.restart._launch_cli") as run_cli,
        ):
            output = capture_stdout(task_restart, project_name, task_id, recreate_if_needed=True)

        assert "Recreating" in output
        sandbox.return_value.rm.assert_not_called()  # nothing to remove
        run_cli.assert_called_once_with(
            load_project(project_name), task_id, unrestricted=False, debug=False, image=ANY
        )


def test_task_restart_recreate_preserves_debug_from_meta() -> None:
    """Recreation rewrites the sidecar, so debug mode is carried from saved meta."""
    project_name = "proj_restart_debug"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)
        update_task_meta(ctx, project_name, task_id, debug=True)

        runtime_mock = _mock_runtime(_mock_container(state=None))
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._sandbox"),
            patch("terok.lib.orchestration.task_runners.restart._launch_cli") as run_cli,
        ):
            capture_stdout(task_restart, project_name, task_id, recreate_if_needed=True)

        run_cli.assert_called_once_with(
            load_project(project_name), task_id, unrestricted=None, debug=True, image=ANY
        )


def test_task_restart_recreate_debug_fails_closed_on_malformed_meta() -> None:
    """A malformed/legacy truthy debug value recreates fully hardened (fail-closed)."""
    project_name = "proj_restart_debug_bad"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)
        update_task_meta(ctx, project_name, task_id, debug="yes")  # not a canonical bool

        runtime_mock = _mock_runtime(_mock_container(state=None))
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._sandbox"),
            patch("terok.lib.orchestration.task_runners.restart._launch_cli") as run_cli,
        ):
            capture_stdout(task_restart, project_name, task_id, recreate_if_needed=True)

        run_cli.assert_called_once_with(
            load_project(project_name), task_id, unrestricted=None, debug=False, image=ANY
        )


def test_task_restart_recreate_asks_about_leaked_credentials_before_the_teardown() -> None:
    """A refused launch question leaves the retained container in place."""
    project_name = "proj_restart_ask_first"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        runtime_mock = _mock_runtime(_mock_container(state="exited"))
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch(
                "terok.lib.orchestration.task_runners.restart.confirm_leaked_credentials",
                side_effect=SystemExit("Launch stopped"),
            ),
            patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox,
            patch("terok.lib.orchestration.task_runners.restart._launch_cli") as run_cli,
            pytest.raises(SystemExit, match="Launch stopped"),
        ):
            task_restart(project_name, task_id, fresh=True)

        sandbox.return_value.rm.assert_not_called()
        run_cli.assert_not_called()


@pytest.mark.parametrize("mode", ["cli", "toad"])
def test_recreation_keeps_the_image_confirmed_before_a_retag(mode: str, tmp_path: Path) -> None:
    """A concurrent rebuild during confirmation must not change the launch or its storage."""
    project_name = "proj_restart_retag"
    runners = "terok.lib.orchestration.task_runners"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name, mode=mode)
        if mode == "toad":
            update_task_meta(ctx, project_name, task_id, web_token="tok")
        retained = _mock_container(state="exited")
        runtime = _mock_runtime(retained, image_id="confirmed")

        def retag(*_args: object) -> None:
            """The project tag now points at an image with an unsupported protocol."""
            runtime.image.return_value = _mock_image("replacement")
            runtime.image.return_value.labels.return_value = {}

        def remove(_ids: list[str]) -> list[Mock]:
            retained.state = None
            return [Mock(removed=True)]

        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime),
            patch(f"{runners}.restart.confirm_leaked_credentials", side_effect=retag) as confirm,
            patch(f"{runners}.restart._sandbox") as sandbox,
            patch(f"{runners}.{mode}._prepare_agent_config", return_value=tmp_path / "config"),
            patch(
                f"{runners}.{mode}.build_task_env_and_volumes", return_value=({}, [], None, None)
            ) as build,
            patch(f"{runners}.{mode}._run_container", side_effect=SystemExit("launched")) as run,
            pytest.raises(SystemExit, match="launched"),
        ):
            sandbox.return_value.rm.side_effect = remove
            task_restart(project_name, task_id, fresh=True)

        sandbox.return_value.rm.assert_called_once_with([retained.id])
        assert run.call_args.kwargs["image"] == "confirmed"
        assert build.call_args.kwargs["roster"] is confirm.call_args.args[1]


def test_task_restart_refuses_before_stopping_a_toad_published_beyond_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A LAN publication without the opt-in is refused before the running container is touched."""
    monkeypatch.delenv("TEROK_ALLOW_CLEARTEXT", raising=False)
    project_name = "proj_restart_toad_lan"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name, mode="toad")
        update_task_meta(
            ctx, project_name, task_id, web_port=8080, web_token="tok", web_bind="0.0.0.0"
        )

        runtime_mock = _mock_runtime(_mock_container(state="running"))
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._stop_running_container") as stop,
            patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox,
            pytest.raises(SystemExit, match="TEROK_ALLOW_CLEARTEXT"),
        ):
            task_restart(project_name, task_id)

        stop.assert_not_called()
        sandbox.return_value.rm.assert_not_called()


@pytest.mark.parametrize("opt_in", [False, True], ids=["refused", "opted-in"])
def test_task_restart_judges_an_unrecorded_toad_publication_before_stopping(
    monkeypatch: pytest.MonkeyPatch, opt_in: bool
) -> None:
    """A record without ``web_bind`` resumes only under the opt-in; a refusal touches nothing."""
    monkeypatch.delenv("TEROK_ALLOW_CLEARTEXT", raising=False)
    if opt_in:
        monkeypatch.setenv("TEROK_ALLOW_CLEARTEXT", "1")
    project_name = "proj_restart_toad_unrecorded"
    restart = "terok.lib.orchestration.task_runners.restart"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name, mode="toad")
        update_task_meta(ctx, project_name, task_id, web_port=8080, web_token="tok")

        runtime_mock = _mock_runtime(_mock_container(state="running"))
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch(f"{restart}._validate_restart_preconditions"),
            patch(f"{restart}._refresh_before_resume"),
            patch(f"{restart}._stop_running_container") as stop,
            patch(f"{restart}._start_and_report_restart", return_value=None) as resume,
            patch(f"{restart}._sandbox") as sandbox,
        ):
            if opt_in:
                capture_stdout(task_restart, project_name, task_id)
            else:
                with pytest.raises(SystemExit, match="--recreate"):
                    task_restart(project_name, task_id)

        assert (stop.called, resume.called) == (opt_in, opt_in)
        sandbox.return_value.rm.assert_not_called()


def test_task_restart_recreate_checks_the_public_host_before_removing_a_toad_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recreation that would publish beyond loopback is refused with the old container kept."""
    monkeypatch.delenv("TEROK_ALLOW_CLEARTEXT", raising=False)
    monkeypatch.setenv("TEROK_PUBLIC_HOST", "lanbox")
    project_name = "proj_recreate_toad_lan"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name, mode="toad")
        update_task_meta(
            ctx, project_name, task_id, web_port=8080, web_token="tok", web_bind="127.0.0.1"
        )

        runtime_mock = _mock_runtime(_mock_container(state="exited"))
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._validate_restart_preconditions"),
            patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox,
            patch("terok.lib.orchestration.task_runners.restart._launch_toad") as run_toad,
            pytest.raises(SystemExit, match="TEROK_ALLOW_CLEARTEXT"),
        ):
            task_restart(project_name, task_id, fresh=True)

        sandbox.return_value.rm.assert_not_called()
        run_toad.assert_not_called()


def test_task_restart_recreate_skips_the_credential_question_under_vault_bypass() -> None:
    """The recreation preflight follows the launch: no vault, no leaked-credential question."""
    project_name = "proj_recreate_bypass"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        runtime_mock = _mock_runtime(_mock_container(state="exited"))
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch(
                "terok.lib.orchestration.task_runners.restart.get_vault_bypass", return_value=True
            ),
            patch(
                "terok.lib.orchestration.task_runners.restart.confirm_leaked_credentials"
            ) as confirm,
            patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox,
            patch("terok.lib.orchestration.task_runners.restart._launch_cli"),
        ):
            sandbox.return_value.rm.return_value = [Mock(removed=True)]
            capture_stdout(task_restart, project_name, task_id, fresh=True)

        confirm.assert_not_called()


def test_task_restart_missing_toad_container_recreates_via_toad_runner() -> None:
    """A gone toad container takes the recreate rung through the toad runner."""
    project_name = "proj_restart_toad_gone"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name, mode="toad")
        update_task_meta(
            ctx, project_name, task_id, web_port=8080, web_token="tok", web_bind="127.0.0.1"
        )

        runtime_mock = _mock_runtime(_mock_container(state=None))
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._sandbox"),
            patch("terok.lib.orchestration.task_runners.restart.assign_web_port"),
            patch("terok.lib.orchestration.task_runners.restart._launch_toad") as run_toad,
            patch("terok.lib.orchestration.task_runners.restart._launch_cli") as run_cli,
        ):
            output = capture_stdout(task_restart, project_name, task_id, recreate_if_needed=True)

        assert "Recreating" in output
        run_toad.assert_called_once_with(
            load_project(project_name), task_id, unrestricted=None, debug=False, image=ANY
        )
        run_cli.assert_not_called()


@pytest.mark.parametrize("interrupted", [False, True])
def test_ensure_task_running_launches_new_task(interrupted: bool) -> None:
    """An interrupted first launch can retry without reissuing checkout permission."""
    project_name = "proj_ensure_launch"
    with project_env(project_config(project_name), project_name=project_name):
        task_id = task_new(project_name)
        grant = load_project(project_name).tasks_root / task_id / WORKSPACE_SEED_PENDING
        if interrupted:
            grant.unlink()

        runtime_mock = _mock_runtime(_mock_container(state=None))
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart.task_run_cli") as run_cli,
        ):
            capture_stdout(
                ensure_task_running, project_name, task_id, mode="cli", unrestricted=True
            )

        run_cli.assert_called_once_with(project_name, task_id, unrestricted=True)
        assert grant.exists() is not interrupted


def test_task_restart_fresh_skips_resume_and_recreates() -> None:
    """``--recreate`` (fresh) tears a healthy running container down and relaunches it."""
    project_name = "proj_restart_fresh"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        container = _mock_container(state="running")
        runtime_mock = _mock_runtime(
            container,
            workspace=load_project(project_name).tasks_root / task_id / WORKSPACE_DANGEROUS_DIRNAME,
        )
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox,
            patch("terok.lib.orchestration.task_runners.restart._launch_cli") as run_cli,
        ):
            sandbox.return_value.rm.return_value = [Mock(removed=True)]
            output = capture_stdout(task_restart, project_name, task_id, fresh=True)

        assert "Recreating" in output
        # Recreate never grants a grace period — the container is
        # destroyed right after, so the stop is an outright kill.
        container.stop.assert_called_once_with(timeout=0)
        container.start.assert_not_called()
        runtime_mock.container.assert_called_with(container.id)
        sandbox.return_value.rm.assert_called_once_with([container.id])
        run_cli.assert_called_once()


def test_task_restart_fresh_survives_wedged_stop() -> None:
    """A stop failure on the recreate rung is a warning, not an abort.

    The container is force-removed on the next step anyway; refusing
    the whole recreate because the stop client timed out would strand
    the operator with a half-stopped container and no relaunch.
    """
    project_name = "proj_restart_fresh_stopfail"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        container = _mock_container(state="running")
        container.stop.side_effect = RuntimeError("podman stop aborted: cleanup wedged")
        runtime_mock = _mock_runtime(
            container,
            workspace=load_project(project_name).tasks_root / task_id / WORKSPACE_DANGEROUS_DIRNAME,
        )
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox,
            patch("terok.lib.orchestration.task_runners.restart._launch_cli") as run_cli,
        ):
            sandbox.return_value.rm.return_value = [Mock(removed=True)]
            output = capture_stdout(task_restart, project_name, task_id, fresh=True)

        assert "Stop did not finish cleanly" in output
        sandbox.return_value.rm.assert_called_once_with([container.id])
        run_cli.assert_called_once()


def test_task_restart_image_drift_warns_and_resumes() -> None:
    """A container on a superseded image is resumed as-is, with a stale-image warning.

    A plain restart keeps a long-running task's container rather than
    upgrading it: it starts the existing container and only warns that
    the image is out of date, pointing at recreate + restart.
    """
    project_name = "proj_restart_drift"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        container_name = f"{project_name}-cli-{task_id}"
        container = _mock_container(state="exited")
        container.login_command.return_value = ["podman", "exec", "-it", container_name, "bash"]
        container.start.side_effect = lambda: setattr(container, "state", "running")
        runtime_mock = _mock_runtime(container)
        rebuilt = _mock_image("img-rebuilt")
        runtime_mock.image.return_value = rebuilt
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox,
            patch("terok.lib.orchestration.task_runners.restart._launch_cli") as run_cli,
        ):
            output = capture_stdout(task_restart, project_name, task_id)

        assert "OUTDATED image" in output
        assert "rebuilt" in output
        assert "--recreate" in output
        container.start.assert_called_once()
        sandbox.return_value.rm.assert_not_called()
        run_cli.assert_not_called()
        assert "Restarted" in output


def test_task_restart_recreate_on_image_drift_upgrades() -> None:
    """``--recreate`` (fresh) tears the container down and relaunches on the new image."""
    project_name = "proj_restart_drift_recreate"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        container = _mock_container(state="exited")
        runtime_mock = _mock_runtime(
            container,
            workspace=load_project(project_name).tasks_root / task_id / WORKSPACE_DANGEROUS_DIRNAME,
        )
        rebuilt = _mock_image("img-rebuilt")
        runtime_mock.image.return_value = rebuilt
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox,
            patch("terok.lib.orchestration.task_runners.restart._launch_cli") as run_cli,
        ):
            sandbox.return_value.rm.return_value = [Mock(removed=True)]
            output = capture_stdout(task_restart, project_name, task_id, fresh=True)

        assert "Recreating" in output
        container.start.assert_not_called()
        sandbox.return_value.rm.assert_called_once_with([container.id])
        run_cli.assert_called_once()


def test_task_restart_headless_start_failure_never_destroys() -> None:
    """A headless container that refuses to start is refused, not torn down.

    The resume-failure fallback must hit the headless refusal *before*
    any teardown — otherwise the container would be removed with nothing
    relaunched into its place (a headless task has no recreate rung).
    """
    project_name = "proj_restart_run_fallback"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name, mode="run")

        container = _mock_container(state="exited")
        container.start.side_effect = RuntimeError("layer missing")
        runtime_mock = _mock_runtime(container)
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox,
        ):
            with pytest.raises(SystemExit, match="never recreated"):
                task_restart(project_name, task_id)

        sandbox.return_value.rm.assert_not_called()


def test_task_restart_headless_ignores_image_drift() -> None:
    """Headless tasks resume on their old image — drift has no recreate rung to take."""
    project_name = "proj_restart_run_drift"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name, mode="run")

        container = _mock_container(state="exited")
        container.start.side_effect = lambda: setattr(container, "state", "running")
        runtime_mock = _mock_runtime(container)
        rebuilt = _mock_image("img-rebuilt")
        runtime_mock.image.return_value = rebuilt
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
        ):
            output = capture_stdout(task_restart, project_name, task_id)

        container.start.assert_called_once()
        assert "Restarted" in output


def test_task_restart_start_failure_falls_back_to_recreate() -> None:
    """When podman refuses to start the container, the ladder recreates instead."""
    project_name = "proj_restart_fallback"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        container = _mock_container(state="exited")
        container.start.side_effect = RuntimeError("layer missing")
        runtime_mock = _mock_runtime(
            container,
            workspace=load_project(project_name).tasks_root / task_id / WORKSPACE_DANGEROUS_DIRNAME,
        )
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox,
            patch("terok.lib.orchestration.task_runners.restart._launch_cli") as run_cli,
        ):
            output = capture_stdout(task_restart, project_name, task_id, recreate_if_needed=True)

        assert "Recreating" in output
        runtime_mock.container.assert_called_with(container.id)
        container.remove_stopped.assert_called_once_with()
        sandbox.return_value.rm.assert_not_called()
        run_cli.assert_called_once()


def test_task_restart_stop_failure_raises() -> None:
    """A RuntimeError from Container.stop surfaces as a user-facing SystemExit."""
    project_name = "proj_restart_stopfail"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        container = _mock_container(state="running")
        container.stop.side_effect = RuntimeError("container locked")
        runtime_mock = _mock_runtime(container)
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
        ):
            with pytest.raises(SystemExit, match="Failed to stop container"):
                task_restart(project_name, task_id)


def test_task_restart_port_unavailable_aborts_before_stopping() -> None:
    """A toad task whose saved web_port is now taken aborts *before* the container is stopped.

    Pins the "validate preconditions before stopping a healthy container"
    safety property: a restart that would fail anyway must not first take
    down a working service.
    """
    project_name = "proj_restart_port"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name, mode="toad")
        update_task_meta(
            ctx, project_name, task_id, web_port=8080, web_token="tok", web_bind="127.0.0.1"
        )

        container = _mock_container(state="running")
        runtime_mock = _mock_runtime(container)
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch(
                "terok.lib.orchestration.task_runners.restart.assign_web_port",
                return_value=9999,  # != saved 8080 → port no longer available
            ),
            patch("terok.lib.orchestration.task_runners.restart.release_web_port") as release,
        ):
            with pytest.raises(SystemExit, match="no longer available"):
                task_restart(project_name, task_id)

        release.assert_called_once_with(project_name, task_id)
        container.stop.assert_not_called()


def test_task_restart_toad_rehydrates_token_and_prints_url() -> None:
    """Restarting a running toad task rehydrates its token and prints the browser URL."""
    project_name = "proj_restart_toad"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name, mode="toad")
        update_task_meta(
            ctx, project_name, task_id, web_port=8080, web_token="sekret", web_bind="127.0.0.1"
        )

        container = _mock_container(state="running")
        runtime_mock = _mock_runtime(container)
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch(
                "terok.lib.orchestration.task_runners.restart.assign_web_port",
                return_value=8080,  # same port → available
            ),
            patch(
                "terok.lib.orchestration.task_runners.restart._rehydrate_toad_token"
            ) as rehydrate,
        ):
            output = capture_stdout(task_restart, project_name, task_id)

        rehydrate.assert_called_once()
        container.stop.assert_called_once()
        container.start.assert_called_once()
        assert "Toad:" in output
        assert "8080" in output


# ── _validate_shield_bundle_version (upgrade-restart gate) ─────────────────


def test_validate_shield_bundle_version_refuses_stale() -> None:
    """A container whose bundle predates this terok is refused before any teardown."""
    from terok.lib.orchestration.task_runners.restart import _validate_shield_bundle_version

    with (
        patch(
            "terok.lib.orchestration.task_runners.restart.resolve_container_shield_version",
            return_value=1,
        ),
        patch("terok.lib.orchestration.task_runners.restart.BUNDLE_VERSION", 15),
        pytest.raises(SystemExit, match="Re-create the task"),
    ):
        _validate_shield_bundle_version("ctr")


def test_validate_shield_bundle_version_passes_current() -> None:
    """A matching bundle version restarts normally (no raise)."""
    from terok.lib.orchestration.task_runners.restart import _validate_shield_bundle_version

    with (
        patch(
            "terok.lib.orchestration.task_runners.restart.resolve_container_shield_version",
            return_value=15,
        ),
        patch("terok.lib.orchestration.task_runners.restart.BUNDLE_VERSION", 15),
    ):
        _validate_shield_bundle_version("ctr")


def test_validate_shield_bundle_version_skips_unreadable() -> None:
    """An unreadable version (unshielded / podman down) is skipped, not blocked."""
    from terok.lib.orchestration.task_runners.restart import _validate_shield_bundle_version

    with patch(
        "terok.lib.orchestration.task_runners.restart.resolve_container_shield_version",
        return_value=None,
    ):
        _validate_shield_bundle_version("ctr")


def test_task_restart_fresh_ignores_stale_bundle() -> None:
    """``--recreate`` is the stale-bundle remedy — the gate must not block it."""
    project_name = "proj_fresh_stale"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        container = _mock_container(state="running")
        runtime_mock = _mock_runtime(
            container,
            workspace=load_project(project_name).tasks_root / task_id / WORKSPACE_DANGEROUS_DIRNAME,
        )
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox,
            patch("terok.lib.orchestration.task_runners.restart._launch_cli") as run_cli,
            patch(
                "terok.lib.orchestration.task_runners.restart.resolve_container_shield_version",
                return_value=1,
            ),
        ):
            sandbox.return_value.rm.return_value = [Mock(removed=True)]
            output = capture_stdout(task_restart, project_name, task_id, fresh=True)

        assert "Recreating" in output
        run_cli.assert_called_once()


def test_task_restart_resume_refuses_stale_bundle_before_stop() -> None:
    """The resume rung gates on the bundle version *before* anything is stopped."""
    project_name = "proj_resume_stale"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)

        container = _mock_container(state="running")
        runtime_mock = _mock_runtime(container)
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch(
                "terok.lib.orchestration.task_runners.restart.resolve_container_shield_version",
                return_value=1,
            ),
            pytest.raises(SystemExit, match="shield bundle"),
        ):
            capture_stdout(task_restart, project_name, task_id)

        container.stop.assert_not_called()
        container.start.assert_not_called()


def test_ensure_running_skips_stale_bundle_gate() -> None:
    """Ensure never disturbs a live container, so it must not gate on the bundle."""
    project_name = "proj_ensure_stale"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)
        container_name = f"{project_name}-cli-{task_id}"

        container = _mock_container(state="running")
        container.login_command.return_value = ["podman", "exec", "-it", container_name, "bash"]
        runtime_mock = _mock_runtime(container)
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch(
                "terok.lib.orchestration.task_runners.restart.resolve_container_shield_version",
                return_value=1,
            ),
        ):
            output = capture_stdout(ensure_task_running, project_name, task_id)

        assert "already running" in output
        container.stop.assert_not_called()


def test_task_restart_resume_refreshes_shield_tiers() -> None:
    """The resume rung recomputes the shield policy bundle before starting."""
    project_name = "proj_resume_refresh"
    with project_env(project_config(project_name), project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)
        container_name = f"{project_name}-cli-{task_id}"

        container = _mock_container(state="exited")
        container.login_command.return_value = ["podman", "exec", "-it", container_name, "bash"]
        container.start.side_effect = lambda: setattr(container, "state", "running")
        runtime_mock = _mock_runtime(container)
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._refresh_shield_tiers") as refresh,
        ):
            capture_stdout(task_restart, project_name, task_id)

        refresh.assert_called_once()
        project_arg, cname_arg, task_dir_arg = refresh.call_args.args
        assert cname_arg == container_name
        assert task_dir_arg == project_arg.tasks_root / str(task_id)
        container.start.assert_called_once()


def test_task_restart_resume_rewrites_the_clearance_mode_before_starting() -> None:
    """A plain restart applies today's ``services.clearance`` through the sidecar.

    The sidecar is the only way the mode reaches the supervisor, and every
    start re-reads it — so the resume rung rewrites it, beside the shield
    tier refresh, before the container is stopped or started.
    """
    project_name = "proj_resume_clearance"
    yaml_text = project_config(project_name) + "services:\n  clearance: mute\n"
    with project_env(yaml_text, project_name=project_name) as ctx:
        task_id = create_task_with_mode(ctx, project_name)
        container_name = f"{project_name}-cli-{task_id}"

        order: list[str] = []
        container = _mock_container(state="running")
        container.login_command.return_value = ["podman", "exec", "-it", container_name, "bash"]
        container.stop.side_effect = lambda **_kw: order.append("stop")
        container.start.side_effect = lambda: setattr(container, "state", "running")
        runtime_mock = _mock_runtime(container)
        with (
            mock_git_config(),
            patch("terok.lib.core.runtime.resolve_runtime", return_value=runtime_mock),
            patch("terok.lib.orchestration.task_runners.restart._refresh_shield_tiers"),
            patch(
                "terok.lib.integrations.sandbox.Sandbox.clearance_refresh",
                autospec=True,
                side_effect=lambda _self, *_a, **_kw: order.append("clearance"),
            ) as refresh,
        ):
            capture_stdout(task_restart, project_name, task_id)

        refresh.assert_called_once()
        assert refresh.call_args.args[1] == container_name
        assert refresh.call_args.kwargs == {"clearance": "mute"}
        assert order[:2] == ["clearance", "stop"]
