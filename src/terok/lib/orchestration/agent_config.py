# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Agent config resolution: layered merging across global, project, and CLI scopes.

Builds a `ConfigStack` from up to three
layers and returns a single merged agent-config dict that can be fed directly
into [`prepare_agent_config_dir`][terok_executor.prepare_agent_config_dir].
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from terok_util import ConfigStack, untrusted_file_lock, write_untrusted_text
from terok_util.config_stack import ConfigScope

from terok.lib.core.config import get_global_agent_config, sandbox_live_mounts_dir
from terok.lib.core.instructions import with_global_instructions
from terok.lib.integrations.executor import AgentRoster, resolve_instructions

if TYPE_CHECKING:
    from terok.lib.core.projects import ProjectConfig


def opencode_import_target(project_name: str | None) -> tuple[Path, str | None]:
    """Resolve the current OpenCode store once, including any shared-write question."""
    from ..core.projects import load_project
    from .environment import project_mounts_dir

    project = load_project(project_name) if project_name is not None else None
    root = project_mounts_dir(project) if project else sandbox_live_mounts_dir()
    directory = AgentRoster.shared().mount_host_dir("_opencode-config")
    dest = root / directory / "opencode.json"
    question = None
    if project and project.credentials_scope == "shared":
        question = (
            f"{project.name} uses the host-wide OpenCode config at {dest}. "
            "Replace it for all projects sharing these folders?"
        )
    return dest, question


def import_opencode_config(source: Path, *, destination: Path | None = None) -> Path:
    """Import a JSON object into the confirmed OpenCode config or the host-wide default."""
    if not source.is_file():
        raise ValueError(f"File not found: {source}")
    try:
        content = source.read_text(encoding="utf-8")
        data = json.loads(content)
    except (ValueError, OSError) as exc:
        raise ValueError(f"Cannot read config: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("Invalid OpenCode config: expected a JSON object")

    dest = destination or opencode_import_target(None)[0]
    # Executor holds this lock while adding instructions at task startup.
    with untrusted_file_lock(dest.with_name(dest.name + ".lock")):
        write_untrusted_text(dest, content)
    return dest


def build_agent_config_stack(
    project_name: str,
    *,
    agent_config: dict[str, Any] | None = None,
    project_root: Path | None = None,
    cli_overrides: dict[str, Any] | None = None,
) -> ConfigStack:
    """Build config stack: global → project → CLI overrides.

    Args:
        project_name: Project identifier (reserved for provenance display).
        agent_config: Project-level agent config dict (from ``project.agent_config``).
        project_root: Project root path (for provenance display).
        cli_overrides: CLI-level overrides (highest priority).

    Returns the `ConfigStack` so callers can either ``.resolve()`` it
    for the merged dict or inspect ``.scopes`` for provenance display.
    """
    stack = ConfigStack()

    # 1. Global agent config, with the global instructions.md
    global_cfg = with_global_instructions(get_global_agent_config())
    if global_cfg:
        stack.push(ConfigScope("global", None, global_cfg))

    # 2. Project agent config (passed in by caller)
    if agent_config:
        source = (project_root / "project.yml") if project_root else None
        stack.push(ConfigScope("project", source, agent_config))

    # 3. CLI overrides
    if cli_overrides:
        stack.push(ConfigScope("cli", None, cli_overrides))

    return stack


def resolve_agent_config(
    project_name: str,
    *,
    agent_config: dict[str, Any] | None = None,
    project_root: Path | None = None,
    cli_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build config stack and return the merged agent config dict.

    Convenience wrapper around [`build_agent_config_stack`][terok.lib.orchestration.agent_config.build_agent_config_stack] for callers
    that only need the final resolved dict (e.g. task runners).
    """
    return build_agent_config_stack(
        project_name,
        agent_config=agent_config,
        project_root=project_root,
        cli_overrides=cli_overrides,
    ).resolve()


def resolve_project_instructions(
    project: ProjectConfig, agent_name: str, effective: dict[str, Any]
) -> str:
    """Render the same project-aware defaults for launches and previews."""
    return resolve_instructions(
        effective,
        agent_name,
        project_root=project.root,
        family=project.known_family,
        has_shared_dir=project.task_shared_dir is not None,
    )
