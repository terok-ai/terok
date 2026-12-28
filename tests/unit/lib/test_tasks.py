# SPDX-FileCopyrightText: 2025 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

import contextlib
import json
import os
import re
import subprocess
import sys
import unittest.mock
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest

from terok.lib.core.projects import load_project
from terok.lib.domain.task_logs import LogViewOptions, task_logs
from terok.lib.integrations.sandbox import CONTAINER_GATE_SOCKET
from terok.lib.orchestration.environment import build_task_env_and_volumes
from terok.lib.orchestration.task_runners import (
    ensure_task_running,
    task_run_cli,
    task_run_toad,
)
from terok.lib.orchestration.task_runners.toad import (
    _ensure_toad_token,
    _rehydrate_toad_token,
    _toad_browser_url,
)
from terok.lib.orchestration.tasks import (
    TaskDeleteResult,
    dossier_path,
    get_tasks,
    load_task_meta,
    read_task_meta,
    task_delete,
    task_list,
    task_new,
    task_rename,
    tasks_meta_dir,
    write_task_meta,
)
from terok.lib.util.host_cmd import WORKSPACE_SEED_PENDING
from terok.lib.util.net import url_host
from terok.tui.clipboard import (
    copy_to_clipboard_detailed,
    get_clipboard_helper_status,
)
from tests.test_utils import (
    assert_task_id,
    captured_runspec,
    mock_git_config,
    project_env,
    write_project,
)
from tests.testfs import CONTAINER_SSH_DIR, MOCK_BASE
from tests.testnet import EXAMPLE_UPSTREAM_URL, FAKE_PEER_PORT, GATE_PORT


def _seed_task_meta(project_name: str, task_id: str) -> None:
    """Create the minimal on-disk task meta ``build_task_env_and_volumes`` expects.

    The real runners load the task meta before materializing the env, and
    the task-persistent gate token is stored in that same file — a
    gate-wired env build without task meta fails loudly ("Unknown task").
    """
    write_task_meta(
        dossier_path(tasks_meta_dir(project_name), task_id),
        {"project_name": project_name, "task_id": task_id},
    )


def _set_state_sequence(mock_runtime, states: list[str | None]):
    """Patch ``runtime.container(...).state`` to yield ``states`` across calls.

    Assigning ``PropertyMock`` directly to ``type(container)`` would leak to
    later tests (the descriptor lives on the shared ``MagicMock`` class), so
    we go through ``patch.object`` with ``create=True`` — the patch context
    restores whatever was there (usually nothing) on exit.
    """
    return unittest.mock.patch.object(
        type(mock_runtime.container.return_value),
        "state",
        new_callable=unittest.mock.PropertyMock,
        side_effect=iter(states).__next__,
        create=True,
    )


def _gate_repo_fragment(project_name: str, *, port: int = GATE_PORT) -> str:
    """Return the gate URL fragment embedded in task env vars.

    Intentionally mode-agnostic: socket transport builds URLs with
    ``localhost:9418`` (container-local socat bridge), tcp transport
    with ``host.containers.internal:<port>``.  We only assert on the
    repo path so these tests pass regardless of ``services.mode``.
    """
    return f":{port}/{project_name}.git"


class TestTask:
    """Tests for task lifecycle, listing filters, and task runner environment behavior."""

    def test_copy_to_clipboard_no_helpers_provides_install_hint(self) -> None:
        with unittest.mock.patch.dict(os.environ, {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}):
            with unittest.mock.patch("terok.tui.clipboard.find_host_tool", return_value=None):
                result = copy_to_clipboard_detailed("hello")
        assert not result.ok
        assert result.hint is not None
        assert "xclip" in result.hint or ""

    def test_copy_to_clipboard_uses_xclip_when_available(self) -> None:
        def which_side_effect(name: str):
            return "/usr/bin/xclip" if name == "xclip" else None

        with unittest.mock.patch.dict(os.environ, {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}):
            with unittest.mock.patch(
                "terok.tui.clipboard.find_host_tool", side_effect=which_side_effect
            ):
                with unittest.mock.patch("terok.tui.clipboard.subprocess.run") as run_mock:
                    run_mock.return_value = subprocess.CompletedProcess(args=[], returncode=0)
                    result = copy_to_clipboard_detailed("hello")

        assert result.ok
        assert result.method == "xclip"
        run_mock.assert_called()

    def test_task_new_and_delete(self) -> None:
        project_name = "proj8"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ) as ctx:
            returned_id = task_new(project_name)
            assert_task_id(returned_id)
            meta_dir = ctx.state_dir / "projects" / project_name / "tasks"
            meta_path = meta_dir / f"{returned_id}_dossier.json"
            assert meta_path.is_file()

            meta = read_task_meta(meta_dir, returned_id) or {}
            assert meta["task_id"] == returned_id
            workspace_value = meta.get("workspace")
            assert workspace_value
            workspace = Path(workspace_value)  # type: ignore[arg-type]
            assert workspace.is_dir()

            # Verify second task returns a different hex ID
            second_id = task_new(project_name)
            assert_task_id(second_id)
            assert second_id != returned_id

            with (
                unittest.mock.patch("terok_executor.AgentRunner.capture_logs", return_value=False),
                mock_git_config(),
            ):
                result = task_delete(project_name, returned_id)

            assert isinstance(result, TaskDeleteResult)
            assert not meta_path.exists()
            assert not workspace.exists()

    def test_task_new_records_created_at(self) -> None:
        """task_new writes an ISO 8601 created_at timestamp that round-trips via get_tasks.

        The TUI uses this field to sort tasks newest-first; task_id is random hex
        and carries no temporal information.
        """
        project_name = "proj_created_at"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ) as ctx:
            tid = task_new(project_name)
            meta_dir = ctx.state_dir / "projects" / project_name / "tasks"
            meta = read_task_meta(meta_dir, tid) or {}

            assert "created_at" in meta
            parsed = datetime.fromisoformat(meta["created_at"])
            assert parsed.tzinfo is not None, "created_at must be timezone-aware"
            assert parsed.utcoffset() == timedelta(0), "created_at must be UTC"

            [task] = [t for t in get_tasks(project_name) if t.task_id == tid]
            assert task.created_at == meta["created_at"]

    def test_task_new_grants_one_initial_checkout(self) -> None:
        """Only the host can authorize a clone, including when the cache misses."""
        project_name = "proj_marker"
        with project_env(
            f"project:\n  id: {project_name}\n  security_class: online\ngit:\n  upstream_url: {EXAMPLE_UPSTREAM_URL}\n",
            project_name=project_name,
        ):
            project = load_project(project_name)
            tid = task_new(project_name)
            grant = project.tasks_root / tid / WORKSPACE_SEED_PENDING
            assert grant.is_file()
            first, *_ = build_task_env_and_volumes(project, tid)
            assert first["TEROK_INITIAL_CLONE"] == "1"
            assert not grant.exists()
            second, *_ = build_task_env_and_volumes(project, tid)
            assert "TEROK_INITIAL_CLONE" not in second

    @staticmethod
    def _patch_task_meta(ctx, project_name: str, tid: str, **updates) -> None:
        """Load a task's metadata, apply updates, and write it back."""
        meta_dir = ctx.state_dir / "projects" / project_name / "tasks"
        meta = read_task_meta(meta_dir, tid) or {}
        meta.update(updates)
        # Setting mode implies the task reached readiness (ready_at marker).
        if "mode" in updates and updates["mode"] is not None and "ready_at" not in updates:
            meta.setdefault("ready_at", "2025-01-01T00:00:00+00:00")
        write_task_meta(dossier_path(meta_dir, tid), meta)

    @staticmethod
    def _task_list_output(
        project_name: str, states: dict[str, str | None] | None, **filters: str
    ) -> str:
        """Run ``task_list`` with mocked container states and capture stdout."""
        with unittest.mock.patch(
            "terok.lib.orchestration.tasks.query.get_all_task_states",
            return_value=states,
        ):
            buf = StringIO()
            with redirect_stdout(buf):
                task_list(project_name, **filters)
        return buf.getvalue()

    @staticmethod
    def _task_row_pattern(task_id: str) -> re.Pattern[str]:
        """Return the regex pattern matching a task row for ``task_id``."""
        return re.compile(rf"(?m)^- {re.escape(task_id)}:")

    def test_task_list_no_filters(self) -> None:
        """task_list with no filters prints all tasks."""
        project_name = "proj_list"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ) as ctx:
            tid1 = task_new(project_name)
            tid2 = task_new(project_name)

            self._patch_task_meta(ctx, project_name, tid1, mode="cli")
            self._patch_task_meta(ctx, project_name, tid2, mode="web")

            output = self._task_list_output(project_name, {tid1: "running", tid2: "exited"})
            assert self._task_row_pattern(tid1).search(output)
            assert "running" in output
            assert self._task_row_pattern(tid2).search(output)
            assert "stopped" in output

    def test_task_list_filter_by_status(self) -> None:
        """task_list --status filters tasks by effective status."""
        project_name = "proj_filt_status"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ) as ctx:
            tid1 = task_new(project_name)
            tid2 = task_new(project_name)

            self._patch_task_meta(ctx, project_name, tid1, mode="cli")
            self._patch_task_meta(ctx, project_name, tid2, mode="cli")

            output = self._task_list_output(
                project_name, {tid1: "running", tid2: "exited"}, status="running"
            )
            assert self._task_row_pattern(tid1).search(output)
            assert "running" in output
            assert not self._task_row_pattern(tid2).search(output)

    def test_task_list_id_format(self) -> None:
        """task_list prints hex task IDs with no alignment padding."""
        project_name = "proj_align"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ) as ctx:
            tid1 = task_new(project_name)
            tid2 = task_new(project_name)
            self._patch_task_meta(ctx, project_name, tid1, mode="cli")
            self._patch_task_meta(ctx, project_name, tid2, mode="cli")

            output = self._task_list_output(
                project_name,
                {
                    tid1: "running",
                    tid2: "exited",
                },
            )
            # Hex IDs are printed without alignment padding
            assert self._task_row_pattern(tid1).search(output)
            assert self._task_row_pattern(tid2).search(output)

    def test_task_list_filter_by_mode(self) -> None:
        """task_list --mode filters tasks by their mode field."""
        project_name = "proj_filt_mode"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ) as ctx:
            tid1 = task_new(project_name)
            tid2 = task_new(project_name)

            self._patch_task_meta(ctx, project_name, tid1, mode="cli")
            self._patch_task_meta(ctx, project_name, tid2, mode="web")

            output = self._task_list_output(project_name, {tid2: None}, mode="web")
            assert not self._task_row_pattern(tid1).search(output)
            assert self._task_row_pattern(tid2).search(output)

    def test_task_list_combined_filters(self) -> None:
        """task_list with multiple filters applies all of them (AND logic)."""
        project_name = "proj_filt_combo"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ) as ctx:
            tid1 = task_new(project_name)
            tid2 = task_new(project_name)
            tid3 = task_new(project_name)

            for tid, mode in [
                (tid1, "cli"),
                (tid2, "web"),
                (tid3, "cli"),
            ]:
                self._patch_task_meta(ctx, project_name, tid, mode=mode)

            # mode filter narrows to cli first, then status=running keeps only task 1
            output = self._task_list_output(
                project_name, {tid1: "running", tid3: "exited"}, status="running", mode="cli"
            )
            assert self._task_row_pattern(tid1).search(output)
            assert not self._task_row_pattern(tid2).search(output)
            assert not self._task_row_pattern(tid3).search(output)

    def test_task_list_no_match(self) -> None:
        """task_list prints 'No tasks found' when filters match nothing."""
        project_name = "proj_filt_none"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ):
            tid = task_new(project_name)

            # New task has no mode → effective status is "created", not "running"
            output = self._task_list_output(project_name, {tid: None}, status="running")
            assert "No tasks found" in output

    def test_task_list_errors_when_state_query_fails(self) -> None:
        """A failed batch query (``None``) is an error — not a page of "not found" rows."""
        project_name = "proj_list_fail"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ):
            task_new(project_name)

            with pytest.raises(SystemExit, match="runtime unavailable"):
                self._task_list_output(project_name, None)

    @unittest.mock.patch(
        "terok.lib.orchestration.environment.mint_gate_token", return_value="tok" * 10 + "ab"
    )
    def test_build_task_env_gatekeeping(self, *_mocks) -> None:
        project_name = "proj9"
        with project_env(
            f"project:\n  id: {project_name}\n  security_class: gatekeeping\ngit:\n  default_branch: main\n",
            project_name=project_name,
            with_config_file=True,
            with_gate=True,
        ):
            _seed_task_meta(project_name, "7")
            env, volumes, egress, _context = build_task_env_and_volumes(
                project=load_project(project_name),
                task_id="7",
            )

            # Executor's roster egress projection rides through to the launcher:
            # dedicated provider API hosts are denied, shared-domain apexes are not.
            assert "api.anthropic.com" in egress.deny_to_vault
            assert "gitlab.com" not in egress.deny_to_vault

            assert "http://" in env["CODE_REPO"]
            assert _gate_repo_fragment(project_name) in env["CODE_REPO"]
            # The minted gate token is surfaced for the per-container
            # supervisor to validate.  The gate runs inside the supervisor
            # now — no host gate-socket bind-mount is emitted.
            assert env["TEROK_GATE_TOKEN"] == "tok" * 10 + "ab"
            gate_mounts = [v for v in volumes if v.container_path == CONTAINER_GATE_SOCKET]
            assert gate_mounts == []
            # Verify SSH is NOT mounted by default in gatekeeping mode
            ssh_mounts = [v for v in volumes if str(CONTAINER_SSH_DIR) in v.container_path]
            assert ssh_mounts == []

    @unittest.mock.patch(
        "terok.lib.orchestration.environment.mint_gate_token", return_value="tok" * 10 + "ab"
    )
    def test_build_task_env_gatekeeping_with_ssh(self, *_mocks) -> None:
        """Gatekeeping mode does not bind-mount SSH (keys go via SSH agent proxy)."""
        project_name = "proj_gatekeeping_ssh"
        with project_env(
            "placeholder",
            project_name=project_name,
            with_config_file=True,
            with_gate=True,
        ) as ctx:
            write_project(
                ctx.config_root,
                project_name,
                f"project:\n  id: {project_name}\n  security_class: gatekeeping\ngit:\n  default_branch: main\n",
            )

            _seed_task_meta(project_name, "9")
            env, volumes, _, _context = build_task_env_and_volumes(
                project=load_project(project_name),
                task_id="9",
            )

            # Verify gatekeeping behavior: CODE_REPO is http:// URL with token
            assert "http://" in env["CODE_REPO"]
            assert _gate_repo_fragment(project_name) in env["CODE_REPO"]
            # Verify SSH is NOT mounted (keys are served via SSH agent proxy)
            ssh_mounts = [v for v in volumes if str(CONTAINER_SSH_DIR) in v.container_path]
            assert ssh_mounts == []

    @unittest.mock.patch(
        "terok.lib.orchestration.environment.mint_gate_token", return_value="tok" * 10 + "ab"
    )
    def test_build_task_env_online(self, *_mocks) -> None:
        project_name = "proj10"
        with project_env(
            "placeholder",
            project_name=project_name,
            with_config_file=True,
            with_gate=True,
        ) as ctx:
            write_project(
                ctx.config_root,
                project_name,
                f"project:\n  id: {project_name}\n  security_class: online\ngit:\n  upstream_url: https://example.com/repo.git\n  default_branch: main\n",
            )

            _seed_task_meta(project_name, "8")
            env, volumes, _, _context = build_task_env_and_volumes(
                load_project(project_name), task_id="8"
            )
            assert env["CODE_REPO"] == "https://example.com/repo.git"
            assert env["GIT_BRANCH"] == "main"
            assert env["TEROK_GIT_AUTHORSHIP"] == "agent-human"
            assert "http://" in env["CLONE_FROM"]
            assert _gate_repo_fragment(project_name) in env["CLONE_FROM"]
            # SSH is NOT bind-mounted (keys are served via SSH agent proxy)
            ssh_mounts = [v for v in volumes if str(CONTAINER_SSH_DIR) in v.container_path]
            assert ssh_mounts == []

    def test_build_task_env_uses_configured_git_authorship(self) -> None:
        """Task containers receive the resolved Git authorship mode."""
        project_name = "proj_authorship_env"
        with project_env(
            f"project:\n  id: {project_name}\n  security_class: online\ngit:\n  upstream_url: https://example.com/repo.git\n  authorship: human-agent\n",
            project_name=project_name,
        ):
            env, _volumes, _, _context = build_task_env_and_volumes(
                load_project(project_name), task_id="1"
            )
            assert env["TEROK_GIT_AUTHORSHIP"] == "human-agent"

    def test_task_run_cli_colors_login_lines_when_tty(self, mock_runtime) -> None:
        project_name = "proj_cli_color"
        with project_env(
            f"project:\n  id: {project_name}\n  security_class: online\n",
            project_name=project_name,
            with_config_file=True,
            clear_env=True,
        ):
            tid = task_new(project_name)
            cname = f"{project_name}-cli-{tid}"
            mock_runtime.container.return_value.login_command.return_value = [
                "podman",
                "exec",
                "-it",
                cname,
                "bash",
            ]
            with (
                _set_state_sequence(mock_runtime, [None, "running"]),
                mock_git_config(),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.cli._supports_color",
                    return_value=True,
                ),
            ):
                buffer = StringIO()
                with redirect_stdout(buffer):
                    task_run_cli(project_name, tid)

            output = buffer.getvalue()
            cname = f"{project_name}-cli-{tid}"
            expected_name = f"\x1b[32m{cname}\x1b[0m"
            expected_enter = f"\x1b[34mpodman exec -it {cname} bash\x1b[0m"
            expected_stop = f"\x1b[31mpodman stop {cname}\x1b[0m"
            assert expected_name in output
            assert expected_enter in output
            assert expected_stop in output

    def test_task_run_cli_does_not_add_files_before_clone(self, mock_runtime) -> None:
        """Interactive CLI startup must not add files to workspace before init clone."""
        project_name = "proj_cli_clean_workspace"
        with project_env(
            f"project:\n  id: {project_name}\n  security_class: online\n",
            project_name=project_name,
            with_config_file=True,
            clear_env=True,
        ) as ctx:
            tid = task_new(project_name)
            sandbox_live = ctx.base / "sandbox-live"
            workspace_dir = sandbox_live / "tasks" / project_name / tid / "workspace-dangerous"
            assert not any(workspace_dir.iterdir())
            with (
                _set_state_sequence(mock_runtime, [None, "running"]),
                mock_git_config(),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.container._agent_runner"
                ) as sandbox_factory,
            ):
                task_run_cli(project_name, tid)

            command = captured_runspec(sandbox_factory).command[-1]
            assert "init-ssh-and-repo.sh && echo __CLI_READY__ && tail" in command
            assert not any(workspace_dir.iterdir())
            agent_mounts = ctx.base / "sandbox-live" / "mounts"
            assert (agent_mounts / "_claude-config" / "settings.json").is_file()

    @pytest.mark.parametrize("legacy", [True, False])
    @pytest.mark.parametrize("scope", ["shared", "project"])
    def test_task_run_uses_project_image_storage(
        self, mock_runtime, legacy: bool, scope: str
    ) -> None:
        """A project may still use the old L2 after another project refreshes the L1."""
        name = "storage-switch"
        image = mock_runtime.image.return_value
        if not legacy:
            image.labels.return_value["ai.terok.storage-generations"] = '{"opencode":1}'
        with (
            project_env(
                f"project:\n  id: {name}\n  security_class: online\ncredentials:\n  scope: {scope}\n",
                project_name=name,
                with_config_file=True,
            ) as ctx,
            mock_git_config(),
            _set_state_sequence(mock_runtime, [None, "running"]),
            unittest.mock.patch(
                "terok.lib.orchestration.environment._check_project_credentials_present"
            ),
            unittest.mock.patch("terok.lib.orchestration.task_runners.cli._apply_shield_policy"),
            unittest.mock.patch(
                "terok.lib.orchestration.task_runners.cli._run_container", return_value=[]
            ) as launch,
        ):
            task_run_cli(name, task_new(name))
            args = launch.call_args.kwargs
            assert args["image"] == image.id
            shared = ctx.base / "sandbox-live" / "mounts"
            mounts = shared if scope == "shared" else load_project(name).project_mounts_dir
            config = mounts / ("_opencode-config" if legacy else "_opencode-config.g1")
            assert (config / "opencode.json").is_file()
            assert config in {v.host_path for v in args["volumes"]}
            assert not (mounts / ("_opencode-data.g1" if legacy else "_opencode-data")).exists()
            if scope == "project":
                assert not (shared / config.name).exists()

    def test_task_run_cli_preserves_name_changed_during_initialization(self, mock_runtime) -> None:
        """Container readiness must not restore the name captured before startup."""
        project_name = "proj_cli_rename"
        with project_env(
            f"project:\n  id: {project_name}\n  security_class: online\n",
            project_name=project_name,
            with_config_file=True,
            clear_env=True,
        ):
            task_id = task_new(project_name, name="original-name")
            mock_runtime.container.return_value.stream_initial_logs.side_effect = lambda **kwargs: (
                task_rename(project_name, task_id, "edited-name")
            )
            with (
                _set_state_sequence(mock_runtime, [None, "running"]),
                mock_git_config(),
            ):
                task_run_cli(project_name, task_id)

            meta, _ = load_task_meta(project_name, task_id)
            assert meta["name"] == "edited-name"
            assert meta["mode"] == "cli"
            assert meta["ready_at"]
            assert meta["unrestricted"] is True
            assert meta["debug"] is False
            assert meta["hooks_fired"] == ["pre_start", "post_start", "post_ready"]

    @staticmethod
    def _first_launch_project(project_name: str):
        """Create an online project that requests one clone without a local gate."""
        return project_env(
            f"project:\n  id: {project_name}\n  security_class: online\ngit:\n  upstream_url: {EXAMPLE_UPSTREAM_URL}\n",
            project_name=project_name,
            with_config_file=True,
            clear_env=True,
        )

    @pytest.mark.parametrize("refusal", ["image", "credentials"])
    def test_first_attach_preflight_preserves_checkout_grant(self, mock_runtime, refusal) -> None:
        """A rebuild request or declined credential prompt isn't a checkout attempt."""
        project_name = "proj_attach_preflight"
        with self._first_launch_project(project_name):
            task_id = task_new(project_name)
            grant = load_project(project_name).tasks_root / task_id / WORKSPACE_SEED_PENDING
            mock_runtime.container.return_value.state = None
            if refusal == "image":
                mock_runtime.image.return_value.labels.return_value = {}
            with (
                mock_git_config(),
                unittest.mock.patch("terok.lib.core.config.get_vault_bypass", return_value=False),
                unittest.mock.patch(
                    "terok.lib.orchestration.environment._confirm_leaked_credentials",
                    side_effect=SystemExit("declined"),
                ),
                pytest.raises(
                    SystemExit, match="refresh-agents" if refusal == "image" else "declined"
                ),
            ):
                ensure_task_running(project_name, task_id, mode="cli")
            assert grant.is_file()

    def test_failed_first_cli_init_can_be_explicitly_recreated(self, mock_runtime) -> None:
        """The runtime retained the container even though init never became ready."""
        from terok.lib.orchestration.task_runners import restart

        project_name = "proj_failed_cli_init"
        with self._first_launch_project(project_name):
            task_id = task_new(project_name)
            with (
                mock_git_config(),
                _set_state_sequence(mock_runtime, [None, "exited"]),
                pytest.raises(SystemExit, match="failed to start"),
            ):
                task_run_cli(project_name, task_id, unrestricted=False)
            meta, _ = load_task_meta(project_name, task_id)
            assert meta["mode"] == "cli"
            assert not meta.get("ready_at")
            mock_runtime.container.return_value.state = "exited"
            with (
                unittest.mock.patch.object(restart, "_sandbox") as sandbox,
                unittest.mock.patch.object(restart, "_launch_cli") as launch,
            ):
                sandbox.return_value.rm.return_value = [unittest.mock.Mock(removed=True)]
                restart.task_restart(project_name, task_id, fresh=True)
            launch.assert_called_once_with(
                load_project(project_name),
                task_id,
                unrestricted=False,
                debug=False,
                image=unittest.mock.ANY,
            )

    @pytest.mark.parametrize("competing", [task_run_cli, task_run_toad])
    def test_toad_launch_excludes_competing_launches(self, mock_runtime, competing) -> None:
        """Both modes share the same lock from token preparation through mode commit."""
        project_name = "proj_launch_race"
        with self._first_launch_project(project_name):
            task_id = task_new(project_name)
            container = mock_runtime.container.return_value
            container.state = None
            container.running = True
            container.stream_initial_logs.return_value = True

            def launch(**_kwargs):
                """Interleave a second caller while the first is launching."""
                token = load_task_meta(project_name, task_id)[0]["web_token"]
                with (
                    unittest.mock.patch("terok.lib.orchestration.task_runners.toad._run_container"),
                    pytest.raises(SystemExit, match="launch already in progress"),
                ):
                    competing(project_name, task_id)
                assert load_task_meta(project_name, task_id)[0]["web_token"] == token
                return []

            with (
                mock_git_config(),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.toad.assign_web_port",
                    return_value=FAKE_PEER_PORT,
                ),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.toad._run_container", side_effect=launch
                ),
            ):
                task_run_toad(project_name, task_id)
            assert load_task_meta(project_name, task_id)[0]["mode"] == "toad"

    @pytest.mark.parametrize("override", [None, True])
    def test_interrupted_first_toad_attach_can_retry_without_reseeding(
        self, mock_runtime, override
    ) -> None:
        """Preparing a web token isn't a successful launch or a second checkout grant."""
        project_name = "proj_toad_retry"
        with self._first_launch_project(project_name):
            task_id = task_new(project_name)
            container = mock_runtime.container.return_value
            container.state = None
            container.running = True
            container.stream_initial_logs.return_value = True
            with (
                mock_git_config(),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.toad.assign_web_port",
                    return_value=FAKE_PEER_PORT,
                ),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.toad._run_container",
                    side_effect=[SystemExit("interrupted"), []],
                ) as launch,
            ):
                with pytest.raises(SystemExit, match="interrupted"):
                    ensure_task_running(project_name, task_id, mode="toad", unrestricted=False)
                assert not load_task_meta(project_name, task_id)[0].get("mode")
                ensure_task_running(project_name, task_id, mode="toad", unrestricted=override)

            first, retry = launch.call_args_list
            assert first.kwargs["env"]["TEROK_INITIAL_CLONE"] == "1"
            assert "TEROK_INITIAL_CLONE" not in retry.kwargs["env"]
            assert ("TEROK_UNRESTRICTED" in retry.kwargs["env"]) is bool(override)
            meta, _ = load_task_meta(project_name, task_id)
            assert meta["mode"] == "toad"
            assert meta["unrestricted"] is bool(override)
            assert meta["web_token"] and meta["ready_at"]
            assert meta["hooks_fired"] == ["pre_start", "post_start", "post_ready"]

    @pytest.mark.parametrize("rename_phase", ["port-allocation", "readiness"])
    def test_task_run_toad_preserves_name_changed_during_initialization(
        self, mock_runtime, rename_phase: str
    ) -> None:
        """Neither Toad state write may restore a name captured before startup."""
        project_name = "proj_toad_rename"
        with project_env(
            f"project:\n  id: {project_name}\n  security_class: online\n",
            project_name=project_name,
            with_config_file=True,
            clear_env=True,
        ):
            task_id = task_new(project_name, name="original-name")

            def assign_port(*_args) -> int:
                """Apply an early rename before the initial launch-state write."""
                if rename_phase == "port-allocation":
                    task_rename(project_name, task_id, "edited-name")
                return FAKE_PEER_PORT

            def finish_initialization(**_kwargs) -> bool:
                """Apply a late rename before readiness is persisted."""
                if rename_phase == "readiness":
                    task_rename(project_name, task_id, "edited-name")
                return True

            mock_runtime.container.return_value.state = None
            mock_runtime.container.return_value.running = True
            mock_runtime.container.return_value.stream_initial_logs.side_effect = (
                finish_initialization
            )
            with (
                mock_git_config(),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.toad.assign_web_port",
                    side_effect=assign_port,
                ),
            ):
                task_run_toad(project_name, task_id)

            meta, _ = load_task_meta(project_name, task_id)
            assert meta["name"] == "edited-name"
            assert meta["mode"] == "toad"
            assert meta["web_port"] == FAKE_PEER_PORT
            assert meta["web_token"]
            assert meta["ready_at"]
            assert meta["unrestricted"] is True
            assert meta["debug"] is False

    def test_task_run_toad_passes_public_url(self, mock_runtime) -> None:
        """task_run_toad passes toad the task's own name under ``.localhost`` and the host port."""
        project_name = "proj_toad_url"
        with project_env(
            f"project:\n  id: {project_name}\n  security_class: online\n",
            project_name=project_name,
            with_config_file=True,
            with_gate=True,
            clear_env=True,
        ):
            tid = task_new(project_name)
            mock_runtime.container.return_value.state = None
            mock_runtime.container.return_value.running = True
            with (
                mock_git_config(),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.toad.assign_web_port",
                    return_value=7861,
                ),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.container._agent_runner"
                ) as sandbox_factory,
            ):
                task_run_toad(project_name, tid)

            spec = captured_runspec(sandbox_factory)
            assert (
                load_task_meta(project_name, tid)[0]["gate_token"] == spec.env["TEROK_GATE_TOKEN"]
            )
            bash_cmd = spec.command[-1]
            # The in-container supervisor (``terok-toad-entry``) now owns
            # the port wiring; terok only passes --public-url through.
            assert bash_cmd.startswith("terok-toad-entry")
            assert f"--public-url http://{tid}.{project_name}.localhost:7861" in bash_cmd

            # Host publishes port 8080 (Caddy); toad listens on loopback
            # 8081 inside the container and is not published.
            extra = list(spec.extra_args)
            port_idx = extra.index("-p")
            assert extra[port_idx + 1] == "127.0.0.1:7861:8080"

    def test_task_run_toad_uses_public_host(
        self, monkeypatch: pytest.MonkeyPatch, mock_runtime
    ) -> None:
        """task_run_toad must use TEROK_PUBLIC_HOST for URLs and bind to 0.0.0.0."""
        project_name = "proj_toad_pub"
        monkeypatch.setenv("TEROK_PUBLIC_HOST", "myserver")
        with project_env(
            f"project:\n  id: {project_name}\n  security_class: online\n",
            project_name=project_name,
            with_config_file=True,
            clear_env=True,
        ):
            # Re-apply after clear_env; a LAN host is a declared-trusted network here.
            monkeypatch.setenv("TEROK_PUBLIC_HOST", "myserver")
            monkeypatch.setenv("TEROK_ALLOW_CLEARTEXT", "1")
            tid = task_new(project_name)
            mock_runtime.container.return_value.state = None
            mock_runtime.container.return_value.running = True
            with (
                mock_git_config(),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.toad.assign_web_port",
                    return_value=7862,
                ),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.container._agent_runner"
                ) as sandbox_factory,
            ):
                task_run_toad(project_name, tid)

            spec = captured_runspec(sandbox_factory)
            bash_cmd = spec.command[-1]
            assert "--public-url http://myserver:7862" in bash_cmd

            # Port forwarding binds to 0.0.0.0 when public host is set
            extra = list(spec.extra_args)
            port_idx = extra.index("-p")
            assert extra[port_idx + 1] == "0.0.0.0:7862:8080"

    def test_task_run_cli_refuses_existing_container(self, mock_runtime) -> None:
        """task_run_cli only creates — an existing container points at ``task restart``."""
        project_name = "proj_cli_running"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ):
            tid = task_new(project_name)
            mock_runtime.container.return_value.state = "running"
            with mock_git_config(), pytest.raises(SystemExit, match="task restart"):
                task_run_cli(project_name, tid)

    def test_ensure_task_running_starts_stopped_container(self, mock_runtime) -> None:
        """The ensure ladder resumes a stopped cli container via ``Container.start``."""
        project_name = "proj_cli_stopped"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ) as ctx:
            tid = task_new(project_name)
            meta_dir = ctx.state_dir / "projects" / project_name / "tasks"

            # Simulate task was previously run
            meta = read_task_meta(meta_dir, tid) or {}
            meta["mode"] = "cli"
            write_task_meta(dossier_path(meta_dir, tid), meta)

            cname = f"{project_name}-cli-{tid}"
            # The drift probe compares container vs project image IDs;
            # share the handle so the resume rung stays open.
            mock_runtime.image.return_value = mock_runtime.container.return_value.image
            retained = mock_runtime.container.return_value
            retained.state = "exited"
            retained.start.side_effect = lambda: setattr(retained, "state", "running")
            with mock_git_config():
                buffer = StringIO()
                with redirect_stdout(buffer):
                    ensure_task_running(project_name, tid)

                # Verify container(cname).start() was called
                mock_runtime.container.assert_any_call(cname)
                mock_runtime.container.return_value.start.assert_called_once_with()

                # Verify metadata mode is preserved
                meta = read_task_meta(meta_dir, tid) or {}
                assert meta["mode"] == "cli"

    def test_copy_to_clipboard_empty_text(self) -> None:
        """Test copy_to_clipboard_detailed returns failure for empty text."""
        result = copy_to_clipboard_detailed("")
        assert not result.ok

    def test_copy_to_clipboard_success_wl_copy(self) -> None:
        """Test copy_to_clipboard_detailed succeeds with wl-copy."""
        with unittest.mock.patch.dict(
            os.environ, {"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"}
        ):
            with unittest.mock.patch(
                "terok.tui.clipboard.find_host_tool", return_value="/usr/bin/wl-copy"
            ):
                with unittest.mock.patch("terok.tui.clipboard.subprocess.run") as run_mock:
                    run_mock.return_value = subprocess.CompletedProcess(args=[], returncode=0)

                    result = copy_to_clipboard_detailed("test content")
                    assert result.ok

                    run_mock.assert_called_once()
                    args, kwargs = run_mock.call_args
                    assert args[0][0] == "/usr/bin/wl-copy"
                    assert kwargs["input"] == "test content"
                    assert kwargs["check"]
                    assert kwargs["text"]
                    # wl-copy's daemon inherits stdout; piping it would
                    # hang the caller forever, so we send it to /dev/null
                    # and only keep stderr for error reporting.
                    assert kwargs["stdout"] == subprocess.DEVNULL
                    assert kwargs["stderr"] == subprocess.PIPE
                    assert kwargs["timeout"] > 0

    def test_copy_to_clipboard_fallback_to_xclip(self) -> None:
        """Test copy_to_clipboard_detailed uses xclip on X11 when available."""
        # Ensure Wayland environment variables are not set to force X11 detection
        env = {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0", "WAYLAND_DISPLAY": ""}

        with unittest.mock.patch.dict(os.environ, env, clear=False):
            with unittest.mock.patch(
                "terok.tui.clipboard.find_host_tool", return_value="/usr/bin/xclip"
            ):
                with unittest.mock.patch("terok.tui.clipboard.subprocess.run") as run_mock:
                    run_mock.return_value = subprocess.CompletedProcess(args=[], returncode=0)

                    result = copy_to_clipboard_detailed("test content")
                    assert result.ok

                    run_mock.assert_called_once()
                    args, _kwargs = run_mock.call_args
                    assert args[0][0] == "/usr/bin/xclip"

    def test_copy_to_clipboard_fallback_to_pbcopy(self) -> None:
        """Test copy_to_clipboard_detailed uses pbcopy on macOS and sets method field."""
        with unittest.mock.patch("terok.tui.clipboard.sys.platform", "darwin"):
            with unittest.mock.patch(
                "terok.tui.clipboard.find_host_tool", return_value="/usr/bin/pbcopy"
            ):
                with unittest.mock.patch("terok.tui.clipboard.subprocess.run") as run_mock:
                    run_mock.return_value = subprocess.CompletedProcess(args=[], returncode=0)

                    result = copy_to_clipboard_detailed("test content")
                    assert result.ok
                    assert result.method == "pbcopy"

                    run_mock.assert_called_once()
                    args, _kwargs = run_mock.call_args
                    assert args[0][0] == "/usr/bin/pbcopy"

    def test_clipboard_executes_absolute_match_not_relative_shadow(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The executable selected by safe lookup is also the one launched."""
        output = tmp_path / "clipboard.json"
        for directory in (tmp_path / "relative", tmp_path / "absolute tools"):
            directory.mkdir()
            helper = directory / "wl-copy"
            helper.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "from pathlib import Path\n"
                f"Path({str(output)!r}).write_text(json.dumps(["
                f"{directory.name!r}, sys.stdin.read(), *sys.argv[1:]]))\n"
            )
            helper.chmod(0o700)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PATH", f"relative:{tmp_path / 'absolute tools'}")
        monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
        monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
        monkeypatch.delenv("DISPLAY", raising=False)
        monkeypatch.setattr("terok.tui.clipboard.sys.platform", "linux")

        result = copy_to_clipboard_detailed("test content")

        assert result.ok
        assert result.method == "wl-copy"
        assert get_clipboard_helper_status().available == ("wl-copy",)
        assert json.loads(output.read_text()) == [
            "absolute tools",
            "test content",
            "--type",
            "text/plain",
        ]

    def test_copy_to_clipboard_all_fail(self) -> None:
        """Test copy_to_clipboard_detailed returns proper error when all clipboard utilities fail."""
        with unittest.mock.patch.dict(os.environ, {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}):

            def which_side_effect(name: str):
                if name in ("xclip", "xsel"):
                    return f"/usr/bin/{name}"
                return None

            with unittest.mock.patch(
                "terok.tui.clipboard.find_host_tool", side_effect=which_side_effect
            ):
                with unittest.mock.patch("terok.tui.clipboard.subprocess.run") as run_mock:
                    run_mock.side_effect = subprocess.CalledProcessError(
                        1, ["xclip"], stderr="boom"
                    )

                    result = copy_to_clipboard_detailed("test content")
                    assert not result.ok
                    assert result.error is not None
                    assert "failed" in result.error

                    assert run_mock.call_count == 2

    def test_copy_to_clipboard_helper_timeout_does_not_hang(self) -> None:
        """A helper that times out must surface as an error, not hang the caller.

        wl-copy's fork-a-daemon behaviour used to deadlock ``subprocess.run``
        when stdout was captured; stdout is now ``DEVNULL`` and the call has
        a hard timeout.  If either defence regresses the caller freezes.

        Also locks in the contract that ``hint`` stays ``None`` when a
        helper was available but failed at runtime — the user already
        has wl-clipboard, so suggesting they install it would be wrong.
        """
        with unittest.mock.patch.dict(
            os.environ, {"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"}
        ):
            with unittest.mock.patch(
                "terok.tui.clipboard.find_host_tool", return_value="/usr/bin/wl-copy"
            ):
                with unittest.mock.patch("terok.tui.clipboard.subprocess.run") as run_mock:
                    run_mock.side_effect = subprocess.TimeoutExpired(cmd=["wl-copy"], timeout=3.0)

                    result = copy_to_clipboard_detailed("test content")
                    assert not result.ok
                    assert result.error is not None
                    assert "timed out" in result.error
                    # A misleading "install wl-clipboard" hint on a system that
                    # already has wl-clipboard would wrongly take precedence
                    # over the real timeout message at the call sites that
                    # prefer ``hint`` over ``error``.
                    assert result.hint is None

    def test_get_clipboard_helper_status_with_available_helpers(self) -> None:
        """Test get_clipboard_helper_status returns available helpers on macOS."""
        with unittest.mock.patch("terok.tui.clipboard.sys.platform", "darwin"):
            with unittest.mock.patch(
                "terok.tui.clipboard.find_host_tool", return_value="/usr/bin/pbcopy"
            ):
                status = get_clipboard_helper_status()
                assert status.available
                assert "pbcopy" in status.available
                assert status.hint is None

    def test_get_clipboard_helper_status_no_helpers_wayland(self) -> None:
        """Test get_clipboard_helper_status returns hint for Wayland when no helpers available."""
        with unittest.mock.patch.dict(
            os.environ, {"XDG_SESSION_TYPE": "wayland", "WAYLAND_DISPLAY": "wayland-0"}
        ):
            with unittest.mock.patch("terok.tui.clipboard.find_host_tool", return_value=None):
                status = get_clipboard_helper_status()
                assert status.available == ()
                assert status.hint is not None
                assert "wl-clipboard" in status.hint

    def test_get_clipboard_helper_status_no_helpers_x11(self) -> None:
        """Test get_clipboard_helper_status returns hint for X11 when no helpers available."""
        with unittest.mock.patch.dict(os.environ, {"XDG_SESSION_TYPE": "x11", "DISPLAY": ":0"}):
            with unittest.mock.patch("terok.tui.clipboard.find_host_tool", return_value=None):
                status = get_clipboard_helper_status()
                assert status.available == ()
                assert status.hint is not None
                assert "xclip" in status.hint

    @unittest.mock.patch(
        "terok.lib.orchestration.environment.mint_gate_token", return_value="tok" * 10 + "ab"
    )
    def test_build_task_env_gatekeeping_expose_external_remote_enabled(self, *_mocks) -> None:
        """Test expose_external_remote=true with upstream_url sets EXTERNAL_REMOTE_URL."""
        project_name = "proj_external_remote_enabled"
        upstream_url = "https://github.com/example/repo.git"
        with project_env(
            f"project:\n  id: {project_name}\n  security_class: gatekeeping\ngit:\n  upstream_url: {upstream_url}\n  default_branch: main\ngatekeeping:\n  expose_external_remote: true\n",
            project_name=project_name,
            with_config_file=True,
            with_gate=True,
        ):
            _seed_task_meta(project_name, "10")
            env, _, _, _context = build_task_env_and_volumes(
                project=load_project(project_name),
                task_id="10",
            )

            # Verify EXTERNAL_REMOTE_URL is set when expose_external_remote is enabled
            assert env["EXTERNAL_REMOTE_URL"] == upstream_url
            # Verify gatekeeping mode settings are still correct
            assert "http://" in env["CODE_REPO"]
            assert _gate_repo_fragment(project_name) in env["CODE_REPO"]

    @unittest.mock.patch(
        "terok.lib.orchestration.environment.mint_gate_token", return_value="tok" * 10 + "ab"
    )
    def test_build_task_env_gatekeeping_expose_external_remote_disabled(self, *_mocks) -> None:
        """Test expose_external_remote=false does not set EXTERNAL_REMOTE_URL."""
        project_name = "proj_external_remote_disabled"
        upstream_url = "https://github.com/example/repo.git"
        with project_env(
            f"project:\n  id: {project_name}\n  security_class: gatekeeping\ngit:\n  upstream_url: {upstream_url}\n  default_branch: main\ngatekeeping:\n  expose_external_remote: false\n",
            project_name=project_name,
            with_config_file=True,
            with_gate=True,
        ):
            _seed_task_meta(project_name, "11")
            env, _, _, _context = build_task_env_and_volumes(
                project=load_project(project_name),
                task_id="11",
            )

            # Verify EXTERNAL_REMOTE_URL is NOT set when expose_external_remote is false
            assert "EXTERNAL_REMOTE_URL" not in env
            # Verify gatekeeping mode settings are still correct
            assert "http://" in env["CODE_REPO"]
            assert _gate_repo_fragment(project_name) in env["CODE_REPO"]

    @unittest.mock.patch(
        "terok.lib.orchestration.environment.mint_gate_token", return_value="tok" * 10 + "ab"
    )
    def test_build_task_env_gatekeeping_expose_external_remote_no_upstream(self, *_mocks) -> None:
        """Test expose_external_remote=true without upstream_url does not set EXTERNAL_REMOTE_URL."""
        project_name = "proj_external_remote_no_upstream"
        with project_env(
            f"project:\n  id: {project_name}\n  security_class: gatekeeping\ngit:\n  default_branch: main\ngatekeeping:\n  expose_external_remote: true\n",
            project_name=project_name,
            with_config_file=True,
            with_gate=True,
        ):
            _seed_task_meta(project_name, "12")
            env, _, _, _context = build_task_env_and_volumes(
                project=load_project(project_name),
                task_id="12",
            )

            # Verify EXTERNAL_REMOTE_URL is NOT set when upstream_url is missing
            assert "EXTERNAL_REMOTE_URL" not in env
            # Verify gatekeeping mode settings are still correct
            assert "http://" in env["CODE_REPO"]
            assert _gate_repo_fragment(project_name) in env["CODE_REPO"]

    @unittest.mock.patch(
        "terok.lib.orchestration.environment.mint_gate_token", return_value="tok" * 10 + "ab"
    )
    def test_build_task_env_online_propagates_gate_remote_url(self, *_mocks) -> None:
        """Online mode forwards GATE_REMOTE_URL through to the container env.

        Regression: ``_security_mode_env_and_volumes`` set the var but the
        outer ``build_task_env_and_volumes`` only forwards an explicit
        allowlist of keys from ``sec_env``.  Missing the var here means
        the init script never adds the ``gate`` remote.
        """
        project_name = "proj_gate_remote_online"
        upstream_url = "https://github.com/example/repo.git"
        with project_env(
            f"project:\n  id: {project_name}\n  security_class: online\ngit:\n  upstream_url: {upstream_url}\n  default_branch: main\n",
            project_name=project_name,
            with_config_file=True,
            with_gate=True,
        ):
            _seed_task_meta(project_name, "13")
            env, _, _, _context = build_task_env_and_volumes(
                project=load_project(project_name),
                task_id="13",
            )

            assert "http://" in env["GATE_REMOTE_URL"]
            assert _gate_repo_fragment(project_name) in env["GATE_REMOTE_URL"]
            # Origin still points at upstream — gate is the secondary remote.
            assert env["CODE_REPO"] == upstream_url


class TestToadHelpers:
    """Tests for the toad-token + URL helpers that gate Caddy ingress."""

    def test_url_host_brackets_ipv6(self) -> None:
        """IPv6 literals get wrapped in square brackets, others pass through."""
        assert url_host("127.0.0.1") == "127.0.0.1"
        assert url_host("example.com") == "example.com"
        assert url_host("::1") == "[::1]"
        assert url_host("2001:db8::1") == "[2001:db8::1]"
        # Already-bracketed input is left alone (no double-bracketing).
        assert url_host("[::1]") == "[::1]"

    def test_toad_browser_url_embeds_token_and_brackets_ipv6(self) -> None:
        """The first-hit URL seeds the Caddy cookie and brackets IPv6 hosts."""
        assert _toad_browser_url("127.0.0.1", 8080, "abc") == "http://127.0.0.1:8080/?token=abc"
        assert _toad_browser_url("::1", 8080, "abc") == "http://[::1]:8080/?token=abc"

    def test_ensure_toad_token_creates_file_with_0600(self, tmp_path: Path) -> None:
        """Fresh call mints a urlsafe token, writes it 0600, returns it."""
        token = _ensure_toad_token(tmp_path / "agent-config")
        path = tmp_path / "agent-inputs" / "toad.token"
        import stat as _stat

        assert path.read_text() == token
        assert _stat.S_IMODE(path.stat().st_mode) == 0o600
        # 32-byte urlsafe token → at least 43 chars, plain `[A-Za-z0-9_-]`.
        assert len(token) >= 43
        assert re.match(r"^[A-Za-z0-9_\-]+$", token)

    def test_ensure_toad_token_reuses_existing(self, tmp_path: Path) -> None:
        """Passing *existing* rewrites the same value (restart path)."""
        token = _ensure_toad_token(tmp_path / "agent-config", existing="deadbeef")
        assert token == "deadbeef"
        assert (tmp_path / "agent-inputs" / "toad.token").read_text() == "deadbeef"

    @pytest.mark.parametrize("link", ["symlink", "hardlink"])
    def test_ensure_toad_token_refuses_link_without_clobbering_victim(
        self, tmp_path: Path, link: str
    ) -> None:
        """Even a linked host input is refused rather than silently accepted."""
        from terok_util import UnsafePathError

        victim = tmp_path / "victim"
        victim.write_text("sensitive")
        target = tmp_path / "agent-inputs" / "toad.token"
        target.parent.mkdir()
        if link == "symlink":
            target.symlink_to(victim)
        else:
            os.link(victim, target)
        with pytest.raises(UnsafePathError):
            _ensure_toad_token(tmp_path / "agent-config")
        assert victim.read_text() == "sensitive"

    def test_rehydrate_toad_token_writes_file_from_metadata(self, tmp_path: Path) -> None:
        """Saved token in ``meta`` is returned and rewritten to disk."""
        project_name = "proj_rehydrate"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
            with_config_file=True,
            clear_env=True,
        ):
            task_id = task_new(project_name)
            project = load_project(project_name)
            agent_cfg = project.tasks_root / str(task_id) / "agent-config"
            agent_cfg.mkdir(parents=True, exist_ok=True)

            out = _rehydrate_toad_token(
                project, task_id, {"web_token": "persisted-value"}, cname="c1"
            )
            assert out == "persisted-value"
            assert (
                agent_cfg.parent / "agent-inputs" / "toad.token"
            ).read_text() == "persisted-value"

    def test_rehydrate_toad_token_requires_metadata(self) -> None:
        """Missing ``web_token`` raises a clear SystemExit — tells the user to re-create."""
        project_name = "proj_no_token"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
            with_config_file=True,
            clear_env=True,
        ):
            task_id = task_new(project_name)
            project = load_project(project_name)
            with pytest.raises(SystemExit, match="no saved web_token"):
                _rehydrate_toad_token(project, task_id, {}, cname="c1")


class TestEnsureToadRunning:
    """End-to-end tests for the ensure ladder on existing toad containers."""

    @staticmethod
    def _seed_toad_meta(project_name: str, task_id: str, *, port: int, token: str) -> None:
        """Preload task metadata as if a toad launch had already succeeded."""
        project = load_project(project_name)
        meta, dossier_handle = load_task_meta(project.name, task_id, "toad")
        meta.update({"mode": "toad", "web_port": port, "web_token": token, "web_bind": "127.0.0.1"})
        write_task_meta(dossier_handle, meta)
        (project.tasks_root / str(task_id) / "agent-config").mkdir(parents=True, exist_ok=True)

    def test_running_container_prints_tokenized_url(self, mock_runtime) -> None:
        """A running container short-circuits with the printed ``?token=…`` URL."""
        project_name = "proj_resume_running"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
            with_config_file=True,
            clear_env=True,
        ):
            tid = task_new(project_name)
            self._seed_toad_meta(project_name, tid, port=7862, token="tok-running")
            mock_runtime.container.return_value.state = "running"
            buf = StringIO()
            with (
                mock_git_config(),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.restart.assign_web_port",
                    return_value=7862,
                ),
                redirect_stdout(buf),
            ):
                ensure_task_running(project_name, tid)
            out = buf.getvalue()
            assert "is already running" in out
            assert "?token=tok-running" in out
            # Token file rehydrated even though the container was already up.
            project = load_project(project_name)
            assert (
                project.tasks_root / str(tid) / "agent-inputs" / "toad.token"
            ).read_text() == "tok-running"

    def test_stopped_container_restarts_and_prints_url(self, mock_runtime) -> None:
        """An existing-but-stopped container is started again with the same token."""
        project_name = "proj_resume_stopped"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
            with_config_file=True,
            clear_env=True,
        ):
            tid = task_new(project_name)
            self._seed_toad_meta(project_name, tid, port=7863, token="tok-stopped")
            mock_runtime.container.return_value.state = "exited"
            mock_runtime.image.return_value = mock_runtime.container.return_value.image
            buf = StringIO()
            with (
                mock_git_config(),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.restart.assign_web_port",
                    return_value=7863,
                ),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.restart._podman_start",
                ),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.restart._assert_running",
                ),
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.restart._apply_shield_policy",
                ),
                redirect_stdout(buf),
            ):
                ensure_task_running(project_name, tid)
            out = buf.getvalue()
            assert "Restarted task" in out
            assert "?token=tok-stopped" in out

    def test_rejects_changed_port(self, mock_runtime) -> None:
        """If the saved port is taken by another user, fail fast."""
        project_name = "proj_resume_taken"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
            with_config_file=True,
            clear_env=True,
        ):
            tid = task_new(project_name)
            self._seed_toad_meta(project_name, tid, port=7864, token="tok")
            mock_runtime.container.return_value.state = "running"
            with (
                unittest.mock.patch(
                    "terok.lib.orchestration.task_runners.restart.assign_web_port",
                    return_value=9999,  # allocator returned a different port
                ),
                pytest.raises(SystemExit, match="no longer available"),
            ):
                ensure_task_running(project_name, tid)


class TestTaskLogs:
    """Tests for task_logs() function."""

    def _setup_task_with_mode(self, project_name, mode="run"):
        """Create a task and set its mode in metadata."""
        task_id = task_new(project_name)
        # Manually update metadata to set mode (normally done by task runners)
        meta_dir = tasks_meta_dir(project_name)
        meta = read_task_meta(meta_dir, task_id) or {}
        meta["mode"] = mode
        write_task_meta(dossier_path(meta_dir, task_id), meta)
        return task_id

    def test_unknown_task_raises(self) -> None:
        """task_logs raises SystemExit for non-existent task."""
        with project_env(
            "project:\n  id: proj_logs1\n",
            project_name="proj_logs1",
        ):
            with mock_git_config():
                with pytest.raises(SystemExit) as cm:
                    task_logs("proj_logs1", "999")
                assert "Unknown task" in str(cm.value)

    def test_no_mode_raises(self) -> None:
        """task_logs raises SystemExit when task has no mode set."""
        with project_env(
            "project:\n  id: proj_logs2\n",
            project_name="proj_logs2",
        ):
            with mock_git_config():
                task_id = task_new("proj_logs2")
                with pytest.raises(SystemExit) as cm:
                    task_logs("proj_logs2", task_id)
                assert "never been run" in str(cm.value)

    def test_container_not_found_raises(self, mock_runtime) -> None:
        """task_logs raises SystemExit when container doesn't exist."""
        mock_runtime.container.return_value.state = None
        with project_env(
            "project:\n  id: proj_logs3\n",
            project_name="proj_logs3",
        ):
            with mock_git_config():
                task_id = self._setup_task_with_mode("proj_logs3", "run")
                with pytest.raises(SystemExit) as cm:
                    task_logs("proj_logs3", task_id)
                assert "does not exist" in str(cm.value)

    def test_negative_tail_raises(self, mock_runtime) -> None:
        """task_logs raises SystemExit for negative tail value."""
        mock_runtime.container.return_value.state = "running"
        with project_env(
            "project:\n  id: proj_logs4\n",
            project_name="proj_logs4",
        ):
            with mock_git_config():
                task_id = self._setup_task_with_mode("proj_logs4", "run")
                with pytest.raises(SystemExit) as cm:
                    task_logs("proj_logs4", task_id, LogViewOptions(tail=-1))
                assert "--tail must be >= 0" in str(cm.value)

    def test_raw_mode_exec(self, mock_runtime) -> None:
        """task_logs in raw mode calls os.execvp."""
        podman = str(MOCK_BASE / "host-bin" / "podman")
        mock_runtime.container.return_value.state = "exited"
        with project_env(
            "project:\n  id: proj_logs5\n",
            project_name="proj_logs5",
        ):
            with mock_git_config():
                task_id = self._setup_task_with_mode("proj_logs5", "cli")
                # os.execvp replaces the process, so mock it to raise SystemExit
                # to prevent fall-through to the formatted mode code path.
                captured_args = []

                def fake_execvp(file, args):
                    captured_args.append((file, args))
                    raise SystemExit(0)

                with (
                    unittest.mock.patch(
                        "terok.lib.domain.task_logs.require_host_tool", return_value=podman
                    ),
                    unittest.mock.patch(
                        "terok.lib.domain.task_logs.os.execvp", side_effect=fake_execvp
                    ),
                ):
                    with pytest.raises(SystemExit):
                        task_logs("proj_logs5", task_id, LogViewOptions(raw=True))
                    assert len(captured_args) == 1
                    assert captured_args[0][0] == podman
                    assert "logs" in captured_args[0][1]

    def test_raw_mode_podman_not_found(self, mock_runtime) -> None:
        """task_logs in raw mode raises SystemExit if podman not found."""
        mock_runtime.container.return_value.state = "exited"
        with project_env(
            "project:\n  id: proj_logs6\n",
            project_name="proj_logs6",
        ):
            with mock_git_config():
                task_id = self._setup_task_with_mode("proj_logs6", "cli")
                with unittest.mock.patch(
                    "terok.lib.domain.task_logs.os.execvp",
                    side_effect=FileNotFoundError("podman"),
                ):
                    with pytest.raises(SystemExit) as cm:
                        task_logs("proj_logs6", task_id, LogViewOptions(raw=True))
                    assert "podman not found" in str(cm.value)

    def test_formatted_mode_feeds_formatter(self, mock_runtime) -> None:
        """task_logs in formatted mode pipes lines through formatter."""
        mock_runtime.container.return_value.state = "exited"
        with project_env(
            "project:\n  id: proj_logs7\n",
            project_name="proj_logs7",
        ):
            with mock_git_config():
                task_id = self._setup_task_with_mode("proj_logs7", "run")

                # Create a mock process that returns some data then exits
                mock_proc = unittest.mock.Mock()
                mock_proc.stdout = unittest.mock.Mock()
                # First poll returns None (running), then 0 (exited), then 0 (finally block)
                mock_proc.poll = unittest.mock.Mock(side_effect=[None, 0, 0])
                # read1 returns data, then read returns remaining
                mock_proc.stdout.read1 = unittest.mock.Mock(return_value=b'{"type":"system"}\n')
                mock_proc.stdout.read = unittest.mock.Mock(return_value=b"")
                mock_proc.stdout.fileno = unittest.mock.Mock(return_value=3)
                mock_proc.stderr = unittest.mock.Mock()
                mock_proc.stderr.read = unittest.mock.Mock(return_value=b"")
                mock_proc.returncode = 0
                mock_proc.wait = unittest.mock.Mock()
                mock_proc.terminate = unittest.mock.Mock()

                mock_formatter = unittest.mock.Mock()

                with (
                    unittest.mock.patch(
                        "terok.lib.domain.task_logs.AgentRunner"
                    ) as mock_runner_cls,
                    unittest.mock.patch(
                        "terok.lib.domain.task_logs.auto_detect_formatter",
                        return_value=mock_formatter,
                    ),
                    unittest.mock.patch("select.select") as mock_select,
                ):
                    mock_runner_cls.return_value.stream_logs_process.return_value = mock_proc
                    mock_select.return_value = ([mock_proc.stdout], [], [])
                    buf = StringIO()
                    with redirect_stdout(buf):
                        task_logs("proj_logs7", task_id)

                    mock_runner_cls.return_value.stream_logs_process.assert_called_once()
                    mock_formatter.feed_line.assert_called()
                    mock_formatter.finish.assert_called_once()

    def test_formatted_mode_podman_not_found(self, mock_runtime) -> None:
        """task_logs in formatted mode raises SystemExit if podman not found."""
        mock_runtime.container.return_value.state = "running"
        with project_env(
            "project:\n  id: proj_logs8\n",
            project_name="proj_logs8",
        ):
            with mock_git_config():
                task_id = self._setup_task_with_mode("proj_logs8", "run")
                with unittest.mock.patch(
                    "terok.lib.domain.task_logs.AgentRunner"
                ) as mock_runner_cls:
                    mock_runner_cls.return_value.stream_logs_process.side_effect = (
                        FileNotFoundError("podman")
                    )
                    with pytest.raises(SystemExit) as cm:
                        task_logs("proj_logs8", task_id)
                    assert "podman not found" in str(cm.value)

    def test_persisted_logs_fallback(self, mock_runtime) -> None:
        """task_logs falls back to persisted log file when container is gone."""
        mock_runtime.container.return_value.state = None
        with project_env(
            "project:\n  id: proj_logs_persist\n",
            project_name="proj_logs_persist",
        ):
            with mock_git_config():
                task_id = self._setup_task_with_mode("proj_logs_persist", "run")

                # Create persisted log file
                from terok.lib.core.config import sandbox_live_dir

                task_dir = Path(sandbox_live_dir()) / "tasks" / "proj_logs_persist" / task_id
                logs_dir = task_dir / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                log_file = logs_dir / "container.log"
                log_file.write_text("line1\nline2\nline3\n", encoding="utf-8")

                mock_formatter = unittest.mock.Mock()

                with unittest.mock.patch(
                    "terok.lib.domain.task_logs.auto_detect_formatter",
                    return_value=mock_formatter,
                ):
                    buf = StringIO()
                    with redirect_stdout(buf):
                        task_logs("proj_logs_persist", task_id)

                    # Formatter should have been fed 3 lines
                    assert mock_formatter.feed_line.call_count == 3
                    mock_formatter.finish.assert_called_once()

    def test_persisted_logs_fallback_with_tail(self, mock_runtime) -> None:
        """task_logs persisted fallback respects --tail option."""
        mock_runtime.container.return_value.state = None
        with project_env(
            "project:\n  id: proj_logs_tail\n",
            project_name="proj_logs_tail",
        ):
            with mock_git_config():
                task_id = self._setup_task_with_mode("proj_logs_tail", "run")

                from terok.lib.core.config import sandbox_live_dir

                task_dir = Path(sandbox_live_dir()) / "tasks" / "proj_logs_tail" / task_id
                logs_dir = task_dir / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                log_file = logs_dir / "container.log"
                log_file.write_text("a\nb\nc\nd\ne\n", encoding="utf-8")

                mock_formatter = unittest.mock.Mock()

                with unittest.mock.patch(
                    "terok.lib.domain.task_logs.auto_detect_formatter",
                    return_value=mock_formatter,
                ):
                    task_logs("proj_logs_tail", task_id, LogViewOptions(tail=2))
                    assert mock_formatter.feed_line.call_count == 2

    def test_no_container_no_logs_raises(self, mock_runtime) -> None:
        """task_logs raises when container is gone and no persisted logs exist."""
        mock_runtime.container.return_value.state = None
        with project_env(
            "project:\n  id: proj_logs_nolog\n",
            project_name="proj_logs_nolog",
        ):
            with mock_git_config():
                task_id = self._setup_task_with_mode("proj_logs_nolog", "run")
                with pytest.raises(SystemExit) as cm:
                    task_logs("proj_logs_nolog", task_id)
                assert "no persisted logs found" in str(cm.value)

    def test_negative_tail_persisted_fallback_raises(self, mock_runtime) -> None:
        """task_logs raises for negative tail even when falling back to persisted logs."""
        mock_runtime.container.return_value.state = None
        with project_env(
            "project:\n  id: proj_logs_negtail\n",
            project_name="proj_logs_negtail",
        ):
            with mock_git_config():
                task_id = self._setup_task_with_mode("proj_logs_negtail", "run")

                from terok.lib.core.config import sandbox_live_dir

                task_dir = Path(sandbox_live_dir()) / "tasks" / "proj_logs_negtail" / task_id
                logs_dir = task_dir / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                (logs_dir / "container.log").write_text("a\nb\n")

                with pytest.raises(SystemExit) as cm:
                    task_logs("proj_logs_negtail", task_id, LogViewOptions(tail=-1))
                assert "--tail must be >= 0" in str(cm.value)


class TestTaskArchive:
    """Tests for task archival on deletion."""

    def test_task_delete_creates_archive(self) -> None:
        """task_delete archives metadata and logs before cleanup."""
        project_name = "proj_archive1"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ) as ctx:
            with mock_git_config():
                task_id = task_new(project_name)
                meta_dir = ctx.state_dir / "projects" / project_name / "tasks"

                # Set mode in metadata (simulating a task that ran)
                meta = read_task_meta(meta_dir, task_id) or {}
                meta["mode"] = "run"
                meta["name"] = "test-task"
                meta["exit_code"] = 0
                write_task_meta(dossier_path(meta_dir, task_id), meta)

                # Create logs dir to simulate persisted logs
                task_dir = ctx.state_dir / "tasks" / project_name / task_id
                logs_dir = task_dir / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                (logs_dir / "container.log").write_text("log content\n")

                log_content = "captured log output\n"

                def _fake_capture(self, cname, dest, *, timestamps=True, timeout=60.0):
                    dest.write_text(log_content)
                    return True

                with unittest.mock.patch(
                    "terok_executor.AgentRunner.capture_logs",
                    new=_fake_capture,
                ):
                    task_delete(project_name, task_id)

                # Task should be deleted
                assert not dossier_path(meta_dir, task_id).exists()

                # Archive should exist under namespace archive tree
                from terok.lib.orchestration.tasks import tasks_archive_dir

                archive_root = tasks_archive_dir(project_name)
                assert archive_root.is_dir()
                archives = list(archive_root.iterdir())
                assert len(archives) == 1

                archive_entry = archives[0]
                # Archive dir name contains task_id and name
                assert task_id in archive_entry.name
                assert "test-task" in archive_entry.name

                # Archive should contain task.json
                archived_meta = archive_entry / "task.json"
                assert archived_meta.is_file()
                archived_data = json.loads(archived_meta.read_text() or "{}")
                assert archived_data["task_id"] == task_id
                assert archived_data["name"] == "test-task"

                # Archive should contain logs (captured from podman)
                archived_logs = archive_entry / "logs" / "container.log"
                assert archived_logs.is_file()
                assert archived_logs.read_text() == "captured log output\n"

    def test_task_delete_archives_without_logs(self) -> None:
        """task_delete still archives metadata even when no logs exist."""
        project_name = "proj_archive2"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ):
            with mock_git_config():
                task_id = task_new(project_name)

                def fake_run(cmd, *, stdout=None, stderr=None, timeout=None, **kw):
                    """No-op mock for subprocess.run."""
                    result = unittest.mock.Mock()
                    result.returncode = 0
                    return result

                with unittest.mock.patch(
                    "terok_executor.AgentRunner.capture_logs",
                    return_value=True,
                ):
                    task_delete(project_name, task_id)

                from terok.lib.orchestration.tasks import tasks_archive_dir

                archive_root = tasks_archive_dir(project_name)
                assert archive_root.is_dir()
                archives = list(archive_root.iterdir())
                assert len(archives) == 1

                # Should have task.json but no logs subdir
                archive_entry = archives[0]
                assert (archive_entry / "task.json").is_file()
                assert not (archive_entry / "logs").exists()

    def test_list_archived_tasks(self) -> None:
        """list_archived_tasks returns archived tasks sorted newest-first."""
        from terok.lib.orchestration.tasks import list_archived_tasks, tasks_archive_dir

        project_name = "proj_archive3"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ):
            # Create archive entries manually
            archive_root = tasks_archive_dir(project_name)
            archive_root.mkdir(parents=True, exist_ok=True)

            for i, ts in enumerate(["20260301T100000Z", "20260302T100000Z", "20260303T100000Z"]):
                entry_dir = archive_root / f"{ts}_{i + 1}_task-{i + 1}"
                entry_dir.mkdir()
                (entry_dir / "task.json").write_text(
                    json.dumps(
                        {
                            "task_id": str(i + 1),
                            "name": f"task-{i + 1}",
                            "mode": "run",
                            "exit_code": 0,
                        },
                        indent=2,
                    )
                )

            archived = list_archived_tasks(project_name)
            assert len(archived) == 3
            # Newest first
            assert archived[0].task_id == "3"
            assert archived[1].task_id == "2"
            assert archived[2].task_id == "1"
            assert archived[0].archived_at == "20260303T100000Z"

    def test_task_archive_logs(self) -> None:
        """task_archive_logs returns log file path for matching archive."""
        from terok.lib.orchestration.tasks import task_archive_logs, tasks_archive_dir

        project_name = "proj_archive4"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ):
            archive_root = tasks_archive_dir(project_name)
            entry_dir = archive_root / "20260305T120000Z_1_my-task"
            logs_dir = entry_dir / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            (logs_dir / "container.log").write_text("archived log\n")

            # Full match
            result = task_archive_logs(project_name, "20260305T120000Z_1_my-task")
            assert result is not None
            assert result.read_text() == "archived log\n"

            # Prefix match
            result = task_archive_logs(project_name, "20260305T120000Z")
            assert result is not None

            # No match
            result = task_archive_logs(project_name, "20990101")
            assert result is None

    def test_task_archive_list_empty(self) -> None:
        """task_archive_list prints message when no archives exist."""
        from terok.lib.orchestration.tasks import task_archive_list

        project_name = "proj_archive5"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ):
            buf = StringIO()
            with redirect_stdout(buf):
                task_archive_list(project_name)
            assert "No archived tasks found" in buf.getvalue()

    def test_capture_task_logs(self) -> None:
        """capture_task_logs delegates to AgentRunner.capture_logs and
        returns the log file path when the executor reports success."""
        from terok.lib.orchestration.tasks import capture_task_logs

        project_name = "proj_capture1"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ):
            with mock_git_config():
                task_id = task_new(project_name)

                log_content = "2026-03-05T12:00:00Z stdout line\n"

                def fake_capture(self, cname, dest, *, timestamps=True, timeout=60.0):
                    """Simulate AgentRunner.capture_logs writing to *dest*."""
                    dest.write_text(log_content)
                    return True

                with unittest.mock.patch(
                    "terok_executor.AgentRunner.capture_logs",
                    new=fake_capture,
                ):
                    log_file = capture_task_logs(project_name, task_id, "run")

                assert log_file is not None
                assert "stdout line" in log_file.read_text()

    def test_capture_task_logs_podman_not_found(self) -> None:
        """capture_task_logs returns None when the executor reports failure
        (podman missing, timeout, non-zero returncode — all surface the same
        way through AgentRunner.capture_logs)."""
        from terok.lib.orchestration.tasks import capture_task_logs

        project_name = "proj_capture2"
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ):
            with mock_git_config():
                task_id = task_new(project_name)

                with unittest.mock.patch(
                    "terok_executor.AgentRunner.capture_logs",
                    return_value=False,
                ):
                    result = capture_task_logs(project_name, task_id, "run")

                assert result is None


class TestTaskDeleteSidecarSweep:
    """``_task_delete`` sweeps per-container sidecar state at real teardown.

    The supervisor sidecar deliberately survives container stops (a
    stopped container must come back supervised on ``podman start``),
    so task delete is where it actually goes — but only once the
    containers are confirmed gone, because a still-live container needs
    its sidecar for the next restart.
    """

    def _delete_with_sweep_mock(
        self,
        mock_runtime,
        project_name: str,
        *,
        container_results: list | None = None,
        sweep_side_effect: BaseException | None = None,
    ) -> tuple[TaskDeleteResult, unittest.mock.MagicMock, str]:
        """Create + delete a task with ``remove_container_state`` mocked out."""
        from types import SimpleNamespace

        mock_runtime.force_remove.return_value = [
            SimpleNamespace(**r) for r in (container_results or [])
        ]
        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ):
            with mock_git_config():
                task_id = task_new(project_name)
                with (
                    unittest.mock.patch(
                        "terok_executor.AgentRunner.capture_logs",
                        return_value=True,
                    ),
                    unittest.mock.patch(
                        "terok.lib.orchestration.tasks.lifecycle.remove_container_state",
                        side_effect=sweep_side_effect,
                    ) as sweep,
                ):
                    result = task_delete(project_name, task_id)
        return result, sweep, task_id

    def test_clean_delete_sweeps_every_mode_container(self, mock_runtime) -> None:
        """After successful removal, every mode's name-keyed state is swept."""
        from terok.lib.core.task_state import CONTAINER_MODES, container_name

        result, sweep, task_id = self._delete_with_sweep_mock(mock_runtime, "proj_sweep1")
        assert result.warnings == []
        swept = {call.args[0] for call in sweep.call_args_list}
        assert swept == {
            container_name("proj_sweep1", mode, str(task_id)) for mode in CONTAINER_MODES
        }

    def test_failed_removal_keeps_sidecars(self, mock_runtime) -> None:
        """A live container still needs its sidecar — no sweep on failed removal."""
        result, sweep, _ = self._delete_with_sweep_mock(
            mock_runtime,
            "proj_sweep2",
            container_results=[{"name": "c1", "removed": False, "error": "locked"}],
        )
        sweep.assert_not_called()
        assert any("supervisor may still be live" in w for w in result.warnings)

    def test_sweep_failure_collects_warning(self, mock_runtime) -> None:
        """A failing sweep is a warning like every other delete step, not a crash."""
        result, sweep, _ = self._delete_with_sweep_mock(
            mock_runtime,
            "proj_sweep3",
            sweep_side_effect=OSError("read-only fs"),
        )
        assert sweep.called
        assert any("Container state sweep failed" in w for w in result.warnings)


class TestTaskDeleteWarnings:
    """Verify that _task_delete collects per-step warnings."""

    @staticmethod
    def _make_rm_result(name: str, removed: bool, error: str | None = None):
        """Build a duck-typed ContainerRemoveResult for testing."""
        from types import SimpleNamespace

        return SimpleNamespace(name=name, removed=removed, error=error)

    def _delete_with_mocks(
        self,
        mock_runtime,
        project_name: str = "proj_warn",
        *,
        container_results: list | None = None,
        rmtree_side_effect: BaseException | None = None,
        unlink_side_effect: BaseException | None = None,
    ) -> TaskDeleteResult:
        """Create a task and delete it with configurable failure injections."""
        if container_results is None:
            container_results = []

        mock_runtime.force_remove.return_value = [
            self._make_rm_result(**r) for r in container_results
        ]

        with project_env(
            f"project:\n  id: {project_name}\n",
            project_name=project_name,
        ):
            with mock_git_config():
                task_id = task_new(project_name)

                patches = [
                    unittest.mock.patch(
                        "terok_executor.AgentRunner.capture_logs",
                        return_value=True,
                    ),
                ]
                if rmtree_side_effect:
                    patches.append(
                        unittest.mock.patch(
                            "terok.lib.orchestration.tasks.lifecycle.shutil.rmtree",
                            side_effect=rmtree_side_effect,
                        )
                    )

                with contextlib.ExitStack() as stack:
                    for p in patches:
                        stack.enter_context(p)

                    if unlink_side_effect:
                        orig_unlink = Path.unlink

                        def _guarded_unlink(self, *a, **kw):
                            if "tasks" in str(self) and self.suffix == ".json":
                                raise unlink_side_effect
                            return orig_unlink(self, *a, **kw)

                        stack.enter_context(
                            unittest.mock.patch.object(Path, "unlink", _guarded_unlink)
                        )

                    return task_delete(project_name, task_id)

    def test_clean_delete_returns_empty_warnings(self, mock_runtime) -> None:
        """Normal deletion returns TaskDeleteResult with no warnings."""
        result = self._delete_with_mocks(mock_runtime, project_name="proj_warn1")
        assert isinstance(result, TaskDeleteResult)
        assert result.warnings == []

    def test_container_rm_failure_produces_warning(self, mock_runtime) -> None:
        """Failed container removal adds a warning and keeps port claimed."""
        result = self._delete_with_mocks(
            mock_runtime,
            project_name="proj_warn3",
            container_results=[
                {"name": "proj-cli-1", "removed": True},
                {"name": "proj-web-1", "removed": False, "error": "locked"},
            ],
        )
        assert any("proj-web-1" in w and "locked" in w for w in result.warnings)
        assert not any("proj-cli-1" in w for w in result.warnings)
        assert any("Web port kept claimed" in w for w in result.warnings)

    def test_workspace_rm_failure_produces_warning(self, mock_runtime) -> None:
        """Failed workspace rmtree adds a warning."""
        result = self._delete_with_mocks(
            mock_runtime,
            project_name="proj_warn4",
            rmtree_side_effect=PermissionError("busy"),
        )
        assert any("Workspace removal" in w for w in result.warnings)

    def test_metadata_rm_failure_produces_warning(self, mock_runtime) -> None:
        """Failed metadata unlink adds a warning."""
        result = self._delete_with_mocks(
            mock_runtime,
            project_name="proj_warn5",
            unlink_side_effect=PermissionError("read-only"),
        )
        assert any("Metadata removal" in w for w in result.warnings)

    def test_multiple_failures_collected(self, mock_runtime) -> None:
        """Multiple failures from different steps all appear in warnings."""
        result = self._delete_with_mocks(
            mock_runtime,
            project_name="proj_warn6",
            container_results=[
                {"name": "c1", "removed": False, "error": "timeout"},
            ],
            rmtree_side_effect=OSError("nfs stale"),
        )
        assert len(result.warnings) >= 3
        assert any("c1" in w for w in result.warnings)
        assert any("Workspace" in w for w in result.warnings)
        assert any("Web port kept claimed" in w for w in result.warnings)


class TestArchiveMetaLoading:
    """_load_archived_task_meta reads task.json and tolerates corrupt snapshots."""

    def test_corrupt_json_returns_none(self, tmp_path: Path) -> None:
        """A malformed task.json yields None rather than raising."""
        from terok.lib.orchestration.tasks.archive import _load_archived_task_meta

        entry = tmp_path / "entry"
        entry.mkdir()
        (entry / "task.json").write_text("{not json")
        assert _load_archived_task_meta(entry) is None

    def test_missing_snapshot_returns_none(self, tmp_path: Path) -> None:
        """An archive entry with neither task.json nor task.yml yields None."""
        from terok.lib.orchestration.tasks.archive import _load_archived_task_meta

        entry = tmp_path / "entry"
        entry.mkdir()
        assert _load_archived_task_meta(entry) is None

    def test_empty_json_reads_as_empty_dict(self, tmp_path: Path) -> None:
        """A whitespace-only task.json reads as an empty dict, not None."""
        from terok.lib.orchestration.tasks.archive import _load_archived_task_meta

        entry = tmp_path / "entry"
        entry.mkdir()
        (entry / "task.json").write_text("  \n")
        assert _load_archived_task_meta(entry) == {}


class TestArchiveListing:
    """list / format / log-lookup over the archive tree."""

    def test_list_skips_non_dirs_and_unparseable_entries(self) -> None:
        """A stray file and a snapshot-less dir are both skipped."""
        from terok.lib.orchestration.tasks import list_archived_tasks, tasks_archive_dir

        pid = "proj_arc_skip"
        with project_env(f"project:\n  id: {pid}\n", project_name=pid):
            root = tasks_archive_dir(pid)
            root.mkdir(parents=True)
            (root / "stray-file.txt").write_text("not a dir")
            (root / "20260101T000000Z_g1v2h").mkdir()  # dir, no snapshot
            good = root / "20260102T000000Z_p7fmn_done"
            good.mkdir()
            (good / "task.json").write_text(
                '{"task_id": "p7fmn", "name": "done", "mode": "run", "exit_code": 0}'
            )
            assert [a.task_id for a in list_archived_tasks(pid)] == ["p7fmn"]

    def test_archive_list_formats_mode_and_exit(self) -> None:
        """task_archive_list renders the mode= / exit= extras for a populated entry."""
        from terok.lib.orchestration.tasks import task_archive_list, tasks_archive_dir

        pid = "proj_arc_fmt"
        with project_env(f"project:\n  id: {pid}\n", project_name=pid):
            entry = tasks_archive_dir(pid) / "20260103T120000Z_k3v8h_fix-bug"
            entry.mkdir(parents=True)
            (entry / "task.json").write_text(
                '{"task_id": "k3v8h", "name": "fix-bug", "mode": "run", "exit_code": 1}'
            )
            buf = StringIO()
            with redirect_stdout(buf):
                task_archive_list(pid)
            out = buf.getvalue()
            assert "k3v8h" in out and "fix-bug" in out
            assert "mode=run" in out and "exit=1" in out

    def test_archive_logs_returns_none_when_no_archive_dir(self) -> None:
        """task_archive_logs yields None when the project has no archive tree yet."""
        from terok.lib.orchestration.tasks import task_archive_logs

        pid = "proj_arc_nodir"
        with project_env(f"project:\n  id: {pid}\n", project_name=pid):
            assert task_archive_logs(pid, "anything") is None


class TestGetTaskMeta:
    """get_task_meta hydrates a TaskMeta from disk plus live container state."""

    def test_unknown_task_raises(self) -> None:
        """A task with no metadata on disk raises SystemExit."""
        from terok.lib.orchestration.tasks import get_task_meta

        pid = "proj_gtm_unknown"
        with project_env(f"project:\n  id: {pid}\n", project_name=pid):
            with pytest.raises(SystemExit, match="Unknown task"):
                get_task_meta(pid, "g1v2h")

    def test_hydrates_live_container_state(self, mock_runtime) -> None:
        """A task that has run gets its container_state filled from the runtime."""
        from terok.lib.orchestration.tasks import get_task_meta

        pid = "proj_gtm_live"
        with project_env(f"project:\n  id: {pid}\n", project_name=pid), mock_git_config():
            task_id = task_new(pid)
            meta_dir = tasks_meta_dir(pid)
            meta = read_task_meta(meta_dir, task_id)
            meta["mode"] = "cli"
            write_task_meta(dossier_path(meta_dir, task_id), meta)
            mock_runtime.container.return_value.state = "running"

            tm = get_task_meta(pid, task_id)
            assert tm.task_id == task_id
            assert tm.mode == "cli"
            assert tm.container_state == "running"

    def test_no_mode_skips_live_state_lookup(self, mock_runtime) -> None:
        """A never-run task (mode unset) reports no container state and skips the runtime."""
        from terok.lib.orchestration.tasks import get_task_meta

        pid = "proj_gtm_nomode"
        with project_env(f"project:\n  id: {pid}\n", project_name=pid), mock_git_config():
            task_id = task_new(pid)  # fresh task — mode is None
            tm = get_task_meta(pid, task_id)
            assert tm.mode is None
            assert tm.container_state is None
            mock_runtime.container.assert_not_called()

    @pytest.mark.parametrize(
        ("persisted", "expected"),
        [(True, True), (False, False), ("true", False), (1, False), (None, False)],
        ids=["true", "false", "truthy-string", "truthy-int", "absent"],
    )
    def test_debug_hydrates_fail_closed(self, mock_runtime, persisted, expected) -> None:
        """Only a canonical JSON ``true`` enables debug; anything else fails closed."""
        from terok.lib.orchestration.tasks import get_task_meta

        pid = "proj_gtm_debug"
        with project_env(f"project:\n  id: {pid}\n", project_name=pid), mock_git_config():
            task_id = task_new(pid)
            meta_dir = tasks_meta_dir(pid)
            meta = read_task_meta(meta_dir, task_id)
            if persisted is not None:
                meta["debug"] = persisted
            write_task_meta(dossier_path(meta_dir, task_id), meta)

            assert get_task_meta(pid, task_id).debug is expected


class TestDossierHandle:
    """_dossier_handle_to_dir_and_id decomposes a dossier-file handle."""

    def test_canonical_handle(self, tmp_path: Path) -> None:
        """The canonical <id>_dossier.json handle decomposes to (dir, id)."""
        from terok.lib.orchestration.tasks.meta import _dossier_handle_to_dir_and_id

        assert _dossier_handle_to_dir_and_id(tmp_path / "k3v8h_dossier.json") == (
            tmp_path,
            "k3v8h",
        )

    @pytest.mark.parametrize("name", ["k3v8h_meta.yml", "k3v8h.json", "random.txt"])
    def test_foreign_filename_raises(self, tmp_path: Path, name: str) -> None:
        """A non-dossier filename raises rather than silently inferring a task ID."""
        from terok.lib.orchestration.tasks.meta import _dossier_handle_to_dir_and_id

        with pytest.raises(ValueError, match="not a dossier-file handle"):
            _dossier_handle_to_dir_and_id(tmp_path / name)


class TestMetaMutations:
    """mark_task_deleting / update_task_exit_code are best-effort on-disk mutations."""

    @pytest.mark.parametrize("field,value", [("exit_code", 7), ("deleting", True)])
    def test_state_update_preserves_concurrent_rename(self, field: str, value: int) -> None:
        """Lifecycle updates must not restore the name from an earlier metadata read."""
        from terok.lib.orchestration.tasks import mark_task_deleting, update_task_exit_code

        pid = "proj_state_rename"
        with project_env(f"project:\n  id: {pid}\n", project_name=pid), mock_git_config():
            task_id = task_new(pid, name="original-name")
            stale_meta, _ = load_task_meta(pid, task_id)
            task_rename(pid, task_id, "edited-name")

            with unittest.mock.patch(
                "terok.lib.orchestration.tasks.meta.read_task_meta", return_value=stale_meta
            ):
                if field == "exit_code":
                    update_task_exit_code(pid, task_id, value)
                else:
                    mark_task_deleting(pid, task_id)

            meta, _ = load_task_meta(pid, task_id)
            assert meta["name"] == "edited-name"
            assert meta[field] == value

    def test_mark_deleting_sets_flag(self) -> None:
        """mark_task_deleting persists deleting=True to the metadata file."""
        from terok.lib.orchestration.tasks import mark_task_deleting, tasks_meta_dir

        pid = "proj_mtd"
        with project_env(f"project:\n  id: {pid}\n", project_name=pid), mock_git_config():
            task_id = task_new(pid)
            mark_task_deleting(pid, task_id)
            assert read_task_meta(tasks_meta_dir(pid), task_id)["deleting"] is True

    def test_mark_deleting_unknown_task_is_noop(self) -> None:
        """Marking a missing task does nothing and does not raise."""
        from terok.lib.orchestration.tasks import mark_task_deleting

        pid = "proj_mtd_missing"
        with project_env(f"project:\n  id: {pid}\n", project_name=pid):
            mark_task_deleting(pid, "g1v2h")  # must not raise

    def test_mark_deleting_swallows_write_errors(self) -> None:
        """A write failure is logged, not raised — deletion must proceed regardless."""
        from terok.lib.orchestration.tasks import mark_task_deleting

        pid = "proj_mtd_err"
        with project_env(f"project:\n  id: {pid}\n", project_name=pid), mock_git_config():
            task_id = task_new(pid)
            with unittest.mock.patch(
                "terok.lib.orchestration.tasks.meta.write_task_state",
                side_effect=OSError("disk full"),
            ):
                mark_task_deleting(pid, task_id)  # must not raise

    def test_update_exit_code_unknown_task_is_noop(self) -> None:
        """Updating the exit code of a missing task does nothing and does not raise."""
        from terok.lib.orchestration.tasks import update_task_exit_code

        pid = "proj_uec_missing"
        with project_env(f"project:\n  id: {pid}\n", project_name=pid):
            update_task_exit_code(pid, "g1v2h", 0)  # must not raise
