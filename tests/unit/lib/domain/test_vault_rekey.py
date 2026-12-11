# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for the rekey pre-flight domain module.

The holder scan runs against a fake ``/proc`` built in ``tmp_path``
(pid directories with ``fd/`` symlinks and ``cmdline`` files), the
fleet enumeration against patched project/task queries — no live
podman, no real signals: ``os.kill`` is recorded, never delivered.
"""

from __future__ import annotations

import os
import signal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from terok.lib.domain import vault_rekey
from terok.lib.domain.vault_rekey import (
    DbHolder,
    RunningTask,
    find_db_holders,
    find_running_tasks,
    restart_tasks_after_rekey,
    stop_tasks_for_rekey,
    terminate_stale_holders,
    wait_for_db_release,
)

_SUPERVISOR_ARGV = (
    b"/usr/bin/python\0-P\0-m\0terok_sandbox\0supervise-child\0vault\0abc123"
    b"\0/home/op/.local/share/terok/sandbox/sidecar/alpaka-fedora-cli-v78t0.json\0"
)
_FOREIGN_ARGV = b"/usr/bin/sqlitebrowser\0/home/op/creds.db\0"
_VAULT_CGROUP = "0::/terok.slice/terok-vault.slice/external-signer.service\n"


@pytest.fixture
def fake_vault(tmp_path: Path) -> SimpleNamespace:
    """A cfg stand-in whose ``db_path`` points into ``tmp_path``."""
    db_path = tmp_path / "vault" / "credentials.db"
    db_path.parent.mkdir(parents=True)
    db_path.touch()
    return SimpleNamespace(db_path=db_path)


@pytest.fixture
def fake_proc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty fake ``/proc`` the scan walks instead of the real one."""
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "locks").write_text("")
    monkeypatch.setattr(vault_rekey, "_PROC", proc)
    return proc


def _add_process(
    proc: Path,
    pid: int,
    *,
    cmdline: bytes,
    holds: Path | None = None,
    cgroup: str | None = None,
    uid: int | None = None,
) -> None:
    """Materialise one fake process, optionally holding *holds* open."""
    pid_dir = proc / str(pid)
    (pid_dir / "fd").mkdir(parents=True)
    (pid_dir / "cmdline").write_bytes(cmdline)
    real_uid = os.getuid() if uid is None else uid
    (pid_dir / "status").write_text(f"Uid:\t{real_uid}\t{real_uid}\t{real_uid}\t{real_uid}\n")
    if cgroup is not None:
        (pid_dir / "cgroup").write_text(cgroup)
    if holds is not None:
        (pid_dir / "fd" / "4").symlink_to(holds)


def _add_lock(proc: Path, pid: int, path: Path, *, waiting: bool = False) -> None:
    """Record the kernel-style identity of one locked database or sidecar."""
    info = path.stat()
    identity = f"{os.major(info.st_dev):x}:{os.minor(info.st_dev):x}:{info.st_ino}"
    with (proc / "locks").open("a") as output:
        output.write(f"1: {'-> ' if waiting else ''}POSIX ADVISORY READ {pid} {identity} 128 128\n")


class TestFindDbHolders:
    """The ``/proc`` fd scan — ground truth for "is the rekey possible"."""

    def test_finds_supervisor_holding_the_db(
        self, fake_proc: Path, fake_vault: SimpleNamespace
    ) -> None:
        """A supervisor-family argv holding the DB file is an owned holder."""
        _add_process(fake_proc, 4242, cmdline=_SUPERVISOR_ARGV, holds=fake_vault.db_path)

        holders = find_db_holders(fake_vault)

        assert [(h.pid, h.owned) for h in holders] == [(4242, True)]
        assert "supervise-child" in holders[0].cmdline

    def test_supervise_child_gets_a_concise_summary(
        self, fake_proc: Path, fake_vault: SimpleNamespace
    ) -> None:
        """The listing line collapses to ``pid · service · task``, not the 200-char argv."""
        _add_process(fake_proc, 4242, cmdline=_SUPERVISOR_ARGV, holds=fake_vault.db_path)

        holder = find_db_holders(fake_vault)[0]

        assert holder.service == "vault"
        assert holder.task_label == "alpaka-fedora-cli-v78t0"
        assert holder.summary == "pid 4242 · vault · alpaka-fedora-cli-v78t0"

    def test_foreign_holder_summary_keeps_full_argv(
        self, fake_proc: Path, fake_vault: SimpleNamespace
    ) -> None:
        """A non-supervise-child holder has no service, so its summary stays identifiable."""
        _add_process(fake_proc, 99, cmdline=_FOREIGN_ARGV, holds=fake_vault.db_path)

        holder = find_db_holders(fake_vault)[0]

        assert holder.service is None
        assert holder.summary == str(holder)
        assert "sqlitebrowser" in holder.summary

    @pytest.mark.parametrize("suffix", ["-wal", "-shm"])
    def test_sqlite_sidecar_counts_as_holding(
        self, fake_proc: Path, fake_vault: SimpleNamespace, suffix: str
    ) -> None:
        """SQLite refuses the journal-mode switch over a held sidecar too."""
        sidecar = fake_vault.db_path.with_name(fake_vault.db_path.name + suffix)
        sidecar.touch()
        _add_process(fake_proc, 77, cmdline=_SUPERVISOR_ARGV, holds=sidecar)

        assert [h.pid for h in find_db_holders(fake_vault)] == [77]

    def test_foreign_process_is_reported_not_owned(
        self, fake_proc: Path, fake_vault: SimpleNamespace
    ) -> None:
        """A non-terok argv is listed so the operator sees it — but never ``owned``."""
        _add_process(fake_proc, 99, cmdline=_FOREIGN_ARGV, holds=fake_vault.db_path)

        holders = find_db_holders(fake_vault)

        assert [(h.pid, h.owned) for h in holders] == [(99, False)]

    @pytest.mark.parametrize(
        "invocation",
        [b"terok", b"terok-sandbox", b"python\0-m\0terok", b"python\0-m\0terok_sandbox"],
    )
    def test_host_signer_requires_service_stop_not_a_stale_pid_kill(
        self, fake_proc: Path, fake_vault: SimpleNamespace, invocation: bytes
    ) -> None:
        """Standalone signers are managed services, never orphaned task supervisors."""
        _add_process(
            fake_proc,
            55,
            cmdline=invocation + b"\0ssh\0serve\0",
            holds=fake_vault.db_path,
        )

        holder = find_db_holders(fake_vault)[0]

        assert not holder.owned
        assert holder.service == "host SSH signer"
        assert holder.summary == "pid 55 · host SSH signer"
        with (
            patch.object(vault_rekey, "wait_for_db_release", return_value=(holder,)),
            patch.object(vault_rekey.os, "kill") as kill,
        ):
            assert terminate_stale_holders([holder], fake_vault) == (holder,)
        kill.assert_not_called()

    @pytest.mark.parametrize("invocation", [b"external-vault-launcher\0", b"terok\0ssh\0serve\0"])
    def test_vault_slice_blocks_rekey_without_readable_fds(
        self, fake_proc: Path, fake_vault: SimpleNamespace, invocation: bytes
    ) -> None:
        """Hardened signers hide their FDs; exact kernel locks remain observable."""
        _add_process(fake_proc, 66, cmdline=invocation, cgroup=_VAULT_CGROUP)
        _add_lock(fake_proc, 66, fake_vault.db_path)

        with patch.object(vault_rekey, "_holds_db_files", return_value=None) as inspect_fds:
            holders = find_db_holders(fake_vault)

        assert [(h.pid, h.owned, h.service) for h in holders] == [(66, False, "host vault service")]
        inspect_fds.assert_not_called()

    @pytest.mark.parametrize("holds_other_db", [False, True])
    @pytest.mark.parametrize("locks_available", [False, True])
    def test_readable_unrelated_service_does_not_veto_rekey(
        self,
        fake_proc: Path,
        fake_vault: SimpleNamespace,
        holds_other_db: bool,
        locks_available: bool,
    ) -> None:
        """A visible empty or unrelated FD set is not a holder of this vault."""
        other_db = fake_vault.db_path.with_name("other.db")
        other_db.touch()
        _add_process(
            fake_proc,
            66,
            cmdline=_FOREIGN_ARGV,
            cgroup=_VAULT_CGROUP,
            holds=other_db if holds_other_db else None,
        )
        if holds_other_db:
            _add_lock(fake_proc, 66, other_db)
        if not locks_available:
            (fake_proc / "locks").unlink()

        assert find_db_holders(fake_vault) == ()

    @pytest.mark.parametrize("holds_other_db", [False, True])
    def test_lock_evidence_distinguishes_hardened_unrelated_services(
        self, fake_proc: Path, fake_vault: SimpleNamespace, holds_other_db: bool
    ) -> None:
        """Unobservable FDs do not hide the absence of a WAL lock on this DB."""
        _add_process(fake_proc, 66, cmdline=_FOREIGN_ARGV, cgroup=_VAULT_CGROUP)
        if holds_other_db:
            other_db = fake_vault.db_path.with_name("other.db")
            other_db.touch()
            _add_lock(fake_proc, 66, other_db)

        with patch.object(vault_rekey, "_holds_db_files", return_value=None):
            assert find_db_holders(fake_vault) == ()

    @pytest.mark.parametrize("lock_evidence", ["missing", "malformed", "unknown_owner"])
    def test_unobservable_managed_service_remains_a_conservative_blocker(
        self, fake_proc: Path, fake_vault: SimpleNamespace, lock_evidence: str
    ) -> None:
        """Only losing both FD and kernel-lock evidence requires a slice-only veto."""
        _add_process(fake_proc, 66, cmdline=_FOREIGN_ARGV, cgroup=_VAULT_CGROUP)
        if lock_evidence == "missing":
            (fake_proc / "locks").unlink()
        elif lock_evidence == "malformed":
            (fake_proc / "locks").write_text("unparseable\n")
        else:
            _add_lock(fake_proc, -1, fake_vault.db_path)

        with patch.object(vault_rekey, "_holds_db_files", return_value=None):
            holders = find_db_holders(fake_vault)

        assert [(h.pid, h.owned) for h in holders] == [(66, False)]

    @pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
    def test_exact_database_and_sidecar_lock_owners_are_found(
        self, fake_proc: Path, fake_vault: SimpleNamespace, suffix: str
    ) -> None:
        """Kernel lock identity matches the target inode, including SQLite sidecars."""
        path = fake_vault.db_path.with_name(fake_vault.db_path.name + suffix)
        path.touch()
        _add_process(fake_proc, 66, cmdline=_FOREIGN_ARGV, cgroup=_VAULT_CGROUP)
        _add_lock(fake_proc, 66, path)

        assert [h.pid for h in find_db_holders(fake_vault)] == [66]

    def test_waiting_lock_request_is_not_a_held_lock(
        self, fake_proc: Path, fake_vault: SimpleNamespace
    ) -> None:
        """The kernel's arrow-prefixed waiter entries do not identify current holders."""
        _add_process(fake_proc, 66, cmdline=_FOREIGN_ARGV, cgroup=_VAULT_CGROUP)
        _add_lock(fake_proc, 66, fake_vault.db_path, waiting=True)

        assert find_db_holders(fake_vault) == ()

    def test_same_user_is_read_from_status_not_proc_directory_owner(
        self, fake_proc: Path, fake_vault: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Hardening may alter procfs ownership without changing the process's UID."""
        _add_process(fake_proc, 66, cmdline=_FOREIGN_ARGV, cgroup=_VAULT_CGROUP)
        _add_lock(fake_proc, 66, fake_vault.db_path)
        original_stat = Path.stat

        def stat(path: Path, *args, **kwargs):
            if path == fake_proc / "66":
                return SimpleNamespace(st_uid=0)
            return original_stat(path, *args, **kwargs)

        monkeypatch.setattr(Path, "stat", stat)

        assert [(h.pid, h.service) for h in find_db_holders(fake_vault)] == [
            (66, "host vault service")
        ]

    def test_colon_in_cgroup_unit_name_preserves_slice_membership(
        self, fake_proc: Path, fake_vault: SimpleNamespace
    ) -> None:
        """Only the first two colons delimit cgroup fields; later colons belong to its path."""
        _add_process(
            fake_proc,
            66,
            cmdline=_FOREIGN_ARGV,
            cgroup=_VAULT_CGROUP.replace("external-signer.service", "external:signer.service"),
        )
        _add_lock(fake_proc, 66, fake_vault.db_path)

        assert find_db_holders(fake_vault)[0].service == "host vault service"

    def test_non_utf8_process_names_do_not_interrupt_the_scan(
        self, fake_proc: Path, fake_vault: SimpleNamespace
    ) -> None:
        """Kernel process and unit names need not be UTF-8; UID and slice still parse."""
        _add_process(fake_proc, 66, cmdline=_FOREIGN_ARGV, cgroup=_VAULT_CGROUP)
        _add_lock(fake_proc, 66, fake_vault.db_path)
        status = fake_proc / "66" / "status"
        status.write_bytes(b"Name:\t\xff\n" + status.read_bytes())
        (fake_proc / "66" / "cgroup").write_bytes(
            _VAULT_CGROUP.encode().replace(b"external-signer", b"external-\xff-signer")
        )

        assert find_db_holders(fake_vault)[0].service == "host vault service"

    @pytest.mark.parametrize("status", [None, "Name:\tunknown\n", "Uid:\n"])
    def test_unverified_process_uid_is_not_inspected(
        self, fake_proc: Path, fake_vault: SimpleNamespace, status: str | None
    ) -> None:
        """Unavailable or malformed UID evidence must not authorize same-user handling."""
        _add_process(fake_proc, 66, cmdline=_FOREIGN_ARGV, holds=fake_vault.db_path)
        _add_lock(fake_proc, 66, fake_vault.db_path)
        status_path = fake_proc / "66" / "status"
        if status is None:
            status_path.unlink()
        else:
            status_path.write_text(status)

        with patch.object(vault_rekey, "_in_vault_slice") as inspect_cgroup:
            assert find_db_holders(fake_vault) == ()
        inspect_cgroup.assert_not_called()

    @pytest.mark.parametrize("slice_name", ["other-terok-vault.slice", "terok-vault.slice-backup"])
    def test_similar_slice_names_are_not_managed_vault_services(
        self, fake_proc: Path, fake_vault: SimpleNamespace, slice_name: str
    ) -> None:
        """Only an exact cgroup path component declares a managed vault consumer."""
        _add_process(
            fake_proc,
            66,
            cmdline=_FOREIGN_ARGV,
            cgroup=_VAULT_CGROUP.replace("terok-vault.slice", slice_name),
        )
        (fake_proc / "locks").unlink()

        with patch.object(vault_rekey, "_holds_db_files", return_value=None):
            assert find_db_holders(fake_vault) == ()

    def test_other_users_vault_slice_does_not_block_rekey(
        self, fake_proc: Path, fake_vault: SimpleNamespace
    ) -> None:
        """A different user can independently run a signer under the same slice name."""
        _add_process(
            fake_proc,
            66,
            cmdline=_FOREIGN_ARGV,
            cgroup=_VAULT_CGROUP,
            holds=fake_vault.db_path,
        )
        _add_lock(fake_proc, 66, fake_vault.db_path)
        other_uid = os.getuid() + 1

        with (
            patch.object(vault_rekey.os, "getuid", return_value=other_uid),
            patch.object(vault_rekey, "_in_vault_slice") as inspect_cgroup,
        ):
            assert find_db_holders(fake_vault) == ()
        inspect_cgroup.assert_not_called()

    @pytest.mark.parametrize("suffix", [".backup", "-wal.backup", "-shm.extra"])
    def test_same_prefix_file_and_lock_are_not_this_database(
        self, fake_proc: Path, fake_vault: SimpleNamespace, suffix: str
    ) -> None:
        """A different filename cannot borrow the DB path's prefix to veto rekey."""
        unrelated = fake_vault.db_path.with_name(fake_vault.db_path.name + suffix)
        unrelated.touch()
        _add_process(fake_proc, 66, cmdline=_FOREIGN_ARGV, cgroup=_VAULT_CGROUP, holds=unrelated)
        _add_lock(fake_proc, 66, unrelated)

        assert find_db_holders(fake_vault) == ()

    @pytest.mark.parametrize("fd_failure", ["directory", "link"])
    def test_fd_permission_failure_is_distinct_from_an_empty_directory(
        self, fake_proc: Path, fake_vault: SimpleNamespace, fd_failure: str
    ) -> None:
        """An inaccessible descriptor set is unknown, not positive evidence of release."""
        _add_process(
            fake_proc, 66, cmdline=_FOREIGN_ARGV, cgroup=_VAULT_CGROUP, holds=fake_vault.db_path
        )
        (fake_proc / "locks").unlink()
        inspection = (
            patch.object(Path, "iterdir", side_effect=PermissionError)
            if fd_failure == "directory"
            else patch.object(vault_rekey.os, "readlink", side_effect=PermissionError)
        )

        with inspection:
            holders = find_db_holders(fake_vault)

        assert [(h.pid, h.owned) for h in holders] == [(66, False)]

    @pytest.mark.parametrize("fd_failure", ["directory", "link"])
    def test_vanished_fds_are_released_not_inaccessible(
        self, fake_proc: Path, fake_vault: SimpleNamespace, fd_failure: str
    ) -> None:
        """A process or FD closing during inspection is not an unknown live holder."""
        _add_process(
            fake_proc, 66, cmdline=_FOREIGN_ARGV, cgroup=_VAULT_CGROUP, holds=fake_vault.db_path
        )
        (fake_proc / "locks").unlink()
        inspection = (
            patch.object(Path, "iterdir", side_effect=FileNotFoundError)
            if fd_failure == "directory"
            else patch.object(vault_rekey.os, "readlink", side_effect=FileNotFoundError)
        )

        with inspection:
            assert find_db_holders(fake_vault) == ()

    def test_unknown_database_inode_cannot_rule_out_a_hardened_holder(
        self, fake_proc: Path, fake_vault: SimpleNamespace
    ) -> None:
        """Absent inode identity is unknown evidence rather than a lock-free snapshot."""
        _add_process(fake_proc, 66, cmdline=_FOREIGN_ARGV, cgroup=_VAULT_CGROUP)
        fake_vault.db_path.unlink()

        with patch.object(vault_rekey, "_holds_db_files", return_value=None):
            assert [h.pid for h in find_db_holders(fake_vault)] == [66]

    def test_unrelated_fds_do_not_match(self, fake_proc: Path, fake_vault: SimpleNamespace) -> None:
        """Holding some other file is not holding the credentials DB."""
        other = fake_vault.db_path.parent / "unrelated.log"
        other.touch()
        _add_process(fake_proc, 11, cmdline=_SUPERVISOR_ARGV, holds=other)

        assert find_db_holders(fake_vault) == ()

    def test_own_pid_is_excluded(self, fake_proc: Path, fake_vault: SimpleNamespace) -> None:
        """The scanning process never lists (or later kills) itself."""
        _add_process(fake_proc, os.getpid(), cmdline=_SUPERVISOR_ARGV, holds=fake_vault.db_path)

        assert find_db_holders(fake_vault) == ()


class TestWaitForDbRelease:
    """Polling out the asynchronous supervisor teardown."""

    def test_returns_empty_once_released(
        self, fake_vault: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A holder that lets go within the timeout yields a clean result."""
        holder = DbHolder(pid=1, cmdline="x", owned=True)
        scans = iter([(holder,), ()])
        monkeypatch.setattr(vault_rekey, "find_db_holders", lambda cfg=None: next(scans))

        assert wait_for_db_release(fake_vault, timeout_s=5.0) == ()

    def test_zero_timeout_is_a_single_scan(
        self, fake_vault: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With nothing stopped there is nothing to wait out — scan once, report."""
        holder = DbHolder(pid=1, cmdline="x", owned=True)
        scan = MagicMock(return_value=(holder,))
        monkeypatch.setattr(vault_rekey, "find_db_holders", scan)

        assert wait_for_db_release(fake_vault, timeout_s=0.0) == (holder,)
        assert scan.call_count == 1


class TestTerminateStaleHolders:
    """The orphan sweep — ours only, graceful first."""

    def test_sigterms_owned_and_never_foreign(
        self, fake_vault: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Owned pids get SIGTERM; a foreign pid is never signalled."""
        ours = DbHolder(pid=101, cmdline="terok_sandbox", owned=True)
        theirs = DbHolder(pid=202, cmdline="sqlitebrowser", owned=False)
        sent: list[tuple[int, int]] = []

        def fake_kill(pid: int, sig: int) -> None:
            sent.append((pid, sig))
            if sig == 0:
                raise ProcessLookupError  # SIGTERM "worked" — pid is gone

        monkeypatch.setattr(os, "kill", fake_kill)
        monkeypatch.setattr(vault_rekey, "wait_for_db_release", lambda cfg=None, timeout_s=0: ())

        assert terminate_stale_holders([ours, theirs], fake_vault) == ()
        assert (101, signal.SIGTERM) in sent
        assert all(pid != 202 for pid, sig in sent if sig != 0)

    def test_escalates_to_sigkill_when_term_is_ignored(
        self, fake_vault: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A holder that shrugs off SIGTERM gets SIGKILL after the grace window."""
        stubborn = DbHolder(pid=303, cmdline="terok_sandbox", owned=True)
        sent: list[tuple[int, int]] = []
        monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
        monkeypatch.setattr(vault_rekey, "_HOLDER_TERM_GRACE_S", 0.0)
        monkeypatch.setattr(
            vault_rekey, "wait_for_db_release", lambda cfg=None, timeout_s=0: (stubborn,)
        )

        assert terminate_stale_holders([stubborn], fake_vault) == (stubborn,)
        assert (303, signal.SIGTERM) in sent
        assert (303, signal.SIGKILL) in sent


class TestFindRunningTasks:
    """Fleet-wide enumeration feeding the stop/restart offer."""

    def test_collects_running_and_paused_across_projects(self) -> None:
        """Only live container states qualify; stopped tasks don't pin the DB."""
        projects = [SimpleNamespace(name="alpha"), SimpleNamespace(name="beta")]
        tasks = {
            "alpha": [
                SimpleNamespace(task_id="1", mode="cli"),
                SimpleNamespace(task_id="2", mode="cli"),
            ],
            "beta": [SimpleNamespace(task_id="7", mode="toad")],
        }
        states = {
            "alpha": {"1": "running", "2": "exited"},
            "beta": {"7": "paused"},
        }
        with (
            patch("terok.lib.core.projects.list_projects", return_value=projects),
            patch("terok.lib.orchestration.tasks.get_tasks", side_effect=lambda p: tasks[p]),
            patch(
                "terok.lib.orchestration.tasks.get_all_task_states",
                side_effect=lambda p, t: states[p],
            ),
        ):
            found = find_running_tasks()

        assert found == (RunningTask("alpha", "1"), RunningTask("beta", "7"))

    def test_failed_state_query_skips_the_project(self) -> None:
        """``None`` states (podman busy, #1134) must not masquerade as running tasks."""
        projects = [SimpleNamespace(name="alpha")]
        tasks = [SimpleNamespace(task_id="1", mode="cli")]
        with (
            patch("terok.lib.core.projects.list_projects", return_value=projects),
            patch("terok.lib.orchestration.tasks.get_tasks", return_value=tasks),
            patch("terok.lib.orchestration.tasks.get_all_task_states", return_value=None),
        ):
            assert find_running_tasks() == ()

    def test_broken_project_is_skipped_not_fatal(self) -> None:
        """One unreadable project must not sink the fleet-wide sweep."""
        projects = [SimpleNamespace(name="broken"), SimpleNamespace(name="ok")]

        def tasks_for(project: str) -> list:
            if project == "broken":
                raise RuntimeError("corrupt meta")
            return [SimpleNamespace(task_id="3", mode="cli")]

        with (
            patch("terok.lib.core.projects.list_projects", return_value=projects),
            patch("terok.lib.orchestration.tasks.get_tasks", side_effect=tasks_for),
            patch(
                "terok.lib.orchestration.tasks.get_all_task_states",
                return_value={"3": "running"},
            ),
        ):
            assert find_running_tasks() == (RunningTask("ok", "3"),)


class TestStopRestartSweeps:
    """Error-collecting round-trip halves — one stubborn task never strands the rest."""

    def test_stop_collects_errors_and_continues(self) -> None:
        """A refused stop lands in its row; later tasks still get stopped."""
        rows = [RunningTask("alpha", "1"), RunningTask("alpha", "2")]

        def stop(project: str, task_id: str) -> None:
            if task_id == "1":
                raise SystemExit("container does not exist")

        with patch("terok.lib.orchestration.tasks.task_stop", side_effect=stop) as stop_mock:
            results = stop_tasks_for_rekey(rows)

        assert results == [
            (rows[0], "container does not exist"),
            (rows[1], None),
        ]
        assert stop_mock.call_count == 2

    def test_restart_collects_errors_and_continues(self) -> None:
        """Same discipline on the way back up."""
        rows = [RunningTask("alpha", "1"), RunningTask("beta", "7")]

        def restart(project: str, task_id: str) -> None:
            if project == "beta":
                raise RuntimeError("image gone")

        with patch(
            "terok.lib.orchestration.task_runners.task_restart", side_effect=restart
        ) as restart_mock:
            results = restart_tasks_after_rekey(rows)

        assert results == [(rows[0], None), (rows[1], "image gone")]
        assert restart_mock.call_count == 2
