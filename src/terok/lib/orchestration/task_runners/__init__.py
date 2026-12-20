# SPDX-FileCopyrightText: 2025 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Task container runners: CLI, headless, toad, and restart.

This package is the single import surface for task-runner operations.
The implementation is split per mode and per concern:

* [`container`][terok.lib.orchestration.task_runners.container] —
  podman launch + lifecycle primitives (``_run_container``,
  ``_podman_start``, …) shared by every runner.
* [`shield`][terok.lib.orchestration.task_runners.shield] — the
  per-task egress-firewall policy applied after a container starts.
* [`config`][terok.lib.orchestration.task_runners.config] —
  agent-config assembly and unrestricted-mode resolution.
* [`cli`][terok.lib.orchestration.task_runners.cli] — interactive
  CLI-mode runner.
* [`toad`][terok.lib.orchestration.task_runners.toad] — the Caddy-gated
  web-TUI runner.
* [`headless`][terok.lib.orchestration.task_runners.headless] —
  unattended run + follow-up runners and their request value objects.
* [`restart`][terok.lib.orchestration.task_runners.restart] — stop +
  start an existing task container.

Task metadata, lifecycle, and queries live in the companion ``tasks``
package.
"""

from .cli import task_run_cli  # noqa: F401 - re-exported public API
from .headless import (  # noqa: F401 - re-exported public API
    DetachedSummary,
    HeadlessRunRequest,
    task_followup_headless,
    task_run_headless,
)
from .restart import (  # noqa: F401 - re-exported public API
    RecreationRequired,
    ensure_task_running,
    task_restart,
)
from .shield import (  # noqa: F401 - re-exported public API
    resolve_container_uuid,
    shield_reload_summary,
    task_shield_manager,
    task_shield_reload,
    task_shield_rules,
)
from .toad import task_run_toad  # noqa: F401 - re-exported public API

__all__ = [
    "DetachedSummary",
    "HeadlessRunRequest",
    "RecreationRequired",
    "resolve_container_uuid",
    "shield_reload_summary",
    "task_followup_headless",
    "ensure_task_running",
    "task_restart",
    "task_run_cli",
    "task_run_headless",
    "task_run_toad",
    "task_shield_manager",
    "task_shield_reload",
    "task_shield_rules",
]
