# SPDX-FileCopyrightText: 2025 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Agent-config assembly shared by the task runners.

``_prepare_agent_config`` runs the resolve → instructions → prepare-dir
sequence; ``_str_to_bool`` / ``_apply_unrestricted_env`` are the small
helpers each runner uses to resolve unrestricted mode and stamp the
auto-approve env onto the container.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from terok.lib.integrations.executor import (
    AgentConfigSpec,
    prepare_agent_config_dir,
    resolve_agent_value,
    resolve_instructions,
)

from ..agent_config import resolve_agent_config
from ..environment import project_mounts_dir

if TYPE_CHECKING:
    from pathlib import Path

    from ...core.project_model import ProjectConfig

_FALSE_STRINGS = frozenset({"false", "0", "no", "off"})


def _str_to_bool(value: object) -> bool:
    """Strictly coerce a config value to bool, treating string ``"false"`` as ``False``.

    String values are stripped and lowercased before the check, so a
    blank/whitespace-only value reads as ``False`` rather than silently
    flipping unrestricted mode on.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        return normalized != "" and normalized not in _FALSE_STRINGS
    return bool(value)


def _launch_unrestricted(project: ProjectConfig, meta: dict, override: bool | None) -> bool:
    """An explicit choice wins; a retry keeps the prior choice ahead of project defaults."""
    if override is not None:
        return override
    if "unrestricted" in meta:
        return meta["unrestricted"] is True
    effective = resolve_agent_config(
        project.name, agent_config=project.agent_config, project_root=project.root
    )
    value = resolve_agent_value("unrestricted", effective, project.default_agent or "claude")
    return value is None or _str_to_bool(value)


def _apply_unrestricted_env(env: dict[str, str]) -> None:
    """Set ``TEROK_UNRESTRICTED`` and all agent auto-approve env vars.

    Each agent reads its own env var (``VIBE_AUTO_APPROVE``,
    ``OPENCODE_PERMISSION``, ``COPILOT_ALLOW_ALL``) regardless of how
    it is launched (CLI wrapper or ACP).  Setting them at the container
    level provides a single, unified permission mechanism.
    """
    from terok.lib.integrations.executor import AgentRoster

    env["TEROK_UNRESTRICTED"] = "1"
    env.update(AgentRoster.shared().collect_all_auto_approve_env())


def _prepare_agent_config(
    project: ProjectConfig,
    project_name: str,
    task_id: str,
    *,
    agent_name: str | None = None,
) -> Path:
    """Resolve agent config, instructions, and prepare the agent-config dir.

    Shared by task runners to avoid duplicating the resolve → instructions →
    prepare sequence.  *agent_name* overrides the auto-detected agent
    (e.g. explicit agent selection).
    """
    effective = resolve_agent_config(
        project_name,
        agent_config=project.agent_config,
        project_root=project.root,
    )
    from terok.lib.integrations.executor import get_agent as _get_agent

    resolved = _get_agent(agent_name, default_agent=project.default_agent)
    instr_text = resolve_instructions(
        effective, resolved.name, project_root=project.root, family=project.known_family
    )
    return prepare_agent_config_dir(
        AgentConfigSpec(
            tasks_root=project.tasks_root,
            task_id=task_id,
            agent=resolved.name,
            instructions=instr_text,
            default_agent=project.default_agent,
            mounts_base=project_mounts_dir(project),
        )
    )


__all__ = [
    "_apply_unrestricted_env",
    "_launch_unrestricted",
    "_prepare_agent_config",
    "_str_to_bool",
]
