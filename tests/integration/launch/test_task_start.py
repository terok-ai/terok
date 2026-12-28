# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Integration tests for launch and restart workflows."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from terok_sandbox import CredentialDB
from terok_sandbox.setup import check_artifacts, setup_receipt
from terok_sandbox.supervisor.install import install_supervisor_hooks
from terok_util import require_setup

from terok.lib.api import make_sandbox_config
from terok.lib.core.setup import complete_setup
from terok.lib.integrations.executor import ensure_sandbox_ready
from tests.test_utils import assert_task_id
from tests.testfs import CURRENT_CONTAINER_PROTOCOL
from tests.testnet import EXAMPLE_UPSTREAM_URL, LOCALHOST

from ..conftest import _reset_layered_config_caches
from ..helpers import FAKE_PODMAN_IMAGE_ID, TerokIntegrationEnv, write_fake_podman

pytestmark = pytest.mark.needs_host_features

PROJECT_NAME = "demo"
TOAD_PORT = 8080

PROJECT_CONFIG = f"""
project:
  name: {PROJECT_NAME}
  security_class: online
git:
  upstream_url: {EXAMPLE_UPSTREAM_URL}
"""

DISABLED_SHIELD_CONFIG = """
shield:
  disable_firewall_no_protection: true
"""


def _configure_fake_runtime(
    terok_env: TerokIntegrationEnv,
    tmp_path: Path,
) -> tuple[Path, dict[str, str]]:
    """Provision checked setup artifacts around a fake, unshielded Podman runtime."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state_path = tmp_path / "fake-podman-state.json"
    write_fake_podman(bin_dir, state_path)

    config_file = terok_env.xdg_config_home / "terok" / "config.yml"
    with config_file.open("a", encoding="utf-8") as config:
        config.write(DISABLED_SHIELD_CONFIG)
    _reset_layered_config_caches()

    path = os.environ.get("PATH", "")
    extra_env = {"PATH": f"{bin_dir}{os.pathsep}{path}" if path else str(bin_dir)}
    with patch.dict(os.environ, extra_env):
        cfg = make_sandbox_config()
        install_supervisor_hooks(root=cfg.state_dir)
        CredentialDB(cfg.db_path, passphrase=cfg.resolve_passphrase()).close()
        require_setup(check_artifacts(cfg, live=True))
        setup_receipt(cfg).write()
        # Artifacts are real and isolated; do not stop or reconfigure host services.
        with patch("terok_executor.integrations.sandbox._handle_sandbox_setup"):
            ensure_sandbox_ready(cfg=cfg)
        complete_setup()
    return state_path, extra_env


def _load_fake_podman_state(state_path: Path) -> dict[str, Any]:
    """Return the recorded fake-podman state."""
    return json.loads(state_path.read_text(encoding="utf-8"))


def _container_args(state: dict[str, Any], name: str) -> list[str]:
    """Return the recorded `podman run` arguments for `name`."""
    return list(state["containers"][name]["args"])


def _env_entries(args: list[str]) -> set[str]:
    """Return the `-e KEY=VALUE` entries from a recorded podman argv."""
    return {args[index + 1] for index, arg in enumerate(args[:-1]) if arg == "-e"}


def _extract_task_id(stdout: str) -> str:
    """Extract the task ID from 'Created task <id> ...' output."""
    match = re.search(r"Created task ([ghjkmnp-tv-z][0-9][0-9a-hjkmnp-tv-z]{3})", stdout)
    assert match, f"Could not extract task ID from: {stdout!r}"
    return match.group(1)


def _extract_web_port(stdout: str) -> int:
    """Extract the dynamically allocated web port from '- URL:  http://...:PORT/' output."""
    match = re.search(r"URL:\s+http://[^/\s]+:(\d+)/", stdout)
    assert match, f"Could not extract web port from: {stdout!r}"
    return int(match.group(1))


class TestLaunchWorkflows:
    """Verify host-only task run/restart flows through the real CLI."""

    def test_task_run_cli_launches_container(
        self, terok_env: TerokIntegrationEnv, tmp_path: Path
    ) -> None:
        """`task run` (default --mode cli) should create a task and launch the CLI container."""
        terok_env.write_project(PROJECT_NAME, PROJECT_CONFIG)
        state_path, extra_env = _configure_fake_runtime(terok_env, tmp_path)

        result = terok_env.run_cli(
            "task",
            "run",
            PROJECT_NAME,
            "--name",
            "Fix Login Bug",
            extra_env=extra_env,
        )

        tid = _extract_task_id(result.stdout)
        assert_task_id(tid)
        cli_container = f"{PROJECT_NAME}-cli-{tid}"
        meta = terok_env.task_meta(PROJECT_NAME, tid)
        state = _load_fake_podman_state(state_path)
        args = _container_args(state, cli_container)

        assert f"Created task {tid} (fix-login-bug)" in result.stdout
        assert "CLI container is running in the background." in result.stdout
        assert f"Login with: terok login demo {tid}" in result.stdout
        assert state["containers"][cli_container]["status"] == "running"
        assert state["containers"][cli_container]["marker"] == "__CLI_READY__"
        assert "--name" in args and args[args.index("--name") + 1] == cli_container
        assert ["image", "inspect", "--", f"{PROJECT_NAME}:l2-cli"] in state["commands"]
        assert FAKE_PODMAN_IMAGE_ID in args
        assert f"TEROK_CONTAINER_PROTOCOL={CURRENT_CONTAINER_PROTOCOL}" in _env_entries(args)
        assert "-p" not in args
        assert meta["mode"] == "cli"
        assert meta["name"] == "fix-login-bug"
        assert meta["unrestricted"] is True

    def test_task_run_toad_launches_browser_tui(
        self, terok_env: TerokIntegrationEnv, tmp_path: Path
    ) -> None:
        """`task run --mode toad` should launch the served Toad workflow."""
        terok_env.write_project(PROJECT_NAME, PROJECT_CONFIG)
        state_path, extra_env = _configure_fake_runtime(terok_env, tmp_path)

        result = terok_env.run_cli(
            "task",
            "run",
            PROJECT_NAME,
            "--mode",
            "toad",
            extra_env=extra_env,
        )

        tid = _extract_task_id(result.stdout)
        web_port = _extract_web_port(result.stdout)
        toad_container = f"{PROJECT_NAME}-toad-{tid}"
        meta = terok_env.task_meta(PROJECT_NAME, tid)
        state = _load_fake_podman_state(state_path)
        args = _container_args(state, toad_container)

        assert "Toad is serving." in result.stdout
        assert state["containers"][toad_container]["marker"] == "TEROK_READY"
        assert args[args.index("-p") + 1] == f"{LOCALHOST}:{web_port}:{TOAD_PORT}"
        assert ["image", "inspect", "--", f"{PROJECT_NAME}:l2-cli"] in state["commands"]
        assert FAKE_PODMAN_IMAGE_ID in args
        # terok-toad-entry (in-container supervisor) starts Caddy + toad;
        # terok only forwards the public URL now.
        assert "terok-toad-entry" in args[-1]
        task_url = f"http://{tid}.{PROJECT_NAME}.localhost:{web_port}/"
        assert f"--public-url {task_url.rstrip('/')}" in args[-1]
        assert meta["mode"] == "toad"
        assert meta["web_port"] == web_port
        assert isinstance(meta.get("web_token"), str) and meta["web_token"]
        assert meta["unrestricted"] is True
        # The printed URL seeds Caddy's cookie on first hit — it must
        # carry the same token we persisted in task metadata.
        assert f"{task_url}?token={meta['web_token']}" in result.stdout

    def test_task_restart_starts_existing_stopped_container(
        self, terok_env: TerokIntegrationEnv, tmp_path: Path
    ) -> None:
        """`task restart` should use `podman start` for an existing stopped container."""
        terok_env.write_project(PROJECT_NAME, PROJECT_CONFIG)
        state_path, extra_env = _configure_fake_runtime(terok_env, tmp_path)

        start_result = terok_env.run_cli("task", "run", PROJECT_NAME, extra_env=extra_env)
        tid = _extract_task_id(start_result.stdout)
        cli_container = f"{PROJECT_NAME}-cli-{tid}"

        state = _load_fake_podman_state(state_path)
        state["containers"][cli_container]["status"] = "exited"
        state_path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")

        result = terok_env.run_cli("task", "restart", PROJECT_NAME, tid, extra_env=extra_env)
        restarted = _load_fake_podman_state(state_path)

        assert f"Restarting task demo/{tid} (cli)..." in result.stdout
        assert f"Restarted task {tid}:" in result.stdout
        assert f"Login with: terok login demo {tid}" in result.stdout
        assert restarted["containers"][cli_container]["status"] == "running"
        assert any(command == ["start", cli_container] for command in restarted["commands"])
