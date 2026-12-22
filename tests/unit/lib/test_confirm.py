# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""A launch question is answered by the operator, by --yes, or by stopping; never by hanging."""

from __future__ import annotations

import socket
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from terok.lib.util import confirm
from terok.lib.util.confirm import (
    ASSUME_YES_ENV,
    QUESTION_FD_ENV,
    confirm_or_exit,
    encode_answer,
    encode_question,
    parse_answer,
    parse_question,
)


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch):
    """Make the question see a terminal (True) or a pipe (False)."""

    def _set(tty: bool) -> None:
        streams = SimpleNamespace(isatty=lambda: tty)
        monkeypatch.setattr(confirm, "sys", SimpleNamespace(stdin=streams, stdout=streams))

    monkeypatch.delenv(ASSUME_YES_ENV, raising=False)
    monkeypatch.delenv(QUESTION_FD_ENV, raising=False)
    return _set


@pytest.mark.parametrize("value", ["1", "true", "YES"])
def test_assume_yes_answers_without_asking(
    terminal, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    terminal(False)
    monkeypatch.setenv(ASSUME_YES_ENV, value)
    with patch("builtins.input") as ask:
        confirm_or_exit("Go on?", hint="stopped")
    ask.assert_not_called()


def test_without_a_terminal_the_launch_stops_with_the_hint(terminal) -> None:
    terminal(False)
    with patch("builtins.input") as ask, pytest.raises(SystemExit, match="^stopped$"):
        confirm_or_exit("Go on?", hint="stopped")
    ask.assert_not_called()


@pytest.mark.parametrize(
    ("answer", "proceeds"), [("y", True), ("Yes", True), ("", False), ("n", False)]
)
def test_the_terminal_answer_decides(terminal, answer: str, proceeds: bool) -> None:
    terminal(True)
    with patch("builtins.input", return_value=answer):
        if proceeds:
            confirm_or_exit("Go on?", hint="stopped")
        else:
            with pytest.raises(SystemExit, match="^stopped$"):
                confirm_or_exit("Go on?", hint="stopped")


def test_a_closed_stdin_counts_as_no(terminal) -> None:
    terminal(True)
    with (
        patch("builtins.input", side_effect=EOFError),
        pytest.raises(SystemExit, match="^stopped$"),
    ):
        confirm_or_exit("Go on?", hint="stopped")


# ── the TUI's private connection ──────────────────────────────────────


@pytest.fixture
def tui(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., list[str]]]:
    """Hand this process a TUI connection that sends *replies*, one per question asked."""
    monkeypatch.delenv(ASSUME_YES_ENV, raising=False)
    asker, answerer = socket.socketpair()
    monkeypatch.setenv(QUESTION_FD_ENV, str(asker.fileno()))
    asked: list[str] = []
    serving: list[threading.Thread] = []

    def _answer(*replies: bytes) -> list[str]:
        def serve() -> None:
            with answerer, answerer.makefile("rwb") as wire:
                for reply in replies:
                    asked.append(parse_question(wire.readline()))
                    wire.write(reply)
                    wire.flush()

        serving.append(threading.Thread(target=serve, daemon=True))
        serving[-1].start()
        return asked

    yield _answer
    for thread in serving:
        thread.join(timeout=5)
    asker.close()


@pytest.mark.parametrize("yes", [True, False])
def test_the_tui_answer_decides(tui, capsys: pytest.CaptureFixture[str], yes: bool) -> None:
    """The question waits for the operator; the log shows what it waited for."""
    asked = tui(encode_answer(yes))
    if yes:
        confirm_or_exit("Go on?", hint="stopped")
    else:
        with pytest.raises(SystemExit, match="^stopped$"):
            confirm_or_exit("Go on?", hint="stopped")
    assert asked == ["Go on?"]
    assert "Go on?" in capsys.readouterr().out


def test_the_connection_serves_every_question(tui) -> None:
    """Asking leaves the inherited connection open for the next question."""
    asked = tui(encode_answer(True), encode_answer(True))
    confirm_or_exit("First?", hint="stopped")
    confirm_or_exit("Second?", hint="stopped")
    assert asked == ["First?", "Second?"]


@pytest.mark.parametrize(
    "replies", [(), (b'{"yes": "true"}\n',), (b"yes\n",)], ids=["hang-up", "string", "bare"]
)
def test_no_clear_answer_is_a_no(
    tui, capsys: pytest.CaptureFixture[str], replies: tuple[bytes, ...]
) -> None:
    """A TUI that goes away or replies anything but a yes/no flag stops the launch."""
    tui(*replies)
    with pytest.raises(SystemExit, match="^stopped$"):
        confirm_or_exit("Go on?", hint="stopped")
    assert "Cannot ask the TUI" in capsys.readouterr().err


@pytest.mark.parametrize("channel", ["file", "not-a-number"])
def test_a_connection_that_is_not_there_is_a_no(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, channel: str
) -> None:
    """An inherited variable without its socket, as in a stray subprocess, never proceeds."""
    monkeypatch.delenv(ASSUME_YES_ENV, raising=False)
    with (tmp_path / "plain").open("w") as plain:
        monkeypatch.setenv(QUESTION_FD_ENV, str(plain.fileno()) if channel == "file" else channel)
        with pytest.raises(SystemExit, match="^stopped$"):
            confirm_or_exit("Go on?", hint="stopped")


def test_questions_and_answers_round_trip() -> None:
    """Each side reads exactly what the other frames."""
    assert parse_question(encode_question("Launch [x]?\nreally")) == "Launch [x]?\nreally"
    assert parse_answer(encode_answer(False)) is False


@pytest.mark.parametrize("frame", [b"", b"[]\n", b'{"yes": true}\n', b'{"question": 1}\n'])
def test_anything_but_a_question_is_refused(frame: bytes) -> None:
    """The TUI never shows a frame that is not a question."""
    with pytest.raises(ValueError):
        parse_question(frame)
