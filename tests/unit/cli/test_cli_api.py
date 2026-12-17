# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""``terok api``: the method table on the command line of both surfaces."""

from __future__ import annotations

import json

import pytest

from terok.lib.api.methods import API_VERSION
from tests.testcli import run_cli


@pytest.mark.parametrize("prog", ["terok", "terokctl"])
def test_describe_names_the_interface_and_its_version(
    prog: str, capfd: pytest.CaptureFixture[str]
) -> None:
    run_cli("api", "describe", prog=prog)
    described = json.loads(capfd.readouterr().out)
    assert (described["interface"], described["version"]) == ("terok", API_VERSION)


def test_a_call_exits_with_the_code_of_its_error(capfd: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        run_cli("api", "call", "GetProject", '{"project": "nope"}')
    assert exited.value.code == 1
    assert json.loads(capfd.readouterr().out) == {
        "error": "ProjectNotFound",
        "message": "no project 'nope'",
        "parameters": {"project": "nope"},
    }


def test_an_unknown_method_is_a_call_error(capfd: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exited:
        run_cli("api", "call", "ListEverything")
    assert exited.value.code == 2
    assert json.loads(capfd.readouterr().out)["error"] == "MethodNotFound"
