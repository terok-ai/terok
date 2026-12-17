# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""``terok api`` — terok's method table for programs.

``terok api describe`` prints the methods, their schemas and errors, and the
API version.  ``terok api call <Method> '<json>'`` runs one method and
answers with JSON lines on stdout.  Both verbs come from
``terok_util.api.api_commands``; the table,
[`METHODS`][terok.lib.api.methods.METHODS], is imported only when one of
them runs.
"""

from __future__ import annotations

import argparse

from terok_util import CommandTree
from terok_util.api import api_commands

#: Where the method table lives, imported on first use.
_TABLE = "terok.lib.api.methods:METHODS"


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Mount the ``api`` verbs under terok's root parser."""
    CommandTree([api_commands(_TABLE)]).wire(subparsers)


def dispatch(args: argparse.Namespace) -> bool:  # noqa: ARG001 - the shared dispatcher signature
    """Leave the ``api`` verbs to the command-tree dispatch, which their parsers select."""
    return False
