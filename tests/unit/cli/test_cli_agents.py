# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for the ``terok agents`` CLI subcommand group.

Verbs are :code:`list` and :code:`set` — the dispatcher routes via the
``agents_cmd`` slot the subparser fills.  ``set`` validates against the
roster before delegating the write to the executor's adapter.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from terok.cli.commands import agents


def _ns_list(*, all_flag: bool = False) -> argparse.Namespace:
    """Namespace shaped as ``terok agents list`` post-parse."""
    return argparse.Namespace(cmd="agents", agents_cmd="list", **{"all": all_flag})


def _ns_set(selection: str | None = None) -> argparse.Namespace:
    """Namespace shaped as ``terok agents set [SELECTION]`` post-parse."""
    return argparse.Namespace(cmd="agents", agents_cmd="set", selection=selection)


def _ns_dir(agent: str | None = None) -> argparse.Namespace:
    """Namespace shaped as ``terok agents dir [AGENT]`` post-parse."""
    return argparse.Namespace(cmd="agents", agents_cmd="dir", agent=agent)


def _fake_roster(
    *,
    agent_names: tuple[str, ...] = ("claude", "codex"),
    all_names: tuple[str, ...] = ("claude", "codex", "gh"),
    labels: dict[str, str] | None = None,
) -> SimpleNamespace:
    """Stand-in for [`AgentRoster`][terok.lib.integrations.executor.AgentRoster] reading what the dispatcher needs."""
    if labels is None:
        labels = {"claude": "Anthropic Claude", "codex": "OpenAI Codex", "gh": "GitHub CLI"}
    agents = {
        name: SimpleNamespace(
            label=labels.get(name, name),
            protocol=None,
            provider_binding=SimpleNamespace(default=name),
        )
        for name in agent_names
    }
    auth_providers = {
        name: SimpleNamespace(label=labels.get(name, name))
        for name in all_names
        if name not in agents
    }

    def _resolve(_selection: object) -> tuple[str, ...]:
        return agent_names

    def _parse(raw: str) -> str:
        return raw or "all"

    def _prompt() -> str:
        try:
            raw = input("[all]: ").strip()
        except EOFError as exc:
            raise SystemExit("non-interactive") from exc
        return raw or "all"

    roster = SimpleNamespace(
        agent_names=agent_names,
        all_names=all_names,
        agents=agents,
        providers={},
        auth_providers=auth_providers,
        installs={name: object() for name in all_names},
        resolve_selection=_resolve,
        parse_selection=staticmethod(_parse),
        prompt_selection=_prompt,
    )

    def _validate(raw: str) -> None:
        # Look up resolve_selection through the namespace so tests that
        # rebind ``roster.resolve_selection = lambda …: raise …`` exercise
        # the failure path the production ``validate_selection`` mirrors.
        try:
            roster.resolve_selection(_parse(raw))
        except ValueError as exc:
            import sys

            print(f"Invalid agent selection: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc

    roster.validate_selection = _validate
    return roster


# ── dispatcher routing ────────────────────────────────────────────────


def test_dispatch_returns_false_for_other_cmds() -> None:
    """The dispatcher must let unrelated commands fall through."""
    assert agents.dispatch(argparse.Namespace(cmd="not-agents")) is False


def test_dispatch_bare_agents_prints_group_help(capsys: pytest.CaptureFixture[str]) -> None:
    """``terok agents`` with no subverb prints the group's usage to stderr."""
    ns = argparse.Namespace(cmd="agents", agents_cmd=None)
    assert agents.dispatch(ns) is True
    err = capsys.readouterr().err
    assert "list" in err
    assert "set" in err


# ── list ──────────────────────────────────────────────────────────────


def test_list_prints_agents_only_by_default(capsys: pytest.CaptureFixture[str]) -> None:
    """Default invocation prints only agent rows, not tool entries."""
    with patch("terok.lib.integrations.executor.AgentRoster.shared", return_value=_fake_roster()):
        assert agents.dispatch(_ns_list()) is True
    out = capsys.readouterr().out
    assert "claude" in out
    assert "codex" in out
    assert "gh" not in out  # tool entry hidden behind --all


def test_list_includes_tool_entries_with_all_flag(capsys: pytest.CaptureFixture[str]) -> None:
    """``--all`` widens the listing to include tool / sidecar entries."""
    with patch("terok.lib.integrations.executor.AgentRoster.shared", return_value=_fake_roster()):
        agents.dispatch(_ns_list(all_flag=True))
    out = capsys.readouterr().out
    assert "claude" in out
    assert "gh" in out


def test_list_classifies_runtime_endpoints_separately(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The list separates installable harnesses from runtime endpoints."""
    names = ("opencode", "blablador", "example", "gh")
    roster = _fake_roster(agent_names=("opencode",), all_names=names, labels={})
    roster.agents["opencode"] = SimpleNamespace(
        label="OpenCode",
        protocol="openai-chat",
        provider_binding=None,
    )
    roster.providers = {
        "blablador": SimpleNamespace(serves={"openai-chat": "/v1"}),
        "example": SimpleNamespace(serves={"openai-chat": "/v1"}),
    }
    roster.installs = {name: object() for name in ("opencode", "blablador", "gh")}
    roster.auth_providers.update(
        {
            "blablador": SimpleNamespace(label="Helmholtz Blablador"),
            "example": SimpleNamespace(label="Example AI"),
        }
    )

    with patch("terok.lib.integrations.executor.AgentRoster.shared", return_value=roster):
        agents.dispatch(_ns_list(all_flag=True))

    out = capsys.readouterr().out
    assert out.splitlines()[0].split() == ["NAME", "TYPE", "LABEL"]
    rows = {
        columns[0]: columns[1]
        for line in out.splitlines()
        if len(columns := line.split(maxsplit=2)) == 3 and columns[0] in names
    }
    assert rows == {
        "blablador": "harness",
        "gh": "tool",
        "opencode": "harness",
        "example": "endpoint",
    }
    assert "Select LLM endpoint providers with --provider" in out
    assert "Do not add LLM endpoint providers to image.agents" in out


def test_list_renders_label_alongside_name(capsys: pytest.CaptureFixture[str]) -> None:
    """The output table carries each agent's human-readable label."""
    with patch("terok.lib.integrations.executor.AgentRoster.shared", return_value=_fake_roster()):
        agents.dispatch(_ns_list())
    out = capsys.readouterr().out
    assert "Anthropic Claude" in out
    assert "OpenAI Codex" in out


def test_list_handles_empty_roster(capsys: pytest.CaptureFixture[str]) -> None:
    """An empty roster prints an explanatory line on stderr instead of an empty table."""
    empty = _fake_roster(agent_names=(), all_names=())
    with patch("terok.lib.integrations.executor.AgentRoster.shared", return_value=empty):
        assert agents.dispatch(_ns_list()) is True
    err = capsys.readouterr().err
    assert "No agents registered" in err


def test_list_falls_back_to_auth_provider_label(capsys: pytest.CaptureFixture[str]) -> None:
    """The list gets the label from ``auth_providers`` when ``agents`` has no entry."""
    roster = _fake_roster(agent_names=("kisski",), all_names=("kisski",), labels={})
    roster.agents = {}
    roster.auth_providers = {"kisski": SimpleNamespace(label="KISSKI AcademicCloud")}
    with patch("terok.lib.integrations.executor.AgentRoster.shared", return_value=roster):
        agents.dispatch(_ns_list())
    assert "KISSKI AcademicCloud" in capsys.readouterr().out


def test_list_falls_back_to_name_when_no_label(capsys: pytest.CaptureFixture[str]) -> None:
    """An agent in neither providers nor auth_providers shows the bare name as label."""
    roster = _fake_roster(agent_names=("nolabel",), all_names=("nolabel",), labels={})
    roster.agents = {}
    roster.auth_providers = {}
    with patch("terok.lib.integrations.executor.AgentRoster.shared", return_value=roster):
        agents.dispatch(_ns_list())
    assert "nolabel" in capsys.readouterr().out


# ── set ───────────────────────────────────────────────────────────────


def test_set_writes_selection_after_validation(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A valid selection passes through validation and lands in config.yml."""
    target = tmp_path / "config.yml"
    with (
        patch("terok.lib.integrations.executor.AgentRoster.shared", return_value=_fake_roster()),
        patch(
            "terok.lib.integrations.executor.AgentRoster.parse_selection",
            side_effect=lambda raw: raw,
        ),
        patch(
            "terok.lib.integrations.executor.ExecutorConfigView.set_image_agents",
            side_effect=lambda raw: target,
        ) as write_mock,
    ):
        assert agents.dispatch(_ns_set("claude,codex")) is True
    write_mock.assert_called_once_with("claude,codex")
    out = capsys.readouterr().out
    assert "claude,codex" in out
    assert str(target) in out


def test_set_rejects_unknown_agent(capsys: pytest.CaptureFixture[str]) -> None:
    """``resolve_selection`` raising ValueError → SystemExit(2), nothing written."""
    roster = _fake_roster()
    roster.resolve_selection = lambda _sel: (_ for _ in ()).throw(
        ValueError("Unknown roster entries: foo"),
    )
    with (
        patch("terok.lib.integrations.executor.AgentRoster.shared", return_value=roster),
        patch(
            "terok.lib.integrations.executor.AgentRoster.parse_selection",
            side_effect=lambda raw: raw,
        ),
        patch("terok.lib.integrations.executor.ExecutorConfigView.set_image_agents") as write_mock,
        pytest.raises(SystemExit) as excinfo,
    ):
        agents.dispatch(_ns_set("foo"))
    assert excinfo.value.code == 2
    write_mock.assert_not_called()
    assert "Invalid agent selection" in capsys.readouterr().err


def test_set_prompts_when_no_argument(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``set`` with no positional → interactive prompt; empty input defaults to ``all``."""
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")
    target = tmp_path / "config.yml"
    with (
        patch("terok.lib.integrations.executor.AgentRoster.shared", return_value=_fake_roster()),
        patch(
            "terok.lib.integrations.executor.AgentRoster.parse_selection",
            side_effect=lambda raw: raw,
        ),
        patch(
            "terok.lib.integrations.executor.ExecutorConfigView.set_image_agents",
            side_effect=lambda raw: target,
        ) as write_mock,
    ):
        agents.dispatch(_ns_set(None))
    write_mock.assert_called_once_with("all")


# ── dir ───────────────────────────────────────────────────────────────


def test_dir_prints_mounts_root(capsys: pytest.CaptureFixture[str]) -> None:
    """``terok agents dir`` prints the shared mounts directory (tmp-isolated)."""
    assert agents.dispatch(_ns_dir()) is True
    assert capsys.readouterr().out.strip().endswith("mounts")


def test_dir_prints_agent_config_subdir(capsys: pytest.CaptureFixture[str]) -> None:
    """``terok agents dir AGENT`` resolves the agent's config-mount subdir from the roster."""
    roster = _fake_roster()
    roster.auth_providers = {"claude": SimpleNamespace(host_dir_name="_claude-config")}
    with patch("terok.lib.integrations.executor.AgentRoster.shared", return_value=roster):
        assert agents.dispatch(_ns_dir("claude")) is True
    out = capsys.readouterr().out.strip()
    assert out.endswith("_claude-config")
    assert "mounts" in out


def test_dir_of_a_project_with_its_own_folders(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--project`` prints the directory that project's tasks mount, ready to be filled."""
    project = SimpleNamespace(
        credentials_scope="shared-login",
        credential_set="default",
        project_mounts_dir=tmp_path / "mine" / "mounts",
    )
    args = argparse.Namespace(cmd="agents", agents_cmd="dir", agent=None, project="mine")
    with patch("terok.lib.core.projects.load_project", return_value=project):
        assert agents.dispatch(args) is True
    printed = Path(capsys.readouterr().out.strip())
    assert printed == project.project_mounts_dir
    assert printed.is_dir()


def test_dir_rejects_unknown_agent(capsys: pytest.CaptureFixture[str]) -> None:
    """An agent with no config mount exits 2 and lists the ones that have one."""
    roster = _fake_roster()
    roster.auth_providers = {"claude": SimpleNamespace(host_dir_name="_claude-config")}
    with (
        patch("terok.lib.integrations.executor.AgentRoster.shared", return_value=roster),
        pytest.raises(SystemExit) as excinfo,
    ):
        agents.dispatch(_ns_dir("bogus"))
    assert excinfo.value.code == 2
    err = capsys.readouterr().err
    assert "Unknown agent" in err
    assert "claude" in err


# ── registration ──────────────────────────────────────────────────────


def test_register_creates_group_with_list_and_set() -> None:
    """``register`` wires the ``agents`` group with both subverbs."""
    parser = argparse.ArgumentParser()
    agents.register(parser.add_subparsers(dest="cmd"))

    parsed_list = parser.parse_args(["agents", "list", "--all"])
    assert parsed_list.cmd == "agents"
    assert parsed_list.agents_cmd == "list"
    assert parsed_list.all is True

    parsed_set = parser.parse_args(["agents", "set", "claude,vibe"])
    assert parsed_set.cmd == "agents"
    assert parsed_set.agents_cmd == "set"
    assert parsed_set.selection == "claude,vibe"

    parsed_bare_set = parser.parse_args(["agents", "set"])
    assert parsed_bare_set.selection is None

    parsed_dir = parser.parse_args(["agents", "dir", "claude"])
    assert parsed_dir.agents_cmd == "dir"
    assert parsed_dir.agent == "claude"
    assert parser.parse_args(["agents", "dir"]).agent is None
