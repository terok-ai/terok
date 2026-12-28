# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for project loading and listing helpers."""

from __future__ import annotations

import os
import tempfile
import unittest.mock
from pathlib import Path

import pytest

from terok.lib.core.config import build_dir, make_sandbox_config, sandbox_live_dir
from terok.lib.core.projects import (
    BrokenProject,
    ProjectConfig,
    derive_project,
    discover_projects,
    list_projects,
    load_project,
    normalize_project_name,
    project_config_path,
    require_project_exists,
    set_project_image_agents,
    set_project_snippet_inline,
    validate_project_yaml,
)
from terok.lib.domain.project_state import get_project_state
from terok.lib.util.yaml import load as yaml_load
from tests.test_utils import project_env, write_project
from tests.testfs import MOCK_BASE
from tests.testnet import GATE_PORT, PRIVATE_LAN_IP, SSH_PORT, TEST_NET_CIDR


def project_yaml(
    project_name: str,
    *,
    security_class: str | None = None,
    authorship: str | None = None,
    shield_down_on_task_run: bool | None = None,
    shield_on_task_restart: str | None = None,
    services_mode: str | None = None,
    timezone: str | None = None,
    ssh_use_personal: bool | None = None,
    credentials_scope: str | None = None,
) -> str:
    """Build project YAML for tests with optional sections."""
    lines = ["project:", f"  id: {project_name}"]
    if security_class is not None:
        lines.append(f"  security_class: {security_class}")
    lines += ["git:", "  upstream_url: https://example.com/repo.git"]
    if authorship is not None:
        lines.append(f"  authorship: {authorship}")
    shield_lines: list[str] = []
    if shield_down_on_task_run is not None:
        shield_lines.append(f"  down_on_task_run: {str(shield_down_on_task_run).lower()}")
    if shield_on_task_restart is not None:
        shield_lines.append(f"  on_task_restart: {shield_on_task_restart}")
    if shield_lines:
        lines += ["shield:", *shield_lines]
    if services_mode is not None:
        lines += ["services:", f"  mode: {services_mode}"]
    if timezone is not None:
        lines += ["run:", f"  timezone: {timezone}"]
    if ssh_use_personal is not None:
        lines += ["ssh:", f"  use_personal: {str(ssh_use_personal).lower()}"]
    if credentials_scope is not None:
        lines += ["credentials:", f"  scope: {credentials_scope}"]
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("global_value", [None, False, True])
@pytest.mark.parametrize("project_value", [None, False, True])
def test_aslr_control_reaches_sandbox(
    tmp_path: Path,
    global_value: bool | None,
    project_value: bool | None,
) -> None:
    """Project overrides, including explicit false, reach sandbox's typed config."""
    global_config = tmp_path / "config.yml"
    global_config.write_text(
        "" if global_value is None else f"run:\n  aslr_control: {str(global_value).lower()}\n"
    )
    yaml = project_yaml("aslr-test")
    if project_value is not None:
        yaml += f"run:\n  aslr_control: {str(project_value).lower()}\n"
    with project_env(
        yaml, project_name="aslr-test", extra_env={"TEROK_CONFIG_FILE": str(global_config)}
    ):
        project = load_project("aslr-test")
        expected = project_value if project_value is not None else bool(global_value)
        assert project.aslr_control is expected
        assert make_sandbox_config(project).aslr_control is expected
        assert make_sandbox_config().aslr_control is bool(global_value)


@pytest.mark.parametrize(
    "global_value, project_value, expected",
    [
        (None, None, None),
        ("512m", None, "512m"),
        (None, "2g", "2g"),
        ("512m", "2g", "2g"),
        ("512m", "0", "0"),
        ("512m", "", "512m"),
    ],
)
def test_shm_size_resolves_project_then_global_then_podman(
    tmp_path: Path, global_value: str | None, project_value: str | None, expected: str | None
) -> None:
    """A project can override the default, including with an explicit zero."""
    global_config = tmp_path / "config.yml"
    global_config.write_text("" if global_value is None else f"run:\n  shm_size: {global_value}\n")
    yaml = project_yaml("shm-test")
    if project_value is not None:
        yaml += f"run:\n  shm_size: {project_value}\n"
    with project_env(
        yaml, project_name="shm-test", extra_env={"TEROK_CONFIG_FILE": str(global_config)}
    ):
        assert load_project("shm-test").shm_size == expected


@pytest.mark.parametrize("global_value", [None, "image"])
@pytest.mark.parametrize("project_value", [None, "none", "image"])
def test_hosts_file_reaches_sandbox(
    tmp_path: Path, global_value: str | None, project_value: str | None
) -> None:
    """A project value overrides the global one, and the unset default is ``none``."""
    global_config = tmp_path / "config.yml"
    global_config.write_text(
        "" if global_value is None else f"run:\n  hosts_file: {global_value}\n"
    )
    yaml = project_yaml("hosts-test")
    if project_value is not None:
        yaml += f"run:\n  hosts_file: {project_value}\n"
    with project_env(
        yaml, project_name="hosts-test", extra_env={"TEROK_CONFIG_FILE": str(global_config)}
    ):
        project = load_project("hosts-test")
        expected = project_value or global_value or "none"
        assert project.hosts_file == expected
        assert make_sandbox_config(project).hosts_file == expected
        assert make_sandbox_config().hosts_file == (global_value or "none")


@pytest.mark.parametrize("global_value", [None, "prompt", "mute", "off"])
@pytest.mark.parametrize("project_value", [None, "prompt", "mute", "off"])
def test_clearance_resolves_project_then_global_then_prompt(
    tmp_path: Path,
    global_value: str | None,
    project_value: str | None,
) -> None:
    """``services.clearance``: the project's value, else the global one, else ``prompt``.

    Whatever wins rides on the sandbox config, which is where the launch
    writes it into the container's sidecar.
    """
    global_config = tmp_path / "config.yml"
    global_config.write_text(
        "" if global_value is None else f"services:\n  clearance: '{global_value}'\n"
    )
    yaml = project_yaml("clearance-test")
    if project_value is not None:
        yaml += f"services:\n  clearance: '{project_value}'\n"
    with project_env(
        yaml, project_name="clearance-test", extra_env={"TEROK_CONFIG_FILE": str(global_config)}
    ):
        project = load_project("clearance-test")
        expected = project_value or global_value or "prompt"
        assert project.clearance == expected
        assert make_sandbox_config(project).clearance == expected
        assert make_sandbox_config().clearance == (global_value or "prompt")


def test_an_unknown_project_clearance_fails_the_load_naming_the_key() -> None:
    """The project is the operator's to fix: no mode is guessed for a typo."""
    yaml = project_yaml("bad-clearance") + "services:\n  clearance: Mute\n"
    with project_env(yaml, project_name="bad-clearance"):
        with pytest.raises(SystemExit, match="services → clearance"):
            load_project("bad-clearance")


class TestProject:
    """Tests for project loading/listing."""

    def test_load_project_gatekeeping_defaults(self) -> None:
        project_name = "proj1"
        with project_env(
            project_yaml(project_name, security_class="gatekeeping"),
            project_name=project_name,
        ):
            project = load_project(project_name)
            assert project.name == project_name
            assert project.security_class == "gatekeeping"
            assert project.tasks_root == (sandbox_live_dir() / "tasks" / project_name).resolve()
            assert (
                project.gate_path
                == (make_sandbox_config().gate_base_path / f"{project_name}.git").resolve()
            )
            assert project.staging_root == (build_dir() / project_name).resolve()
            assert project.git_authorship == "agent-human"
            # Default credentials.scope: shared bucket, no per-project carve-out.
            assert project.credentials_scope == "shared"
            assert project.credential_set == "default"

    @pytest.mark.parametrize(
        ("scope", "credential_set"), [("project", "proj-creds"), ("shared-login", "default")]
    )
    def test_load_project_with_its_own_agent_folders(self, scope: str, credential_set: str) -> None:
        """Both scopes mount folders under the project; only ``project`` separates the logins."""
        from terok.lib.orchestration.environment import project_mounts_dir

        project_name = "proj-creds"
        with project_env(
            project_yaml(project_name, credentials_scope=scope),
            project_name=project_name,
        ):
            project = load_project(project_name)
            assert project.credentials_scope == scope
            assert project.credential_set == credential_set
            assert project_mounts_dir(project) == project.root / "mounts"

    @pytest.mark.parametrize(
        ("image", "expected"),
        [
            ({"base_image": "fedora:44"}, "rpm"),
            ({"base_image": "ubuntu:24.04"}, "deb"),
            ({"base_image": "rockylinux:9", "family": "rpm"}, "rpm"),
            ({"base_image": "rockylinux:9"}, None),
        ],
        ids=["detected-rpm", "detected-deb", "override-wins", "unrecognized-none"],
    )
    def test_known_family(self, image: dict[str, str], expected: str | None) -> None:
        """``known_family`` detects from ``base_image``; ``family:`` wins; unknown → None."""
        project = ProjectConfig(
            name="proj-family",
            security_class="online",
            upstream_url=None,
            default_branch=None,
            root=MOCK_BASE / "projects" / "proj-family",
            tasks_root=MOCK_BASE / "tasks",
            gate_path=MOCK_BASE / "gate" / "proj-family.git",
            staging_root=None,
            **image,
        )
        assert project.known_family == expected

    @pytest.mark.parametrize(
        ("project_name", "yaml_text", "config_text", "expected"),
        [
            (
                "proj-authorship",
                project_yaml("proj-authorship", authorship="human-agent"),
                None,
                "human-agent",
            ),
            (
                "proj-global-authorship",
                project_yaml("proj-global-authorship"),
                "git:\n  authorship: human\n",
                "human",
            ),
        ],
        ids=["project-authorship", "global-authorship"],
    )
    def test_git_authorship_resolution(
        self,
        project_name: str,
        yaml_text: str,
        config_text: str | None,
        expected: str,
    ) -> None:
        with project_env(yaml_text, project_name=project_name) as ctx:
            if config_text is None:
                project = load_project(project_name)
            else:
                config_file = ctx.base / "config.yml"
                config_file.write_text(config_text, encoding="utf-8")
                with unittest.mock.patch.dict(os.environ, {"TEROK_CONFIG_FILE": str(config_file)}):
                    project = load_project(project_name)
        assert project.git_authorship == expected

    @pytest.mark.parametrize(
        ("project_name", "yaml_text", "config_text", "expected"),
        [
            pytest.param(
                "ssh-default", project_yaml("ssh-default"), None, False, id="default-false"
            ),
            pytest.param(
                "ssh-project-on",
                project_yaml("ssh-project-on", ssh_use_personal=True),
                None,
                True,
                id="project-yaml-on",
            ),
            pytest.param(
                "ssh-global-on",
                project_yaml("ssh-global-on"),
                "ssh:\n  use_personal: true\n",
                True,
                id="global-config-on",
            ),
            pytest.param(
                "ssh-project-overrides-global",
                project_yaml("ssh-project-overrides-global", ssh_use_personal=False),
                "ssh:\n  use_personal: true\n",
                False,
                id="project-overrides-global",
            ),
        ],
    )
    def test_ssh_use_personal_resolution(
        self,
        project_name: str,
        yaml_text: str,
        config_text: str | None,
        expected: bool,
    ) -> None:
        """``ssh.use_personal`` resolves through the layered config tiers.

        Order (lowest → highest, applied at load time):
        global ``config.yml`` ssh section → ``project.yml`` ssh section.
        The CLI override ``--use-personal-ssh`` sits one tier above
        this and is applied in [`make_git_gate`][terok.cli.commands.project.make_git_gate], not here.

        Sandbox owns both the schema (``RawSSHSection``) and the
        global-tier reader (``gate_use_personal_ssh_default``); terok
        composes the project layer via ``_build_project_config``.
        """
        with project_env(yaml_text, project_name=project_name) as ctx:
            if config_text is None:
                project = load_project(project_name)
            else:
                config_file = ctx.base / "config.yml"
                config_file.write_text(config_text, encoding="utf-8")
                with unittest.mock.patch.dict(os.environ, {"TEROK_CONFIG_FILE": str(config_file)}):
                    project = load_project(project_name)
        assert project.ssh_use_personal is expected

    def test_load_project_invalid_git_authorship_raises(self) -> None:
        with project_env(
            project_yaml("proj-bad-authorship", authorship="mystery-mode"),
            project_name="proj-bad-authorship",
        ):
            with pytest.raises(SystemExit, match="git.authorship"):
                load_project("proj-bad-authorship")

    def test_list_projects_prefers_user(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            system_config = base / "system"
            system_projects = system_config / "projects"
            user_projects = base / "user" / "terok" / "projects"
            system_projects.mkdir(parents=True, exist_ok=True)
            user_projects.mkdir(parents=True, exist_ok=True)

            write_project(
                system_projects,
                "proj2",
                project_yaml("proj2").replace("example.com", "system.example"),
            )
            write_project(
                user_projects, "proj2", project_yaml("proj2").replace("example.com", "user.example")
            )

            with unittest.mock.patch.dict(
                os.environ,
                {
                    "TEROK_CONFIG_DIR": str(system_config),
                    "XDG_CONFIG_HOME": str(base / "user"),
                },
            ):
                projects = list_projects()
        assert len(projects) == 1
        assert projects[0].upstream_url == "https://user.example/repo.git"
        assert projects[0].root == (user_projects / "proj2").resolve()

    def test_gatekeeping_with_gate_disabled_rejected_at_load(self) -> None:
        """gatekeeping *is* the gate-enforced mode; disabling the gate is incoherent."""
        yaml = (
            "project:\n"
            "  id: bad\n"
            "  security_class: gatekeeping\n"
            "git:\n"
            "  upstream_url: https://example.com/r.git\n"
            "gate:\n"
            "  enabled: false\n"
        )
        with project_env(yaml, project_name="bad"):
            with pytest.raises(SystemExit, match="gatekeeping"):
                load_project("bad")

    def test_gate_enabled_defaults_true(self) -> None:
        """Projects without an explicit gate section keep the old default (enabled)."""
        yaml = "project:\n  id: p\ngit:\n  upstream_url: https://example.com/r.git\n"
        with project_env(yaml, project_name="p"):
            project = load_project("p")
        assert project.gate_enabled is True

    def test_gate_backups_default_on_with_30_day_retention(self) -> None:
        """Backups guard destructive gate ops by default; retention bounds growth."""
        yaml = "project:\n  id: p\ngit:\n  upstream_url: https://example.com/r.git\n"
        with project_env(yaml, project_name="p"):
            project = load_project("p")
        assert project.gate_backups_enabled is True
        assert project.gate_backup_retention_days == 30

    def test_gate_backups_configurable(self) -> None:
        """gate.backups.{enabled,retention_days} flow through to the config."""
        yaml = (
            "project:\n"
            "  id: p\n"
            "git:\n"
            "  upstream_url: https://example.com/r.git\n"
            "gate:\n"
            "  backups:\n"
            "    enabled: false\n"
            "    retention_days: 0\n"
        )
        with project_env(yaml, project_name="p"):
            project = load_project("p")
        assert project.gate_backups_enabled is False
        assert project.gate_backup_retention_days == 0

    def test_gate_disabled_loads_in_online_mode(self) -> None:
        """online + gate.enabled: false is the supported disabled-gate shape."""
        yaml = (
            "project:\n"
            "  id: hostless\n"
            "  security_class: online\n"
            "git:\n"
            "  upstream_url: git@github.com:user/repo.git\n"
            "gate:\n"
            "  enabled: false\n"
        )
        with project_env(yaml, project_name="hostless"):
            project = load_project("hostless")
        assert project.gate_enabled is False
        assert project.upstream_url == "git@github.com:user/repo.git"

    def test_load_project_rejects_new_name_mismatching_directory(self) -> None:
        """``project.name`` and the project directory must be the same identity."""
        yaml = "project:\n  name: other\n"
        with project_env(yaml, project_name="actual"):
            with pytest.raises(SystemExit) as exc_info:
                load_project("actual")
        message = str(exc_info.value)
        assert "Project name mismatch" in message
        assert "directory name: 'actual'" in message
        assert "project.yml name: 'other'" in message
        assert "terok project normalize-name actual" in message

    def test_load_project_rejects_legacy_id_mismatching_directory(self) -> None:
        """Legacy ``project.id`` is normalised first, then compared to the directory."""
        yaml = "project:\n  id: old-slug\n  name: Pretty Project\n"
        with project_env(yaml, project_name="actual"):
            with pytest.raises(SystemExit) as exc_info:
                load_project("actual")
        message = str(exc_info.value)
        assert "Project name mismatch" in message
        assert "project.yml name: 'old-slug'" in message

    def test_discover_projects_surfaces_name_mismatch_as_broken(self) -> None:
        """Mismatch errors flow through discovery so the TUI can render the broken row."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            config_base = base / "config"
            projects_root = config_base / "projects"
            write_project(projects_root, "actual", "project:\n  name: other\n")
            with unittest.mock.patch.dict(
                os.environ,
                {"TEROK_CONFIG_DIR": str(config_base), "XDG_CONFIG_HOME": str(base / "empty")},
            ):
                valid, broken = discover_projects()

        assert valid == []
        assert [bp.name for bp in broken] == ["actual"]
        assert "normalize-name actual" in broken[0].error

    def test_normalize_project_name_rewrites_mismatching_new_name(self) -> None:
        """Quick fix makes the config identity match the directory name."""
        yaml = "project:\n  name: other\n  description: Kept\n"
        with project_env(yaml, project_name="actual") as ctx:
            path = normalize_project_name("actual")
            assert path == ctx.config_root / "actual" / "project.yml"
            project = load_project("actual")
            content = path.read_text(encoding="utf-8")

        assert project.name == "actual"
        assert project.description == "Kept"
        assert "name: actual" in content
        assert "description: Kept" in content
        assert "id:" not in content

    def test_normalize_project_name_preserves_legacy_display_name(self) -> None:
        """Legacy ``id`` + display ``name`` becomes new ``name`` + ``description``."""
        yaml = "project:\n  id: old-slug\n  name: Pretty Project\n"
        with project_env(yaml, project_name="actual") as ctx:
            path = normalize_project_name("actual")
            project = load_project("actual")
            content = path.read_text(encoding="utf-8")

        assert path == ctx.config_root / "actual" / "project.yml"
        assert project.name == "actual"
        assert project.description == "Pretty Project"
        assert "name: actual" in content
        assert "description: Pretty Project" in content
        assert "id:" not in content

    def test_normalize_project_name_preserves_no_id_display_name(self) -> None:
        """Old display-only ``name`` without ``id`` is retained as description."""
        yaml = "project:\n  name: Pretty Project\n"
        with project_env(yaml, project_name="actual"):
            path = normalize_project_name("actual")
            project = load_project("actual")
            content = path.read_text(encoding="utf-8")

        assert project.name == "actual"
        assert project.description == "Pretty Project"
        assert "name: actual" in content
        assert "description: Pretty Project" in content

    def test_normalize_project_name_replaces_invalid_project_section(self) -> None:
        """The quick fix repairs an invalid ``project:`` scalar section."""
        yaml = "project: Pretty Project\n"
        with project_env(yaml, project_name="actual"):
            path = normalize_project_name("actual")
            project = load_project("actual")
            raw = yaml_load(path.read_text(encoding="utf-8"))

        assert project.name == "actual"
        assert raw["project"]["name"] == "actual"

    def test_normalize_project_name_rejects_malformed_yaml(self) -> None:
        """Malformed ``project.yml`` still reports an explicit read/parse failure."""
        with project_env(project_yaml("actual"), project_name="actual") as ctx:
            path = ctx.config_root / "actual" / "project.yml"
            path.write_text("project:\n  name: [unterminated\n", encoding="utf-8")
            with pytest.raises(SystemExit, match="Failed to read"):
                normalize_project_name("actual")

    def test_normalize_project_name_rejects_non_mapping_yaml(self) -> None:
        """The quick fix requires the top-level YAML document to be a mapping."""
        with project_env(project_yaml("actual"), project_name="actual") as ctx:
            path = ctx.config_root / "actual" / "project.yml"
            path.write_text("- not-a-mapping\n", encoding="utf-8")
            with pytest.raises(SystemExit, match="expected a mapping"):
                normalize_project_name("actual")

    def test_require_project_exists_accepts_existing_project(self) -> None:
        """The stat-only project existence guard accepts a known project."""
        with project_env(project_yaml("actual"), project_name="actual"):
            require_project_exists("actual")

    def test_derive_project_preserves_legacy_display_name_as_description(self) -> None:
        """Deriving a legacy config does not discard the old display label."""
        source = (
            "project:\n"
            "  id: source\n"
            "  name: Pretty Source\n"
            "git:\n"
            "  upstream_url: https://example.com/repo.git\n"
        )
        with project_env(source, project_name="source") as ctx:
            derived_root = derive_project("source", "derived")
            content = (derived_root / "project.yml").read_text(encoding="utf-8")
            derived = load_project("derived")

        assert derived_root.name == "derived"
        assert derived_root != ctx.config_root / "derived"  # derive writes to the user project root
        assert derived.name == "derived"
        assert derived.description == "Pretty Source"
        assert "name: derived" in content
        assert "description: Pretty Source" in content
        assert "id:" not in content

    def test_derive_project_rejects_target_path_escape(self) -> None:
        """The derive target stays under the user projects directory."""
        with project_env(project_yaml("source"), project_name="source"):
            with (
                unittest.mock.patch("terok.lib.core.projects.validate_project_name"),
                pytest.raises(SystemExit, match="path escapes projects directory"),
            ):
                derive_project("source", "../escape")

    def test_discover_projects_splits_valid_and_broken(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """discover_projects returns (valid, broken) without touching stderr (#565)."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            config_base = base / "config"
            projects_root = config_base / "projects"
            write_project(
                projects_root,
                "good",
                "project:\n  id: good\ngit:\n  upstream_url: https://example.com/good.git\n",
            )
            write_project(projects_root, "bad", "project:\n  id: bad\n  foo: [invalid\n")
            with unittest.mock.patch.dict(
                os.environ,
                {"TEROK_CONFIG_DIR": str(config_base), "XDG_CONFIG_HOME": str(base / "empty")},
            ):
                valid, broken = discover_projects()

        assert [p.name for p in valid] == ["good"]
        assert [bp.name for bp in broken] == ["bad"]
        bp = broken[0]
        assert isinstance(bp, BrokenProject)
        assert bp.config_path == (projects_root / "bad" / "project.yml")
        assert bp.error  # message is populated and non-empty

        # discover_projects is the TUI-facing entrypoint; ``list_projects``
        # owns the CLI-side stderr warning.  If this ever starts printing
        # directly, the TUI would get duplicate noise on top of its toast.
        captured = capsys.readouterr()
        assert captured.err.strip() == ""

    def test_discover_surfaces_legacy_reserved_id_as_broken(self) -> None:
        """A legacy on-disk project named ``default`` is broken, not silently dropped.

        ``default`` was creatable before the reserved-name guard landed, so an
        upgraded install can still have one on disk.  Discovery must not let the
        reservation hide it — that would turn "project vanished" into a mystery
        (#565).  It surfaces as a BrokenProject carrying the reserved-name hint.
        """
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            config_base = base / "config"
            projects_root = config_base / "projects"
            write_project(
                projects_root,
                "default",
                "project:\n  id: default\ngit:\n  upstream_url: https://example.com/d.git\n",
            )
            with unittest.mock.patch.dict(
                os.environ,
                {"TEROK_CONFIG_DIR": str(config_base), "XDG_CONFIG_HOME": str(base / "empty")},
            ):
                valid, broken = discover_projects()

        assert [p.name for p in valid] == []
        assert [bp.name for bp in broken] == ["default"]
        assert "reserved" in broken[0].error

    def test_list_projects_skips_malformed_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            config_base = base / "config"
            projects_root = config_base / "projects"
            write_project(
                projects_root,
                "good",
                "project:\n  id: good\ngit:\n  upstream_url: https://example.com/good.git\n",
            )
            write_project(projects_root, "bad", "project:\n  id: bad\n  foo: [invalid\n")
            with unittest.mock.patch.dict(
                os.environ,
                {"TEROK_CONFIG_DIR": str(config_base), "XDG_CONFIG_HOME": str(base / "empty")},
            ):
                projects = list_projects()
        assert len(projects) == 1
        assert projects[0].name == "good"

    def test_list_projects_sanitizes_control_chars_in_stderr(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Error messages stripped of ANSI/control bytes to prevent TTY-escape spoofing."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            config_base = base / "config"
            projects_root = config_base / "projects"
            # A healthy project proves the broken one was skipped (not
            # that list_projects crashed outright).
            write_project(
                projects_root,
                "good",
                "project:\n  id: good\ngit:\n  upstream_url: https://example.com/good.git\n",
            )
            # YAML with a string value containing ANSI escape sequences and
            # a null byte — the parser may surface these unchanged in its
            # error message if the config is otherwise malformed.
            write_project(
                projects_root,
                "evil",
                'project:\n  id: evil\n  foo: "\x1b[31mPWNED\x1b[0m\x00" broken\n',
            )
            with unittest.mock.patch.dict(
                os.environ,
                {"TEROK_CONFIG_DIR": str(config_base), "XDG_CONFIG_HOME": str(base / "empty")},
            ):
                result = list_projects()
        # Skip-and-continue: 'evil' is dropped, 'good' survives.
        ids = {p.name for p in result}
        assert ids == {"good"}
        err = capsys.readouterr().err
        assert "warning: skipping broken project 'evil'" in err
        assert "\x1b" not in err
        assert "\x00" not in err

    def test_load_project_malformed_yaml(self) -> None:
        malformed = "project:\n  id: bad-yaml\n  foo: [invalid yaml\n"
        with project_env(malformed, project_name="bad-yaml"):
            with pytest.raises(SystemExit, match="Failed to read"):
                load_project("bad-yaml")

    def test_load_project_catches_non_yaml_exceptions(self) -> None:
        """Parser internal crashes (e.g. ruamel.yaml ``IndexError``) become SystemExit.

        Users have tripped ruamel.yaml's scanner into ``IndexError`` with
        inputs that *look* syntactically valid but hit a reader edge
        case.  Without a broad catch, the exception would bubble all the
        way up to the Textual keypress handler and take down the TUI —
        instead the file becomes a "broken project" visible in the list.

        The assertion checks the *full* shape of the surfaced message
        — the "Failed to read" prefix **and** the original exception's
        type and details — so future refactors can't silently drop the
        parser diagnostics on the floor.
        """
        import terok.lib.core.projects as projects_mod

        def _raise_index_error(text: str) -> object:
            raise IndexError("string index out of range")

        with project_env(project_yaml("weird"), project_name="weird"):
            with unittest.mock.patch.object(
                projects_mod, "_yaml_load", side_effect=_raise_index_error
            ):
                with pytest.raises(SystemExit) as exc_info:
                    load_project("weird")
        message = str(exc_info.value)
        assert "Failed to read" in message
        assert "IndexError" in message
        assert "string index out of range" in message
        # Chained cause is preserved so `__cause__` gives debuggers the
        # full traceback of the underlying scanner crash.
        assert isinstance(exc_info.value.__cause__, IndexError)

    @pytest.mark.parametrize(
        ("project_name", "yaml_text", "expected"),
        [
            ("proj-shield-default", project_yaml("proj-shield-default"), True),
            (
                "proj-shield-drop",
                project_yaml("proj-shield-drop", shield_down_on_task_run=True),
                True,
            ),
            (
                "proj-shield-no-drop",
                project_yaml("proj-shield-no-drop", shield_down_on_task_run=False),
                False,
            ),
        ],
        ids=["default", "enabled", "disabled"],
    )
    def test_shield_down_on_task_run(
        self,
        project_name: str,
        yaml_text: str,
        expected: bool,
    ) -> None:
        """Project-level down_on_task_run overrides global default."""
        with project_env(yaml_text, project_name=project_name):
            assert load_project(project_name).shield_down_on_task_run is expected

    @pytest.mark.parametrize(
        ("project_name", "yaml_text", "expected"),
        [
            ("proj-restart-default", project_yaml("proj-restart-default"), "retain"),
            (
                "proj-restart-up",
                project_yaml("proj-restart-up", shield_on_task_restart="up"),
                "up",
            ),
        ],
        ids=["default-retain", "explicit-up"],
    )
    def test_shield_on_task_restart(
        self,
        project_name: str,
        yaml_text: str,
        expected: str,
    ) -> None:
        """Project-level on_task_restart overrides global default."""
        with project_env(yaml_text, project_name=project_name):
            assert load_project(project_name).shield_on_task_restart == expected

    @pytest.mark.parametrize(
        ("project_name", "yaml_text", "expected"),
        [
            ("proj-svc-default", project_yaml("proj-svc-default"), "socket"),
            ("proj-svc-tcp", project_yaml("proj-svc-tcp", services_mode="tcp"), "tcp"),
            (
                "proj-svc-socket",
                project_yaml("proj-svc-socket", services_mode="socket"),
                "socket",
            ),
        ],
        ids=["inherit-global-default", "override-tcp", "explicit-socket"],
    )
    def test_services_mode(
        self,
        project_name: str,
        yaml_text: str,
        expected: str,
    ) -> None:
        """Project-level services.mode overrides the global default."""
        with project_env(yaml_text, project_name=project_name):
            assert load_project(project_name).services_mode == expected

    def test_services_mode_inherits_global_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An unset project services.mode follows the *global* services.mode."""
        monkeypatch.setattr("terok.lib.core.projects.get_services_mode", lambda: "tcp")
        with project_env(project_yaml("proj-svc-inherit"), project_name="proj-svc-inherit"):
            assert load_project("proj-svc-inherit").services_mode == "tcp"

    def test_shield_allow_and_override_load(self) -> None:
        """``shield.allow``/``override`` load; unquoted and quoted expiry dates both parse.

        ``expires: 2099-12-31`` is the natural way to write a date in YAML —
        ruamel hands the schema a ``datetime.date``, and a quoted ISO string
        must coerce to the same thing (regression: a ``str`` field rejected
        the unquoted form and broke the whole project.yml).
        """
        from datetime import date as _date

        yaml_text = project_yaml("proj-shield-tiers") + (
            "shield:\n"
            "  allow:\n"
            "    - pypi.org\n"
            "  override:\n"
            "    - host: api.example.org\n"
            "      reason: testing\n"
            "      expires: 2099-12-31\n"
            "    - host: api2.example.org\n"
            "      reason: testing\n"
            '      expires: "2099-06-30"\n'
        )
        with project_env(yaml_text, project_name="proj-shield-tiers"):
            project = load_project("proj-shield-tiers")
        assert project.shield_allow == ("pypi.org",)
        assert [(o.host, o.expires) for o in project.shield_override] == [
            ("api.example.org", _date(2099, 12, 31)),
            ("api2.example.org", _date(2099, 6, 30)),
        ]

    def test_shield_allow_holds_a_host_with_its_port(self) -> None:
        """``shield.allow`` takes what shield's project-allow tier takes, a port included."""
        entries = (
            f"buildbox.lan.example:{SSH_PORT}",
            f"{PRIVATE_LAN_IP}:{SSH_PORT}",
            PRIVATE_LAN_IP,
            f"localhost:{GATE_PORT}",
            "*.corp.example",
        )
        yaml_text = project_yaml("proj-shield-ports") + (
            "shield:\n  allow:\n" + "".join(f'    - "{entry}"\n' for entry in entries)
        )
        with project_env(yaml_text, project_name="proj-shield-ports"):
            assert load_project("proj-shield-ports").shield_allow == entries

    @pytest.mark.parametrize(
        ("entry", "words"),
        [
            pytest.param(f"*.corp.example:{SSH_PORT}", "a wildcard names none", id="wildcard-port"),
            pytest.param(f"{TEST_NET_CIDR}:{SSH_PORT}", "not on a subnet", id="subnet-port"),
            pytest.param("localhost", "needs an explicit port", id="bare-localhost"),
            pytest.param("two words.example", "invalid target", id="no-host"),
        ],
    )
    def test_shield_allow_entry_shield_would_refuse_fails_the_load(
        self, entry: str, words: str
    ) -> None:
        """An entry shield would refuse at launch fails the load instead, naming its key."""
        yaml_text = project_yaml("proj-shield-badallow") + (
            f'shield:\n  allow:\n    - pypi.org\n    - "{entry}"\n'
        )
        with project_env(yaml_text, project_name="proj-shield-badallow"):
            with pytest.raises(SystemExit, match=f"shield → allow → 1: .*{words}"):
                load_project("proj-shield-badallow")

    def test_shield_override_with_a_port_fails_the_load_and_names_shield_allow(self) -> None:
        """An override opens the whole host: a port is refused, never read and dropped."""
        yaml_text = project_yaml("proj-shield-ovport") + (
            "shield:\n  override:\n"
            f'    - host: "buildbox.lan.example:{SSH_PORT}"\n      reason: testing\n'
        )
        with project_env(yaml_text, project_name="proj-shield-ovport"):
            with pytest.raises(SystemExit, match=r"override → 0 → host: .*shield\.allow holds"):
                load_project("proj-shield-ovport")

    def test_shield_sets_load_and_default(self) -> None:
        """``shield.sets`` loads as authored, ``recommended`` included; unset stays ``None``."""
        yaml_text = project_yaml("proj-shield-sets") + ("shield:\n  sets: [recommended, python]\n")
        with project_env(yaml_text, project_name="proj-shield-sets"):
            assert load_project("proj-shield-sets").shield_sets == ("recommended", "python")
        with project_env(project_yaml("proj-shield-nosets"), project_name="proj-shield-nosets"):
            assert load_project("proj-shield-nosets").shield_sets is None

    def test_shield_sets_unknown_name_fails_loudly(self) -> None:
        """A typo in ``shield.sets`` refuses the load and spells out the registry."""
        yaml_text = project_yaml("proj-shield-badset") + ("shield:\n  sets: [pythn]\n")
        with project_env(yaml_text, project_name="proj-shield-badset"):
            with pytest.raises(SystemExit, match="Available sets"):
                load_project("proj-shield-badset")

    def test_set_project_shield_sets_round_trips(self) -> None:
        """The writer persists the recommended meta-set, an explicit, and an empty selection."""
        from terok.lib.core.egress_sets import RECOMMENDED_SET
        from terok.lib.core.projects import set_project_shield_sets

        name = "proj-shield-write"
        with project_env(project_yaml(name), project_name=name):
            set_project_shield_sets(name, (RECOMMENDED_SET,))
            assert load_project(name).shield_sets == (RECOMMENDED_SET,)
            set_project_shield_sets(name, ("python", "git-hosting"))
            assert load_project(name).shield_sets == ("python", "git-hosting")
            set_project_shield_sets(name, ())
            assert load_project(name).shield_sets == ()

    def test_set_project_shield_sets_validates_names(self) -> None:
        """The writer refuses unknown names before touching project.yml."""
        from terok.lib.core.projects import set_project_shield_sets

        name = "proj-shield-badwrite"
        with project_env(project_yaml(name), project_name=name):
            with pytest.raises(SystemExit, match="Available sets"):
                set_project_shield_sets(name, ("nonsense",))
            assert load_project(name).shield_sets is None  # nothing written

    def test_shield_override_rejects_non_iso_expires(self) -> None:
        """A non-ISO expiry (e.g. US-style) fails loading loudly, never silently drops."""
        yaml_text = project_yaml("proj-shield-badexp") + (
            "shield:\n"
            "  override:\n"
            "    - host: api.example.org\n"
            "      reason: testing\n"
            '      expires: "12/31/2099"\n'
        )
        with project_env(yaml_text, project_name="proj-shield-badexp"):
            with pytest.raises(SystemExit, match="expires"):
                load_project("proj-shield-badexp")

    def test_shield_override_accepts_cidr_host(self) -> None:
        """A CIDR break-glass entry opens a whole range above the deny — allowed, shield warns."""
        yaml_text = project_yaml("proj-shield-cidr") + (
            "shield:\n  override:\n    - host: 10.0.0.0/8\n      reason: local services\n"
        )
        with project_env(yaml_text, project_name="proj-shield-cidr"):
            project = load_project("proj-shield-cidr")
        assert [o.host for o in project.shield_override] == ["10.0.0.0/8"]

    def test_shield_override_model_accepts_cidr_host(self) -> None:
        """The resolved model carries a range through for callers that skip the YAML."""
        from terok.lib.core.project_model import ShieldOverride

        assert ShieldOverride(host="2001:db8::/32", reason="testing").host == "2001:db8::/32"

    def test_shared_dir_true_resolves_to_tasks_root(self) -> None:
        """``shared_dir: true`` resolves to tasks_root/_shared."""
        yaml_text = project_yaml("proj-shared") + "shared_dir: true\n"
        with project_env(yaml_text, project_name="proj-shared"):
            project = load_project("proj-shared")
        assert project.shared_dir is not None
        assert project.shared_dir.name == "_shared"
        assert project.shared_dir.parent == project.tasks_root

    def test_shared_dir_path_resolves_absolute(self) -> None:
        """``shared_dir: /path`` resolves to an absolute Path."""
        yaml_text = project_yaml("proj-shared-path") + "shared_dir: /tmp/terok-testing/custom\n"
        with project_env(yaml_text, project_name="proj-shared-path"):
            project = load_project("proj-shared-path")
        assert project.shared_dir == Path("/tmp/terok-testing/custom")

    def test_shared_dir_relative_path_rejected(self) -> None:
        """Relative path in shared_dir raises SystemExit."""
        yaml_text = project_yaml("proj-shared-rel") + "shared_dir: relative/path\n"
        with project_env(yaml_text, project_name="proj-shared-rel"):
            with pytest.raises(SystemExit, match="absolute path"):
                load_project("proj-shared-rel")

    def test_shared_dir_omitted_is_none(self) -> None:
        """Omitting ``shared_dir`` leaves it None (disabled)."""
        with project_env(project_yaml("proj-no-shared"), project_name="proj-no-shared"):
            project = load_project("proj-no-shared")
        assert project.shared_dir is None

    def test_timezone_from_run_section(self) -> None:
        """``run.timezone`` in project.yml surfaces on ``ProjectConfig.timezone``."""
        with project_env(
            project_yaml("proj-tz", timezone="Europe/Prague"),
            project_name="proj-tz",
        ):
            assert load_project("proj-tz").timezone == "Europe/Prague"

    @pytest.mark.parametrize("mode", ["none", "wl-mitm", "wl-direct"])
    def test_wayland_mode_from_project(self, mode: str) -> None:
        """The explicit project grant reaches the resolved launch configuration."""
        from terok.lib.integrations.sandbox import WaylandMode

        yaml_text = project_yaml("proj-desktop") + f"run:\n  wayland: {mode}\n"
        with project_env(yaml_text, project_name="proj-desktop"):
            assert load_project("proj-desktop").wayland is WaylandMode(mode)

    def test_wayland_defaults_off(self) -> None:
        from terok.lib.integrations.sandbox import WaylandMode

        with project_env(project_yaml("proj-headless"), project_name="proj-headless"):
            assert load_project("proj-headless").wayland is WaylandMode.NONE

    def test_timezone_omitted_is_none(self) -> None:
        """Without ``run.timezone`` the field is ``None`` — terok-executor will follow the host."""
        with project_env(project_yaml("proj-no-tz"), project_name="proj-no-tz"):
            assert load_project("proj-no-tz").timezone is None

    def test_get_project_state(self, mock_runtime) -> None:
        project_name = "proj3"
        with project_env(
            project_yaml(project_name), project_name=project_name, with_config_file=True
        ) as env:
            stage_dir = build_dir() / project_name
            stage_dir.mkdir(parents=True, exist_ok=True)
            for name in ("L0.Dockerfile", "L1.cli.Dockerfile", "L1.ui.Dockerfile", "L2.Dockerfile"):
                (stage_dir / name).write_text("", encoding="utf-8")

            gate_dir = make_sandbox_config().gate_base_path / f"{project_name}.git"
            gate_dir.mkdir(parents=True, exist_ok=True)

            mock_runtime.image.return_value.exists.return_value = True
            # SSH "ready" check now hits the vault DB — stub the probe directly.
            with (
                unittest.mock.patch(
                    "terok.lib.core.projects._get_global_git_config", return_value=None
                ),
                unittest.mock.patch(
                    "terok.lib.domain.project_state._scope_has_vault_key",
                    return_value=True,
                ),
            ):
                state = get_project_state(project_name, gate_commit_provider=lambda _pid: None)
            _ = env  # silence unused; tmp-env drives config resolution

        assert state == {
            "dockerfiles": True,
            "dockerfiles_old": True,
            "images": True,
            "images_old": True,
            "stale_layers": ["l0", "l1", "l2"],
            "ssh": True,
            "gate": True,
            "gate_last_commit": None,
            "gate_pending_ops": None,
        }

    def test_get_project_state_threads_pending_provider(self, mock_runtime) -> None:
        """The pending-op count flows through; a failing provider degrades to None."""
        project_name = "proj3"
        with project_env(
            project_yaml(project_name), project_name=project_name, with_config_file=True
        ):
            gate_dir = make_sandbox_config().gate_base_path / f"{project_name}.git"
            gate_dir.mkdir(parents=True, exist_ok=True)
            mock_runtime.image.return_value.exists.return_value = False

            def _boom(_pid: str) -> int:
                raise RuntimeError("gate exploded")

            with (
                unittest.mock.patch(
                    "terok.lib.core.projects._get_global_git_config", return_value=None
                ),
                unittest.mock.patch(
                    "terok.lib.domain.project_state._scope_has_vault_key",
                    return_value=False,
                ),
            ):
                counted = get_project_state(project_name, gate_pending_provider=lambda _pid: 2)
                degraded = get_project_state(project_name, gate_pending_provider=_boom)

        assert counted["gate_pending_ops"] == 2
        assert degraded["gate_pending_ops"] is None


class TestShareSshKeyAssignments:
    """Source's vault key assignments are shared with the derived scope."""

    @staticmethod
    def _patch_vault_db(db):
        from tests.test_utils import patch_vault_db

        return patch_vault_db(db, module="project")

    def test_delegates_to_db_assign(self) -> None:
        """Every assignment on the source scope becomes an assignment on the new scope."""
        from terok.lib.domain.project import _share_ssh_key_assignments

        row_a = unittest.mock.MagicMock(id=11)
        row_b = unittest.mock.MagicMock(id=22)
        db = unittest.mock.MagicMock()
        db.list_ssh_keys_for_scope.return_value = [row_a, row_b]
        with self._patch_vault_db(db):
            _share_ssh_key_assignments("alpha", "beta")
        db.list_ssh_keys_for_scope.assert_called_once_with("alpha")
        assert [c.args for c in db.assign_ssh_key.call_args_list] == [
            ("beta", 11),
            ("beta", 22),
        ]

    def test_missing_source_entry_is_noop(self) -> None:
        """No assignments on source — derived project is left unregistered."""
        from terok.lib.domain.project import _share_ssh_key_assignments

        db = unittest.mock.MagicMock()
        db.list_ssh_keys_for_scope.return_value = []
        with self._patch_vault_db(db):
            _share_ssh_key_assignments("alpha", "beta")
        db.assign_ssh_key.assert_not_called()


class TestSetProjectImageAgents:
    """Round-trip writer for the per-project ``image.agents`` field."""

    def test_writes_into_existing_image_section(self) -> None:
        """Updating ``image.agents`` keeps unrelated keys in the same section."""
        project_name = "proj-set-agents"
        yaml_text = (
            "project:\n"
            f"  id: {project_name}\n"
            "git:\n"
            "  upstream_url: https://example.com/repo.git\n"
            "image:\n"
            "  base_image: ubuntu:24.04\n"
            "  agents: claude\n"
        )
        with project_env(yaml_text, project_name=project_name) as env:
            written = set_project_image_agents(project_name, "all,-vibe")
            content = written.read_text(encoding="utf-8")
            assert "agents: all,-vibe" in content
            assert "base_image: ubuntu:24.04" in content
            # Sanity-check the path landed where the loader expects it.
            assert written == env.config_root / project_name / "project.yml"

    def test_creates_image_section_when_missing(self) -> None:
        """A project.yml without ``image:`` gets the section minted on write."""
        project_name = "proj-no-image"
        yaml_text = (
            f"project:\n  id: {project_name}\ngit:\n  upstream_url: https://example.com/repo.git\n"
        )
        with project_env(yaml_text, project_name=project_name):
            written = set_project_image_agents(project_name, "claude")
            content = written.read_text(encoding="utf-8")
            assert "image:" in content
            assert "agents: claude" in content

    def test_preserves_comments_on_write(self) -> None:
        """ruamel round-trip keeps inline comments around the edited section."""
        project_name = "proj-comments"
        yaml_text = (
            f"project:\n  id: {project_name}\n"
            "git:\n  upstream_url: https://example.com/repo.git\n"
            "image:\n"
            "  # base image pin\n"
            "  base_image: ubuntu:24.04\n"
            "  agents: claude\n"
        )
        with project_env(yaml_text, project_name=project_name):
            written = set_project_image_agents(project_name, "vibe")
            content = written.read_text(encoding="utf-8")
            assert "# base image pin" in content
            assert "agents: vibe" in content

    def test_missing_project_raises(self) -> None:
        """An unknown project name raises ``SystemExit`` with a not-found message."""
        with pytest.raises(SystemExit, match="not found"):
            set_project_image_agents("nonexistent-project", "all")


class TestDeriveProject:
    """``derive_project`` clones a project's config onto a fresh slug."""

    def test_renames_slug_drops_legacy_id_and_clears_agent(self) -> None:
        """Derive writes ``name``, drops a legacy ``id`` key, and clears ``agent``."""
        source = (
            "project:\n"
            "  id: src\n"  # legacy slug key — must be read, then dropped on write
            "  description: My source project\n"
            "  security_class: online\n"
            "git:\n  upstream_url: https://example.com/repo.git\n"
            "agent:\n  provider: codex\n"
        )
        with project_env(source, project_name="src"):
            target = derive_project("src", "derived")
            out = yaml_load((target / "project.yml").read_text(encoding="utf-8"))
            assert out["project"]["name"] == "derived"
            assert "id" not in out["project"]  # stale slug can't shadow name on reload
            assert out["project"]["description"] == "My source project"
            assert "agent" not in out  # agent section cleared
            assert out["gate"]["path"]  # gate pinned to the shared source mirror
            # The derived project re-loads cleanly under its new name.
            assert load_project("derived").name == "derived"

    def test_copies_instructions_md_when_present(self) -> None:
        """A source ``instructions.md`` is carried into the derived project."""
        source = (
            "project:\n  name: src\n  security_class: online\n"
            "git:\n  upstream_url: https://example.com/repo.git\n"
        )
        with project_env(source, project_name="src") as env:
            (env.config_root / "src" / "instructions.md").write_text("house rules\n")
            target = derive_project("src", "derived")
            assert (target / "instructions.md").read_text() == "house rules\n"

    def test_rejects_existing_target(self) -> None:
        """Deriving onto an existing project name aborts rather than overwriting."""
        source = (
            "project:\n  name: src\n  security_class: online\n"
            "git:\n  upstream_url: https://example.com/repo.git\n"
        )
        with project_env(source, project_name="src"):
            derive_project("src", "derived")
            with pytest.raises(SystemExit, match="already exists"):
                derive_project("src", "derived")


class TestProjectYamlEditing:
    """The checks and writes behind the TUI's ``project.yml`` and snippet editors."""

    def test_validate_accepts_a_loadable_text_and_writes_nothing(self) -> None:
        """A text ``load_project`` would accept passes, and the file on disk stays as it was."""
        with project_env(project_yaml("demo"), project_name="demo") as ctx:
            path = ctx.config_root / "demo" / "project.yml"
            before = path.read_text(encoding="utf-8")
            edited = project_yaml("demo", security_class="gatekeeping")
            assert validate_project_yaml("demo", edited) is None
            assert path.read_text(encoding="utf-8") == before

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            pytest.param("project:\n  name: demo\n  bogus: 1\n", "bogus", id="schema"),
            pytest.param("project: [\n", "Failed to read", id="yaml-syntax"),
            pytest.param("project:\n  name: other\n", "Project name mismatch", id="name"),
            pytest.param(
                "project:\n  name: demo\nshield:\n  sets: [nope]\n",
                "Unknown shield.sets entry",
                id="egress-set",
            ),
            pytest.param(
                "project:\n  name: demo\n  security_class: gatekeeping\ngate:\n  enabled: false\n",
                "requires gate.enabled",
                id="gatekeeping-without-gate",
            ),
        ],
    )
    def test_validate_reports_what_load_project_rejects(self, text: str, expected: str) -> None:
        """Every check ``load_project`` runs refuses the text, with its message."""
        with project_env(project_yaml("demo"), project_name="demo"):
            verdict = validate_project_yaml("demo", text)
        assert verdict is not None
        assert expected in verdict

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            pytest.param(
                "project:\n  name: demo\nshared_dir: ~terok-no-such-user/shared\n",
                "shared_dir: cannot expand",
                id="unknown-home",
            ),
            pytest.param(
                f'project:\n  name: demo\ntasks:\n  root: "{MOCK_BASE}/a\\0b"\n',
                "Invalid project.yml",
                id="nul-in-path",
            ),
            pytest.param(
                "project:\n  name: demo\nimage:\n  user_snippet_file: ~terok-no-such-user/x\n",
                "image.user_snippet_file: cannot expand",
                id="snippet-unknown-home",
            ),
        ],
    )
    def test_validate_refuses_a_path_no_filesystem_accepts(self, text: str, expected: str) -> None:
        """A path that cannot be expanded or resolved is a refused text, not an exception."""
        with project_env(project_yaml("demo"), project_name="demo"):
            verdict = validate_project_yaml("demo", text)
        assert verdict is not None
        assert expected in verdict

    def test_unusable_path_on_disk_lists_the_project_as_broken(self) -> None:
        """Discovery shows such a project as broken instead of failing the whole scan."""
        yaml_text = "project:\n  name: demo\nshared_dir: ~terok-no-such-user/shared\n"
        with project_env(yaml_text, project_name="demo"):
            valid, broken = discover_projects()
        assert valid == []
        assert [bp.name for bp in broken] == ["demo"]
        assert "cannot expand" in broken[0].error

    def test_validate_checks_a_new_project_like_the_wizard_creates_it(self) -> None:
        """A project that does not exist yet is checked as a new user-scope project."""
        with project_env(project_yaml("demo"), project_name="demo"):
            assert validate_project_yaml("fresh", "project:\n  name: fresh\n") is None
            verdict = validate_project_yaml("fresh", "project:\n  name: other\n")
        assert verdict is not None
        assert "Project name mismatch" in verdict

    def test_validate_strips_terminal_control_characters(self) -> None:
        """A verdict quotes the text back, so escape sequences in it are blanked."""
        with project_env(project_yaml("demo"), project_name="demo"):
            verdict = validate_project_yaml("demo", 'project:\n  name: "\x1b[31mred"\n')
        assert verdict is not None
        assert "\x1b" not in verdict

    def test_config_path_finds_a_broken_project_too(self) -> None:
        """The path lookup does not parse the file, so a broken project has one as well."""
        with project_env("project: [\n", project_name="demo") as ctx:
            assert project_config_path("demo") == ctx.config_root / "demo" / "project.yml"

    def test_config_path_rejects_an_unknown_project(self) -> None:
        with project_env(project_yaml("demo"), project_name="demo"):
            with pytest.raises(SystemExit, match="not found"):
                project_config_path("nope")

    def test_inline_snippet_is_written_as_a_literal_block(self) -> None:
        """The snippet stays a readable ``|`` block, and the rest of the file keeps its comments."""
        yaml_text = project_yaml("demo") + "# keep me\nimage:\n  agents: all\n"
        with project_env(yaml_text, project_name="demo"):
            path = set_project_snippet_inline("demo", "RUN one\nRUN two\n")
            written = path.read_text(encoding="utf-8")
            loaded = load_project("demo").snippet_inline
        assert "user_snippet_inline: |\n    RUN one\n    RUN two\n" in written
        assert "# keep me" in written
        assert loaded == "RUN one\nRUN two\n"

    def test_inline_snippet_write_keeps_a_symlinked_project_yml(self) -> None:
        """The setters edit project.yml in place: a link stays a link, the mode stays."""
        with project_env(project_yaml("demo"), project_name="demo") as ctx:
            project_yml = ctx.config_root / "demo" / "project.yml"
            target = ctx.base / "dotfiles-project.yml"
            target.write_text(project_yml.read_text(encoding="utf-8"), encoding="utf-8")
            target.chmod(0o644)
            project_yml.unlink()
            project_yml.symlink_to(target)
            set_project_snippet_inline("demo", "RUN true\n")
            assert project_yml.is_symlink()
            assert target.stat().st_mode & 0o777 == 0o644
            assert load_project("demo").snippet_inline == "RUN true\n"

    def test_inline_snippet_with_control_characters_keeps_the_project_loadable(self) -> None:
        """Pasted terminal colours must not leave a project.yml that no longer parses."""
        snippet = "RUN echo \x1b[1mready\x1b[0m\n"
        with project_env(
            project_yaml("demo") + "image:\n  user_snippet_inline: |\n    RUN x\n",
            project_name="demo",
        ):
            set_project_snippet_inline("demo", snippet)
            assert load_project("demo").snippet_inline == snippet


class TestSnippetPath:
    """``ProjectConfig.snippet_path`` resolves ``image.user_snippet_file`` like the image build."""

    def _snippet_path(self, configured: str | None) -> tuple[Path | None, Path]:
        yaml_text = project_yaml("demo")
        if configured is not None:
            yaml_text += f"image:\n  user_snippet_file: {configured}\n"
        with project_env(yaml_text, project_name="demo"):
            project = load_project("demo")
        return project.snippet_path, project.root

    def test_unset_means_no_snippet_file(self) -> None:
        assert self._snippet_path(None)[0] is None

    def test_relative_path_resolves_against_the_project_directory(self) -> None:
        path, root = self._snippet_path("snippets/extra.dockerfile")
        assert path == root / "snippets" / "extra.dockerfile"

    def test_absolute_path_is_kept(self) -> None:
        absolute = MOCK_BASE / "snippets" / "extra.dockerfile"
        assert self._snippet_path(str(absolute))[0] == absolute

    def test_home_is_expanded(self) -> None:
        path, _root = self._snippet_path("~/extra.dockerfile")
        assert path == Path.home() / "extra.dockerfile"
