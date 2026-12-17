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
    AgentRoster,
    prepare_agent_config_dir,
    require_image_input_protocol,
    resolve_instructions,
)

from ...core.images import project_cli_image
from ..agent_config import resolve_agent_config
from ..environment import project_mounts_dir

if TYPE_CHECKING:
    from pathlib import Path

    from terok.lib.integrations.sandbox import ContainerRuntime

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


def _apply_unrestricted_env(env: dict[str, str]) -> None:
    """Set ``TEROK_UNRESTRICTED`` and all agent auto-approve env vars.

    Each agent reads its own env var (``VIBE_AUTO_APPROVE``,
    ``OPENCODE_CONFIG_CONTENT``, ``COPILOT_ALLOW_ALL``) regardless of how
    it is launched (CLI wrapper or ACP).  Setting them at the container
    level provides a single, unified permission mechanism.
    """
    env["TEROK_UNRESTRICTED"] = "1"
    env.update(AgentRoster.shared().collect_all_auto_approve_env())


def _task_image(runtime: ContainerRuntime, project_name: str) -> tuple[str, AgentRoster]:
    """Choose storage and launch by the same immutable image, even across a rebuild."""
    try:
        image = require_image_input_protocol(runtime.image(project_cli_image(project_name)))
        return image.id, AgentRoster.load().for_image(image.labels)
    except (RuntimeError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc


def _prepare_agent_config(
    project: ProjectConfig,
    project_name: str,
    task_id: str,
    *,
    roster: AgentRoster,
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
            roster=roster,
        )
    )


__all__ = [
    "_apply_unrestricted_env",
    "_prepare_agent_config",
    "_str_to_bool",
    "_task_image",
]
