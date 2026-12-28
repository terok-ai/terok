# SPDX-FileCopyrightText: 2025 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for core config helpers."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from terok_sandbox import port_registry as reg

from terok.lib.core import config as cfg, paths as _paths
from terok.lib.util.net import PublicHost


@pytest.fixture(autouse=True)
def reset_experimental() -> Iterator[None]:
    """Reset the module-global experimental flag around each test."""
    cfg.set_experimental(False)
    yield
    cfg.set_experimental(False)


def write_config(tmp_path: Path, content: str) -> Path:
    """Write a temporary config file and return its path."""
    path = tmp_path / "config.yml"
    path.write_text(content, encoding="utf-8")
    return path


def test_global_config_search_paths_respects_env_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.yml"
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(config_path))
    assert cfg.global_config_search_paths() == [config_path]


def test_global_config_path_prefers_xdg(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("TEROK_CONFIG_FILE", raising=False)
    config_file = tmp_path / "terok" / "config.yml"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text("gate_server:\n  port: 7000\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert cfg.global_config_path() == config_file


@pytest.mark.parametrize(
    ("env_var", "config_text", "resolver", "expected_name"),
    [
        ("TEROK_STATE_DIR", None, _paths.core_state_dir, "state"),
        (
            "TEROK_CONFIG_FILE",
            "paths:\n  user_projects_dir: {path}\n",
            cfg.user_projects_dir,
            "projects",
        ),
        (
            "TEROK_CONFIG_FILE",
            "credentials:\n  dir: {path}\n",
            cfg.vault_dir,
            "envs",
        ),
    ],
    ids=["state-env", "projects-config", "credentials-config"],
)
def test_path_resolution(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env_var: str,
    config_text: str | None,
    resolver: Callable[[], Path],
    expected_name: str,
) -> None:
    expected_path = tmp_path / expected_name
    if config_text is None:
        monkeypatch.setenv(env_var, str(expected_path))
    else:
        monkeypatch.setenv(
            env_var, str(write_config(tmp_path, config_text.format(path=expected_path)))
        )
    assert resolver() == expected_path.resolve()


@pytest.mark.parametrize(
    ("config_text", "expected"),
    [
        ("tui:\n  default_tmux: true\n", True),
        ("", False),
        ("tui:\n  default_tmux: false\n", False),
    ],
    ids=["true", "default-false", "explicit-false"],
)
def test_tui_default_tmux(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_text: str,
    expected: bool,
) -> None:
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, config_text)))
    assert cfg.get_tui_default_tmux() is expected


@pytest.mark.parametrize(
    ("config_text", "expected"),
    [
        ("", False),
        ("tui:\n  external_editor: true\n", True),
        ("tui:\n  external_editor: false\n", False),
    ],
    ids=["default-false", "explicit-true", "explicit-false"],
)
def test_tui_external_editor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_text: str,
    expected: bool,
) -> None:
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, config_text)))
    assert cfg.get_tui_external_editor() is expected


@pytest.mark.parametrize(
    ("config_text", "expected"),
    [
        ("", 14400),
        ("tui:\n  container_resync_seconds: 2\n", 2),
        ("tui:\n  container_resync_seconds: 0\n", 0),
        # Negative intervals are rejected at the schema (ge=0); config falls
        # back to the default rather than scheduling an aggressive resync.
        ("tui:\n  container_resync_seconds: -5\n", 14400),
    ],
    ids=["default-4h", "monitor-2s", "disabled", "negative-rejected"],
)
def test_tui_container_resync_seconds(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_text: str,
    expected: int,
) -> None:
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, config_text)))
    assert cfg.get_tui_container_resync_seconds() == expected


def test_experimental_flag_roundtrip() -> None:
    assert not cfg.is_experimental()
    cfg.set_experimental(True)
    assert cfg.is_experimental()
    cfg.set_experimental(False)
    assert not cfg.is_experimental()


def test_get_public_host_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset, each task is advertised at its own name under ``.localhost``."""
    monkeypatch.delenv("TEROK_PUBLIC_HOST", raising=False)
    assert cfg.get_public_host() == PublicHost("localhost", per_task=True)


def test_get_public_host_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEROK_PUBLIC_HOST", "myserver.local")
    assert cfg.get_public_host() == PublicHost("myserver.local", per_task=False)


def test_get_public_host_suffix_names_each_task(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEROK_PUBLIC_HOST", ".lan.example")
    assert cfg.get_public_host().for_task("proj", "h0shm") == "h0shm.proj.lan.example"


@pytest.mark.parametrize("value", [".", ".127.0.0.1", ".[::1]"])
def test_get_public_host_refuses_a_suffix_that_is_no_domain(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("TEROK_PUBLIC_HOST", value)
    with pytest.raises(SystemExit, match="TEROK_PUBLIC_HOST"):
        cfg.get_public_host()


@pytest.mark.parametrize(
    ("section", "expected"),
    [
        ({}, False),
        ({"disable_firewall_no_protection": True}, True),
        ({"disable_firewall_no_protection": False}, False),
    ],
    ids=["default-false", "enabled", "explicit-false"],
)
def test_get_shield_disable_firewall_no_protection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    section: dict[str, bool],
    expected: bool,
) -> None:
    config_text = (
        ""
        if not section
        else f"shield:\n  disable_firewall_no_protection: {str(section['disable_firewall_no_protection']).lower()}\n"
    )
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, config_text)))
    assert cfg.get_shield_disable_firewall_no_protection() is expected


@pytest.mark.parametrize(
    ("config_yaml", "expected_drop", "expected_restart"),
    [
        ("", True, "retain"),
        ("shield:\n  down_on_task_run: false\n  on_task_restart: up\n", False, "up"),
    ],
    ids=["defaults", "explicit"],
)
def test_get_shield_policy_accessors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_yaml: str,
    expected_drop: bool,
    expected_restart: str,
) -> None:
    """Shield policy accessors read from the global config file."""
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, config_yaml)))
    assert cfg.get_shield_down_on_task_run() is expected_drop
    assert cfg.get_shield_on_task_restart() == expected_restart


# ---------- Renamed / new path functions ----------


def test_projects_dir_appends_subdir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``projects_dir()`` always returns ``<config_root>/projects``."""
    monkeypatch.setenv("TEROK_CONFIG_DIR", str(tmp_path))
    assert cfg.projects_dir() == (tmp_path / "projects").resolve()


def test_core_state_dir_via_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``core_state_dir()`` reads TEROK_STATE_DIR."""
    target = tmp_path / "my-state"
    monkeypatch.setenv("TEROK_STATE_DIR", str(target))
    assert _paths.core_state_dir() == target.resolve()


def test_core_state_dir_via_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``core_state_dir()`` honors ``paths.root`` from config as namespace root."""
    from terok_util import paths as util_paths

    util_paths._reset_config_caches_for_tests()
    target = tmp_path / "custom-root"
    monkeypatch.delenv("TEROK_STATE_DIR", raising=False)
    monkeypatch.delenv("TEROK_ROOT", raising=False)
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, f"paths:\n  root: {target}\n")),
    )
    try:
        assert _paths.core_state_dir() == (target / "core").resolve()
    finally:
        util_paths._reset_config_caches_for_tests()


def test_build_dir_via_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``build_dir()`` reads ``paths.build_dir`` from global config."""
    target = tmp_path / "builds"
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, f"paths:\n  build_dir: {target}\n")),
    )
    assert cfg.build_dir() == target.resolve()


def test_build_dir_defaults_under_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``build_dir()`` falls back to ``state_dir()/build``."""
    monkeypatch.setenv("TEROK_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.build_dir() == (tmp_path / "build").resolve()


def test_archive_dir_at_namespace_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``archive_dir()`` lives at the namespace state root."""
    monkeypatch.setenv("TEROK_ROOT", str(tmp_path))
    assert cfg.archive_dir() == (tmp_path / "archive").resolve()


def test_sandbox_live_dir_via_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``sandbox_live_dir()`` reads TEROK_SANDBOX_LIVE_DIR."""
    target = tmp_path / "live"
    monkeypatch.setenv("TEROK_SANDBOX_LIVE_DIR", str(target))
    assert cfg.sandbox_live_dir() == target.resolve()


def test_sandbox_live_dir_via_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``sandbox_live_dir()`` reads ``paths.sandbox_live_dir`` from config."""
    target = tmp_path / "custom-live"
    monkeypatch.delenv("TEROK_SANDBOX_LIVE_DIR", raising=False)
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, f"paths:\n  sandbox_live_dir: {target}\n")),
    )
    assert cfg.sandbox_live_dir() == target.resolve()


def test_sandbox_live_dir_defaults_under_namespace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``sandbox_live_dir()`` defaults to ``namespace_root/sandbox-live``."""
    monkeypatch.delenv("TEROK_SANDBOX_LIVE_DIR", raising=False)
    monkeypatch.setenv("TEROK_ROOT", str(tmp_path))
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.sandbox_live_dir() == (tmp_path / "sandbox-live").resolve()


def test_sandbox_live_mounts_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``sandbox_live_mounts_dir()`` appends ``mounts/`` to sandbox-live."""
    monkeypatch.setenv("TEROK_SANDBOX_LIVE_DIR", str(tmp_path / "live"))
    assert cfg.sandbox_live_mounts_dir() == (tmp_path / "live" / "mounts").resolve()


def test_vault_dir_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``vault_dir()`` prioritizes TEROK_VAULT_DIR env var."""
    target = tmp_path / "creds"
    monkeypatch.setenv("TEROK_VAULT_DIR", str(target))
    assert cfg.vault_dir() == target.resolve()


def test_vault_dir_config_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``vault_dir()`` reads ``credentials.dir`` from config when no env var."""
    target = tmp_path / "config-creds"
    monkeypatch.delenv("TEROK_VAULT_DIR", raising=False)
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, f"credentials:\n  dir: {target}\n")),
    )
    assert cfg.vault_dir() == target.resolve()


def test_vault_dir_env_beats_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Env var wins over config file for ``vault_dir()``."""
    env_target = tmp_path / "env-creds"
    cfg_target = tmp_path / "cfg-creds"
    monkeypatch.setenv("TEROK_VAULT_DIR", str(env_target))
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, f"credentials:\n  dir: {cfg_target}\n")),
    )
    assert cfg.vault_dir() == env_target.resolve()


def test_gate_repos_dir_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``gate_repos_dir()`` falls back to sandbox's ``gate_base_path``."""
    sandbox_state = tmp_path / "sandbox-state"
    monkeypatch.setenv("TEROK_SANDBOX_STATE_DIR", str(sandbox_state))
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.gate_repos_dir() == (sandbox_state / "gate").resolve()


def test_gate_repos_dir_custom(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``gate_repos_dir()`` reads ``gate_server.repos_dir`` from config."""
    target = tmp_path / "custom-gate"
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, f"gate_server:\n  repos_dir: {target}\n")),
    )
    assert cfg.gate_repos_dir() == target.resolve()


def test_user_projects_dir_via_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``user_projects_dir()`` reads ``paths.user_projects_dir`` from config."""
    target = tmp_path / "projects"
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, f"paths:\n  user_projects_dir: {target}\n")),
    )
    assert cfg.user_projects_dir() == target.resolve()


def test_get_prefix_default() -> None:
    """``get_prefix()`` returns sys.prefix when TEROK_PREFIX is not set."""
    import sys

    result = cfg.get_prefix()
    assert result == Path(sys.prefix).resolve()


def test_get_prefix_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_prefix()`` reads TEROK_PREFIX when set."""
    monkeypatch.setenv("TEROK_PREFIX", str(tmp_path))
    assert cfg.get_prefix() == tmp_path.resolve()


# ---------- Validated config accessor coverage ----------


def test_get_global_human_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_global_human_name()`` reads from config."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "git:\n  human_name: Jean-Luc Picard\n")),
    )
    assert cfg.get_global_human_name() == "Jean-Luc Picard"


def test_get_global_human_name_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_global_human_name()`` returns None when unset."""
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.get_global_human_name() is None


def test_get_global_human_email(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_global_human_email()`` reads from config."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "git:\n  human_email: picard@enterprise.fed\n")),
    )
    assert cfg.get_global_human_email() == "picard@enterprise.fed"


def test_get_logs_partial_streaming_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``get_logs_partial_streaming()`` defaults to True."""
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.get_logs_partial_streaming() is True


def test_get_logs_partial_streaming_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``get_logs_partial_streaming()`` reads config."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "logs:\n  partial_streaming: false\n")),
    )
    assert cfg.get_logs_partial_streaming() is False


def test_get_vault_bypass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_vault_bypass()`` reads from config."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "vault:\n  bypass_no_secret_protection: true\n")),
    )
    assert cfg.get_vault_bypass() is True


def test_get_gate_server_port_default_none(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_gate_server_port()`` defaults to None (auto-allocate)."""
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.get_gate_server_port() is None


def test_get_gate_server_port_explicit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_gate_server_port()`` returns explicit port from config."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "gate_server:\n  port: 9500\n")),
    )
    assert cfg.get_gate_server_port() == 9500


def test_get_vault_token_broker_port_default_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``get_vault_token_broker_port()`` defaults to None (auto-allocate)."""
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.get_vault_token_broker_port() is None


def test_get_vault_token_broker_port_explicit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``get_vault_token_broker_port()`` returns explicit port from config."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "vault:\n  port: 19000\n")),
    )
    assert cfg.get_vault_token_broker_port() == 19000


def test_get_vault_ssh_signer_port_default_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``get_vault_ssh_signer_port()`` defaults to None (auto-allocate)."""
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.get_vault_ssh_signer_port() is None


def test_get_vault_ssh_signer_port_explicit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``get_vault_ssh_signer_port()`` returns explicit port from config."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "vault:\n  ssh_signer_port: 19001\n")),
    )
    assert cfg.get_vault_ssh_signer_port() == 19001


def test_get_gate_server_suppress_warning(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_gate_server_suppress_warning()`` reads from config."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "gate_server:\n  suppress_systemd_warning: true\n")),
    )
    assert cfg.get_gate_server_suppress_warning() is True


# ---------- Validated config error paths ----------


def test_load_validated_returns_defaults_on_malformed_yaml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``_load_validated()`` returns defaults when config is unreadable."""
    bad_file = tmp_path / "config.yml"
    bad_file.write_text("not: {valid: yaml: broken", encoding="utf-8")
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(bad_file))
    # Should not raise — falls back to defaults
    assert cfg.get_gate_server_port() is None


def test_load_validated_returns_defaults_on_invalid_schema(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``_load_validated()`` returns defaults when config has invalid schema."""
    bad_file = tmp_path / "config.yml"
    bad_file.write_text("gate_server:\n  port: not-a-number\n", encoding="utf-8")
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(bad_file))
    assert cfg.get_gate_server_port() is None


# ---------- make_sandbox_config() factory ----------


def test_make_sandbox_config_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Factory uses sandbox's own state_dir (not terok's)."""
    sandbox_state = tmp_path / "sandbox-state"
    monkeypatch.setenv("TEROK_SANDBOX_STATE_DIR", str(sandbox_state))
    monkeypatch.setenv("TEROK_VAULT_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    sc = cfg.make_sandbox_config()
    assert sc.state_dir == sandbox_state
    assert sc.vault_dir == (tmp_path / "creds").resolve()


def test_make_sandbox_config_ssh_keys_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Factory's ssh_keys_dir derives from sandbox's state, not terok's."""
    sandbox_state = tmp_path / "sandbox-state"
    monkeypatch.setenv("TEROK_SANDBOX_STATE_DIR", str(sandbox_state))
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    sc = cfg.make_sandbox_config()
    assert sc.ssh_keys_dir == sandbox_state / "ssh-keys"


def test_make_sandbox_config_project_overlay_pins_services_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A project overlay pins ``services_mode``; without it the global mode rules."""
    from types import SimpleNamespace

    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    project = SimpleNamespace(
        services_mode="tcp", clearance="prompt", aslr_control=False, hosts_file="none"
    )
    assert cfg.make_sandbox_config(project).services_mode == "tcp"  # type: ignore[arg-type]
    assert cfg.make_sandbox_config().services_mode == "socket"


def test_make_sandbox_config_carries_the_clearance_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The project's resolved ``services.clearance`` rides to the sidecar; else the global one."""
    from types import SimpleNamespace

    monkeypatch.setenv(
        "TEROK_CONFIG_FILE", str(write_config(tmp_path, "services:\n  clearance: mute\n"))
    )
    project = SimpleNamespace(
        services_mode="socket", clearance="off", aslr_control=False, hosts_file="none"
    )
    assert cfg.make_sandbox_config(project).clearance == "off"  # type: ignore[arg-type]
    assert cfg.make_sandbox_config().clearance == "mute"
    assert cfg.get_services_clearance() == "mute"


def test_make_sandbox_config_carries_the_clearance_prompt_lifetime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``clearance.verdict_ttl`` rides to the sidecar for every project; it has no project value.

    The clearance hub cannot read the key in its confined child, so the
    sandbox config has to carry it.  terok validates the same key through
    clearance's schema, and the two reads must agree.
    """
    from types import SimpleNamespace

    monkeypatch.setenv(
        "TEROK_CONFIG_FILE", str(write_config(tmp_path, "clearance:\n  verdict_ttl: 2h\n"))
    )
    project = SimpleNamespace(
        services_mode="socket", clearance="prompt", aslr_control=False, hosts_file="none"
    )
    assert cfg.make_sandbox_config(project).clearance_verdict_ttl == "2h"  # type: ignore[arg-type]
    assert cfg.make_sandbox_config().clearance_verdict_ttl == "2h"
    assert cfg._load_validated().clearance.verdict_ttl == "2h"


def test_global_clearance_defaults_to_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Unset, the operator is asked — today's behaviour."""
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.get_services_clearance() == "prompt"
    assert cfg.make_sandbox_config().clearance == "prompt"


def test_a_global_clearance_section_no_longer_costs_the_config_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``services.clearance`` is a legal global key: the rest of config.yml still applies."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "services:\n  mode: tcp\n  clearance: 'off'\n")),
    )
    assert cfg.get_services_mode() == "tcp"
    assert cfg.get_services_clearance() == "off"


def test_make_sandbox_config_from_config_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Factory propagates vault_dir from config.yml."""
    target = tmp_path / "cfg-creds"
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, f"credentials:\n  dir: {target}\n")),
    )
    sc = cfg.make_sandbox_config()
    assert sc.vault_dir == target.resolve()


def test_make_sandbox_config_dnsmasq_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Factory propagates ``shield.dnsmasq_path`` from global config; unset stays ``None``."""
    binary = tmp_path / "dnsmasq-nftset"
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, f"shield:\n  dnsmasq_path: {binary}\n")),
    )
    assert cfg.make_sandbox_config().shield_dnsmasq_path == binary

    monkeypatch.setattr(cfg, "_validated_config_cache", None)
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.make_sandbox_config().shield_dnsmasq_path is None


def test_make_sandbox_config_gate_port(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Factory propagates explicit gate_server.port from global config."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "gate_server:\n  port: 1234\n")),
    )
    assert cfg.make_sandbox_config().gate_port == 1234


def test_make_sandbox_config_token_broker_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Factory propagates explicit vault.port from global config."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "vault:\n  port: 19000\n")),
    )
    assert cfg.make_sandbox_config().token_broker_port == 19000


def test_make_sandbox_config_ssh_signer_port(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Factory propagates explicit vault.ssh_signer_port from global config."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "vault:\n  ssh_signer_port: 19001\n")),
    )
    assert cfg.make_sandbox_config().ssh_signer_port == 19001


def test_make_sandbox_config_leaves_ports_unresolved_until_consumer_resolves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Factory carries unresolved ports; consumers opt in via ``with_resolved_ports``.

    Post-R2 (sandbox#315), ``SandboxConfig`` is side-effect-free at
    construction — port allocation hits the shared registry and binds
    test sockets, so it's kept out of the constructor and run only by
    service consumers (``Sandbox`` and the per-container supervisor)
    that actually launch services.  ``make_sandbox_config`` therefore
    must NOT resolve ports up-front: passing the resulting cfg into
    sickbay or a config-inspection path stays free of side effects.

    The pair below pins both halves: unresolved out of the factory,
    fully-resolved (distinct, in-range, stable across calls) once a
    consumer explicitly wraps via ``with_resolved_ports``.
    """
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "services:\n  mode: tcp\n")))
    sc = cfg.make_sandbox_config()
    assert sc.gate_port is None
    assert sc.token_broker_port is None
    assert sc.ssh_signer_port is None

    resolved = sc.with_resolved_ports()
    ports = {resolved.gate_port, resolved.token_broker_port, resolved.ssh_signer_port}
    assert len(ports) == 3, "Auto-allocated ports must be distinct"
    for p in ports:
        assert p in reg.PORT_RANGE, f"Port {p} outside expected range"

    # Second resolution returns the same claim (registry-backed).
    resolved2 = cfg.make_sandbox_config().with_resolved_ports()
    assert resolved2.gate_port == resolved.gate_port
    assert resolved2.token_broker_port == resolved.token_broker_port
    assert resolved2.ssh_signer_port == resolved.ssh_signer_port


def test_make_sandbox_config_credentials_propagation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Factory's credential-derived properties use terok's vault_dir."""
    monkeypatch.setenv("TEROK_VAULT_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    sc = cfg.make_sandbox_config()
    assert sc.db_path == (tmp_path / "creds" / "credentials.db").resolve()


@pytest.fixture
def credential_config_layers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Isolate real layer discovery while exercising both configuration readers."""
    from terok_util import paths

    prefix = tmp_path / "prefix"
    system = tmp_path / "system" / paths._CONFIG_RELATIVE_PATH
    user = tmp_path / "user" / system.name
    monkeypatch.delenv("TEROK_CONFIG_FILE", raising=False)
    monkeypatch.setattr(paths, "_SYSTEM_CONFIG_FILE", system)
    monkeypatch.setattr(paths.sys, "prefix", str(prefix))
    monkeypatch.setattr(paths, "namespace_config_dir", lambda: user.parent)
    prefix_config = prefix / paths._CONFIG_RELATIVE_PATH
    prefix_config.parent.mkdir(parents=True)
    user.parent.mkdir(parents=True)
    return prefix_config, user


def test_prefix_keyring_policy_reaches_sandbox(credential_config_layers: tuple[Path, Path]) -> None:
    """A prefix-only prohibition reaches the vault without changing its default reader."""
    prefix, user = credential_config_layers
    prefix.write_text("credentials:\n  use_desktop_keyring: false\n")
    assert cfg._load_validated().credentials.use_desktop_keyring is False
    assert cfg.make_sandbox_config().credentials_use_desktop_keyring is False
    user.write_text("credentials:\n  use_desktop_keyring: true\n")
    assert cfg.make_sandbox_config().credentials_use_desktop_keyring is True


def test_prefix_keyring_policy_is_not_cached(credential_config_layers: tuple[Path, Path]) -> None:
    """A cached application config cannot keep a newly disabled source enabled."""
    prefix, _ = credential_config_layers
    assert cfg._load_validated().credentials.use_desktop_keyring is True
    assert cfg.make_sandbox_config().credentials_use_desktop_keyring is True
    prefix.write_text("credentials:\n  use_desktop_keyring: false\n")
    assert cfg.make_sandbox_config().credentials_use_desktop_keyring is False


def test_invalid_prefix_credentials_fail_closed(
    credential_config_layers: tuple[Path, Path],
) -> None:
    """Malformed prefix credentials cannot fall back to an enabled passphrase source."""
    from terok.lib.integrations.sandbox import CredentialsConfigError

    prefix, _ = credential_config_layers
    prefix.write_text("credentials:\n  use_desktop_keyring: [\n")
    with pytest.raises(CredentialsConfigError, match="credentials"):
        cfg.make_sandbox_config()


def test_make_sandbox_config_shield_disabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Factory bridges shield.disable_firewall_no_protection to SandboxConfig.shield_disabled."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "shield:\n  disable_firewall_no_protection: true\n")),
    )
    assert cfg.make_sandbox_config().shield_disabled is True


def test_make_sandbox_config_shield_disabled_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Factory defaults shield_disabled to False."""
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.make_sandbox_config().shield_disabled is False


def test_make_sandbox_config_shield_audit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Factory bridges shield.audit to SandboxConfig.shield_audit."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "shield:\n  audit: false\n")),
    )
    assert cfg.make_sandbox_config().shield_audit is False


def test_make_sandbox_config_shield_audit_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Factory defaults shield_audit to True."""
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.make_sandbox_config().shield_audit is True


# ---------- Experimental flag from config ----------


def test_is_experimental_reads_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``is_experimental()`` falls back to the config file when the CLI flag is off."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "experimental: true\n")),
    )
    assert cfg.is_experimental() is True


def test_is_experimental_cli_flag_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """CLI flag (``set_experimental``) overrides the config file."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "experimental: false\n")),
    )
    cfg.set_experimental(True)
    assert cfg.is_experimental() is True


# ---------- Claude agent config getters ----------


def test_vault_transport_for_socket_mode() -> None:
    """``socket`` mode → vault transport ``"socket"`` (container reads the mounted socket)."""
    assert cfg.vault_transport_for("socket") == "socket"


def test_vault_transport_for_tcp_mode() -> None:
    """``tcp`` mode → vault transport ``"direct"`` (container connects via TCP)."""
    assert cfg.vault_transport_for("tcp") == "direct"


def test_claude_allow_oauth_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_claude_allow_oauth()`` defaults to False."""
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.get_claude_allow_oauth() is False


def test_claude_allow_oauth_enabled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_claude_allow_oauth()`` reads ``agent.claude.allow_oauth``."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "agent:\n  claude:\n    allow_oauth: true\n")),
    )
    assert cfg.get_claude_allow_oauth() is True


def test_claude_allow_oauth_rejects_truthy_string(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``get_claude_allow_oauth()`` returns False for non-bool values like ``"yes"``."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, 'agent:\n  claude:\n    allow_oauth: "yes"\n')),
    )
    assert cfg.get_claude_allow_oauth() is False


def test_claude_expose_oauth_token_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_claude_expose_oauth_token()`` defaults to False."""
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.get_claude_expose_oauth_token() is False


def test_claude_expose_oauth_token_enabled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_claude_expose_oauth_token()`` reads config."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "agent:\n  claude:\n    expose_oauth_token: true\n")),
    )
    assert cfg.get_claude_expose_oauth_token() is True


def test_claude_agent_config_non_dict_returns_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``_claude_agent_config()`` returns ``{}`` when ``agent.claude`` is not a dict."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "agent:\n  claude: just-a-string\n")),
    )
    assert cfg.get_claude_allow_oauth() is False
    assert cfg.get_claude_expose_oauth_token() is False


def test_is_claude_oauth_proxied_when_allowed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``is_claude_oauth_proxied()`` returns True when experimental + allow_oauth."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(
            write_config(tmp_path, "experimental: true\nagent:\n  claude:\n    allow_oauth: true\n")
        ),
    )
    assert cfg.is_claude_oauth_proxied() is True


def test_is_claude_oauth_not_proxied_when_exposed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``is_claude_oauth_proxied()`` returns False when token is exposed."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(
            write_config(
                tmp_path,
                "experimental: true\nagent:\n  claude:\n    allow_oauth: true\n    expose_oauth_token: true\n",
            )
        ),
    )
    assert cfg.is_claude_oauth_proxied() is False


def test_is_claude_oauth_exposed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``is_claude_oauth_exposed()`` returns True when experimental + expose_oauth_token."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(
            write_config(
                tmp_path,
                "experimental: true\nagent:\n  claude:\n    expose_oauth_token: true\n",
            )
        ),
    )
    assert cfg.is_claude_oauth_exposed() is True


def test_is_claude_oauth_not_exposed_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``is_claude_oauth_exposed()`` returns False when experimental is off."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "agent:\n  claude:\n    expose_oauth_token: true\n")),
    )
    assert cfg.is_claude_oauth_exposed() is False


# ---------- Codex OAuth helpers (mirror Claude) ----------


def test_codex_allow_oauth_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_codex_allow_oauth()`` defaults to False."""
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, "")))
    assert cfg.get_codex_allow_oauth() is False


def test_codex_expose_oauth_token_enabled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``get_codex_expose_oauth_token()`` reads ``agent.codex.expose_oauth_token``."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "agent:\n  codex:\n    expose_oauth_token: true\n")),
    )
    assert cfg.get_codex_expose_oauth_token() is True


def test_codex_agent_config_non_dict_returns_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``_codex_agent_config()`` returns ``{}`` when ``agent.codex`` is not a dict."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "agent:\n  codex: just-a-string\n")),
    )
    assert cfg.get_codex_allow_oauth() is False
    assert cfg.get_codex_expose_oauth_token() is False


def test_is_codex_oauth_exposed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """``is_codex_oauth_exposed()`` requires experimental + expose_oauth_token."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(
            write_config(
                tmp_path,
                "experimental: true\nagent:\n  codex:\n    expose_oauth_token: true\n",
            )
        ),
    )
    assert cfg.is_codex_oauth_exposed() is True


def test_is_codex_oauth_not_exposed_without_experimental(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``is_codex_oauth_exposed()`` returns False without the experimental gate."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "agent:\n  codex:\n    expose_oauth_token: true\n")),
    )
    assert cfg.is_codex_oauth_exposed() is False


@pytest.mark.parametrize("experimental", [True, False])
def test_antigravity_login_needs_the_experimental_exposed_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, experimental: bool
) -> None:
    """The Google login is offered and exposed with both flags, else neither."""
    text = "agent:\n  antigravity:\n    expose_oauth_token: true\n"
    if experimental:
        text = f"experimental: true\n{text}"
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, text)))
    assert cfg.is_antigravity_login_exposed() is experimental
    assert cfg.is_login_enabled_for("antigravity") is experimental
    assert ("antigravity" in cfg.exposed_credential_providers()) is experimental


@pytest.mark.parametrize(
    "agent", ["antigravity: just-a-string", "antigravity:\n    allow_oauth: true"]
)
def test_antigravity_login_has_no_vault_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, agent: str
) -> None:
    """``allow_oauth`` does not enable a login that must not enter the vault."""
    text = f"experimental: true\nagent:\n  {agent}\n"
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, text)))
    assert cfg.is_login_enabled_for("antigravity") is False


def test_is_codex_oauth_proxied_when_allowed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``is_codex_oauth_proxied()`` returns True when experimental + allow_oauth."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(
            write_config(tmp_path, "experimental: true\nagent:\n  codex:\n    allow_oauth: true\n")
        ),
    )
    assert cfg.is_codex_oauth_proxied() is True


def test_is_codex_oauth_proxied_can_be_lifted_from_experimental(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One SSOT switch controls whether secure Codex vaulting needs experimental."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(write_config(tmp_path, "agent:\n  codex:\n    allow_oauth: true\n")),
    )
    monkeypatch.setattr(cfg, "CODEX_VAULTED_OAUTH_REQUIRES_EXPERIMENTAL", False)

    assert cfg.is_codex_oauth_proxied() is True


def test_is_codex_oauth_not_proxied_when_exposed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``is_codex_oauth_proxied()`` returns False when token is exposed (exposed wins)."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(
            write_config(
                tmp_path,
                "experimental: true\nagent:\n  codex:\n    allow_oauth: true\n"
                "    expose_oauth_token: true\n",
            )
        ),
    )
    assert cfg.is_codex_oauth_proxied() is False
    assert cfg.is_codex_oauth_exposed() is True


# ---------- Cross-provider OAuth gate ----------


@pytest.mark.parametrize(
    ("yaml_body", "provider", "expected"),
    [
        ("", "claude", False),
        ("agent:\n  claude:\n    allow_oauth: true\n", "claude", False),
        ("experimental: true\nagent:\n  claude:\n    allow_oauth: true\n", "claude", True),
        ("experimental: true\nagent:\n  claude:\n    expose_oauth_token: true\n", "claude", True),
        ("experimental: true\nagent:\n  codex:\n    allow_oauth: true\n", "codex", True),
        ("", "gh", True),
    ],
    ids=[
        "claude-default-off",
        "claude-no-experimental",
        "claude-proxied",
        "claude-exposed",
        "codex-proxied",
        "unknown-provider-open",
    ],
)
def test_is_login_enabled_for(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    yaml_body: str,
    provider: str,
    expected: bool,
) -> None:
    """Cross-provider OAuth gate honours the per-provider experimental config."""
    monkeypatch.setenv("TEROK_CONFIG_FILE", str(write_config(tmp_path, yaml_body)))
    assert cfg.is_login_enabled_for(provider) is expected


def test_codex_expose_flag_blocks_vaulting_even_when_not_experimental(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The insecure expose flag wins even if secure vaulting no longer needs experimental."""
    monkeypatch.setenv(
        "TEROK_CONFIG_FILE",
        str(
            write_config(
                tmp_path,
                "agent:\n  codex:\n    allow_oauth: true\n    expose_oauth_token: true\n",
            )
        ),
    )
    monkeypatch.setattr(cfg, "CODEX_VAULTED_OAUTH_REQUIRES_EXPERIMENTAL", False)

    assert cfg.is_codex_oauth_proxied() is False
    assert cfg.is_codex_oauth_exposed() is False


# ---------- Layered config merging ----------


class TestLayeredConfig:
    """Tests for system + user config deep-merge via ConfigStack."""

    def _write_layers(self, tmp_path: Path, system: str, user: str) -> tuple[Path, Path]:
        """Write system and user config files and return their paths."""
        sys_dir = tmp_path / "etc" / "terok"
        sys_dir.mkdir(parents=True)
        sys_cfg = sys_dir / "config.yml"
        sys_cfg.write_text(system, encoding="utf-8")

        usr_dir = tmp_path / "user" / "terok"
        usr_dir.mkdir(parents=True)
        usr_cfg = usr_dir / "config.yml"
        usr_cfg.write_text(user, encoding="utf-8")
        return sys_cfg, usr_cfg

    def test_user_overrides_system_at_leaf(self, tmp_path: Path) -> None:
        """User config overrides system defaults at the leaf level."""
        sys_cfg, usr_cfg = self._write_layers(
            tmp_path,
            system="gate_server:\n  port: 9418\ntui:\n  default_tmux: true\n",
            user="gate_server:\n  port: 1234\n",
        )
        from unittest.mock import patch

        with patch.object(
            cfg,
            "config_file_paths",
            return_value=[
                ("system", sys_cfg),
                ("user", usr_cfg),
            ],
        ):
            result = cfg._load_validated()
            assert result.tui.default_tmux is True  # inherited from system
            assert result.gate_server.port == 1234  # overridden by user

    def test_system_only_when_no_user_file(self, tmp_path: Path) -> None:
        """System config is used when user config file does not exist."""
        sys_dir = tmp_path / "etc" / "terok"
        sys_dir.mkdir(parents=True)
        sys_cfg = sys_dir / "config.yml"
        sys_cfg.write_text("gate_server:\n  port: 9999\n", encoding="utf-8")
        missing_usr = tmp_path / "missing.yml"
        from unittest.mock import patch

        with patch.object(
            cfg,
            "config_file_paths",
            return_value=[
                ("system", sys_cfg),
                ("user", missing_usr),
            ],
        ):
            assert cfg._load_validated().gate_server.port == 9999

    def test_user_can_delete_via_null(self, tmp_path: Path) -> None:
        """User can remove a system key by setting it to null."""
        sys_cfg, usr_cfg = self._write_layers(
            tmp_path,
            system="git:\n  human_name: Admin\n  human_email: admin@co\n",
            user="git:\n  human_name: null\n",
        )
        from unittest.mock import patch

        with patch.object(
            cfg,
            "config_file_paths",
            return_value=[
                ("system", sys_cfg),
                ("user", usr_cfg),
            ],
        ):
            result = cfg._load_validated()
            assert result.git.human_name is None  # deleted by user
            assert result.git.human_email == "admin@co"  # inherited

    def test_malformed_layer_skipped(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A malformed layer is skipped with a warning; other layers apply."""
        sys_dir = tmp_path / "etc" / "terok"
        sys_dir.mkdir(parents=True)
        bad_sys = sys_dir / "config.yml"
        bad_sys.write_text("not: {valid: yaml: {{{\n", encoding="utf-8")

        usr_dir = tmp_path / "user" / "terok"
        usr_dir.mkdir(parents=True)
        good_usr = usr_dir / "config.yml"
        good_usr.write_text("gate_server:\n  port: 5555\n", encoding="utf-8")

        from unittest.mock import patch as mock_patch

        with mock_patch.object(
            cfg,
            "config_file_paths",
            return_value=[
                ("system", bad_sys),
                ("user", good_usr),
            ],
        ):
            result = cfg._load_validated()
            assert result.gate_server.port == 5555
            captured = capsys.readouterr()
            assert "Malformed YAML" in captured.err

    def test_load_global_config_merges(self, tmp_path: Path) -> None:
        """``load_global_config()`` also merges layers."""
        sys_cfg, usr_cfg = self._write_layers(
            tmp_path,
            system="tui:\n  default_tmux: true\n",
            user="gate_server:\n  port: 2222\n",
        )
        from unittest.mock import patch

        with patch.object(
            cfg,
            "config_file_paths",
            return_value=[
                ("system", sys_cfg),
                ("user", usr_cfg),
            ],
        ):
            merged = cfg.load_global_config()
            assert merged["tui"]["default_tmux"] is True
            assert merged["gate_server"]["port"] == 2222

    def test_non_dict_yaml_skipped_with_warning(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A config file that parses to a non-dict is skipped with a warning."""
        bad = tmp_path / "list.yml"
        bad.write_text("- item1\n- item2\n", encoding="utf-8")
        good = tmp_path / "good.yml"
        good.write_text("gate_server:\n  port: 4444\n", encoding="utf-8")
        from unittest.mock import patch

        with patch.object(
            cfg,
            "config_file_paths",
            return_value=[("bad", bad), ("good", good)],
        ):
            result = cfg._load_validated()
            assert result.gate_server.port == 4444
            captured = capsys.readouterr()
            assert "expected mapping" in captured.err

    def test_load_global_config_cache_hit(self, tmp_path: Path) -> None:
        """Second call to ``load_global_config()`` returns the cached result."""
        sys_cfg, usr_cfg = self._write_layers(
            tmp_path,
            system="tui:\n  default_tmux: true\n",
            user="gate_server:\n  port: 3333\n",
        )
        from unittest.mock import patch

        with patch.object(
            cfg,
            "config_file_paths",
            return_value=[("system", sys_cfg), ("user", usr_cfg)],
        ):
            first = cfg.load_global_config()
            second = cfg.load_global_config()
            assert first is second
            assert first["gate_server"]["port"] == 3333

    def test_config_layers_env_override_bypasses_layering(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """``TEROK_CONFIG_FILE`` returns a single-element layer list."""
        override = tmp_path / "override.yml"
        monkeypatch.setenv("TEROK_CONFIG_FILE", str(override))
        layers = cfg.config_file_paths()
        assert len(layers) == 1
        assert layers[0][0] == "override"

    def test_config_layers_default_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Without env override, layers go system → prefix → user."""
        monkeypatch.delenv("TEROK_CONFIG_FILE", raising=False)
        layers = cfg.config_file_paths()
        labels = [label for label, _ in layers]
        assert labels[0] == "system"
        assert labels[-1] == "user"


class TestRootConfigFile:
    """Root keeps its user config in ``/etc/terok``, where the sibling packages write it."""

    @pytest.fixture(autouse=True)
    def _as_root(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("TEROK_CONFIG_FILE", raising=False)
        monkeypatch.setattr("terok_util.paths._is_root", lambda: True)

    def test_user_file_stays_the_top_layer_once(self) -> None:
        """An editor replaces the top layer, so root's file has to be the top one."""
        layers = cfg.config_file_paths()
        assert layers[-1] == ("user", cfg.global_config_path())
        assert [path for _, path in layers].count(cfg.global_config_path()) == 1


# ---------- TUI theme persistence (tui.theme) ----------


class TestTuiThemePersistence:
    """``save_tui_theme`` / ``get_tui_theme`` — the persisted TUI theme choice."""

    def test_creates_missing_file_and_round_trips(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Saving into a nonexistent config file creates it, and reads see the value."""
        path = tmp_path / "confdir" / "config.yml"
        monkeypatch.setenv("TEROK_CONFIG_FILE", str(path))
        assert cfg.get_tui_theme() is None
        cfg.save_tui_theme("ansi-dark")
        assert path.is_file()
        # The write invalidated the config caches — no manual reset needed.
        assert cfg.get_tui_theme() == "ansi-dark"

    def test_surgical_update_preserves_keys_and_comments(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Only ``tui.theme`` changes; sibling keys and comments survive the rewrite."""
        path = write_config(
            tmp_path,
            "# hand-written note\ngate_server:\n  port: 7000\ntui:\n  default_tmux: true\n",
        )
        monkeypatch.setenv("TEROK_CONFIG_FILE", str(path))
        cfg.save_tui_theme("textual-light")
        text = path.read_text(encoding="utf-8")
        assert "# hand-written note" in text
        assert cfg.get_tui_theme() == "textual-light"
        assert cfg.get_tui_default_tmux() is True
        assert cfg._load_validated().gate_server.port == 7000

    def test_overwrites_previous_choice(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A second save replaces the stored theme."""
        path = tmp_path / "config.yml"
        monkeypatch.setenv("TEROK_CONFIG_FILE", str(path))
        cfg.save_tui_theme("textual-light")
        cfg.save_tui_theme("ansi-dark")
        assert cfg.get_tui_theme() == "ansi-dark"
        assert path.read_text(encoding="utf-8").count("theme:") == 1

    def test_non_mapping_file_left_untouched(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A file whose top level isn't a mapping is refused, not clobbered."""
        from terok.lib.util.yaml import YAMLError

        path = write_config(tmp_path, "- not\n- a mapping\n")
        monkeypatch.setenv("TEROK_CONFIG_FILE", str(path))
        original = path.read_text(encoding="utf-8")
        with pytest.raises(YAMLError):
            cfg.save_tui_theme("ansi-dark")
        assert path.read_text(encoding="utf-8") == original

    def test_new_config_file_is_private(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A config file terok creates gets 0600, in a directory created 0700."""
        path = tmp_path / "terok" / "config.yml"
        monkeypatch.setenv("TEROK_CONFIG_FILE", str(path))
        cfg.save_tui_theme("ansi-dark")
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700

    def test_symlinked_config_file_stays_a_link_with_its_mode(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """A dotfiles-managed config.yml is edited through its link; its mode stays."""
        target = write_config(tmp_path, "tui:\n  default_tmux: true\n")
        target.chmod(0o644)
        link = tmp_path / "linked-config.yml"
        link.symlink_to(target)
        monkeypatch.setenv("TEROK_CONFIG_FILE", str(link))
        cfg.save_tui_theme("ansi-dark")
        assert link.is_symlink()
        assert "theme: ansi-dark" in target.read_text(encoding="utf-8")
        assert target.stat().st_mode & 0o777 == 0o644

    def test_scalar_tui_section_is_replaced(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """An invalid scalar ``tui:`` value (schema-rejected anyway) becomes a mapping."""
        path = write_config(tmp_path, "tui: nonsense\n")
        monkeypatch.setenv("TEROK_CONFIG_FILE", str(path))
        cfg.save_tui_theme("ansi-dark")
        assert cfg.get_tui_theme() == "ansi-dark"


# ── validate_global_config ────────────────────────────────────────────

_EXAMPLE_CONFIG = Path(__file__).parents[3] / "examples" / "terok-config.yml"
"""The global config that the usage guide tells an operator to start from."""


def _config_layers_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, system_text: str | None = None
) -> Path:
    """Point the config layers at a system file and a user file under *tmp_path*.

    Returns the user file's path; it is not created.
    """
    system, user = tmp_path / "system.yml", tmp_path / "user.yml"
    if system_text is not None:
        system.write_text(system_text, encoding="utf-8")
    monkeypatch.setattr(cfg, "config_file_paths", lambda: [("system", system), ("user", user)])
    return user


def test_validate_global_config_accepts_a_partial_file_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    user = _config_layers_in(monkeypatch, tmp_path)
    assert cfg.validate_global_config("tui:\n  default_tmux: true\n") is None
    assert cfg.validate_global_config("") is None
    assert not user.exists()


def test_validate_global_config_accepts_the_example_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``docs/usage.md`` says to copy the example, so the example must load as it is."""
    _config_layers_in(monkeypatch, tmp_path)
    assert cfg.validate_global_config(_EXAMPLE_CONFIG.read_text(encoding="utf-8")) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("tui:\n  bogus: 1\n", "tui.bogus: Extra inputs", id="schema"),
        pytest.param("image:\n  user_snippet_inline: RUN true\n", "set per project", id="snippet"),
        pytest.param("tui: [\n", "Malformed YAML", id="yaml-syntax"),
        pytest.param("- a\n", "top level must be a mapping", id="not-a-mapping"),
    ],
)
def test_validate_global_config_reports_why_a_text_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str, expected: str
) -> None:
    _config_layers_in(monkeypatch, tmp_path)
    verdict = cfg.validate_global_config(text)
    assert verdict is not None
    assert expected in verdict


def test_validate_global_config_validates_the_merged_layers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A problem in a lower layer stays a problem — startup would fall back to defaults."""
    _config_layers_in(monkeypatch, tmp_path, system_text="tui:\n  bogus: 1\n")
    verdict = cfg.validate_global_config("tui:\n  default_tmux: true\n")
    assert verdict is not None
    assert "tui.bogus" in verdict
    assert str(tmp_path / "system.yml") in verdict


def test_validate_global_config_resolves_inherit_markers_like_startup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``_inherit`` is merge syntax, not a schema key — it must not read as an unknown key."""
    _config_layers_in(monkeypatch, tmp_path, system_text="tui:\n  default_tmux: true\n")
    assert cfg.validate_global_config("tui:\n  _inherit: true\n  theme: x\n") is None


@pytest.mark.parametrize("surface", ["startup", "editor"])
@pytest.mark.parametrize(
    ("text", "location"),
    [
        pytest.param(
            'credentials:\n  passphrase: "PRIVATE_CONFIG_SENTINEL\n',
            "Malformed YAML",
            id="malformed-yaml",
        ),
        pytest.param(
            "credentials:\n  PRIVATE_CONFIG_SENTINEL: PRIVATE_CONFIG_SENTINEL\n",
            "credentials",
            id="unknown-credential-key",
        ),
        pytest.param(
            "credentials:\n  use_desktop_keyring: PRIVATE_CONFIG_SENTINEL\n",
            "credentials.use_desktop_keyring",
            id="invalid-credential-value",
        ),
        pytest.param(
            "credentials:\n  passphrase: PRIVATE_CONFIG_SENTINEL\n",
            "credentials.passphrase",
            id="removed-plaintext-tier",
        ),
    ],
)
def test_global_config_diagnostics_keep_credential_values_private(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    surface: str,
    text: str,
    location: str,
) -> None:
    """Startup warnings, their logs and editor refusals never reproduce credential input."""
    from terok_util import BestEffortLogger

    from terok.lib.util import logging_utils

    user = _config_layers_in(monkeypatch, tmp_path)
    log_file = tmp_path / "config-diagnostics.log"
    monkeypatch.setattr(logging_utils, "_logger", BestEffortLogger(lambda: log_file))
    if surface == "startup":
        user.write_text(text, encoding="utf-8")
        assert cfg._load_validated().credentials.use_desktop_keyring is True
        refusal = ""
    else:
        refusal = cfg.validate_global_config(text)
        assert refusal is not None
        assert not user.exists()

    captured = capsys.readouterr()
    diagnostics = refusal + captured.out + captured.err
    if log_file.exists():
        diagnostics += log_file.read_text(encoding="utf-8")
    assert "PRIVATE_CONFIG_SENTINEL" not in diagnostics
    assert str(user) in diagnostics
    assert location in diagnostics


def test_global_config_read_error_keeps_exception_details_private(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file-read failure identifies the file and error class, not its arbitrary details."""
    user = _config_layers_in(monkeypatch, tmp_path)
    user.touch()

    def unreadable(_path: Path, **_kwargs: object) -> str:
        raise OSError("PRIVATE_CONFIG_SENTINEL")

    monkeypatch.setattr(Path, "read_text", unreadable)
    assert cfg._build_config_stack().resolve() == {}
    captured = capsys.readouterr()
    assert "PRIVATE_CONFIG_SENTINEL" not in captured.err
    assert str(user) in captured.err
    assert "OSError" in captured.err


def test_global_config_editor_keeps_unexpected_parser_errors_private(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Even an unexpected parser failure cannot echo secret-bearing exception text."""
    user = _config_layers_in(monkeypatch, tmp_path)

    def broken_parser(_text: str) -> object:
        raise RuntimeError("PRIVATE_CONFIG_SENTINEL")

    monkeypatch.setattr(cfg, "_yaml_load", broken_parser)
    refusal = cfg.validate_global_config("credentials: {}\n")
    assert refusal is not None
    assert "PRIVATE_CONFIG_SENTINEL" not in refusal
    assert str(user) in refusal
    assert "RuntimeError" in refusal


@pytest.mark.parametrize("override", [True, False], ids=["TEROK_CONFIG_FILE", "xdg"])
def test_top_config_layer_is_the_user_config_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, override: bool
) -> None:
    """The edited text replaces the top layer, which must be the file the editor writes."""
    if override:
        monkeypatch.setenv("TEROK_CONFIG_FILE", str(tmp_path / "override.yml"))
    else:
        monkeypatch.delenv("TEROK_CONFIG_FILE", raising=False)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert cfg.config_file_paths()[-1][1] == cfg.global_config_path()
