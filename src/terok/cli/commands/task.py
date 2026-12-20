# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Task management commands: list, run, stop, restart, etc."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from terok_util import sanitize_log_text

from ...lib.api import (
    HeadlessRunRequest,
    LogViewOptions,
    build_images,
    ensure_task_running,
    project_image_exists,
    require_project_exists,
    task_archive_list,
    task_archive_logs,
    task_delete,
    task_followup_headless,
    task_list,
    task_login,
    task_logs,
    task_new,
    task_rename,
    task_restart,
    task_run_cli,
    task_run_headless,
    task_run_toad,
    task_status,
    task_stop,
)
from ...lib.core.config import get_logs_partial_streaming as _get_logs_partial_streaming
from ...lib.orchestration.tasks import resolve_task_id
from ...lib.util.ansi import supports_color
from ...lib.util.confirm import ASSUME_YES_ENV
from ...lib.util.output_capture import tee_output
from ._completers import add_project_name, add_task_id


def _add_project_arg(parser: argparse.ArgumentParser, **kwargs: object) -> None:
    """Add a ``project_name`` positional with project name completion."""
    add_project_name(parser, **kwargs)


def _add_project_task_args(parser: argparse.ArgumentParser) -> None:
    """Add ``project_name`` and ``task_id`` positionals with completers.

    The ``task_id`` positional is ``nargs="?"`` so the same parser
    accepts both forms — ``terok task <verb> proj task`` (two
    positionals, primary) and ``terok task <verb> proj/task`` (single
    positional, alias).  Same dual-form precedent as ``git push
    origin master`` vs ``origin/master``.
    [`_normalize_pt`][terok.cli.commands.task._normalize_pt] runs at
    the top of [`dispatch`][terok.cli.commands.task.dispatch] to split
    the slash form into the canonical pair before any verb-specific
    handling.
    """
    add_project_name(parser)
    add_task_id(parser, nargs="?", default=None)


def _normalize_pt(args: argparse.Namespace) -> None:
    """If ``project_name`` is ``"<p>/<t>"`` and ``task_id`` is unset, split it.

    Idempotent — calling twice has the same effect.  Inputs without
    ``/`` or with ``task_id`` already set pass through untouched.
    Verbs that require ``task_id`` raise their own actionable errors
    when it remains ``None`` after normalization.

    Path-traversal guard: ``str.partition("/")`` splits at the *first*
    ``/`` only, so the parts must be checked individually.  Each part
    is rejected with ``SystemExit`` when it's empty (``"/task"`` or
    ``"proj/"``), equals ``.`` or ``..``, starts with ``..`` (covers
    ``"../etc/passwd"``, ``"proj/..secret"``), or itself contains
    ``/`` (covers nested segments like ``"proj/a/b"`` where the tail
    ``"a/b"`` would otherwise reach the filesystem helpers verbatim).
    """
    pid = getattr(args, "project_name", None)
    if isinstance(pid, str) and "/" in pid and getattr(args, "task_id", None) is None:
        project, _, task = pid.partition("/")
        for part, label in ((project, "project_name"), (task, "task_id")):
            if not part or part in (".", "..") or part.startswith("..") or "/" in part:
                raise SystemExit(f"Invalid slash-form {label}: {part!r}")
        args.project_name = project
        args.task_id = task or None


def _add_restriction_flags(parser: argparse.ArgumentParser) -> None:
    """Add mutually exclusive ``--unrestricted`` / ``--restricted`` flags."""
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--unrestricted",
        action="store_true",
        default=None,
        help="Run agent fully autonomous (skip all approval prompts)",
    )
    group.add_argument(
        "--restricted",
        action="store_true",
        default=None,
        help="Run agent with vendor-default permissions (ask before acting)",
    )


def _resolve_unrestricted(args: argparse.Namespace) -> bool | None:
    """Resolve ``--unrestricted`` / ``--restricted`` to a tri-state bool."""
    if getattr(args, "unrestricted", None):
        return True
    if getattr(args, "restricted", None):
        return False
    return None


def register(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
    *,
    prog: str = "terok",
) -> None:
    """Register task-related subcommands.

    *prog* gates the scripting-only verbs (``task new``, ``task attach``) to
    the ``terokctl`` surface.  The human-facing ``terok`` binary exposes
    only the unified ``task run`` that creates+runs in one step.

    Note on ordering: the ``task`` group is added *before* the flat
    ``login`` shortcut so ``--help`` reads ``task`` → ``login``, matching
    the mental model of "task management, with login as a quick way to
    attach."
    """
    is_ctl = prog == "terokctl"

    # task subcommand group
    p_task = subparsers.add_parser("task", help="Manage tasks")
    tsub = p_task.add_subparsers(dest="task_cmd", required=True)

    # Unified ``task run <project>`` — creates a new task and runs it in the
    # chosen mode.  CLI (interactive) is the default; ``--mode headless``
    # runs unattended (requires ``--prompt``); ``--mode toad`` starts the
    # Toad multi-agent TUI (browser access).
    t_run = tsub.add_parser(
        "run",
        help="Create a new task and run it (mode selects the runtime)",
    )
    _add_project_arg(t_run, help="Project name")
    t_run.add_argument(
        "--mode",
        choices=("cli", "toad", "headless"),
        default="cli",
        help="Runtime mode: cli (interactive, default), toad (browser TUI), headless (unattended)",
    )
    t_run.add_argument(
        "-y",
        "--yes",
        dest="assume_yes",
        action="store_true",
        help="Answer yes to launch questions, such as launching while credential files are "
        "readable by the task (unattended runs)",
    )
    t_run.add_argument(
        "--prompt",
        default=None,
        help="Agent prompt — required when --mode=headless, ignored otherwise",
    )
    t_run.add_argument("--name", help="Human-readable task name (slug-style, e.g. fix-auth-bug)")
    _add_restriction_flags(t_run)
    t_run.add_argument(
        "--debug",
        action="store_true",
        help=(
            "Debug mode: launch with the hardening floor relaxed so a debugger can "
            "attach to the supervised service processes (skips PR_SET_DUMPABLE only; "
            "core-limit + mlockall still apply). Marked with a cockroach badge in the TUI."
        ),
    )
    # CLI-mode attach (default: attach when stdout is a TTY).  Headless
    # already streams/follows on its own; toad returns a URL + token.
    attach_group = t_run.add_mutually_exclusive_group()
    attach_group.add_argument(
        "--attach",
        action="store_true",
        default=None,
        help="After container is ready, log into it (default on TTY, --mode=cli only)",
    )
    attach_group.add_argument(
        "--no-attach",
        dest="attach",
        action="store_false",
        help="Print login instructions instead of attaching",
    )
    # Headless-only flags (silently ignored in cli/toad modes).  The agent
    # roster is imported here, at register time, rather than at module scope
    # so that merely importing the CLI (e.g. for any other subcommand) does
    # not pull the executor/agent stack.
    from terok.lib.api.agents import AGENT_NAMES

    t_run.add_argument(
        "--agent",
        choices=list(AGENT_NAMES),
        default=None,
        help="Agent to run (headless only; default: from project/global config, or claude)",
    )
    t_run.add_argument(
        "--provider",
        default=None,
        help=(
            "LLM endpoint provider the agent routes to, e.g. openrouter "
            "(headless only; default: from project/global config, or the agent's own provider)"
        ),
    )
    t_run.add_argument(
        "--config",
        dest="agent_config",
        help="Path to agent config YAML file (headless only)",
    )
    t_run.add_argument("--model", help="Model override (headless only; provider-specific)")
    t_run.add_argument("--timeout", type=int, help="Maximum runtime in seconds (headless only)")
    t_run.add_argument(
        "--no-follow",
        action="store_true",
        help="Detach after starting, don't stream output (headless only)",
    )
    t_run.add_argument(
        "--instructions",
        metavar="FILE",
        help="Path to instructions file (headless only; overrides config stack)",
    )

    # ---- Scripting-only (terokctl) ----------------------------------------
    # ``task new`` creates metadata + workspace but does not start a
    # container.  Only useful as a building block for automation — humans
    # always want ``task run``.
    if is_ctl:
        t_new = tsub.add_parser(
            "new",
            help="Create task metadata + workspace without running it (scripting)",
        )
        _add_project_arg(t_new)
        t_new.add_argument(
            "--name", help="Human-readable task name (slug-style, e.g. fix-auth-bug)"
        )

        # ``task attach`` runs an existing task in CLI or Toad mode.
        t_attach = tsub.add_parser(
            "attach",
            help="Run an existing task in the chosen interactive mode (scripting)",
        )
        _add_project_task_args(t_attach)
        t_attach.add_argument(
            "--mode",
            choices=("cli", "toad"),
            default="cli",
            help="Runtime mode: cli (default) or toad",
        )
        t_attach.add_argument(
            "-y",
            "--yes",
            dest="assume_yes",
            action="store_true",
            help="Answer yes to launch questions, such as launching while credential files are "
            "readable by the task (unattended runs)",
        )
        _add_restriction_flags(t_attach)

    t_list = tsub.add_parser("list", help="List tasks")
    _add_project_arg(t_list)
    t_list.add_argument(
        "--status",
        dest="filter_status",
        help="Filter by task status (e.g. running, stopped, created)",
    )
    t_list.add_argument(
        "--mode",
        dest="filter_mode",
        help="Filter by task mode (e.g. cli, web, run)",
    )

    t_delete = tsub.add_parser("delete", help="Delete a task and its containers")
    _add_project_task_args(t_delete)

    t_stop = tsub.add_parser("stop", help="Gracefully stop a running task container")
    _add_project_task_args(t_stop)
    t_stop.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="Seconds before SIGKILL (overrides project run.shutdown_timeout, default 10)",
    )

    t_restart = tsub.add_parser(
        "restart",
        help="Restart a task's container (stop if running, then resume in "
        "place; the container is kept as-is even when the project image was "
        "rebuilt — a stale image is warned about, not upgraded)",
    )
    replacement = t_restart.add_mutually_exclusive_group()
    replacement.add_argument(
        "--recreate-if-needed",
        action="store_true",
        help="Allow replacement only if the container is missing, incompatible, or fails to start; "
        "container-only changes are lost",
    )
    replacement.add_argument(
        "--recreate",
        action="store_true",
        help="Recreate the container instead of resuming it, picking up a "
        "rebuilt project image; keeps the host workspace but loses container-only changes",
    )
    t_restart.add_argument(
        "-y",
        "--yes",
        dest="assume_yes",
        action="store_true",
        help="Answer yes to launch questions, such as launching while credential files are "
        "readable by the task (unattended runs)",
    )
    _add_project_task_args(t_restart)

    t_followup = tsub.add_parser(
        "followup", help="Follow up on a completed/failed headless task with a new prompt"
    )
    _add_project_task_args(t_followup)
    t_followup.add_argument("-p", "--prompt", required=True, help="Follow-up prompt for the agent")
    t_followup.add_argument(
        "--no-follow",
        action="store_true",
        help="Detach after starting (don't stream output)",
    )

    t_mute = tsub.add_parser(
        "mute",
        help="Stop putting a running task's refused connections to you "
        "(they stay refused and logged; lasts until the task next starts)",
    )
    _add_project_task_args(t_mute)
    t_unmute = tsub.add_parser(
        "unmute", help="Put a running task's refused connections to you again"
    )
    _add_project_task_args(t_unmute)

    t_rename = tsub.add_parser("rename", help="Rename a task")
    _add_project_task_args(t_rename)
    t_rename.add_argument("name", help="New task name (slug-style, e.g. fix-auth-bug)")

    t_status = tsub.add_parser("status", help="Show actual container state vs metadata")
    _add_project_task_args(t_status)
    t_status.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help=(
            "Also show on-host debug locations: container ID, mounts, and the "
            "supervisor log / wrapper / PID / sidecar paths (for sending logs to support)"
        ),
    )

    t_revoke = tsub.add_parser(
        "revoke-credentials",
        help="Revoke every phantom token bound to a task — leaves the container running",
    )
    _add_project_task_args(t_revoke)

    t_audit = tsub.add_parser(
        "audit-credentials",
        help="Show the broker's credential-use audit lines for a task",
    )
    _add_project_task_args(t_audit)
    t_audit.add_argument(
        "--provider",
        default=None,
        help="Keep only lines for this provider (claude, openai, github, …)",
    )
    t_audit.add_argument(
        "--since",
        default=None,
        help=(
            "ISO-8601 timestamp with timezone offset; drop lines older "
            "than this (e.g. 2026-05-05T12:00:00+00:00).  Naive "
            "timestamps are rejected — the audit log records UTC and "
            "comparing aware vs. naive raises TypeError."
        ),
    )
    t_audit.add_argument(
        "--tail",
        type=int,
        default=None,
        help="Show only the last N matching lines",
    )
    t_audit.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit raw JSONL (one entry per line) instead of the formatted table",
    )

    t_logs = tsub.add_parser("logs", help="View formatted container logs for a task")
    _add_project_task_args(t_logs)
    t_logs.add_argument("-f", "--follow", action="store_true", help="Follow live output")
    t_logs.add_argument(
        "--raw", action="store_true", help="Show raw podman output (bypass formatting)"
    )
    t_logs.add_argument("--tail", type=int, default=None, help="Show only the last N lines")
    stream_group = t_logs.add_mutually_exclusive_group()
    stream_group.add_argument(
        "--stream",
        action="store_true",
        default=None,
        help="Enable partial streaming (typewriter effect, default)",
    )
    stream_group.add_argument(
        "--no-stream",
        action="store_true",
        default=None,
        help="Disable partial streaming (show coalesced messages only)",
    )

    t_archive = tsub.add_parser("archive", help="View archived (deleted) tasks")
    archive_sub = t_archive.add_subparsers(dest="archive_cmd", required=True)

    t_archive_list = archive_sub.add_parser("list", help="List archived tasks")
    _add_project_arg(t_archive_list)

    t_archive_logs = archive_sub.add_parser("logs", help="View logs from an archived task")
    _add_project_arg(t_archive_logs)
    t_archive_logs.add_argument(
        "archive_id",
        help="Archive ID prefix (timestamp, e.g. 20260305T143000Z)",
    )
    t_archive_logs.add_argument(
        "--raw", action="store_true", help="Replay archived output, including terminal controls"
    )

    # login (top-level shortcut — registered after the task group so --help
    # lists ``task`` → ``login`` in intuitive order)
    p_login = subparsers.add_parser("login", help="Open interactive shell in a running container")
    _add_project_task_args(p_login)


def dispatch(args: argparse.Namespace) -> bool:
    """Handle task-related commands.  Returns True if handled."""
    _normalize_pt(args)
    if args.cmd == "login":
        tid = resolve_task_id(args.project_name, args.task_id)
        task_login(args.project_name, tid)
        return True
    if args.cmd == "task":
        return _dispatch_task_sub(args)
    return False


def _cmd_task_run(args: argparse.Namespace) -> None:
    """Dispatch ``terok task run`` to the runner for the chosen mode."""
    _setup_verdict_or_exit()
    mode = getattr(args, "mode", "cli")
    if mode == "headless":
        _cmd_task_run_headless(args)
    elif mode == "toad":
        _cmd_task_run_interactive(args, runner=task_run_toad, attach=False)
    else:  # mode == "cli"
        _cmd_task_run_interactive(args, runner=task_run_cli, attach=_resolve_attach(args))


def _setup_verdict_or_exit() -> None:
    """Require downward setup checks, with exit 3 for repairs and 4 for downgrades."""
    from terok_util import SetupDowngradeError, SetupRequiredError, require_setup

    from terok.lib.api.setup import check_setup

    try:
        require_setup(check_setup(live=True))
    except SetupDowngradeError as exc:
        from .setup import DOWNGRADE_HINT

        print(f"terok: refusing to run — {exc}\n  Fix: {DOWNGRADE_HINT}", file=sys.stderr)
        raise SystemExit(4) from exc
    except SetupRequiredError as exc:
        print(f"terok: {exc}\n  Fix: terok setup", file=sys.stderr)
        raise SystemExit(3) from exc


def _cmd_task_run_interactive(args: argparse.Namespace, *, runner: Any, attach: bool) -> None:
    """Create a task, launch its container, and optionally attach to it.

    *runner* is the mode-specific launcher (CLI or Toad).  Toad prints a
    URL + token and returns; CLI under *attach* execs into ``task_login``
    once the container reports ready.
    """
    pid = args.project_name
    _ensure_project_image(pid)
    tid = task_new(pid, name=getattr(args, "name", None))
    with tee_output("run", project=pid, task_id=tid):
        runner(
            pid,
            tid,
            unrestricted=_resolve_unrestricted(args),
            debug=getattr(args, "debug", False),
        )
    if attach:
        # ``task_login`` calls ``os.execvp`` and never returns on success.
        task_login(pid, tid)


def _cmd_task_run_headless(args: argparse.Namespace) -> None:
    """Unattended path: create a task and run it headlessly against the prompt.

    Cheap validation (``--prompt`` present, ``--instructions`` file readable)
    runs first so the user sees those errors before the image preflight
    potentially asks to build for several minutes.
    """
    prompt = getattr(args, "prompt", None)
    if not prompt:
        raise SystemExit("--prompt is required when --mode=headless")

    instructions_text = _read_instructions(getattr(args, "instructions", None))

    _ensure_project_image(args.project_name)

    with tee_output("run", project=args.project_name):
        task_run_headless(
            HeadlessRunRequest(
                project_name=args.project_name,
                prompt=prompt,
                config_path=getattr(args, "agent_config", None),
                model=getattr(args, "model", None),
                timeout=getattr(args, "timeout", None),
                follow=not getattr(args, "no_follow", False),
                name=getattr(args, "name", None),
                agent=getattr(args, "agent", None),
                provider=getattr(args, "provider", None),
                instructions=instructions_text,
                unrestricted=_resolve_unrestricted(args),
                debug=getattr(args, "debug", False),
            )
        )


def _resolve_attach(args: argparse.Namespace) -> bool:
    """Decide whether a CLI-mode ``task run`` execs into ``terok login`` on ready.

    Default is True on an interactive TTY (``docker run -it`` mental model),
    False otherwise — scripts piping the output want "start it and return"
    rather than ``execvp`` into an interactive shell.
    """
    if args.attach is not None:
        return bool(args.attach)
    return sys.stdin.isatty() and sys.stdout.isatty()


def _ensure_project_image(project_name: str) -> None:
    """Ensure the project's L2 image exists, offering to build it when missing.

    TTY → interactive ``Build now? [Y/n]`` prompt, then ``build_images()``
    inline.  Non-TTY → exit with a hint so scripts stay deterministic.
    """
    require_project_exists(project_name)

    if project_image_exists(project_name):
        return

    hint = (
        f"Image for project {project_name!r} is not present. "
        f"Build it first: terok project build {project_name}"
    )
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise SystemExit(hint)

    try:
        answer = (
            input(f"Image for project {project_name!r} is missing. Build now? [Y/n]: ")
            .strip()
            .lower()
        )
    except EOFError:
        # stdin closed — treat as implicit decline, print the hint.
        print()
        raise SystemExit(hint) from None
    except KeyboardInterrupt:
        # Ctrl-C stays Ctrl-C: exit 130 (conventional SIGINT), no hint.
        print()
        raise SystemExit(130) from None

    if answer in ("n", "no"):
        raise SystemExit(hint)

    with tee_output("build", project=project_name):
        build_images(project_name)


def _read_instructions(instructions_path: str | None) -> str | None:
    """Load an instructions file or return None; raises SystemExit on IO errors."""
    if not instructions_path:
        return None
    from pathlib import Path

    ipath = Path(instructions_path)
    if not ipath.is_file():
        raise SystemExit(f"Instructions file not found: {instructions_path}")
    try:
        return ipath.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise SystemExit(f"Instructions file must be UTF-8 text: {instructions_path}") from exc
    except OSError as exc:
        raise SystemExit(f"Failed to read instructions file {instructions_path}: {exc}") from exc


def _cmd_task_revoke_credentials(project_name: str, task_id: str) -> None:
    """Run ``terok task revoke-credentials`` — DB-side phantom-token nuke.

    Leaves the container alive so the operator can inspect forensic
    state (audit lines, container logs, mounted workspace) after
    deciding the agent has misbehaved.  The next request the agent
    issues from inside the container gets a 401; in-flight proxy
    calls already past
    [`lookup_token`][terok_sandbox.vault.store.db.CredentialDB.lookup_token]
    complete on their real credential, which is the intended
    semantics.
    """
    from ...lib.domain.task_credentials import revoke_credentials

    count = revoke_credentials(project_name, task_id)
    if count == 0:
        print(f"No phantom tokens found for {project_name}/{task_id}.")
    else:
        suffix = "" if count == 1 else "s"
        print(f"Revoked {count} phantom token{suffix} for {project_name}/{task_id}.")


def _cmd_task_audit_credentials(project_name: str, task_id: str, args: argparse.Namespace) -> None:
    """Run ``terok task audit-credentials`` — filtered tail of the broker's audit JSONL."""
    from datetime import datetime

    from ...lib.domain.task_credentials import audit_credentials

    since: datetime | None = None
    if since_arg := getattr(args, "since", None):
        try:
            since = datetime.fromisoformat(since_arg)
        except ValueError as exc:
            raise SystemExit(f"Invalid --since timestamp {since_arg!r}: {exc}") from exc
        if since.tzinfo is None:
            raise SystemExit(
                f"--since {since_arg!r} is naive (no timezone offset).  Audit "
                "lines record UTC; pass an offset-aware ISO-8601 timestamp "
                "(append '+00:00' for UTC, or your local offset)."
            )

    entries = audit_credentials(
        project_name,
        task_id,
        provider=getattr(args, "provider", None),
        since=since,
        tail=getattr(args, "tail", None),
    )

    if getattr(args, "json_output", False):
        for entry in entries:
            print(json.dumps(entry, separators=(",", ":")))
        return

    rows = list(entries)
    if not rows:
        print(f"No credential-audit entries for {project_name}/{task_id}.")
        return
    for row in rows:
        ts = row.get("ts", "?")
        provider = row.get("provider", "?")
        method = row.get("method", "?")
        path = row.get("path", "?")
        status = row.get("status", "?")
        outcome = row.get("outcome", "?")
        duration = row.get("duration_ms", "?")
        print(f"{ts}  {provider:10s} {method:6s} {status} {outcome:25s} {duration}ms  {path}")


def _resolve_required_task_id(args: argparse.Namespace) -> str:
    """Resolve the ``task_id`` positional, or exit with a usage error.

    The positional is ``nargs="?"`` so the ``proj/task`` slash form
    parses as a single argument — which means a verb that *requires* a
    task ID can still reach dispatch with ``task_id is None`` (the user
    gave only the project). Surface that as an actionable usage error
    rather than crashing in prefix resolution on a ``None`` input.
    """
    pid = args.project_name
    if getattr(args, "task_id", None) is None:
        cmd = args.task_cmd
        raise SystemExit(
            f"Missing task ID — `terok task {cmd}` needs one.\n"
            f"  Usage: terok task {cmd} <project> <task_id>  (or <project>/<task_id>)\n"
            f"  List tasks: terok task list {pid}"
        )
    return resolve_task_id(pid, args.task_id)


def _dispatch_task_sub(args: argparse.Namespace) -> bool:
    """Dispatch ``task <subcommand>`` to the right handler."""
    if getattr(args, "assume_yes", False):
        os.environ[ASSUME_YES_ENV] = "1"
    # ``task run`` creates a new task (no task_id to resolve yet).
    if args.task_cmd == "run":
        _cmd_task_run(args)
        return True

    # ``task new`` (terokctl scripting surface) — same: no task_id yet.
    if args.task_cmd == "new":
        task_new(args.project_name, name=getattr(args, "name", None))
        return True

    pid = args.project_name
    require_project_exists(pid)
    # ``list`` carries no ``task_id`` positional (project-only); every other
    # verb here requires one and gets a clean error when it's missing.
    tid = _resolve_required_task_id(args) if hasattr(args, "task_id") else ""
    if args.task_cmd == "list":
        task_list(
            pid,
            status=getattr(args, "filter_status", None),
            mode=getattr(args, "filter_mode", None),
        )
    elif args.task_cmd == "attach":
        # terokctl-only: bring an existing task up in the chosen interactive mode.
        # Same setup gate as run/restart — attach can launch containers too.
        _setup_verdict_or_exit()
        ensure_task_running(
            pid,
            tid,
            mode=getattr(args, "mode", "cli"),
            unrestricted=_resolve_unrestricted(args),
        )
    elif args.task_cmd == "delete":
        result = task_delete(pid, tid)
        if result.warnings:
            for w in result.warnings:
                print(f"  Warning: {w}", file=sys.stderr)
            print(f"Deleted task {tid} (with warnings). Archive: terok task archive list {pid}")
        else:
            print(f"Deleted task {tid}. Archive: terok task archive list {pid}")
    elif args.task_cmd == "stop":
        task_stop(pid, tid, timeout=getattr(args, "timeout", None))
    elif args.task_cmd == "restart":
        _setup_verdict_or_exit()
        with tee_output("run", project=pid, task_id=tid):
            task_restart(pid, tid, fresh=args.recreate, recreate_if_needed=args.recreate_if_needed)
    elif args.task_cmd == "followup":
        _setup_verdict_or_exit()
        task_followup_headless(
            pid,
            tid,
            args.prompt,
            follow=not getattr(args, "no_follow", False),
        )
    elif args.task_cmd in ("mute", "unmute"):
        _cmd_task_mute(pid, tid, muted=args.task_cmd == "mute")
    elif args.task_cmd == "rename":
        task_rename(pid, tid, args.name)
    elif args.task_cmd == "status":
        task_status(pid, tid, verbose=getattr(args, "verbose", False))
    elif args.task_cmd == "revoke-credentials":
        _cmd_task_revoke_credentials(pid, tid)
    elif args.task_cmd == "audit-credentials":
        _cmd_task_audit_credentials(pid, tid, args)
    elif args.task_cmd == "logs":
        # Resolve streaming: CLI flag → config → default (True)
        if getattr(args, "no_stream", None):
            stream = False
        elif getattr(args, "stream", None):
            stream = True
        else:
            stream = _get_logs_partial_streaming()
        task_logs(
            pid,
            tid,
            LogViewOptions(
                follow=getattr(args, "follow", False),
                raw=getattr(args, "raw", False),
                tail=getattr(args, "tail", None),
                streaming=stream,
            ),
        )
    elif args.task_cmd == "archive":
        return _dispatch_archive_sub(args)
    else:
        return False
    return True


def _cmd_task_mute(project_name: str, task_id: str, *, muted: bool) -> None:
    """Mute or unmute a task's clearance prompts, worded as the TUI's ``m`` / ``M`` are.

    The task's own hub is told, by the short id the shield recorded; the
    result says what it holds now.  A warning — the task never started, it
    started with clearance off, or a mute left audit off — goes to stderr and
    exits 0: nothing failed.  An error — the hub did not answer, or kept the
    other state — exits 1.
    """
    from ...lib.api.clearance import set_task_prompts_muted

    result = set_task_prompts_muted(project_name, task_id, muted=muted)
    if result.severity == "information":
        print(result.message)
        return
    label = "Error" if result.severity == "error" else "Warning"
    print(f"{label}: {result.message}", file=sys.stderr)
    if result.severity == "error":
        raise SystemExit(1)


def _dispatch_archive_sub(args: argparse.Namespace) -> bool:
    """Dispatch ``task archive <subcommand>``."""
    if args.archive_cmd == "list":
        task_archive_list(args.project_name)
    elif args.archive_cmd == "logs":
        log_file = task_archive_logs(args.project_name, args.archive_id)
        if log_file is None:
            raise SystemExit(
                f"No archived logs found for prefix {args.archive_id!r}. "
                f"Use 'terok task archive list {args.project_name}' to see available archives."
            )
        color = supports_color()
        with log_file.open("r", encoding="utf-8", errors="replace", newline="\n") as f:
            for line in f:
                print(line if args.raw else sanitize_log_text(line, color=color), end="")
    else:
        return False
    return True
