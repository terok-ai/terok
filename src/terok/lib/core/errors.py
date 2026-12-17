# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Errors terok promises to its callers.

Each derives from [`TerokError`][terok.lib.core.errors.TerokError], an
``terok_util.ApiError``: a stable name, structured
parameters and an exit code, so the human commands and ``terok api call``
report it alike.  Library code that still ends with ``SystemExit`` moves to
these errors one call at a time.
"""

from __future__ import annotations

from terok_util import ApiError


class TerokError(ApiError):
    """Base of the errors terok's methods promise."""


class ProjectNotFoundError(TerokError):
    """No project of that name."""


class TaskNotFoundError(TerokError):
    """The project has no task of that id."""


class ContainerRuntimeUnavailableError(TerokError):
    """podman did not answer, so live task states are unknown; try again."""
