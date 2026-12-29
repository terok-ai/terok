# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Retained task containers cannot resume the obsolete writable-input protocol."""

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, call, patch

import pytest

from terok.lib.integrations.sandbox import (
    RuntimeInspectionError,
    WaylandMode,
    WaylandRecreationRequired,
)
from terok.lib.orchestration.task_runners import container, restart
from terok.lib.util.host_cmd import WORKSPACE_DANGEROUS_DIRNAME
from tests.testfs import WORKSPACE_ROOT


@pytest.fixture
def upgrade_task(tmp_path: Path, mock_runtime: MagicMock) -> Iterator[SimpleNamespace]:
    """Isolate restart policy from launch, token and firewall implementation details."""
    project = SimpleNamespace(
        name="protocol-upgrade",
        tasks_root=tmp_path / "tasks",
        shutdown_timeout=10,
        hook_post_stop=None,
        hook_post_start=None,
        is_sealed=False,
        wayland=WaylandMode.NONE,
    )
    mock_runtime.container.return_value.mounts = [
        (str(project.tasks_root / "1" / WORKSPACE_DANGEROUS_DIRNAME), str(WORKSPACE_ROOT))
    ]
    meta = {"mode": "cli", "unrestricted": False, "debug": True, "web_bind": "127.0.0.1"}
    with (
        patch.object(restart, "load_project", return_value=project),
        patch.object(restart, "validate_host_setup"),
        patch.object(restart, "load_task_meta", return_value=(meta, tmp_path / "dossier.json")),
        patch.object(restart, "_validate_restart_preconditions") as preconditions,
        patch.object(container, "require_image_input_protocol") as image_protocol,
        patch.object(restart, "_print_reach_footer"),
        patch.object(restart, "confirm_leaked_credentials"),
        patch.object(restart, "run_hook"),
        patch.object(restart, "_sandbox") as sandbox,
        patch.object(restart, "_launch_lock"),
        patch.object(restart, "_launch_cli") as cli,
        patch.object(restart, "_launch_toad") as toad,
    ):
        image_protocol.return_value.labels = {}
        mock_runtime.container.return_value.removing_id.return_value = None
        sandbox.return_value.rm.return_value = [SimpleNamespace(removed=True)]
        yield SimpleNamespace(
            project=project,
            meta=meta,
            container=mock_runtime.container.return_value,
            sandbox=sandbox.return_value,
            cli=cli,
            toad=toad,
            preconditions=preconditions,
            image_protocol=image_protocol,
        )


def test_unknown_storage_does_not_destroy_retained_container(upgrade_task: SimpleNamespace) -> None:
    """Storage metadata must be usable before the operator loses a running task."""
    task = upgrade_task
    task.container.state = "running"
    task.image_protocol.return_value.labels = {"ai.terok.storage-generations": '{"opencode":-1}'}
    with pytest.raises(SystemExit, match="storage generation"):
        restart.task_restart(task.project.name, "1", fresh=True)
    task.container.stop.assert_not_called()
    task.sandbox.rm.assert_not_called()


@pytest.mark.parametrize("entrypoint", [restart.ensure_task_running, restart.task_restart])
@pytest.mark.parametrize("mode", ["cli", "toad"])
@pytest.mark.parametrize("state", ["running", "exited"])
@pytest.mark.parametrize("obsolete", ["container-env", "image-label"])
@pytest.mark.parametrize("configured_sealed", [False, True])
def test_legacy_interactive_container_requires_explicit_recreation(
    upgrade_task: SimpleNamespace,
    entrypoint,
    mode: str,
    state: str,
    obsolete: str,
    configured_sealed: bool,
) -> None:
    """Plain attach and restart keep legacy containers untouched, including running ones."""
    task = upgrade_task
    task.project.is_sealed = configured_sealed
    task.meta["mode"] = mode
    task.container.state = state
    if obsolete == "container-env":
        task.container.env = {"TEROK_CONTAINER_PROTOCOL": "3"}
    else:
        task.container.image.labels.return_value = {}

    with pytest.raises(restart.RecreationRequired, match="obsolete input protocol") as error:
        entrypoint(task.project.name, "1")
    assert f"terok project build {task.project.name} --refresh-agents" in str(error.value)
    assert f"terok task restart {task.project.name} 1 --recreate" in str(error.value)
    task.image_protocol.assert_not_called()
    task.preconditions.assert_not_called()
    task.container.start.assert_not_called()
    task.container.stop.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()
    task.toad.assert_not_called()


@pytest.mark.parametrize("entrypoint", [restart.ensure_task_running, restart.task_restart])
@pytest.mark.parametrize("state", ["running", "exited"])
def test_legacy_headless_container_is_refused_without_replaying(
    upgrade_task: SimpleNamespace, entrypoint, state: str
) -> None:
    """A headless protocol upgrade neither resumes nor destroys the retained task."""
    task = upgrade_task
    task.meta["mode"] = "run"
    task.container.state = state
    task.container.env = {}

    with pytest.raises(SystemExit, match="obsolete input protocol.*never recreated"):
        entrypoint(task.project.name, "1")

    task.container.start.assert_not_called()
    task.container.stop.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()
    task.toad.assert_not_called()


@pytest.mark.parametrize("backing", ["other-source", "nested-only", "duplicate"])
def test_recreation_warns_about_unverified_workspace_backing(
    upgrade_task: SimpleNamespace,
    tmp_path: Path,
    backing: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Unverified workspace persistence warns without changing the recreation workflow."""
    task = upgrade_task
    task.container.state = "running"
    source, destination = task.container.mounts[0]
    task.container.mounts = {
        "other-source": [(str(tmp_path / "unrelated"), destination)],
        "nested-only": [(source, str(WORKSPACE_ROOT / "child"))],
        "duplicate": [(source, destination), (source, destination)],
    }[backing]

    restart.task_restart(task.project.name, "1", fresh=True)

    task.image_protocol.assert_called_once()
    task.container.stop.assert_called_once_with(timeout=0)
    task.sandbox.rm.assert_called_once_with([task.container.id])
    task.cli.assert_called_once_with(task.project, "1", unrestricted=False, debug=True, image=ANY)
    task.toad.assert_not_called()
    warning = capsys.readouterr().err
    assert "container-only workspace changes" in warning
    assert "discard" in warning


def test_current_running_container_is_not_recreated(upgrade_task: SimpleNamespace) -> None:
    """The secure input protocol preserves the ordinary already-running fast path."""
    task = upgrade_task
    task.container.state = "running"

    restart.ensure_task_running(task.project.name, "1")

    task.container.start.assert_not_called()
    task.container.stop.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()
    task.toad.assert_not_called()


@pytest.mark.parametrize("obsolete", [False, True])
def test_recovery_replaces_only_a_container_that_still_needs_it(
    upgrade_task: SimpleNamespace, obsolete: bool
) -> None:
    """A late Recreate offer neither bounces a recovered task nor spares an obsolete one."""
    task = upgrade_task
    task.container.state = "running"
    if obsolete:
        task.container.env = {"TEROK_CONTAINER_PROTOCOL": "3"}

    restart.ensure_task_running(task.project.name, "1", recreate_if_needed=True)

    task.container.start.assert_not_called()
    if obsolete:
        task.sandbox.rm.assert_called_once_with([task.container.id])
        task.cli.assert_called_once()
    else:
        task.container.stop.assert_not_called()
        task.sandbox.rm.assert_not_called()
        task.cli.assert_not_called()


@pytest.mark.parametrize("fresh", [False, True])
@pytest.mark.parametrize("mode", ["cli", "toad"])
@pytest.mark.parametrize("state", ["running", "exited"])
def test_recreation_requires_replacement_image_before_teardown(
    upgrade_task: SimpleNamespace,
    fresh: bool,
    mode: str,
    state: str,
) -> None:
    """Legacy upgrades and explicit recreation both preflight before touching retained state."""
    task = upgrade_task
    task.meta["mode"] = mode
    task.container.state = state
    if not fresh:
        task.container.env = {}
    task.image_protocol.side_effect = restart.InputProtocolMismatch(
        "Rebuild replacement image first"
    )

    with pytest.raises(SystemExit, match="Rebuild replacement image.*--refresh-agents"):
        restart.task_restart(task.project.name, "1", fresh=fresh, recreate_if_needed=not fresh)

    task.image_protocol.assert_called_once()
    task.preconditions.assert_not_called()
    task.container.start.assert_not_called()
    task.container.stop.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()
    task.toad.assert_not_called()


@pytest.mark.parametrize("mode", ["cli", "toad", "run"])
def test_failed_resume_preserves_container_when_recreation_is_unsafe(
    upgrade_task: SimpleNamespace, mode: str
) -> None:
    """A failed start cannot bypass replacement preflight or the headless replay refusal."""
    task = upgrade_task
    task.meta["mode"] = mode
    task.container.state = "exited"
    task.image_protocol.side_effect = RuntimeError("Rebuild replacement image first")
    expected = "never recreated" if mode == "run" else "Rebuild replacement image"
    with (
        patch.object(restart, "_validate_shield_bundle_version"),
        patch.object(restart, "_refresh_shield_tiers"),
        patch.object(restart, "_refresh_clearance_mode"),
        patch.object(
            restart, "_start_and_report_restart", side_effect=restart.StartFailed("start failed")
        ),
        pytest.raises(SystemExit, match=expected),
    ):
        restart.task_restart(task.project.name, "1", recreate_if_needed=True)

    assert task.image_protocol.call_count == (0 if mode == "run" else 1)
    task.container.stop.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()
    task.toad.assert_not_called()


@pytest.mark.parametrize("entrypoint", [restart.ensure_task_running, restart.task_restart])
@pytest.mark.parametrize("mode", ["cli", "toad", "run"])
def test_wayland_recreation_required_never_removes_the_retained_container(
    upgrade_task: SimpleNamespace, entrypoint, mode: str
) -> None:
    """A changed direct desktop grant requires an explicit recreation, not the fallback."""
    task = upgrade_task
    task.meta["mode"] = mode
    task.container.state = "exited"
    fault = WaylandRecreationRequired("wl-direct recreation required: restore its SELinux policy")
    with (
        patch.object(restart, "_refresh_before_resume"),
        patch("terok.lib.orchestration.task_runners.container._sandbox") as sandbox,
        pytest.raises(SystemExit, match="wl-direct recreation required") as raised,
    ):
        sandbox.return_value.start.side_effect = fault
        entrypoint(task.project.name, "1")

    assert raised.value.__cause__ is fault
    task.image_protocol.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()
    task.toad.assert_not_called()


@pytest.mark.parametrize("mode", ["cli", "toad", "run"])
@pytest.mark.parametrize("state", ["running", "exited"])
@pytest.mark.parametrize("failure", [WaylandRecreationRequired, RuntimeInspectionError])
def test_wayland_preflight_preserves_task_before_any_restart_mutation(
    upgrade_task: SimpleNamespace, mode: str, state: str, failure: type[RuntimeError]
) -> None:
    """Incompatible or unverifiable desktop grants never stop a task or rewrite its inputs."""
    task = upgrade_task
    task.meta["mode"] = mode
    task.container.state = state
    before = task.meta.copy()
    fault = failure("cannot verify desktop access")
    task.sandbox.wayland_preflight.side_effect = fault
    with (
        patch.object(restart, "_refresh_before_resume") as refresh,
        patch.object(restart, "_start_and_report_restart") as start,
        pytest.raises(SystemExit, match="cannot verify desktop access") as raised,
    ):
        restart.task_restart(task.project.name, "1")

    assert raised.value.__cause__ is fault
    assert task.meta == before
    task.sandbox.wayland_preflight.assert_called_once_with(f"{task.project.name}-{mode}-1")
    task.preconditions.assert_not_called()
    refresh.assert_not_called()
    start.assert_not_called()
    task.container.stop.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()
    task.toad.assert_not_called()


def test_resume_protocol_guard_runs_before_mutating_start_inputs(
    upgrade_task: SimpleNamespace, mock_runtime: MagicMock
) -> None:
    """The headless-follow-up guard refuses legacy inputs before any refresh."""
    task = upgrade_task
    task.container.env = {}
    with (
        patch.object(restart, "_validate_shield_bundle_version") as version,
        patch.object(restart, "_refresh_shield_tiers") as tiers,
        patch.object(restart, "_refresh_clearance_mode") as clearance,
        pytest.raises(SystemExit, match="obsolete input protocol") as error,
    ):
        restart._refresh_before_resume(
            task.project, "legacy", task.project.tasks_root / "1", runtime=mock_runtime
        )

    assert isinstance(error.value.__cause__, RuntimeError)
    version.assert_not_called()
    tiers.assert_not_called()
    clearance.assert_not_called()
    task.container.start.assert_not_called()


@pytest.mark.parametrize("legacy", [False, True])
def test_protocol_preflight_reuses_the_resolved_runtime(
    upgrade_task: SimpleNamespace, mock_runtime: MagicMock, legacy: bool
) -> None:
    """Protocol and refresh checks do not repeat expensive runtime resolution."""
    task = upgrade_task
    task.container.state = "exited"
    if legacy:
        task.container.env = {}
    with (
        patch.object(restart._rt, "resolve_runtime", return_value=mock_runtime) as resolve,
        patch.object(restart, "_validate_shield_bundle_version"),
        patch.object(restart, "_refresh_shield_tiers"),
        patch.object(restart, "_refresh_clearance_mode"),
        patch.object(restart, "_start_and_report_restart") as resume,
        patch.object(restart, "_recreate_in_place") as recreate,
    ):
        restart.task_restart(task.project.name, "1", recreate_if_needed=True)

    resolve.assert_called_once_with(task.project)
    assert resume.called is not legacy
    assert recreate.called is legacy
    if legacy:
        task.image_protocol.assert_called_once_with(mock_runtime.image.return_value)


@pytest.mark.parametrize("trigger", ["fallback", "fresh"])
@pytest.mark.parametrize("mode", ["cli", "toad"])
@pytest.mark.parametrize("state", ["running", "exited"])
@pytest.mark.parametrize("configured_sealed", [False, True])
def test_retained_sealed_workspace_recreates_with_warning(
    upgrade_task: SimpleNamespace,
    trigger: str,
    mode: str,
    state: str,
    configured_sealed: bool,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Actual retained storage selects the warning, never a separate workflow gate."""
    task = upgrade_task
    task.project.is_sealed = configured_sealed
    task.meta["mode"] = mode
    task.container.state = state
    task.container.mounts = []
    if trigger != "fresh":
        task.container.env = {}
    restart.task_restart(
        task.project.name, "1", fresh=trigger == "fresh", recreate_if_needed=trigger == "fallback"
    )

    task.image_protocol.assert_called_once()
    task.preconditions.assert_called_once()
    task.container.start.assert_not_called()
    if state == "running":
        task.container.stop.assert_called_once_with(timeout=0)
    else:
        task.container.stop.assert_not_called()
    task.sandbox.rm.assert_called_once_with([task.container.id])
    runner = task.cli if mode == "cli" else task.toad
    other = task.toad if mode == "cli" else task.cli
    runner.assert_called_once_with(task.project, "1", unrestricted=False, debug=True, image=ANY)
    other.assert_not_called()
    warning = capsys.readouterr().err
    assert "container-only workspace changes" in warning
    assert "discard" in warning


@pytest.mark.parametrize("mode", ["cli", "toad"])
def test_failed_resume_recreates_sealed_workspace_with_warning(
    upgrade_task: SimpleNamespace, mode: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed start follows the same recreation fallback for sealed and shared storage."""
    task = upgrade_task
    task.meta["mode"] = mode
    task.container.state = "exited"
    task.container.mounts = []
    with (
        patch.object(restart, "_refresh_before_resume"),
        patch.object(
            restart, "_start_and_report_restart", side_effect=restart.StartFailed("start failed")
        ),
    ):
        restart.task_restart(task.project.name, "1", recreate_if_needed=True)

    task.image_protocol.assert_called_once()
    task.container.stop.assert_not_called()
    task.container.remove_stopped.assert_called_once_with()
    task.sandbox.rm.assert_not_called()
    runner = task.cli if mode == "cli" else task.toad
    other = task.toad if mode == "cli" else task.cli
    runner.assert_called_once_with(task.project, "1", unrestricted=False, debug=True, image=ANY)
    other.assert_not_called()
    warning = capsys.readouterr().err
    assert "container-only workspace changes" in warning
    assert "discard" in warning


def test_failed_resume_cannot_force_remove_a_late_recovery(upgrade_task: SimpleNamespace) -> None:
    """The same container can start between the final inspection and removal."""
    task = upgrade_task
    task.container.state = "exited"
    task.container.remove_stopped.side_effect = RuntimeError("container is running")
    with (
        patch.object(restart, "_refresh_before_resume"),
        patch.object(
            restart, "_start_and_report_restart", side_effect=restart.StartFailed("start failed")
        ),
        pytest.raises(SystemExit, match="container is running"),
    ):
        restart.task_restart(task.project.name, "1", recreate_if_needed=True)

    task.container.remove_stopped.assert_called_once_with()
    task.container.stop.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()


@pytest.mark.parametrize("state", ["running", "exited"])
@pytest.mark.parametrize("bounce", [False, True])
def test_current_sealed_container_can_still_resume(
    upgrade_task: SimpleNamespace, state: str, bounce: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """Nondestructive attach or resume needs no discarded-workspace warning."""
    task = upgrade_task
    task.container.state = state
    task.container.mounts = []
    entrypoint = restart.task_restart if bounce else restart.ensure_task_running
    with (
        patch.object(restart, "_refresh_before_resume"),
        patch.object(restart, "_start_and_report_restart") as resume,
    ):
        entrypoint(task.project.name, "1")

    assert resume.called is (bounce or state == "exited")
    task.image_protocol.assert_not_called()
    assert task.container.stop.call_count == int(bounce and state == "running")
    task.sandbox.rm.assert_not_called()
    assert "container-only workspace changes" not in capsys.readouterr().err


@pytest.mark.parametrize("stage", ["container", "image", "missing-image"])
@pytest.mark.parametrize("fresh", [False, True])
def test_uncertain_inspection_never_authorizes_recreation(
    upgrade_task: SimpleNamespace, stage: str, fresh: bool
) -> None:
    """Inspection failure and unavailable images are not confirmed obsolete protocols."""
    task = upgrade_task
    task.container.state = "exited"
    if stage == "container":
        task.container.state = None  # The old display probe falsely suggested absence.
        task.container.inspect.side_effect = RuntimeInspectionError("inspection failed")
    elif stage == "image":
        task.container.image.inspect.side_effect = RuntimeInspectionError("inspection failed")
    else:
        task.container.image = None

    with pytest.raises(SystemExit, match="inspection failed|originating image"):
        restart.task_restart(task.project.name, "1", fresh=fresh)

    task.image_protocol.assert_not_called()
    task.preconditions.assert_not_called()
    task.container.start.assert_not_called()
    task.container.stop.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()
    task.toad.assert_not_called()


@pytest.mark.parametrize("mode", ["cli", "toad"])
@pytest.mark.parametrize("inspectable", [False, True])
def test_explicit_recreation_finishes_interrupted_removal(upgrade_task, mode, inspectable):
    """Missing layers do not strand a task with a confirmed removal in progress."""
    task = upgrade_task
    task.meta["mode"] = mode
    task.container.state = "removing"
    task.container.id = "a" * 64
    task.container.removing_id.return_value = task.container.id
    if not inspectable:
        task.container.inspect.side_effect = RuntimeInspectionError("layer not known")

    restart.task_restart(task.project.name, "1", fresh=True)

    task.image_protocol.assert_called_once()
    task.container.stop.assert_not_called()
    task.container.start.assert_not_called()
    task.sandbox.rm.assert_called_once_with([task.container.id])
    getattr(task, mode).assert_called_once()


@pytest.mark.parametrize("current", [None, "b" * 64])
def test_pending_removal_must_still_match_after_preflight(upgrade_task, current):
    """A changed identity or state under the launch lock invalidates recovery."""
    task = upgrade_task
    task.container.inspect.side_effect = RuntimeInspectionError("layer not known")
    task.container.removing_id.side_effect = ["a" * 64, current]
    with pytest.raises(SystemExit, match="changed during restart"):
        restart.task_restart(task.project.name, "1", fresh=True)
    task.image_protocol.assert_called_once()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()


@pytest.mark.parametrize("entrypoint", [restart.task_restart, restart.ensure_task_running])
@pytest.mark.parametrize("conditional", [False, True])
def test_only_explicit_recreate_can_recover_removal(upgrade_task, entrypoint, conditional):
    """Neither attach nor conditional replacement recovers an uninspectable container."""
    task = upgrade_task
    task.container.inspect.side_effect = RuntimeInspectionError("layer not known")
    task.container.removing_id.return_value = "a" * 64
    with pytest.raises(SystemExit, match="layer not known"):
        entrypoint(task.project.name, "1", recreate_if_needed=conditional)
    task.container.removing_id.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()


def test_conditional_recreate_never_finishes_an_inspectable_removal(upgrade_task):
    """Even a readable container in Removing state requires explicit recreation."""
    task = upgrade_task
    task.container.state = "removing"
    task.container.env = {}
    with pytest.raises(SystemExit, match="being removed"):
        restart.task_restart(task.project.name, "1", recreate_if_needed=True)
    task.container.start.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()


def test_recovery_never_replays_headless_task(upgrade_task):
    """A missing layer cannot grant permission to replay a headless prompt."""
    task = upgrade_task
    task.meta["mode"] = "run"
    task.container.inspect.side_effect = RuntimeInspectionError("layer not known")
    task.container.removing_id.return_value = "a" * 64
    with pytest.raises(SystemExit, match="layer not known"):
        restart.task_restart(task.project.name, "1", fresh=True)
    task.container.removing_id.assert_not_called()
    task.sandbox.rm.assert_not_called()


def test_recreation_retries_timeout_once_by_id(upgrade_task):
    """An interrupted teardown may succeed on a second removal of the same ID."""
    task = upgrade_task
    task.container.state = "exited"
    task.container.id = "a" * 64
    task.sandbox.rm.side_effect = [
        [SimpleNamespace(removed=False, timed_out=True, error="timed out")],
        [SimpleNamespace(removed=True)],
    ]
    restart.task_restart(task.project.name, "1", fresh=True)
    assert task.sandbox.rm.call_args_list == [call([task.container.id])] * 2
    task.cli.assert_called_once()


@pytest.mark.parametrize("timeout", [False, True])
def test_failed_removal_prevents_launch(upgrade_task, timeout):
    """A refusal or an exhausted retry surfaces the removal error, not a name collision."""
    task = upgrade_task
    task.container.state = "exited"
    reason = "timed out after 120s" if timeout else "storage busy"
    task.sandbox.rm.return_value = [SimpleNamespace(removed=False, timed_out=timeout, error=reason)]
    with pytest.raises(SystemExit, match=reason) as caught:
        restart.task_restart(task.project.name, "1", fresh=True)
    assert task.container.id in str(caught.value)
    assert task.sandbox.rm.call_count == (2 if timeout else 1)
    task.cli.assert_not_called()
    task.toad.assert_not_called()


def test_recreation_aborts_on_final_inspection_failure(
    upgrade_task: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unreadable final snapshot aborts independently of the workspace warning policy."""
    task = upgrade_task
    task.container.state = "running"
    task.container.env = {}
    observed = task.container.inspect()
    task.container.inspect.side_effect = [observed, RuntimeInspectionError("inspection failed")]

    with pytest.raises(SystemExit, match="inspection failed"):
        restart.task_restart(task.project.name, "1", recreate_if_needed=True)

    task.container.stop.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()
    task.toad.assert_not_called()
    assert "container-only workspace changes" not in capsys.readouterr().err


@pytest.mark.parametrize("initial", ["absent", "obsolete", "failed-start"])
def test_conditional_replacement_rechecks_the_target(upgrade_task, initial):
    """A competing launch or a recovered start invalidates fallback permission."""
    task = upgrade_task
    task.container.state = "running"
    current = task.container.inspect()
    previous = {
        "absent": None,
        "obsolete": replace(current, id="old-container", env={}),
        "failed-start": replace(current, state="exited"),
    }[initial]
    task.container.inspect.side_effect = [previous, current]
    with (
        patch.object(restart, "_refresh_before_resume"),
        patch.object(restart, "_podman_start", side_effect=restart.StartFailed("start failed")),
        pytest.raises(SystemExit, match="changed during restart"),
    ):
        restart.task_restart(task.project.name, "1", recreate_if_needed=True)
    task.container.stop.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()


def test_recreation_warns_from_final_workspace_snapshot(
    upgrade_task: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    """Lost backing in the final snapshot changes the warning, not the recreation workflow."""
    task = upgrade_task
    task.container.state = "running"
    task.container.env = {}
    observed = task.container.inspect()
    task.container.inspect.side_effect = [observed, replace(observed, mounts=())]

    restart.task_restart(task.project.name, "1", recreate_if_needed=True)

    task.container.stop.assert_called_once_with(timeout=0)
    task.sandbox.rm.assert_called_once_with([task.container.id])
    task.cli.assert_called_once_with(task.project, "1", unrestricted=False, debug=True, image=ANY)
    task.toad.assert_not_called()
    warning = capsys.readouterr().err
    assert "container-only workspace changes" in warning
    assert "discard" in warning


@pytest.mark.parametrize("entrypoint", [restart.task_restart, restart.ensure_task_running])
@pytest.mark.parametrize("missing", [False, True])
def test_plain_resume_never_replaces_missing_or_failed_container(upgrade_task, entrypoint, missing):
    """Only explicit authorization allows either fallback, even in unattended mode."""
    task = upgrade_task
    task.container.state = None if missing else "exited"
    with (
        patch.object(restart, "_refresh_before_resume"),
        patch.object(
            restart, "_start_and_report_restart", side_effect=restart.StartFailed("failed")
        ),
        pytest.raises(restart.RecreationRequired, match="--recreate"),
    ):
        entrypoint(task.project.name, "1")
    task.image_protocol.assert_not_called()
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()


def test_fallback_does_not_replace_after_post_start_error(upgrade_task):
    """A policy or post-start hook failure is not a failed container start."""
    task = upgrade_task
    task.container.state = "exited"
    with (
        patch.object(restart, "_refresh_before_resume"),
        patch.object(restart, "_podman_start"),
        patch.object(restart, "_assert_running"),
        patch.object(restart, "run_hook", side_effect=SystemExit("post-start failure")),
        pytest.raises(SystemExit, match="post-start failure"),
    ):
        restart.task_restart(task.project.name, "1", recreate_if_needed=True)
    task.sandbox.rm.assert_not_called()
    task.cli.assert_not_called()
