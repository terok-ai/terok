# SPDX-FileCopyrightText: 2025 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for the terok-web serve entry point."""

from __future__ import annotations

import argparse
import os
import stat
import sys
from pathlib import Path
from unittest import mock

import pytest

from terok.tui.serve import (
    _bootstrap_password,
    _hash_password,
    _load_password_record,
    _save_password,
    _valid_port,
    _verify_password,
    main,
)


class TestValidPort:
    """Tests for port validation."""

    @pytest.mark.parametrize("value", ["1", "80", "8566", "65535"])
    def test_accepts_valid_ports(self, value: str) -> None:
        """Valid port numbers are returned as integers."""
        assert _valid_port(value) == int(value)

    @pytest.mark.parametrize("value", ["0", "-1", "65536", "99999"])
    def test_rejects_out_of_range(self, value: str) -> None:
        """Out-of-range port numbers raise ArgumentTypeError with descriptive message."""
        with pytest.raises(argparse.ArgumentTypeError, match="must be between 1 and 65535"):
            _valid_port(value)

    @pytest.mark.parametrize("value", ["abc", "", "12.5"])
    def test_rejects_non_integer(self, value: str) -> None:
        """Non-integer strings raise ArgumentTypeError with descriptive message."""
        with pytest.raises(argparse.ArgumentTypeError, match="must be an integer"):
            _valid_port(value)


class TestMain:
    """Tests for the main entry point."""

    def test_missing_textual_serve_exits(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
    ) -> None:
        """When textual-serve is not installed, the serve path prints guidance and exits."""
        monkeypatch.setitem(sys.modules, "textual_serve", None)
        monkeypatch.setitem(sys.modules, "textual_serve.server", None)
        monkeypatch.setattr("sys.argv", ["terok-web"])
        monkeypatch.setenv("TEROK_CONFIG_DIR", str(tmp_path))
        with pytest.raises(SystemExit, match="1"):
            main()
        captured = capsys.readouterr()
        assert "textual-serve" in captured.err
        assert "pip install textual-serve" in captured.err

    def test_set_password_runs_without_textual_serve(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """``--set-password`` must not require textual-serve to be importable."""
        import terok.tui.serve as serve_mod

        monkeypatch.setitem(sys.modules, "textual_serve", None)
        monkeypatch.setitem(sys.modules, "textual_serve.server", None)
        monkeypatch.setattr("sys.argv", ["terok-web", "--set-password"])
        monkeypatch.setenv("TEROK_CONFIG_DIR", str(tmp_path))
        monkeypatch.setattr(serve_mod, "_prompt_password", lambda: "picked-by-user")
        main()
        record = _load_password_record(tmp_path / "serve.password")
        assert record is not None and _verify_password("picked-by-user", record)

    def test_server_created_with_defaults(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Server is instantiated with default host and port when no args given."""
        mock_server_instance = mock.MagicMock()
        mock_server_cls = mock.MagicMock(return_value=mock_server_instance)

        server_mod = mock.MagicMock()
        server_mod.Server = mock_server_cls

        monkeypatch.setitem(sys.modules, "textual_serve", mock.MagicMock())
        monkeypatch.setitem(sys.modules, "textual_serve.server", server_mod)
        monkeypatch.setattr("sys.argv", ["terok-web"])
        monkeypatch.setenv("TEROK_CONFIG_DIR", str(tmp_path))

        main()

        mock_server_cls.assert_called_once_with(
            "terok-tui", host="localhost", port=8566, public_url=None
        )
        mock_server_instance.serve.assert_called_once()

    def test_server_created_with_custom_args(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Server respects --host and --port arguments."""
        mock_server_instance = mock.MagicMock()
        mock_server_cls = mock.MagicMock(return_value=mock_server_instance)

        server_mod = mock.MagicMock()
        server_mod.Server = mock_server_cls

        monkeypatch.setitem(sys.modules, "textual_serve", mock.MagicMock())
        monkeypatch.setitem(sys.modules, "textual_serve.server", server_mod)
        monkeypatch.setattr("sys.argv", ["terok-web", "--host", "0.0.0.0", "--port", "9000"])
        monkeypatch.setenv("TEROK_CONFIG_DIR", str(tmp_path))
        monkeypatch.setenv("TEROK_ALLOW_CLEARTEXT", "1")

        main()

        mock_server_cls.assert_called_once_with(
            "terok-tui", host="0.0.0.0", port=9000, public_url=None
        )
        mock_server_instance.serve.assert_called_once()

    def test_non_loopback_bind_is_refused_without_the_opt_in(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Basic auth beyond loopback is plain text; without the opt-in nothing listens."""
        mock_server_cls = mock.MagicMock()
        server_mod = mock.MagicMock()
        server_mod.Server = mock_server_cls

        monkeypatch.setitem(sys.modules, "textual_serve", mock.MagicMock())
        monkeypatch.setitem(sys.modules, "textual_serve.server", server_mod)
        monkeypatch.setattr("sys.argv", ["terok-web", "--host", "0.0.0.0"])
        monkeypatch.setenv("TEROK_CONFIG_DIR", str(tmp_path))
        monkeypatch.delenv("TEROK_ALLOW_CLEARTEXT", raising=False)

        with pytest.raises(SystemExit, match="TEROK_ALLOW_CLEARTEXT"):
            main()

        mock_server_cls.assert_not_called()


class TestPasswordHashing:
    """Tests for the scrypt password storage and verify pipeline."""

    def test_hash_roundtrip(self) -> None:
        """A password verifies against its own hash and fails on a mismatch."""
        record = _hash_password("hunter2")
        assert record.startswith("scrypt$")
        assert _verify_password("hunter2", record)
        assert not _verify_password("hunter3", record)

    def test_hash_is_salted(self) -> None:
        """Hashing the same password twice produces different records."""
        first, second = _hash_password("same"), _hash_password("same")
        assert first != second

    def test_verify_rejects_garbage(self) -> None:
        """Malformed records never verify."""
        assert not _verify_password("x", "not-a-record")
        assert not _verify_password("x", "scrypt$bogus")
        assert not _verify_password("x", "scrypt$1$1$1$!!!$!!!")

    def test_file_roundtrip(self, tmp_path: Path) -> None:
        """Written files come back as the original record and are mode 0600."""
        path = tmp_path / "pw"
        _save_password(path, "s3cret")
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        record = _load_password_record(path)
        assert record is not None and _verify_password("s3cret", record)

    def test_read_missing_returns_none(self, tmp_path: Path) -> None:
        """Reading a non-existent path returns ``None`` (not an error)."""
        assert _load_password_record(tmp_path / "nope") is None

    def test_read_rejects_loose_perms(self, tmp_path: Path) -> None:
        """A 0644 password file is refused on load."""
        path = tmp_path / "pw"
        _save_password(path, "s3cret")
        os.chmod(path, 0o644)
        from terok.tui.serve import _PasswordRecordRefused

        with pytest.raises(_PasswordRecordRefused, match="mode "):
            _load_password_record(path)


class TestBootstrap:
    """Tests for first-launch password minting and reuse."""

    @staticmethod
    def _strip_ansi(text: str) -> str:
        import re

        return re.sub(r"\x1b\[[0-9;]*m", "", text)

    @classmethod
    def _extract_printed_password(cls, err: str) -> str:
        for raw in err.splitlines():
            line = cls._strip_ansi(raw)
            if "Password:" in line:
                return line.split("Password:", 1)[1].strip().rstrip("|").strip()
        raise AssertionError(f"Password row not found in banner:\n{err}")

    def test_first_launch_mints_and_prints(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """On first launch a random password is generated, printed, and stored."""
        path = tmp_path / "serve.password"
        stored = _bootstrap_password(path)
        assert stored.startswith("scrypt$")
        err = capsys.readouterr().err
        password = self._extract_printed_password(err)
        assert _verify_password(password, stored)
        # Banner is framed with plain ASCII (works regardless of TTY).
        assert "+--" in err and "--+" in err

    def test_banner_colours_username_and_password_when_supported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """When the stream supports ANSI, the username and password values get red codes."""
        import terok.tui.serve as serve_mod

        monkeypatch.setattr(serve_mod, "supports_color", lambda: True)
        stored = _bootstrap_password(tmp_path / "pw")
        err = capsys.readouterr().err
        assert "\x1b[31m" in err
        # The value on the Password row starts with the red ANSI escape.
        pw_row = next(line for line in err.splitlines() if "Password:" in line)
        assert "\x1b[31m" in pw_row
        # Hash is still valid, independent of colour.
        password = self._extract_printed_password(err)
        assert _verify_password(password, stored)

    def test_banner_frame_lines_align(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Every framed line is the same visible width — ANSI doesn't widen the frame."""
        _bootstrap_password(tmp_path / "pw")
        err = capsys.readouterr().err
        framed = [
            self._strip_ansi(line) for line in err.splitlines() if line.startswith(("+", "|"))
        ]
        widths = {len(line) for line in framed}
        assert len(widths) == 1, f"frame rows have uneven widths: {widths!r}\n{framed!r}"

    def test_second_launch_reuses_hash(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Subsequent launches reuse the hash without reprinting the plaintext."""
        path = tmp_path / "serve.password"
        _bootstrap_password(path)  # first launch mints + prints
        first_err = capsys.readouterr().err
        password = self._extract_printed_password(first_err)

        second = _bootstrap_password(path)
        second_err = capsys.readouterr().err
        assert second.startswith("scrypt$")
        # Critical: the plaintext must not leak again, even partially.
        assert password not in self._strip_ansi(second_err)
        assert "Password:" not in second_err


@pytest.fixture
def password_file(tmp_path: Path) -> Path:
    """A stored record for the password ``secret``."""
    from terok.tui.serve import _save_password

    path = tmp_path / "serve.password"
    _save_password(path, "secret")
    return path


def _basic(password: str) -> dict[str, str]:
    from base64 import b64encode

    return {"Authorization": "Basic " + b64encode(f"terok:{password}".encode()).decode()}


async def _no_content(_request: object) -> object:
    from aiohttp import web

    return web.Response(status=204)


class TestBasicAuthMiddleware:
    """Tests for the basic-auth aiohttp middleware."""

    async def test_rejects_without_credentials(self, password_file: Path) -> None:
        """A request without Authorization gets a 401 + Basic challenge."""
        from aiohttp.test_utils import make_mocked_request

        from terok.tui.serve import _basic_auth_middleware

        mw = _basic_auth_middleware(password_file, None)
        req = make_mocked_request("GET", "/")
        resp = await mw(req, lambda _: None)
        assert resp.status == 401
        assert "Basic" in resp.headers["WWW-Authenticate"]

    async def test_accepts_correct_credentials(self, password_file: Path) -> None:
        """Valid Basic auth passes through to the inner handler."""
        from aiohttp.test_utils import make_mocked_request

        from terok.tui.serve import _basic_auth_middleware

        mw = _basic_auth_middleware(password_file, None)
        req = make_mocked_request("GET", "/", headers=_basic("secret"))
        resp = await mw(req, _no_content)
        assert resp.status == 204

    async def test_rejects_wrong_password(self, password_file: Path) -> None:
        """Wrong password still yields a 401 rather than passing through."""
        from aiohttp.test_utils import make_mocked_request

        from terok.tui.serve import _basic_auth_middleware

        mw = _basic_auth_middleware(password_file, None)
        req = make_mocked_request("GET", "/", headers=_basic("wrong"))
        resp = await mw(req, lambda _: None)
        assert resp.status == 401

    async def test_new_password_applies_without_a_restart(self, password_file: Path) -> None:
        """``--set-password`` rewrites the record; the running gateway follows on the next request."""
        from aiohttp.test_utils import make_mocked_request

        from terok.tui.serve import _basic_auth_middleware, _save_password

        mw = _basic_auth_middleware(password_file, None)
        _save_password(password_file, "rotated")
        old = await mw(make_mocked_request("GET", "/", headers=_basic("secret")), _no_content)
        new = await mw(make_mocked_request("GET", "/", headers=_basic("rotated")), _no_content)
        assert (old.status, new.status) == (401, 204)

    async def test_a_loose_record_fails_the_request_not_the_gateway(
        self, password_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A chmod gone wrong on the record yields 401s and a stderr line, not a dead server."""
        from aiohttp.test_utils import make_mocked_request

        from terok.tui.serve import _basic_auth_middleware

        mw = _basic_auth_middleware(password_file, None)
        os.chmod(password_file, 0o644)
        resp = await mw(make_mocked_request("GET", "/", headers=_basic("secret")), _no_content)
        assert resp.status == 401
        assert "Refusing to read" in capsys.readouterr().err

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
    async def test_an_unreadable_record_fails_the_request_not_the_gateway(
        self, password_file: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A record the gateway may not open answers 401 with a stderr line, not a 500."""
        from aiohttp.test_utils import make_mocked_request

        from terok.tui.serve import _basic_auth_middleware

        mw = _basic_auth_middleware(password_file, None)
        os.chmod(password_file, 0o000)
        resp = await mw(make_mocked_request("GET", "/", headers=_basic("secret")), _no_content)
        assert resp.status == 401
        assert "Cannot read" in capsys.readouterr().err

    async def test_missing_record_fails_closed(self, password_file: Path) -> None:
        """No record on disk means nobody authenticates, not everybody."""
        from aiohttp.test_utils import make_mocked_request

        from terok.tui.serve import _basic_auth_middleware

        mw = _basic_auth_middleware(password_file, None)
        password_file.unlink()
        resp = await mw(make_mocked_request("GET", "/", headers=_basic("secret")), _no_content)
        assert resp.status == 401


_UPGRADE = {"Upgrade": "websocket", "Connection": "Upgrade", "Host": "localhost:8566"}


class TestWebSocketOrigin:
    """A WebSocket handshake carries cached credentials from any page; only our own page may open one."""

    async def test_cross_origin_upgrade_is_refused_despite_credentials(
        self, password_file: Path
    ) -> None:
        from aiohttp.test_utils import make_mocked_request

        from terok.tui.serve import _basic_auth_middleware

        mw = _basic_auth_middleware(password_file, None)
        headers = {**_UPGRADE, "Origin": "http://evil.example", **_basic("secret")}
        resp = await mw(make_mocked_request("GET", "/ws", headers=headers), _no_content)
        assert resp.status == 403

    @pytest.mark.parametrize(
        ("public_url", "origin"),
        [
            (None, "http://localhost:8566"),
            (None, "http://LOCALHOST:8566"),
            ("https://tui.example.org", "https://tui.example.org"),
            ("https://tui.example.org:443", "https://tui.example.org"),
            ("https://tui.example.org", "https://tui.example.org:443"),
        ],
        ids=["own-host", "case-insensitive", "advertised-proxy", "explicit-443", "origin-443"],
    )
    async def test_own_origin_upgrade_passes(
        self, password_file: Path, public_url: str | None, origin: str
    ) -> None:
        from aiohttp.test_utils import make_mocked_request

        from terok.tui.serve import _basic_auth_middleware

        mw = _basic_auth_middleware(password_file, public_url)
        headers = {**_UPGRADE, "Origin": origin, **_basic("secret")}
        resp = await mw(make_mocked_request("GET", "/ws", headers=headers), _no_content)
        assert resp.status == 204

    @pytest.mark.parametrize(
        ("public_url", "origin"),
        [
            ("https://tui.example.org", "http://tui.example.org"),
            ("https://tui.example.org", "https://tui.example.org:8443"),
            (None, "https://localhost:8566"),
        ],
        ids=["scheme", "port", "scheme-direct"],
    )
    async def test_same_authority_different_origin_is_refused(
        self, password_file: Path, public_url: str | None, origin: str
    ) -> None:
        """An origin is scheme, host and port together; a matching authority alone is not ours."""
        from aiohttp.test_utils import make_mocked_request

        from terok.tui.serve import _basic_auth_middleware

        mw = _basic_auth_middleware(password_file, public_url)
        headers = {**_UPGRADE, "Origin": origin, **_basic("secret")}
        resp = await mw(make_mocked_request("GET", "/ws", headers=headers), _no_content)
        assert resp.status == 403

    async def test_behind_the_proxy_only_the_advertised_origin_is_ours(
        self, password_file: Path
    ) -> None:
        """A TLS proxy forwards the public host over HTTP; a plain-HTTP page on that host is not ours."""
        from aiohttp.test_utils import make_mocked_request

        from terok.tui.serve import _basic_auth_middleware

        mw = _basic_auth_middleware(password_file, "https://tui.example.org")
        forwarded = {**_UPGRADE, "Host": "tui.example.org", **_basic("secret")}
        refused = await mw(
            make_mocked_request(
                "GET", "/ws", headers={**forwarded, "Origin": "http://tui.example.org"}
            ),
            _no_content,
        )
        passed = await mw(
            make_mocked_request(
                "GET", "/ws", headers={**forwarded, "Origin": "https://tui.example.org"}
            ),
            _no_content,
        )
        assert (refused.status, passed.status) == (403, 204)

    async def test_non_browser_upgrade_without_origin_still_needs_the_password(
        self, password_file: Path
    ) -> None:
        from aiohttp.test_utils import make_mocked_request

        from terok.tui.serve import _basic_auth_middleware

        mw = _basic_auth_middleware(password_file, None)
        ok = await mw(
            make_mocked_request("GET", "/ws", headers={**_UPGRADE, **_basic("secret")}), _no_content
        )
        anon = await mw(make_mocked_request("GET", "/ws", headers=_UPGRADE), _no_content)
        assert (ok.status, anon.status) == (204, 401)

    async def test_origin_is_only_checked_on_upgrades(self, password_file: Path) -> None:
        """Plain page loads keep working from anywhere; Basic auth alone guards them."""
        from aiohttp.test_utils import make_mocked_request

        from terok.tui.serve import _basic_auth_middleware

        mw = _basic_auth_middleware(password_file, None)
        headers = {"Origin": "http://evil.example", "Host": "localhost:8566", **_basic("secret")}
        resp = await mw(make_mocked_request("GET", "/", headers=headers), _no_content)
        assert resp.status == 204
