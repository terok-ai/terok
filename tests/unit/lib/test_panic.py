# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Emergency shutdown never depends on untrusted task telemetry."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from terok.lib.domain import panic
from terok.lib.integrations.sandbox import RuntimeContainer


@pytest.fixture
def emergency(monkeypatch, tmp_path):
    """Replace host services and runtime operations with independent test doubles."""
    runtime = MagicMock()
    runtime.inventory.return_value = []
    monkeypatch.setattr(panic, "PodmanRuntime", lambda: runtime)
    monkeypatch.setattr(panic, "core_state_dir", lambda: tmp_path)
    for name in ("_kill_supervisors", "_stop_host_vault_services", "_stop_vault", "_raise_shield"):
        monkeypatch.setattr(panic, name, MagicMock(return_value=[]))
    return runtime


def _container(root, name="task", state="running", **annotations):
    """Make a runtime row with trusted annotations but no task metadata on disk."""
    return RuntimeContainer(
        id=("a" if name == "task" else "b") * 64,
        name=name,
        state=state,
        annotations={
            panic._DOSSIER_ANNOTATION: str(root / "projects" / "p" / "tasks" / "1_dossier.json"),
            **annotations,
        },
    )


def test_kills_live_containers_without_task_files(emergency, tmp_path):
    """Missing sidecars and corrupt task status cannot hide runtime containers."""
    (tmp_path / "work-status.yml").write_text("message: 2026-99-99")
    running = _container(tmp_path)
    paused = _container(tmp_path, "paused", "paused")
    emergency.inventory.return_value = [running, paused, _container(tmp_path, "old", "exited")]
    result = panic.execute_panic()
    assert result.total_running == 2
    assert sorted(result.containers_stopped) == ["paused", "task"]
    assert not result.has_errors
    assert {c.args[0] for c in emergency.force_stop.call_args_list} == {running.id, paused.id}
    assert panic.is_panicked()
    panic.clear_panic_lock()
    assert not panic.is_panicked()


@pytest.mark.parametrize(
    "suffix", ["foreign", "projects/p/tasks/../evil", "projects/../tasks/1_dossier.json"]
)
def test_does_not_kill_unrelated_containers(emergency, tmp_path, suffix):
    """Do not guess ownership from a container name or a foreign annotation."""
    target = _container(tmp_path)
    target.annotations[panic._DOSSIER_ANNOTATION] = str(tmp_path / suffix)
    emergency.inventory.return_value = [target]
    assert panic.execute_panic().total_running == 0
    emergency.force_stop.assert_not_called()


def test_each_failure_is_independent(emergency, tmp_path, monkeypatch):
    """A broken interlock, vault, supervisor or shield never prevents a kill."""
    emergency.inventory.return_value = [_container(tmp_path, **{panic._SHIELD_ANNOTATION: "bad"})]
    for name in ("_write_panic_lock", "_stop_vault", "_kill_supervisors", "_raise_shield"):
        monkeypatch.setattr(panic, name, MagicMock(side_effect=SystemExit(name)))
    result = panic.execute_panic()
    assert result.containers_stopped == ["task"]
    assert result.lock_error
    assert result.vault_error
    assert result.supervisor_errors
    assert result.shield_errors
    assert result.has_errors
    report = panic.format_panic_report(result)
    assert "Containers killed: 1" in report
    assert "panic marker:" in report
    assert "--clear does not wait for or cancel it" in report


def test_inventory_failure_does_not_skip_global_shutdown(emergency):
    """Runtime failure is visible while host-side access is still cut."""
    emergency.inventory.side_effect = OSError("runtime unavailable")
    result = panic.execute_panic()
    assert result.discovery_error == "runtime unavailable"
    panic._kill_supervisors.assert_called_once()
    panic._stop_host_vault_services.assert_called_once()
    panic._stop_vault.assert_called_once()
    assert panic.is_panicked()


def test_host_signer_shutdown_does_not_wait_for_container_supervisors(emergency, monkeypatch):
    """A stuck supervisor manager cannot suppress the independent vault-service stop."""
    release = threading.Event()
    monkeypatch.setattr(panic, "_PANIC_TIMEOUT_S", 0.1)
    monkeypatch.setattr(panic, "_kill_supervisors", lambda: release.wait(5))
    panic._stop_host_vault_services.return_value = [("terok-vault.slice", None)]
    try:
        result = panic.execute_panic()
        assert result.supervisors_killed == ["terok-vault.slice"]
        assert result.supervisor_errors[0][0] == "*"
    finally:
        release.set()


def test_host_signer_stop_failure_is_identified(emergency):
    """Report host-service shutdown failure separately from container supervisors."""
    panic._stop_host_vault_services.side_effect = RuntimeError("manager unavailable")
    result = panic.execute_panic()
    assert result.supervisor_errors == [("host-vault", "manager unavailable")]


@pytest.mark.parametrize("exception", [OSError, TimeoutError, RuntimeError, SystemExit])
@pytest.mark.parametrize(
    ("action", "field"),
    [
        ("_stop_vault", "vault_error"),
        ("_write_panic_lock", "lock_error"),
        ("inventory", "discovery_error"),
    ],
)
def test_empty_exception_message_is_still_a_reported_failure(
    emergency: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    field: str,
    exception: type[BaseException],
) -> None:
    """Silent exceptions still make panic fail visibly instead of reporting success."""
    if action == "inventory":
        emergency.inventory.side_effect = exception()
    else:
        monkeypatch.setattr(panic, action, MagicMock(side_effect=exception()))

    result = panic.execute_panic()

    assert getattr(result, field) == exception.__name__
    assert result.has_errors
    assert exception.__name__ in panic.format_panic_report(result)


@pytest.mark.parametrize("absolute", [False, True])
def test_raise_shield_refuses_invalid_annotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, absolute: bool
) -> None:
    """Relative paths and unrelated directories cannot select a quarantine manager."""
    manager = MagicMock()
    monkeypatch.setattr("terok.lib.integrations.sandbox.ShieldManager", manager)
    state_dir = tmp_path / "other" if absolute else Path("relative") / "shield"
    target = _container(tmp_path, **{panic._SHIELD_ANNOTATION: str(state_dir)})

    with pytest.raises(ValueError, match="Invalid shield state directory"):
        panic._raise_shield(target)

    manager.assert_not_called()


def test_raise_shield_quarantines_exact_runtime_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The validated shield directory selects its parent and the immutable runtime ID."""
    manager = MagicMock()
    monkeypatch.setattr("terok.lib.integrations.sandbox.ShieldManager", manager)
    target = _container(tmp_path, **{panic._SHIELD_ANNOTATION: str(tmp_path / "shield")})

    panic._raise_shield(target)

    manager.assert_called_once_with(tmp_path)
    manager.return_value.quarantine.assert_called_once_with(target.id)


def test_kill_and_quarantine_successes_are_both_collected(
    emergency: MagicMock, tmp_path: Path
) -> None:
    """One container's independent shutdown actions both appear in the final report."""
    target = _container(tmp_path, **{panic._SHIELD_ANNOTATION: str(tmp_path / "shield")})
    emergency.inventory.return_value = [target]

    result = panic.execute_panic()

    assert result.containers_stopped == [target.name]
    assert result.shields_raised == [target.name]
    assert not result.has_errors


def test_expired_discovery_does_not_start_more_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Targets discovered at the overall deadline are explicit failures, not new work."""
    target = _container(tmp_path)
    start = MagicMock()
    monkeypatch.setattr(panic.time, "monotonic", lambda: 1.0)

    errors = panic._start_container_shutdown(MagicMock(), [target], start, 1.0)

    assert errors == [(target.name, "deadline expired before kill")]
    start.assert_not_called()


def test_one_kill_failure_does_not_skip_another(emergency, tmp_path):
    """Each container gets its own shutdown attempt."""
    emergency.inventory.return_value = [_container(tmp_path), _container(tmp_path, "other")]

    def stop(container_id, **_kwargs):
        if container_id.startswith("a"):
            raise OSError("cannot stop")

    emergency.force_stop.side_effect = stop
    result = panic.execute_panic()
    assert result.containers_stopped == ["other"]
    assert result.container_stop_errors == [("task", "cannot stop")]


def test_hung_actions_have_one_deadline(emergency, tmp_path, monkeypatch):
    """A wedged helper neither postpones kills nor mutates the result after return."""
    release = threading.Event()
    emergency.inventory.return_value = [_container(tmp_path)]
    monkeypatch.setattr(panic, "_PANIC_TIMEOUT_S", 0.1)
    monkeypatch.setattr(panic, "_stop_vault", lambda: release.wait(5))
    started = time.monotonic()
    try:
        result = panic.execute_panic()
        assert time.monotonic() - started < 2
        assert result.containers_stopped == ["task"]
        assert "timed out" in result.vault_error
        assert not result.vault_stopped
    finally:
        release.set()
    assert not result.vault_stopped


def test_supervisor_partial_failure_is_reported(emergency, monkeypatch):
    """Preserve the per-supervisor success and failure rows."""
    monkeypatch.setattr(
        panic._kill_supervisors, "return_value", [("first", None), ("second", "refused")]
    )
    result = panic.execute_panic()
    assert result.supervisors_killed == ["first"]
    assert result.supervisor_errors == [("second", "refused")]


@pytest.mark.parametrize("state", ["stopping", "restarting"])
def test_transitional_live_states_are_also_killed(emergency, tmp_path, state):
    """An earlier graceful stop must not buy an untrusted task extra time."""
    emergency.inventory.return_value = [_container(tmp_path, state=state)]
    assert panic.execute_panic().containers_stopped == ["task"]


@pytest.mark.parametrize("message", ["cannot start worker", ""])
def test_worker_start_failure_does_not_skip_other_actions(
    emergency: MagicMock, monkeypatch: pytest.MonkeyPatch, message: str
) -> None:
    """Thread resource failures are per-action errors rather than aborting panic."""
    original = threading.Thread.start

    def start(thread):
        if thread.name == "panic-vault-":
            raise RuntimeError(message)
        original(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    result = panic.execute_panic()
    assert result.vault_error == (message or "RuntimeError")
    assert result.has_errors
    panic._kill_supervisors.assert_called_once()
    emergency.inventory.assert_called_once()
    assert panic.is_panicked()
