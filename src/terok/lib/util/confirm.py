# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""One yes-or-no question before a launch proceeds, with an answer for unattended runs.

A background action of the TUI asks on a private connection that the TUI
opened for that action alone; ``TEROK_QUESTION_FD`` names its inherited
file descriptor.  The exchange is one JSON line each way: the action
sends ``{"question": "..."}``, the TUI replies ``{"yes": true}`` or
``{"yes": false}``.
"""

from __future__ import annotations

import json
import os
import socket
import sys

ASSUME_YES_ENV = "TEROK_ASSUME_YES"
"""Set by ``--yes``: every launch question on the way answers itself."""

QUESTION_FD_ENV = "TEROK_QUESTION_FD"
"""Set for a TUI background action: the inherited socket on which its questions are answered."""


def confirm_or_exit(question: str, *, hint: str) -> None:
    """Ask *question*; proceed on yes, stop with *hint* otherwise.

    ``TEROK_ASSUME_YES`` answers yes without asking.  Otherwise the
    question goes to the TUI that runs this action in the background,
    else to an interactive terminal.  With neither, the launch stops:
    a script never hangs on a prompt and never proceeds by accident.
    """
    if os.environ.get(ASSUME_YES_ENV, "").strip().lower() in ("1", "true", "yes"):
        return
    if not _answered_yes(question):
        raise SystemExit(hint)


def confirm_shared_write(question: str) -> None:
    """Require an explicit answer; launch-wide --yes does not cover shared writes."""
    if not _answered_yes(question):
        raise SystemExit(f"{question} No host-wide changes made.")


def _answered_yes(question: str) -> bool:
    """Ask the TUI that runs this action, else the terminal; no way to ask is a no."""
    if (channel := os.environ.get(QUESTION_FD_ENV)) is not None:
        return _ask_tui(channel, question)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return False
    try:
        answer = input(f"{question} [y/N] ").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def _ask_tui(channel: str, question: str) -> bool:
    """Put *question* on the TUI's connection and wait for its answer.

    The action's log shows the question too.  A connection that is not
    there, or a malformed reply, is a no.
    """
    print(question, flush=True)
    try:
        # fromfd duplicates the descriptor: a later question finds it open.
        with (
            socket.fromfd(int(channel), socket.AF_UNIX, socket.SOCK_STREAM) as tui,
            tui.makefile("rwb") as wire,
        ):
            wire.write(encode_question(question))
            wire.flush()
            return parse_answer(wire.readline())
    except (OSError, ValueError) as exc:
        print(f"Cannot ask the TUI: {exc}", file=sys.stderr)
        return False


def encode_question(question: str) -> bytes:
    """Frame *question* for the TUI."""
    return (json.dumps({"question": question}) + "\n").encode()


def parse_question(line: bytes) -> str:
    """Read a framed question; raise [`ValueError`][ValueError] on anything else."""
    match json.loads(line):
        case {"question": str(question)}:
            return question
    raise ValueError(f"not a question: {line!r}")


def encode_answer(yes: bool) -> bytes:
    """Frame the operator's answer for the asking action."""
    return (json.dumps({"yes": yes}) + "\n").encode()


def parse_answer(line: bytes) -> bool:
    """Read a framed answer; raise [`ValueError`][ValueError] on anything else, EOF included."""
    match json.loads(line):
        case {"yes": bool(yes)}:
            return yes
    raise ValueError(f"not an answer: {line!r}")
