# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Shared helpers for terok integration tests."""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import shlex
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Literal

from tests.testfs import CURRENT_INPUT_LABELS

ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = ROOT / "src"
PROJECT_FILENAME = "project.yml"
WORKSPACE_DIRNAME = "workspace-dangerous"
PODMAN_BASE_IMAGE = "docker.io/library/alpine:latest"
PODMAN_TEST_IMAGE = "terok-itest:latest"
FAKE_PODMAN_IMAGE_ID = "sha256:" + hashlib.sha256(b"fake-podman-image").hexdigest()
PODMAN_CONTAINER_PREFIX = "terok-itest"
PODMAN_SLEEP_COMMAND = ("sleep", "300")
SHIELD_STATE_DIR_ANNOTATION = "terok.shield.state_dir"
SHIELD_HOOK_ERROR_LOG = "hook-error.log"

type ProjectScope = Literal["user", "system"]


def podman_subprocess_env() -> dict[str, str]:
    """Return a subprocess env with ``HOME`` pointing at the real user home.

    The ``terok_env`` fixture monkeypatches ``HOME`` to a per-test tmp dir so
    terok's own config-resolution paths land inside the sandbox.  Podman uses
    ``$HOME/.local/share/containers/storage`` for its rootless image store, so
    inheriting the patched HOME makes ``podman run`` consult an empty store —
    even when ``_pull_image`` already built the image in the real one.

    Read the real home from ``/etc/passwd`` (immune to ``os.environ`` edits)
    and splice it back in just for podman.

    Safety boundary: this re-exposes the operator's real container state to the
    test.  Container stories that use it must scope every mutation to a single
    ``terok-itest-<story>-<uuid4>`` container — created and removed in
    ``finally`` — and pull with ``--pull=never`` so no registry traffic
    occurs.  If a caller adds subprocess calls that mutate user state more
    broadly, re-evaluate whether they belong in an integration test at all.
    """
    real_home = pwd.getpwuid(os.getuid()).pw_dir
    env = {**os.environ, "HOME": real_home}
    # XDG_CONFIG_HOME must go with it: the fixture's tmp XDG carries a
    # generated containers/storage.conf for terok's *children*; leaving it
    # in place here would point this real-HOME podman at that store
    # definition too, and the image _pull_image built would be invisible.
    env.pop("XDG_CONFIG_HOME", None)
    return env


@dataclass(frozen=True)
class TerokShieldIntegrationEnv:
    """Filesystem roots for a shield-focused integration test."""

    base_dir: Path
    task_dir: Path
    state_dir: Path


@dataclass(frozen=True)
class TerokIntegrationEnv:
    """Filesystem roots and helpers for a single integration test."""

    base_dir: Path
    home_dir: Path
    xdg_config_home: Path
    system_config_root: Path
    state_root: Path

    @property
    def user_projects_root(self) -> Path:
        """Return the isolated user projects root."""
        return self.xdg_config_home / "terok" / "projects"

    @property
    def vault_dir(self) -> Path:
        """Return the isolated vault directory."""
        return self.base_dir / "credentials"

    @property
    def system_projects_root(self) -> Path:
        """Return the isolated system projects root."""
        return self.system_config_root / "projects"

    def _projects_root(self, scope: ProjectScope) -> Path:
        """Return the projects root for the requested scope."""
        return self.user_projects_root if scope == "user" else self.system_projects_root

    @property
    def sandbox_live_root(self) -> Path:
        """Return the isolated sandbox-live directory."""
        return self.base_dir / "sandbox-live"

    @property
    def sandbox_state_root(self) -> Path:
        """Return the isolated sandbox-state directory."""
        return self.base_dir / "sandbox-state"

    @property
    def cli_env(self) -> dict[str, str]:
        """Return environment variables for a real ``python -m terok.cli`` run."""
        env = os.environ.copy()
        pythonpath = os.environ.get("PYTHONPATH")
        env["PYTHONPATH"] = f"{SRC_DIR}{os.pathsep}{pythonpath}" if pythonpath else str(SRC_DIR)
        env.update(
            {
                "HOME": str(self.home_dir),
                "XDG_CONFIG_HOME": str(self.xdg_config_home),
                "TEROK_CONFIG_DIR": str(self.system_config_root),
                "TEROK_ROOT": str(self.base_dir),
                "TEROK_STATE_DIR": str(self.state_root),
                "TEROK_VAULT_DIR": str(self.vault_dir),
                "TEROK_SANDBOX_LIVE_DIR": str(self.sandbox_live_root),
                "TEROK_SANDBOX_STATE_DIR": str(self.sandbox_state_root),
            }
        )
        return env

    def run_cli(
        self,
        *args: str,
        input_text: str | None = None,
        extra_env: dict[str, str] | None = None,
        check: bool = True,
        timeout: int = 30,
        prog: str = "terok",
    ) -> subprocess.CompletedProcess[str]:
        """Run the terok CLI in a subprocess and capture the result.

        *prog* selects which surface to exercise — ``"terok"`` is the
        human-facing default, ``"terokctl"`` is the scripting surface
        (exposes scripting-only verbs like ``task new`` / ``task attach``).
        """
        # Validate up front — typos like ``prog="terrok"`` previously fell
        # through to the terokctl entry silently because the old branch
        # was ``"main" if prog == "terok" else "terokctl_main"``.
        _ENTRY_FNS = {"terok": "main", "terokctl": "terokctl_main"}
        if prog not in _ENTRY_FNS:
            raise ValueError(f"run_cli prog must be one of {sorted(_ENTRY_FNS)}, got {prog!r}")
        entry_fn = _ENTRY_FNS[prog]

        env = self.cli_env
        if extra_env:
            env.update(extra_env)
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                f"from terok.cli.main import {entry_fn}; {entry_fn}()",
                "--no-emoji",
                *args,
            ],
            input=input_text,
            capture_output=True,
            text=True,
            cwd=ROOT,
            env=env,
            timeout=timeout,
        )
        if check and result.returncode != 0:
            raise AssertionError(
                "CLI command failed:\n"
                f"  command: {prog} {shlex.join(args)}\n"
                f"  exit: {result.returncode}\n"
                f"  stdout:\n{result.stdout}\n"
                f"  stderr:\n{result.stderr}"
            )
        return result

    def write_project(
        self,
        project_name: str,
        yaml_text: str,
        *,
        scope: ProjectScope = "user",
    ) -> Path:
        """Write ``project.yml`` for *project_name* under the requested scope."""
        project_root = self._projects_root(scope) / project_name
        project_root.mkdir(parents=True, exist_ok=True)
        content = textwrap.dedent(yaml_text).strip() + "\n"
        (project_root / PROJECT_FILENAME).write_text(content, encoding="utf-8")
        return project_root

    def project_root(self, project_name: str, *, scope: ProjectScope = "user") -> Path:
        """Return the project root path for *project_name* in the requested scope."""
        return self._projects_root(scope) / project_name

    def tasks_root(self, project_name: str) -> Path:
        """Return the live task workspace root for *project_name*."""
        return self.sandbox_live_root / "tasks" / project_name

    def task_dir(self, project_name: str, task_id: str) -> Path:
        """Return the task directory for *task_id*."""
        return self.tasks_root(project_name) / task_id

    def task_workspace(self, project_name: str, task_id: str) -> Path:
        """Return the task workspace directory for *task_id*."""
        return self.task_dir(project_name, task_id) / WORKSPACE_DIRNAME

    def task_meta_dir(self, project_name: str) -> Path:
        """Return the metadata directory for project tasks."""
        return self.state_root / "projects" / project_name / "tasks"

    def task_meta_path(self, project_name: str, task_id: str) -> Path:
        """Return the metadata YAML path for *task_id*."""
        return self.task_meta_dir(project_name) / f"{task_id}_meta.yml"

    def task_dossier_path(self, project_name: str, task_id: str) -> Path:
        """Return the wire-dossier JSON path for *task_id*."""
        return self.task_meta_dir(project_name) / f"{task_id}_dossier.json"

    def task_meta(self, project_name: str, task_id: str) -> dict:
        """Return the merged on-disk task meta — dossier (JSON) ∪ bookkeeping (YAML).

        Mirrors the in-memory shape ``read_task_meta`` produces for terok
        internal callers, so integration assertions can ask for ``name``
        / ``mode`` / ``web_port`` / etc. without caring which file each
        field actually lives in.
        """
        from ruamel.yaml import YAML

        result: dict = {}
        yml = self.task_meta_path(project_name, task_id)
        if yml.is_file():
            data = YAML(typ="rt").load(yml.read_text(encoding="utf-8")) or {}
            result.update({str(k): v for k, v in data.items()})
        dossier = self.task_dossier_path(project_name, task_id)
        if dossier.is_file():
            text = dossier.read_text(encoding="utf-8")
            wire = json.loads(text) if text.strip() else {}
            for src, dst in (("project", "project_name"), ("task", "task_id"), ("name", "name")):
                if wire.get(src):
                    result[dst] = wire[src]
        return result

    def task_archive_root(self, project_name: str) -> Path:
        """Return the archive root for deleted tasks."""
        return self.base_dir / "archive" / project_name / "tasks"

    def gate_path(self, project_name: str) -> Path:
        """Return the host-side gate mirror path for ``project_name``."""
        return self.sandbox_state_root / "gate" / f"{project_name}.git"


def _hook_diagnostics(extra_args: list[str]) -> str:
    """Read the hook error log from the annotated per-task shield state."""
    prefix = f"{SHIELD_STATE_DIR_ANNOTATION}="
    state_dir = next(
        (
            value.removeprefix(prefix)
            for option, value in pairwise(extra_args)
            if option == "--annotation" and value.startswith(prefix)
        ),
        "",
    )
    if not state_dir:
        return f"\n  [diag] missing {SHIELD_STATE_DIR_ANNOTATION} annotation"

    log_path = Path(state_dir) / SHIELD_HOOK_ERROR_LOG
    try:
        contents = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"\n  [diag] cannot read {log_path}: {exc}"
    return f"\n  [diag] {log_path}: {contents.strip()!r}"


def start_shielded_container(
    name: str,
    extra_args: list[str],
    image: str = PODMAN_TEST_IMAGE,
    *,
    timeout: int = 60,
) -> None:
    """Start a podman container with shield args and detailed failure output."""
    result = subprocess.run(
        ["podman", "run", "-d", "--name", name, *extra_args, image, *PODMAN_SLEEP_COMMAND],
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode != 0:
        diagnostics = _hook_diagnostics(extra_args)
        raise RuntimeError(
            f"podman run failed (exit {result.returncode}):\n"
            f"  stderr: {result.stderr.strip()}\n"
            f"  stdout: {result.stdout.strip()}\n"
            f"  extra_args: {extra_args}{diagnostics}"
        )


def inspect_container_json(container: str, *, timeout: int = 30) -> dict[str, object]:
    """Return ``podman inspect`` output for ``container`` as a single JSON object."""
    result = subprocess.run(
        ["podman", "inspect", container, "--format", "json"],
        capture_output=True,
        text=True,
        check=True,
        timeout=timeout,
    )
    data = json.loads(result.stdout)
    return data[0]


def exec_in_container(
    container: str, *cmd: str, timeout: int = 10
) -> subprocess.CompletedProcess[str]:
    """Run ``cmd`` inside ``container`` via ``podman exec``."""
    return subprocess.run(
        ["podman", "exec", container, *cmd],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def wget(container: str, url: str, timeout: int = 5) -> subprocess.CompletedProcess[str]:
    """Attempt an outbound HTTP/HTTPS request from inside ``container``."""
    return exec_in_container(
        container,
        "wget",
        "-q",
        "-O",
        "/dev/null",
        f"--timeout={timeout}",
        url,
        timeout=timeout + 5,
    )


def _assert_container_running(container: str) -> None:
    """Assert that ``container`` is running to avoid false-positive assertions."""
    result = subprocess.run(
        ["podman", "inspect", "--format", "{{.State.Running}}", container],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0 and result.stdout.strip() == "true", (
        f"Container {container} is not running — cannot assert network behavior: {result.stderr}"
    )


def is_reachable(result: subprocess.CompletedProcess[str]) -> bool:
    """Return whether a wget result proves the target was reachable."""
    if result.returncode == 0:
        return True
    return "bad address" in result.stderr


def assert_blocked(container: str, url: str, timeout: int = 10) -> None:
    """Assert that ``url`` is blocked from inside ``container``."""
    _assert_container_running(container)
    result = wget(container, url, timeout=timeout)
    assert result.returncode != 0, f"Expected {url} to be blocked, but it was reachable"


def assert_reachable(container: str, url: str, timeout: int = 10) -> None:
    """Assert that ``url`` is reachable from inside ``container``."""
    _assert_container_running(container)
    result = wget(container, url, timeout=timeout)
    assert is_reachable(result), (
        f"Expected {url} to be reachable, but it was blocked: {result.stderr}"
    )


def write_fake_podman(bin_dir: Path, state_path: Path) -> Path:
    """Create a fake ``podman`` executable that records simple lifecycle state."""
    script_path = bin_dir / "podman"
    script_path.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env python3
            import hashlib
            import json
            import sys
            from pathlib import Path

            state_path = Path({str(state_path)!r})
            image_id = {FAKE_PODMAN_IMAGE_ID!r}

            def container_id(name: str) -> str:
                return hashlib.sha256(name.encode()).hexdigest()

            def option_values(args: list[str], option: str) -> list[str]:
                return [args[index + 1] for index, arg in enumerate(args[:-1]) if arg == option]

            def inspect_container(name: str, container: dict) -> dict:
                run_args = container["args"]
                mounts = []
                for volume in option_values(run_args, "-v"):
                    source, destination, *_ = volume.split(":")
                    mounts.append({{"Source": source, "Destination": destination}})
                return {{
                    "Id": container_id(name),
                    "State": {{"Status": container["status"]}},
                    "Image": image_id,
                    "Config": {{"Env": option_values(run_args, "-e")}},
                    "Mounts": mounts,
                }}

            def load_state() -> dict:
                if state_path.exists():
                    return json.loads(state_path.read_text(encoding="utf-8"))
                return {{"commands": [], "containers": {{}}}}

            def save_state(state: dict) -> None:
                state_path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")

            def ready_marker(args: list[str]) -> str:
                joined = " ".join(args)
                if "terok-toad-entry" in joined:
                    return "TEROK_READY"
                if any(arg == "-p" for arg in args):
                    return "Terok Web UI started"
                return "__CLI_READY__"

            args = sys.argv[1:]
            state = load_state()
            state["commands"].append(args)

            if args[:2] == ["image", "inspect"]:
                print(json.dumps([{{"Id": image_id, "Config": {{"Labels": {CURRENT_INPUT_LABELS!r}}}}}]))
                save_state(state)
                raise SystemExit(0)

            if args[:2] == ["container", "inspect"]:
                name = args[-1]
                container = state["containers"].get(name)
                save_state(state)
                if container is None:
                    raise SystemExit(1)
                print(json.dumps([inspect_container(name, container)]))
                raise SystemExit(0)

            if args[:2] in (["image", "exists"], ["container", "exists"]):
                present = args[0] == "image" or args[-1] in state["containers"]
                save_state(state)
                raise SystemExit(0 if present else 1)

            if args[:2] == ["info", "-f"]:
                print("pasta")
                save_state(state)
                raise SystemExit(0)

            if args[:2] in (["inspect", "-f"], ["inspect", "--format"]):
                fmt, name = args[2], args[3]
                if fmt == "{{{{json .Config.Labels}}}}":
                    print(json.dumps({CURRENT_INPUT_LABELS!r}))
                    save_state(state)
                    raise SystemExit(0)
                container = state["containers"].get(name)
                if fmt == "{{{{.Id}}}}":
                    print(container_id(name) if container is not None else image_id)
                    save_state(state)
                    raise SystemExit(0)
                if container is None:
                    save_state(state)
                    raise SystemExit(1)
                if fmt == "{{{{.State.Status}}}}":
                    print(container["status"])
                elif fmt == "{{{{.State.Running}}}}":
                    print("true" if container["status"] == "running" else "false")
                elif fmt == "{{{{.Image}}}}":
                    print(image_id)
                elif fmt == "{{{{json .Config.Env}}}}":
                    print(json.dumps(option_values(container["args"], "-e")))
                save_state(state)
                raise SystemExit(0)

            if args[:2] == ["logs", "-f"]:
                name = args[2]
                container = state["containers"].get(name)
                if container is None:
                    save_state(state)
                    raise SystemExit(1)
                marker = container.get("marker", "")
                if marker:
                    print(marker)
                save_state(state)
                raise SystemExit(0)

            if args[:2] == ["rm", "-f"]:
                state["containers"].pop(args[2], None)
                save_state(state)
                raise SystemExit(0)

            if args and args[0] == "run":
                try:
                    name = args[args.index("--name") + 1]
                except (ValueError, IndexError):
                    save_state(state)
                    print("fake podman: missing --name for run", file=sys.stderr)
                    raise SystemExit(1)
                state["containers"][name] = {{
                    "status": "running",
                    "marker": ready_marker(args),
                    "args": args,
                }}
                print(container_id(name))
                save_state(state)
                raise SystemExit(0)

            if args and args[0] == "start":
                name = args[1]
                container = state["containers"].setdefault(
                    name,
                    {{"args": [], "marker": "__CLI_READY__"}},
                )
                container["status"] = "running"
                print(name)
                save_state(state)
                raise SystemExit(0)

            if args and args[0] == "stop":
                name = args[-1]
                container = state["containers"].setdefault(
                    name,
                    {{"args": [], "marker": "__CLI_READY__"}},
                )
                container["status"] = "exited"
                print(name)
                save_state(state)
                raise SystemExit(0)

            if args and args[0] == "ps":
                for name, container in state["containers"].items():
                    print(f"{{name}} {{container.get('status', '')}}")
                save_state(state)
                raise SystemExit(0)

            save_state(state)
            raise SystemExit(0)
            """
        ),
        encoding="utf-8",
    )
    script_path.chmod(0o755)
    return script_path
