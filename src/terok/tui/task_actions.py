# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""TaskActionsMixin — task lifecycle operations for TerokTUI.

Handles task creation, deletion, renaming, running (CLI/toad/unattended),
login, restart, follow-up, and log viewing.
"""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from terok.lib.api.agents import write_initial_prompt
from terok.lib.api.setup import validate_host_setup
from terok.lib.api.shield import task_shield_manager

from ..lib.api import (
    HeadlessRunRequest,
    agent_config_dir,
    container_name,
    effective_status,
    generate_task_name,
    get_config,
    get_container_state,
    get_login_command,
    load_project,
    mark_task_deleting,
    task_delete,
    task_followup_headless,
    task_new,
    task_rename,
    task_run_headless,
    wait_for_container_exit,
)
from .console_log import Remedy
from .screens import (
    AgentSelectionScreen,
    LoginProgressScreen,
    TaskCreateScreen,
    TaskLaunchScreen,
    TaskNameScreen,
    UnattendedPromptScreen,
)
from .tmux_session import rename_login_window
from .widgets import TaskList
from .worker_actions import RECREATE_REQUIRED_EXIT

if TYPE_CHECKING:
    from textual.app import App

    from terok.lib.api.clearance import MuteResult
    from terok.lib.api.shield import ShieldManager, ShieldState

    from .console_log import ConsoleLogEntry

    # At type-check time, the mixin "is-an" App so all of its methods resolve
    # naturally on `self`. At runtime it's plain `object` — the actual host
    # composes the multiple inheritance.
    _MixinBase = App
else:
    _MixinBase = object


def _save_initial_prompt(project_name: str, task_id: str, prompt: str | None) -> None:
    """Publish host-owned instructions without ever rewriting task-authored state."""
    if prompt:
        write_initial_prompt(agent_config_dir(project_name, task_id).parent, prompt)


def _login_title(project_name: str, task_id: str, task_name: str) -> str:
    """Build a unified terminal/tmux title for task login sessions."""
    return f"{project_name}:{task_id}:{task_name}"


def _shield_up(cname: str, task_dir: Path) -> str | None:
    """Bring this task's shield up; return the rotation warning UP now carries, if any.

    Resolves the container UUID first because shield's per-container
    hub socket is keyed on it — see
    [`ShieldManager.up`][terok_sandbox.ShieldManager.up].  The warning is
    the degraded-DNS-tier one, worded for UP: names the task's tier pinned
    to the addresses they resolved to, refused (or, for a vault host,
    escaping its deny) once the provider moves them.  The toast confirming
    the posture carries it, since shield's own log never reaches the TUI.
    """
    from terok.lib.api.shield import ShieldState

    from ..lib.orchestration.task_runners import resolve_container_uuid

    manager = task_shield_manager(task_dir)
    manager.up(cname, resolve_container_uuid(cname))
    return _rotation_warning(manager, ShieldState.UP)


def _shield_down(cname: str, task_dir: Path, *, disengaged: bool = False) -> str | None:
    """Drop this task's shield; return the rotation warning the new posture carries, if any.

    See [`_shield_up`][terok.tui.task_actions._shield_up] for the
    container-UUID rationale.  In DOWN only the deny side of the warning
    still matters — a vault host's rotated address is accepted — and a
    disengaged shield enforces nothing, so it carries none.
    """
    from terok.lib.api.shield import ShieldState

    from ..lib.orchestration.task_runners import resolve_container_uuid

    manager = task_shield_manager(task_dir)
    manager.down(cname, resolve_container_uuid(cname), disengaged=disengaged)
    return _rotation_warning(manager, ShieldState.DISENGAGED if disengaged else ShieldState.DOWN)


def _rotation_warning(manager: "ShieldManager", posture: "ShieldState") -> str | None:
    """The degraded-tier warning lines that matter in *posture*, one per line; ``None`` if none do.

    A file read of the task's recorded tier and policy.  It never fails the
    action it follows: the posture already changed, so a warning that cannot
    be read is left out rather than reported as the action failing.
    """
    try:
        risk = manager.rotation_risk
        lines = risk.lines(posture) if risk is not None else []
    except Exception:  # noqa: BLE001 - advisory: the posture change already landed
        return None
    return "\n".join(lines) or None


def _shield_bypass(cname: str, task_dir: Path, *, duration: str | None = None) -> str:
    """Open this task's timed allow-all window for *duration*; return the duration granted.

    No container UUID: the window is an nft element, not a posture, so nothing
    is announced to the hub.  The manager comes with terok's config, so the
    kill switch refuses the window here rather than letting it open on a
    container started before the switch was thrown.
    """
    return task_shield_manager(task_dir).bypass(cname, duration)


def _shield_bypass_off(cname: str, task_dir: Path) -> None:
    """Close this task's timed allow-all window before its timeout runs out."""
    task_shield_manager(task_dir).bypass_off(cname)


def _shield_reload(project_name: str, task_id: str) -> str:
    """Apply the project's current policy to this task; return what that did, in words."""
    from terok.lib.api.shield import shield_reload_summary, task_shield_reload

    return shield_reload_summary(task_id, task_shield_reload(project_name, task_id))


_ROTATION_NOTICE_TIMEOUT_S = 20.0
"""How long a posture notice carrying the degraded-tier warning stays up.

Several long lines of names — four times a plain notice's default — so they
can be read before the toast goes; the task pane keeps them afterwards."""

#: How a shield action reads in its success and failure notices, by the
#: action name its worker carries.
_SHIELD_ACTION_PHRASES: dict[str, str] = {
    "down": "drop the shield",
    "up": "raise the shield",
    "bypass": "open the bypass window",
    "bypass-off": "close the bypass window",
    "reload": "reload the shield policy",
}


class TaskActionsMixin(_MixinBase):
    """Task-related action handlers for the TerokTUI application.

    Provides all ``action_*`` and ``_action_*`` methods for task lifecycle
    operations.  The host class must provide the standard Textual ``App``
    interface plus the instance attributes initialised by ``TerokTUI.__init__``.
    """

    _unattended_pending_name: str | None = None

    if TYPE_CHECKING:
        # TerokTUI-specific state and helpers (not on textual.App).
        current_project_name: str | None
        current_task: Any
        _last_selected_tasks: dict[str, str]
        _deleting_tasks: set[tuple[str, str]]

        async def refresh_tasks(self) -> None: ...
        def _log_debug(self, message: str) -> None: ...
        def _refresh_project_state(self) -> None: ...
        def _run_console_action(
            self,
            ref: str,
            *args: object,
            title: str,
            refresh: str | None = ...,
            on_complete: Callable[[], None] | None = ...,
            remedies: dict[int, Remedy] | None = ...,
        ) -> None: ...
        def dispatch_console_action(
            self,
            ref: str,
            *args: object,
            title: str,
            on_complete: Callable[[ConsoleLogEntry], None] | None = ...,
            env: dict[str, str] | None = ...,
            remedies: dict[int, Remedy] | None = ...,
        ) -> ConsoleLogEntry: ...
        def _launch_terminal_session(self, *args: Any, **kwargs: Any) -> Any: ...
        def _save_selection_state(self) -> None: ...
        def _update_task_details(self) -> None: ...
        def _mark_launching(self, project_name: str, task_id: str) -> None: ...
        def _unmark_launching(self, project_name: str, task_id: str) -> None: ...

    # ---------- Helpers ----------

    def _focus_task_after_creation(self, project_name: str, task_id: str) -> None:
        """Persist selection so the newly created task is focused after refresh."""
        self._last_selected_tasks[project_name] = task_id
        self._save_selection_state()

    # ---------- Worker helpers ----------

    def _queue_task_delete(self, project_name: str, task_id: str, task_name: str) -> None:
        """Schedule a background worker to delete a task."""
        self._deleting_tasks.add((project_name, task_id))
        self.run_worker(
            lambda: self._delete_task(project_name, task_id, task_name),
            name=f"task-delete:{project_name}:{task_id}",
            group="task-delete",
            thread=True,
            exit_on_error=False,
        )

    def _delete_task(
        self, project_name: str, task_id: str, task_name: str
    ) -> tuple[str, str, str, str | None, list[str]]:
        """Delete a task and return ``(project_name, task_id, task_name, error, warnings)``."""
        try:
            result = task_delete(project_name, task_id)
            return project_name, task_id, task_name, None, result.warnings
        except SystemExit as e:
            return project_name, task_id, task_name, str(e), []
        except Exception as e:
            return project_name, task_id, task_name, str(e), []

    # ---------- Task lifecycle actions ----------

    async def _action_task_start_cli(self) -> None:
        """Create a new task and immediately run CLI agent."""
        if not self.current_project_name:
            self.notify("No project selected.")
            return

        default_name = generate_task_name(self.current_project_name)
        await self._start_cli_task_background(default_name)

    async def _start_cli_task_background(self, name: str) -> None:
        """Create a CLI task and start its container in the background.

        The container start runs as a captured ConsoleLog entry — it
        stays in the background; the launch modal's "Show log" button is
        the only thing that foregrounds it.  A launch question waits for
        **Answer prompt**, in the modal or in the log.

        The launch screen is pushed *immediately* with a placeholder
        (loading) agent dropdown; the slow ``installed_agents`` lookup
        runs in a worker and fills the dropdown when it returns.  This
        keeps the name and prompt editable while the container starts.
        """
        pid = self.current_project_name
        if not pid:
            return
        try:
            await asyncio.to_thread(validate_host_setup)
            task_id = task_new(pid, name=name)
        except (SystemExit, Exception) as e:
            self.notify(f"Failed to create task: {e}")
            return
        self._focus_task_after_creation(pid, task_id)
        cname = container_name(pid, "cli", task_id)

        self._mark_launching(pid, task_id)

        def _on_done(entry: object) -> None:
            self._unmark_launching(pid, task_id)
            if not getattr(entry, "ok", False):
                self.notify(
                    f"CLI task {name} failed to start — open Console output for the log.",
                    severity="error",
                )
            self.run_worker(self.refresh_tasks())

        console_entry = self.dispatch_console_action(
            "terok.tui.worker_actions:start_cli_container",
            pid,
            task_id,
            title=f"Starting CLI container for {name}",
            on_complete=_on_done,
        )

        # ``load_project`` is a fast file read, so it stays inline — that
        # gives the launch screen its default login agent without delaying
        # the push.  The slow ``installed_agents`` lookup (podman inspect)
        # is offloaded to a worker so the screen surfaces immediately.
        default_shell = "bash"
        project = None
        try:
            project = load_project(pid)
            default_shell = project.default_shell or "bash"
        except (SystemExit, Exception) as exc:
            self._log_debug(
                f"_start_cli_task_background: project lookup failed for {pid!r}; "
                f"falling back to bash. {exc}"
            )

        launch_screen = TaskLaunchScreen(
            container_name=cname,
            project_name=pid,
            task_id=task_id,
            task_name=name,
            default_shell=default_shell,
            installed=None,  # None = still loading; populated by the worker
            console_entry=console_entry,
        )

        if project is not None:
            self.run_worker(self._fill_installed_agents(launch_screen, project))
        else:
            launch_screen.set_installed(frozenset())

        await self.push_screen(launch_screen, self._on_launch_screen_result)
        await self.refresh_tasks()

    async def _fill_installed_agents(self, launch_screen: TaskLaunchScreen, project: Any) -> None:
        """Resolve installed agents off-thread and feed them to *launch_screen*."""
        import asyncio

        from ..lib.api import installed_agents_for_project

        try:
            installed = await asyncio.to_thread(installed_agents_for_project, project)
        except (SystemExit, Exception) as exc:
            self._log_debug(
                f"_fill_installed_agents: agents lookup failed for project "
                f"{getattr(project, 'name', '?')!r}; dropdown will show all. {exc}"
            )
            installed = frozenset()
        launch_screen.set_installed(installed)

    async def _on_launch_screen_result(
        self, result: "tuple[str, str, str, str, str | None, str | None] | None"
    ) -> None:
        """Handle the result from TaskLaunchScreen.

        The result carries the full launch context captured at creation time
        so it is immune to ``self.current_task`` changes while the modal is open.
        A ``None`` *agent* means the user dismissed the modal: the prompt is
        still persisted (so it greets them on the next ``login``) but no
        terminal is launched.
        """
        if result is None:
            await self.refresh_tasks()
            return

        pid, tid, task_name, cname, agent, prompt = result

        # The read-only input mount sees atomic publication even after launch.
        # Consumption is a separate writable acknowledgement, not a rename.
        try:
            _save_initial_prompt(pid, tid, prompt)
        except (OSError, ValueError) as exc:
            self.notify(f"Could not publish initial prompt: {exc}", severity="error")
            return

        # Dismissed without choosing an agent: the prompt is saved for the next
        # manual login, and there is no terminal session to open.
        if agent is None:
            await self.refresh_tasks()
            return

        # All agents (including bash) launch interactively inside tmux so the
        # user can re-attach later with 'login'.  The base command is always
        # podman exec -it <cname> tmux new-session -A -s main [bash -lc <cmd>].
        # Blocking spinner + threaded preflight, same rationale as
        # ``_action_login``.
        title = _login_title(pid, tid, task_name)
        progress = LoginProgressScreen(title)
        await self.push_screen(progress)
        try:
            base_cmd = await asyncio.to_thread(get_login_command, pid, tid)

            if agent == "bash":
                cmd = base_cmd
            else:
                from terok.lib.api.agents import AGENTS

                agent_obj = AGENTS.get(agent)
                if not agent_obj:
                    self.notify(f"Unknown agent: {agent}")
                    return
                cmd = [*base_cmd, "bash", "-lc", agent_obj.binary]

            await self._launch_terminal_session(cmd, title=title, cname=cname)
        except SystemExit as e:
            self.notify(str(e))
        finally:
            progress.dismiss()

    async def _action_task_start_toad(self) -> None:
        """Create a new task and immediately run Toad serve."""
        if not self.current_project_name:
            self.notify("No project selected.")
            return

        default_name = generate_task_name(self.current_project_name)
        await self.push_screen(
            TaskNameScreen(default_name=default_name),
            self._on_task_start_toad_name,
        )

    async def _on_task_start_toad_name(self, name: str | None) -> None:
        """Handle name result from TaskNameScreen for Toad task start."""
        if name is None or not self.current_project_name:
            return
        await self._start_toad_task_background(name)

    async def _start_toad_task_background(self, name: str) -> None:
        """Create a Toad task and start its container in the background.

        The container start runs as a captured ConsoleLog entry \u2014 view
        it from the ``Console output`` command if it needs inspecting.  A
        launch question waits there for **Answer prompt**.
        """
        pid = self.current_project_name
        if not pid:
            return
        try:
            await asyncio.to_thread(validate_host_setup)
            task_id = task_new(pid, name=name)
        except (SystemExit, Exception) as e:
            self.notify(f"Failed to create task: {e}")
            return
        self._focus_task_after_creation(pid, task_id)

        self._mark_launching(pid, task_id)

        def _on_done(entry: object) -> None:
            self._unmark_launching(pid, task_id)
            if getattr(entry, "ok", False):
                self.notify(f"Toad task {task_id} is running")
            else:
                self.notify(
                    f"Toad task {name} failed to start \u2014 open Console output for the log.",
                    severity="error",
                )
            self.run_worker(self.refresh_tasks())

        self.dispatch_console_action(
            "terok.tui.worker_actions:start_toad_container",
            pid,
            task_id,
            title=f"Starting Toad container for {name}",
            on_complete=_on_done,
        )
        self.notify("Starting Toad task\u2026")
        await self.refresh_tasks()

    async def _action_task_start_unattended(self) -> None:
        """Create a new task and run Claude headlessly (unattended)."""
        if not self.current_project_name:
            self.notify("No project selected.")
            return

        # Show name input screen first, then prompt
        default_name = generate_task_name(self.current_project_name)
        await self.push_screen(
            TaskNameScreen(default_name=default_name),
            self._on_unattended_name_result,
        )

    _unattended_pending_agent: str | None = None

    async def _on_unattended_name_result(self, name: str | None) -> None:
        """Handle the name returned from TaskNameScreen for unattended."""
        if name is None or not self.current_project_name:
            return

        pid = self.current_project_name

        # Store the name and show agent selection screen
        self._unattended_pending_name = name

        try:
            project = load_project(pid)
        except (SystemExit, Exception) as e:
            self._unattended_pending_name = None
            self.notify(f"Error loading project: {e}")
            return

        default_agent = project.default_agent or "claude"

        # podman inspect would block the event loop; offload it.
        import asyncio

        from ..lib.api import installed_agents_for_project

        installed: frozenset[str] | None = None
        try:
            installed = await asyncio.to_thread(installed_agents_for_project, project)
        except (SystemExit, Exception):
            # podman missing or inspect failure — fall back to unfiltered picker
            # (unlabeled images are treated as unrestricted) rather than aborting
            # the unattended flow.
            pass

        await self.push_screen(
            AgentSelectionScreen(
                default_agent=default_agent,
                installed=installed,
            ),
            self._on_agent_selection_result,
        )

    async def _on_agent_selection_result(self, result: str | None) -> None:
        """Handle the result from AgentSelectionScreen, then show the prompt screen."""
        if result is None:
            self._unattended_pending_name = None
            return

        self._unattended_pending_agent = result
        await self.push_screen(
            UnattendedPromptScreen(),
            self._on_unattended_prompt_result,
        )

    async def _on_unattended_prompt_result(self, prompt: str | None) -> None:
        """Handle the prompt returned from UnattendedPromptScreen and launch."""
        if not prompt:
            self._unattended_pending_name = None
            self._unattended_pending_agent = None
            return

        agent_name = self._unattended_pending_agent
        self._unattended_pending_agent = None
        if not agent_name:
            return

        await self._launch_unattended(prompt, agent=agent_name)

    async def _launch_unattended(self, prompt: str, agent: str | None = None) -> None:
        """Launch a headless unattended task in a background worker."""
        if not self.current_project_name:
            return
        pid = self.current_project_name
        name = getattr(self, "_unattended_pending_name", None)
        self._unattended_pending_name = None
        self.notify(f"Starting unattended task for {pid}...")
        self.run_worker(
            lambda: self._run_headless_worker(pid, prompt, name, agent=agent),
            name=f"unattended-launch:{pid}",
            group="unattended-launch",
            thread=True,
            exit_on_error=False,
        )

    def _run_headless_worker(
        self,
        project_name: str,
        prompt: str,
        name: str | None = None,
        agent: str | None = None,
    ) -> tuple[str, str, str | None]:
        """Background worker: launch task_run_headless and return result."""
        try:
            task_id = task_run_headless(
                HeadlessRunRequest(
                    project_name=project_name,
                    prompt=prompt,
                    follow=False,
                    name=name,
                    agent=agent,
                )
            )
            return project_name, task_id, None
        except SystemExit as e:
            return project_name, "", str(e)
        except Exception as e:
            return project_name, "", str(e)

    def _start_unattended_watcher(self, project_name: str, task_id: str) -> None:
        """Spawn a background worker that waits for the container to finish
        and updates task metadata with the exit code."""
        cname = container_name(project_name, "run", task_id)
        self.run_worker(
            lambda: self._unattended_wait_worker(project_name, task_id, cname),
            name=f"unattended-wait:{project_name}:{task_id}",
            group="unattended-wait",
            thread=True,
            exit_on_error=False,
        )

    def _unattended_wait_worker(
        self, project_name: str, task_id: str, cname: str
    ) -> tuple[str, str, int | None, str | None]:
        """Background worker: wait for the container to exit and update metadata."""
        exit_code, error = wait_for_container_exit(cname, project_name, task_id)
        return project_name, task_id, exit_code, error

    # ── Follow-up on completed/failed unattended tasks ──

    async def _action_task_followup(self) -> None:
        """Follow up on a completed/failed unattended task with a new prompt."""
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return
        task = self.current_task
        if task.mode != "run" or effective_status(task) not in {"completed", "failed"}:
            self.notify("Follow-up is only available for completed/failed unattended tasks.")
            return

        await self.push_screen(
            UnattendedPromptScreen(),
            self._on_followup_prompt_result,
        )

    async def _on_followup_prompt_result(self, prompt: str | None) -> None:
        """Handle the prompt returned from follow-up prompt screen."""
        if not prompt or not self.current_project_name or not self.current_task:
            return
        pid = self.current_project_name
        tid = self.current_task.task_id
        self.notify(f"Sending follow-up to task {tid}...")
        self.run_worker(
            lambda: self._run_followup_worker(pid, tid, prompt),
            name=f"followup-launch:{pid}:{tid}",
            group="followup-launch",
            thread=True,
            exit_on_error=False,
        )

    def _run_followup_worker(
        self, project_name: str, task_id: str, prompt: str
    ) -> tuple[str, str, str | None]:
        """Background worker: call task_followup_headless and return result."""
        try:
            task_followup_headless(project_name, task_id, prompt, follow=False)
            return project_name, task_id, None
        except SystemExit as e:
            return project_name, task_id, str(e)
        except Exception as e:
            return project_name, task_id, str(e)

    async def _action_follow_logs(self) -> None:
        """View logs for a task in the integrated log viewer."""
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return
        task = self.current_task
        if not task.mode:
            self.notify("Task has no mode set (never started).")
            return

        pid = self.current_project_name
        tid = task.task_id
        cname = container_name(pid, task.mode, tid)

        state = get_container_state(cname)
        if state is None:
            self.notify(f"No container found for task {tid}.")
            return
        follow = state == "running"

        from .log_viewer import LogViewerScreen, TaskContainerRef

        agent = getattr(task, "agent", None)
        await self.push_screen(
            LogViewerScreen(
                TaskContainerRef(
                    project_name=pid,
                    task_id=tid,
                    mode=task.mode,
                    container_name=cname,
                    agent=agent,
                ),
                follow=follow,
            )
        )

    async def _action_restart_task(self) -> None:
        """Restart a task container in place (stops it first if running).

        Keeps the container as-is even when the project image was
        rebuilt; a stale image is warned about, not upgraded.  Use
        ``_action_recreate_task`` to pick up a rebuilt image.  A refusal
        offers **Recreate** for this task, not the selection; taken later,
        it leaves a recovered task alone and replaces only if still needed.
        """
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return
        pid = self.current_project_name
        tid = self.current_task.task_id
        self._run_console_action(
            "terok.tui.worker_actions:task_restart",
            pid,
            tid,
            title=f"Restarting task {tid}",
            refresh="tasks",
            remedies={
                RECREATE_REQUIRED_EXIT: Remedy(
                    "recreate the container",
                    "R",
                    lambda: self._run_console_action(
                        "terok.tui.worker_actions:task_recover",
                        pid,
                        tid,
                        title=f"Recreating task {tid} if still needed",
                        refresh="tasks",
                    ),
                )
            },
        )

    async def _action_recreate_task(self) -> None:
        """Recreate + restart a task container, picking up a rebuilt image."""
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return
        tid = self.current_task.task_id
        self._run_console_action(
            "terok.tui.worker_actions:task_recreate",
            self.current_project_name,
            tid,
            title=f"Recreating task {tid}",
            refresh="tasks",
        )

    async def _action_stop_task(self) -> None:
        """Stop a running task container."""
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return
        pid = self.current_project_name
        tid = self.current_task.task_id
        self._run_console_action(
            "terok.tui.worker_actions:task_stop",
            pid,
            tid,
            title=f"Stopping task {tid}",
            refresh="tasks",
        )

    async def _action_login(self) -> None:
        """Log into the selected task's running container.

        The whole flow runs under a blocking
        [`LoginProgressScreen`][terok.tui.screens.LoginProgressScreen]
        spinner — see its docstring for why blocking is the point here.

        CLI login attaches a host terminal to the container — impossible
        when the TUI is served over the web (textual-serve), where there
        is no host terminal.  Gated on ``App.is_web``: web users get an
        error notification pointing at the toad-mode alternative (its
        browser URL works without a host shell).
        """
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return
        if self.is_web:
            self.notify(
                "CLI login is unavailable in the web TUI — it needs a host "
                "terminal.  Run a task in toad mode instead (toad serves in "
                "the browser), or open a host shell and use `terok login`.",
                severity="error",
                timeout=12,
            )
            return
        pid = self.current_project_name
        tid = self.current_task.task_id
        mode = self.current_task.mode or "cli"
        cname = container_name(pid, mode, tid)
        task_name = self.current_task.name or tid
        title = _login_title(pid, tid, task_name)

        # A blocking spinner covers the whole login: it ends with the view
        # jumping into the container, so anything the operator started in
        # the meantime would be yanked away mid-gesture.  The blocking
        # work runs threaded — the preflight asks podman for the
        # container's live state, and podman can sit on its lock for many
        # seconds — which is what keeps the spinner animating.
        progress = LoginProgressScreen(title)
        await self.push_screen(progress)
        try:
            cmd = await asyncio.to_thread(get_login_command, pid, tid)
            await self._launch_terminal_session(cmd, title=title, cname=cname)
        except SystemExit as e:
            self.notify(str(e))
        finally:
            progress.dismiss()

    # ---------- Task management actions ----------

    async def action_delete_task(self) -> None:
        """Delete the currently selected task and its containers."""
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return

        tid = self.current_task.task_id
        tname = self.current_task.name or ""
        pid = self.current_project_name
        task_label = f"{pid} {tid}" + (f" {tname}" if tname else "")
        # Guard on the live in-flight set, not the on-disk ``deleting`` flag:
        # a flag left behind by a crashed session is stale and must stay
        # retriable, whereas a worker running *now* must not be double-queued.
        if (pid, tid) in self._deleting_tasks:
            self.notify(f"Task {task_label} is already being deleted.")
            return

        self._log_debug(f"delete: start project_name={pid} task_id={tid}")
        self.notify(f"Deleting task {task_label}...")

        self.current_task.deleting = True
        task_list = self.query_one("#task-list", TaskList)
        task_list.mark_deleting(tid)
        self._update_task_details()

        mark_task_deleting(pid, tid)
        self._queue_task_delete(pid, tid, tname)

    async def _action_rename_task(self) -> None:
        """Rename the currently selected task."""
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return
        current_name = self.current_task.name or ""
        await self.push_screen(
            TaskNameScreen(default_name=current_name),
            self._on_rename_task_result,
        )

    async def _on_rename_task_result(self, name: str | None) -> None:
        """Handle name result from TaskNameScreen for rename."""
        if name is None or not self.current_project_name or not self.current_task:
            return
        pid = self.current_project_name
        tid = self.current_task.task_id
        try:
            task_rename(pid, tid, name)
        except SystemExit as e:
            self.notify(str(e))
            return
        cname = container_name(pid, self.current_task.mode or "cli", tid)
        await asyncio.to_thread(rename_login_window, cname, _login_title(pid, tid, name))
        self.notify(f"Task {tid} renamed.")
        await self.refresh_tasks()

    # --- Shield actions ---

    def _action_shield_toggle(
        self,
        action: str,
        shield_fn: Callable[[str, Path], str | None],
    ) -> None:
        """Run a shield action for the current task in a background worker.

        The worker hands back ``(project, task, error, detail)``: *error* is
        the failure text (``None`` on success), *detail* whatever the action
        returned — the duration a bypass window was granted for, the
        degraded-tier warning a posture change carries — so the result
        handler can say what actually happened either way.
        """
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return
        pid = self.current_project_name
        task = self.current_task
        tid = task.task_id
        cname = container_name(pid, task.mode or "cli", tid)

        def work() -> tuple[str, str, str | None, str | None]:
            """Execute shield action in background thread."""
            try:
                task_dir = load_project(pid).tasks_root / str(tid)
                detail = shield_fn(cname, task_dir)
                return pid, tid, None, detail
            except SystemExit as e:
                return pid, tid, str(e), None
            except Exception as e:
                return pid, tid, str(e), None

        self.run_worker(
            work,
            name=f"shield-action:{action}:{pid}:{tid}",
            group="shield-action",
            thread=True,
            exit_on_error=False,
        )

    def _action_shield_down(self) -> None:
        """Bring the shield down for the current task (no egress filtering)."""
        if self._notify_shield_disabled():
            return
        self._action_shield_toggle("down", _shield_down)

    def _report_shield_action(
        self, action: str, task_id: str, error: str | None, detail: str | None
    ) -> None:
        """Announce how a shield action on *task_id* went — the failure as loudly as the success.

        *action* is the name the worker was started under; *detail* is what the
        action returned: for an opened bypass window, the duration the shield
        granted; for a posture change, the degraded-DNS-tier warning that
        posture carries.  That warning turns the posture's confirmation into a
        warning toast with its lines, held longer than a plain notice — shield
        logs it too, but nothing it logs reaches the TUI.  The window notice
        says what the window does and does not do: what the allowlist refuses
        is accepted and logged, while the security tier and the private ranges
        sit above it and stay refused.
        """
        if error:
            phrase = _SHIELD_ACTION_PHRASES.get(action, f"run shield {action}")
            self.notify(f"Could not {phrase} for task {task_id}: {error}", severity="error")
        elif action in ("down", "up"):
            if action == "down":
                done = f"Shield dropped for task {task_id}. {get_config().shield_security_hint}"
            else:
                done = f"Shield up for task {task_id}"
            if detail:
                self.notify(
                    f"{done}\n{detail}",
                    severity="warning",
                    timeout=_ROTATION_NOTICE_TIMEOUT_S,
                    markup=False,
                )
            else:
                self.notify(done)
        elif action == "bypass":
            granted = f" for {detail}" if detail else ""
            self.notify(
                f"Bypass window open for task {task_id}{granted} — what the allowlist refuses "
                "is accepted and logged; the security tier and private ranges stay refused"
            )
        elif action == "bypass-off":
            self.notify(f"Bypass window closed for task {task_id}")
        elif action == "reload":
            self.notify(detail or f"Shield policy reloaded for task {task_id}")

    def _notify_shield_disabled(self) -> bool:
        """Warn the user and return ``True`` if the shield kill-switch is active."""
        cfg = get_config()
        if not cfg.shield_disable_firewall_no_protection:
            return False
        self.notify(
            f"Shield unavailable (disable_firewall_no_protection). {cfg.shield_security_hint}"
        )
        return True

    def _action_shield_up(self) -> None:
        """Raise the shield (deny-all) for the current task."""
        if self._notify_shield_disabled():
            return
        self._action_shield_toggle("up", _shield_up)

    def _action_shield_disengaged(self) -> None:
        """Disengage the shield — enforce nothing (deny sets and private ranges open)."""
        if self._notify_shield_disabled():
            return
        self._action_shield_toggle("down", lambda c, d: _shield_down(c, d, disengaged=True))

    async def _action_shield_bypass(self) -> None:
        """Ask for a duration, then open (or close) the timed allow-all window."""
        if self._notify_shield_disabled():
            return
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return
        from .shield_bypass_screen import ShieldBypassScreen

        await self.push_screen(
            ShieldBypassScreen(get_config().shield_bypass_duration),
            self._on_shield_bypass_result,
        )

    def _on_shield_bypass_result(self, duration: str | None) -> None:
        """Open the window for *duration*, or close it when the field came back empty."""
        if duration is None:
            return
        if duration:
            self._action_shield_toggle(
                "bypass", lambda c, d: _shield_bypass(c, d, duration=duration)
            )
        else:
            self._action_shield_toggle("bypass-off", _shield_bypass_off)

    def _action_shield_reload(self) -> None:
        """Apply the project's current policy to the current task; its posture stays.

        What an edit to ``project.yml`` needs to reach a task that keeps
        running: no restart.  The notice says which posture the task kept, or
        that a stopped task takes the policy at its next start.
        """
        if self._notify_shield_disabled():
            return
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return
        pid, tid = self.current_project_name, self.current_task.task_id
        self._action_shield_toggle("reload", lambda _cname, _task_dir: _shield_reload(pid, tid))

    async def _action_shield_rules(self) -> None:
        """Show the current task's nft ruleset in force — what ``terok shield rules`` prints.

        The listing enters the container's network namespace, so it is read
        off the UI thread.
        """
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return
        from terok.lib.api.shield import task_shield_rules

        from .text_screens import TextViewScreen

        pid, tid = self.current_project_name, self.current_task.task_id
        try:
            rules = await asyncio.to_thread(task_shield_rules, pid, tid)
        except (SystemExit, Exception) as exc:  # noqa: BLE001 - a read; shown instead of raised
            self.notify(f"Could not read the shield rules of task {tid}: {exc}", severity="error")
            return
        await self.push_screen(TextViewScreen(rules, title=f"Shield rules — task {tid}"))

    async def _action_shield_harvest(self) -> None:
        """Open the harvest screen: what this task reached for, and promoting what it needed.

        The screen reads the review itself, in a worker — the audit log is
        read whole, which has no place on the UI thread — so all it is handed
        is what no file says: the task's posture and open window as the last
        shield-state read found them, and whether its container runs.
        """
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return
        from .shield_harvest_screen import ShieldHarvestScreen

        task = self.current_task
        await self.push_screen(
            ShieldHarvestScreen(
                self.current_project_name,
                task.task_id,
                posture=task.shield_state,
                running=task.container_state == "running",
                bypass_closes_at=task.bypass_closes_at,
            )
        )

    def _action_clearance_mute(self) -> None:
        """Stop prompting for this task's refusals; they stay refused and logged."""
        self._set_clearance_mute(True)

    def _action_clearance_unmute(self) -> None:
        """Ask again about this task's refusals."""
        self._set_clearance_mute(False)

    def _set_clearance_mute(self, muted: bool) -> None:
        """Mute or unmute this task's clearance prompts in a worker; the result is announced.

        Explicit rather than a toggle: the hub holds the mute in memory and
        every container start rebuilds it in the project's
        ``services.clearance`` mode, so saying which state you want always
        lands.  The library addresses the hub by the short container id the
        shield recorded — the hub the task started with, whatever its
        project's ``services.clearance`` says now — says so when the task
        never started or started with clearance ``off``, and warns when the
        task's audit is off; the worker returns its ``MuteResult``, which the
        app's worker handler shows — success and failure alike.
        """
        if not self.current_project_name or not self.current_task:
            self.notify("No task selected.")
            return
        pid = self.current_project_name
        tid = self.current_task.task_id

        def work() -> "MuteResult":
            """Ask the task's hub, folding any failure into a result the handler can show."""
            from terok.lib.api.clearance import MuteResult, set_task_prompts_muted

            try:
                return set_task_prompts_muted(pid, tid, muted=muted)
            except (SystemExit, Exception) as exc:
                verb = "mute" if muted else "unmute"
                return MuteResult(None, f"Could not {verb} task {pid}/{tid}: {exc}", "error")

        self.run_worker(
            work,
            name=f"clearance-mute:{pid}:{tid}",
            group="clearance-mute",
            thread=True,
            exit_on_error=False,
        )

    async def _action_shield_interactive(self) -> None:
        """Open the native shield clearance screen for live verdict handling.

        Replaces the terminal NFLOG fallback (``shield_interactive_session``)
        — that fallback exists only for hosts without the D-Bus clearance
        hub and cannot work web-served.  In the TUI the native
        [`ClearanceScreen`][terok.tui.clearance_screen.ClearanceScreen] *is*
        the interactive verdict handler.
        """
        await self._open_clearance_screen()

    async def _action_shield_watch(self) -> None:
        """Open the native shield clearance screen — its event log streams blocked access.

        Replaces the terminal ``shield_watch_session`` stream:
        [`ClearanceScreen`][terok.tui.clearance_screen.ClearanceScreen]
        already renders the same blocked-access events in its scrolling
        event log, alongside the interactive pending list.
        """
        await self._open_clearance_screen()

    async def _open_clearance_screen(self) -> None:
        """Push the live clearance screen — unless it could only ever wait for nothing.

        With ``services.clearance: off`` (globally, and for the selected
        project) and no task running a hub, no refusal is put to anyone; an
        empty screen that never fills would read as broken, so the notice
        says why instead.  Any hub still listening — a task started before
        the switch keeps its mode — opens the screen as usual.  Every entry
        point (``C``, the palette, the task menu, ``v`` / ``W``) comes here.
        """
        from terok.lib.api.clearance import clearance_off_notice

        notice = clearance_off_notice(self.current_project_name)
        if notice is not None:
            self.notify(notice, severity="warning", timeout=10)
            return
        from .clearance_screen import ClearanceScreen

        await self.push_screen(ClearanceScreen())

    # --- Main-screen task pane shortcuts (c/w/X/D/s) ---

    async def action_run_cli_from_main(self) -> None:
        """Start a new CLI task from the main screen."""
        await self._action_task_start_cli()

    async def action_run_toad_from_main(self) -> None:
        """Start a new Toad task from the main screen."""
        await self._action_task_start_toad()

    async def action_delete_task_from_main(self) -> None:
        """Delete the selected task from the main screen."""
        await self.action_delete_task()

    def action_shield_down_from_main(self) -> None:
        """Drop the shield from the main screen."""
        if self._notify_shield_disabled():
            return
        self._action_shield_toggle("down", _shield_down)

    def action_shield_disengaged_from_main(self) -> None:
        """Disengage the shield (enforce nothing) for the current task."""
        self._action_shield_disengaged()

    def action_shield_up_from_main(self) -> None:
        """Raise the shield from the main screen."""
        if self._notify_shield_disabled():
            return
        self._action_shield_toggle("up", _shield_up)

    async def action_shield_interactive_from_main(self) -> None:
        """Start shield interactive mode from the main screen."""
        await self._action_shield_interactive()

    async def action_shield_watch_from_main(self) -> None:
        """Start shield watch mode from the main screen."""
        await self._action_shield_watch()

    async def action_login_from_main(self) -> None:
        """Login to the selected task from the main screen."""
        await self._action_login()

    async def action_run_unattended_from_main(self) -> None:
        """Start a new unattended task from the main screen."""
        await self._action_task_start_unattended()

    async def action_follow_logs_from_main(self) -> None:
        """Follow logs for the selected unattended task from the main screen."""
        await self._action_follow_logs()

    async def action_create_task_from_main(self) -> None:
        """Show the task creation modal from the main screen."""
        if not self.current_project_name:
            self.notify("No project selected.")
            return
        default_name = generate_task_name(self.current_project_name)
        await self.push_screen(
            TaskCreateScreen(default_name=default_name),
            self._on_create_task_result,
        )

    async def _on_create_task_result(self, result: "tuple[str, str] | None") -> None:
        """Dispatch create-task result to the appropriate background launcher."""
        if result is None:
            return
        name, mode = result
        if mode == "cli":
            await self._start_cli_task_background(name)
        elif mode == "toad":
            await self._start_toad_task_background(name)
        elif mode == "unattended":
            await self._on_unattended_name_result(name)
