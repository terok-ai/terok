# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for task_runners internal helpers and the _run_container delegation.

Covers the utility functions (_str_to_bool, _podman_start, _apply_shield_policy)
and the RunSpec delegation path through _run_container.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, PropertyMock, patch

import pytest
from terok_executor import BuildError

from terok.lib.integrations.sandbox import BrokerContext
from terok.lib.orchestration.task_runners.config import _apply_unrestricted_env, _str_to_bool
from terok.lib.orchestration.task_runners.container import _run_container
from tests.test_utils import captured_runspec
from tests.testfs import MOCK_BASE, MOCK_TASK_DIR
from tests.testnet import PRIVATE_LAN_IP, SSH_PORT

# ── _str_to_bool ─────────────────────────────────────────


class TestStrToBool:
    """Verify strict config-value coercion."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (True, True),
            (False, False),
            ("true", True),
            ("True", True),
            ("yes", True),
            ("1", True),
            ("false", False),
            ("False", False),
            ("0", False),
            ("no", False),
            ("off", False),
            ("OFF", False),
            (1, True),
            (0, False),
        ],
        ids=[
            "bool-true",
            "bool-false",
            "str-true",
            "str-True",
            "str-yes",
            "str-1",
            "str-false",
            "str-False",
            "str-0",
            "str-no",
            "str-off",
            "str-OFF",
            "int-1",
            "int-0",
        ],
    )
    def test_coercion(self, value: object, expected: bool) -> None:
        """Each value coerces to the expected boolean."""
        assert _str_to_bool(value) is expected


# ── _podman_start ─────────────────────────────────────────


class TestPodmanStart:
    """Verify _podman_start error handling."""

    def test_returns_what_the_start_warned_about(self) -> None:
        """A restart hands its warnings back for the same repeat as a fresh launch."""
        from terok.lib.orchestration.task_runners.container import _podman_start

        with patch("terok.lib.orchestration.task_runners.container._sandbox") as sandbox:
            sandbox.return_value.start.side_effect = lambda _name, *, hooks: hooks.warning("heed")
            assert _podman_start(Mock(), "test-ctr") == ["heed"]

    def test_raises_on_missing_podman(self, mock_runtime) -> None:
        """FileNotFoundError becomes SystemExit with install hint."""
        from terok.lib.orchestration.task_runners.container import _podman_start

        mock_runtime.container.return_value.start.side_effect = FileNotFoundError
        with pytest.raises(SystemExit, match="podman not found"):
            _podman_start(Mock(), "test-ctr")

    def test_raises_on_start_failure(self, mock_runtime) -> None:
        """Runtime failure surfaces as a user-facing SystemExit."""
        from terok.lib.orchestration.task_runners.container import _podman_start

        mock_runtime.container.return_value.start.side_effect = RuntimeError("container not found")
        with pytest.raises(SystemExit, match="container not found"):
            _podman_start(Mock(), "test-ctr")

    def test_raises_on_start_failure_empty_stderr(self, mock_runtime) -> None:
        """Any RuntimeError from the runtime is translated to SystemExit."""
        from terok.lib.orchestration.task_runners.container import _podman_start

        mock_runtime.container.return_value.start.side_effect = RuntimeError("rc=125")
        with pytest.raises(SystemExit):
            _podman_start(Mock(), "test-ctr")

    def test_ensures_runtime_dir_before_start(self, mock_runtime) -> None:
        """The /run/terok bind source is rebuilt (mode 0700) before start.

        After a host reboot the per-container runtime dir is wiped; without
        recreating it ``podman start`` fails on the missing mount source.
        The dir must exist *at* start time, so the check rides the mocked
        start call.
        """
        from terok.lib.core.config import make_sandbox_config
        from terok.lib.orchestration.task_runners.container import _podman_start

        cname = "terok-cli-reboot"
        run_dir = make_sandbox_config().runtime_dir / "run" / cname
        assert not run_dir.exists()

        def _check_dir_ready() -> None:
            assert run_dir.is_dir(), "runtime dir must exist before podman start"
            assert (run_dir.stat().st_mode & 0o777) == 0o700

        mock_runtime.container.return_value.start.side_effect = _check_dir_ready
        _podman_start(Mock(), cname)
        mock_runtime.container.return_value.start.assert_called_once()


# ── _apply_shield_policy ─────────────────────────────────


class TestApplyShieldPolicy:
    """Verify shield policy logic for creation and restart."""

    def _make_project(self, *, down: bool = True, on_restart: str = "retain") -> MagicMock:
        """Return a mock ProjectConfig with shield fields set."""
        p = MagicMock()
        p.shield_down_on_task_run = down
        p.shield_on_task_restart = on_restart
        return p

    def test_fresh_skips_when_down_disabled(self, tmp_path: Path) -> None:
        """No shield_down call when down_on_task_run is False."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        project = self._make_project(down=False)
        with patch(
            "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
            return_value=False,
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=False)
        assert (tmp_path / "shield_desired_state").read_text().strip() == "up"

    def test_fresh_takes_down_and_persists(self, tmp_path: Path) -> None:
        """Fresh creation with down=True calls shield_down and writes state."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        project = self._make_project(down=True)
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.orchestration.task_runners.shield.ShieldManager") as mock_down,
            patch(
                "terok.lib.orchestration.task_runners.shield.resolve_container_uuid",
                return_value="cafef00d",
            ),
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=False)
        mock_down.return_value.down.assert_called_once_with("ctr", "cafef00d")
        assert (tmp_path / "shield_desired_state").read_text().strip() == "down"

    @staticmethod
    def _record_dns_tier(task_dir: Path, tier: str) -> None:
        shield_dir = task_dir / "shield"
        shield_dir.mkdir()
        (shield_dir / "dns.tier").write_text(f"{tier}\n")

    def test_warns_on_degraded_dns_tier(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A recorded degraded tier surfaces as a stderr warning after policy applies."""
        from terok.lib.api import DnsTier
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        self._record_dns_tier(tmp_path, DnsTier.LOOKUP.value)
        project = self._make_project(down=False)
        with patch(
            "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
            return_value=False,
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=False)
        err = capsys.readouterr().err
        assert "lookup (degraded)" in err
        assert DnsTier.LOOKUP.hint in err

    def test_silent_on_dnsmasq_tier(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The healthy tier prints nothing."""
        from terok.lib.api import DnsTier
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        self._record_dns_tier(tmp_path, DnsTier.DNSMASQ_LIVE.value)
        project = self._make_project(down=False)
        with patch(
            "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
            return_value=False,
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=False)
        assert capsys.readouterr().err == ""

    def test_silent_when_no_tier_recorded(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A task with no recorded tier (unshielded, or pre-recording) prints nothing."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        project = self._make_project(down=False)
        with patch(
            "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
            return_value=False,
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=False)
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize(
        ("down", "is_restart", "desired", "posture_name"),
        [
            pytest.param(True, False, None, "DOWN", id="created-down"),
            pytest.param(False, False, None, "UP", id="created-up"),
            pytest.param(True, True, "disengaged", "DISENGAGED", id="restored-disengaged"),
            pytest.param(True, True, "up", "UP", id="restored-up"),
        ],
    )
    def test_names_the_pinned_hosts_for_the_posture_it_left(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        down: bool,
        is_restart: bool,
        desired: str | None,
        posture_name: str,
    ) -> None:
        """The degraded-tier warning names the pinned hosts, worded for the posture just applied.

        Shield logs and audits them, which a CLI user never sees; the launch
        and restart print them on stderr like ``terok shield up`` does —
        all of them UP, the deny line DOWN, nothing DISENGAGED.
        """
        from terok.lib.api import DnsTier
        from terok.lib.api.shield import ShieldState
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        if desired is not None:
            (tmp_path / "shield_desired_state").write_text(f"{desired}\n")
        project = self._make_project(down=down, on_restart="retain")
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.orchestration.task_runners.shield.ShieldManager") as manager_cls,
            patch(
                "terok.lib.orchestration.task_runners.shield.resolve_container_uuid",
                return_value="cafef00d",
            ),
        ):
            manager = manager_cls.return_value
            manager.dns_tier = DnsTier.LOOKUP
            manager.rotation_risk.lines.return_value = ["Security: pinned deny line"]
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=is_restart)

        manager.rotation_risk.lines.assert_called_once_with(ShieldState[posture_name])
        err = capsys.readouterr().err
        assert "lookup (degraded)" in err
        assert "Security: pinned deny line" in err

    def test_a_failed_down_names_the_pinned_hosts_in_launch_wording(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A transition that failed leaves the posture unknown: the launch wording covers both."""
        from terok.lib.api import DnsTier
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        project = self._make_project(down=True)
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.orchestration.task_runners.shield.ShieldManager") as manager_cls,
            patch(
                "terok.lib.orchestration.task_runners.shield.resolve_container_uuid",
                return_value="cafef00d",
            ),
        ):
            manager = manager_cls.return_value
            manager.down.side_effect = RuntimeError("nft missing")
            manager.dns_tier = DnsTier.GETENT
            manager.rotation_risk.lines.return_value = ["DNS tier getent pins 1 allowlisted name"]
            with pytest.warns(match="shield down"):
                _apply_shield_policy(project, "ctr", tmp_path, is_restart=False)

        manager.rotation_risk.lines.assert_called_once_with(None)
        assert "DNS tier getent pins 1 allowlisted name" in capsys.readouterr().err

    def test_pinned_overrides_are_named_on_the_live_tier_too(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Break-glass names are pinned on every tier, so they print without a tier line."""
        from terok.lib.api import DnsTier
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        project = self._make_project(down=False)
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.orchestration.task_runners.shield.ShieldManager") as manager_cls,
        ):
            manager = manager_cls.return_value
            manager.dns_tier = DnsTier.DNSMASQ_LIVE
            manager.rotation_risk.lines.return_value = ["Break-glass override name is pinned"]
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=False)

        assert capsys.readouterr().err == "Break-glass override name is pinned\n"

    def test_an_unreadable_rotation_risk_leaves_the_launch_alone(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Advisory only: a bundle that cannot be read costs the warning, never the launch."""
        from terok.lib.api import DnsTier
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        project = self._make_project(down=False)
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.orchestration.task_runners.shield.ShieldManager") as manager_cls,
        ):
            manager = manager_cls.return_value
            manager.dns_tier = DnsTier.LOOKUP
            # Each mock has its own class, so this property is this manager's alone.
            type(manager).rotation_risk = PropertyMock(side_effect=OSError("unreadable bundle"))
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=False)

        assert "lookup (degraded)" in capsys.readouterr().err

    def test_skips_when_firewall_disabled(self) -> None:
        """No-op when the shield kill-switch is set globally."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        project = self._make_project(down=True)
        with patch(
            "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
            return_value=True,
        ):
            _apply_shield_policy(project, "ctr", MOCK_TASK_DIR, is_restart=False)

    def test_restart_retain_restores_down(self, tmp_path: Path) -> None:
        """Restart with retain policy restores a saved 'down' state."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        (tmp_path / "shield_desired_state").write_text("down\n")
        project = self._make_project(on_restart="retain")
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.orchestration.task_runners.shield.ShieldManager") as mock_down,
            patch(
                "terok.lib.orchestration.task_runners.shield.resolve_container_uuid",
                return_value="cafef00d",
            ),
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=True)
        mock_down.return_value.down.assert_called_once_with("ctr", "cafef00d", disengaged=False)

    def test_restart_retain_restores_disengaged(self, tmp_path: Path) -> None:
        """Restart with retain policy restores a saved 'disengaged' state."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        (tmp_path / "shield_desired_state").write_text("disengaged\n")
        project = self._make_project(on_restart="retain")
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.orchestration.task_runners.shield.ShieldManager") as mock_down,
            patch(
                "terok.lib.orchestration.task_runners.shield.resolve_container_uuid",
                return_value="cafef00d",
            ),
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=True)
        mock_down.return_value.down.assert_called_once_with("ctr", "cafef00d", disengaged=True)

    def test_restart_retain_noop_when_up(self, tmp_path: Path) -> None:
        """Restart with retain + saved 'up' does nothing (hook already applied UP)."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        (tmp_path / "shield_desired_state").write_text("up\n")
        project = self._make_project(on_restart="retain")
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.orchestration.task_runners.shield.ShieldManager") as mock_down,
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=True)
        mock_down.return_value.down.assert_not_called()

    def test_corrupt_desired_state_raises(self, tmp_path: Path) -> None:
        """A truncated/corrupt shield-state file must raise — silently
        falling back to the OCI-hook default would flip the operator's
        last persisted policy without any diagnostic."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        (tmp_path / "shield_desired_state").write_text("do")
        project = self._make_project(on_restart="retain")
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            pytest.raises(ValueError, match="corrupt shield-state file"),
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=True)

    def test_restart_up_policy_noop(self, tmp_path: Path) -> None:
        """Restart with 'up' policy never calls shield_down."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        (tmp_path / "shield_desired_state").write_text("down\n")
        project = self._make_project(on_restart="up")
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.orchestration.task_runners.shield.ShieldManager") as mock_down,
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=True)
        mock_down.return_value.down.assert_not_called()

    def test_down_failure_is_best_effort(self, tmp_path: Path) -> None:
        """A failed down transition warns but does not propagate — it is best-effort and
        re-attempts on the next restart; the ``down`` intent still persists."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        project = self._make_project(down=True)
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch(
                "terok.lib.orchestration.task_runners.shield.ShieldManager",
                side_effect=RuntimeError("nft missing"),
            ),
            pytest.warns(match="shield down"),
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=False)
        # Intent persists even when the down transition failed — restart will retry.
        assert (tmp_path / "shield_desired_state").read_text() == "down\n"

    def test_post_start_failure_stops_container_and_reraises(
        self, mock_runtime: MagicMock, tmp_path: Path
    ) -> None:
        """An unexpected shield-application failure stops the live container
        before re-raising — a half-protected, untracked container must never be
        left running."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        project = self._make_project(down=True)
        project.shutdown_timeout = 7
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch(
                "terok.lib.orchestration.task_runners.shield._shield_down_on_creation",
                side_effect=RuntimeError("nft missing"),
            ),
            pytest.raises(RuntimeError, match="nft missing"),
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=False)
        mock_runtime.container.assert_any_call("ctr")
        mock_runtime.container.return_value.stop.assert_called_once_with(timeout=7)

    def test_stop_failure_does_not_mask_shield_error(
        self, mock_runtime: MagicMock, tmp_path: Path
    ) -> None:
        """The best-effort stop swallows its own errors so the original
        shield failure stays the surface error."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        project = self._make_project(down=True)
        mock_runtime.container.return_value.stop.side_effect = RuntimeError("podman gone")
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch(
                "terok.lib.orchestration.task_runners.shield._shield_down_on_creation",
                side_effect=RuntimeError("nft missing"),
            ),
            pytest.raises(RuntimeError, match="nft missing"),
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=False)
        mock_runtime.container.return_value.stop.assert_called_once()

    def test_restart_retain_noop_when_no_file(self, tmp_path: Path) -> None:
        """Restart with retain + no persisted state file does nothing."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        project = self._make_project(on_restart="retain")
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.orchestration.task_runners.shield.ShieldManager") as mock_down,
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=True)
        mock_down.return_value.down.assert_not_called()

    def test_restart_retain_warns_on_restore_failure(self, tmp_path: Path) -> None:
        """Restart with retain warns on restore failure but does not propagate —
        restore is best-effort, like the down transition."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        (tmp_path / "shield_desired_state").write_text("down\n")
        project = self._make_project(on_restart="retain")
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch(
                "terok.lib.orchestration.task_runners.shield.ShieldManager",
                side_effect=RuntimeError("nft not found"),
            ),
            pytest.warns(match="shield restore"),
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=True)

    def test_restart_unknown_policy_raises(self, tmp_path: Path) -> None:
        """Unknown on_task_restart value raises ValueError."""
        from terok.lib.orchestration.task_runners.shield import _apply_shield_policy

        project = self._make_project(on_restart="bogus")
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            pytest.raises(ValueError, match="Unknown shield.on_task_restart"),
        ):
            _apply_shield_policy(project, "ctr", tmp_path, is_restart=True)


# ── _compose_shield_tiers ─────────────────────────────────


def _tier_project(**overrides: object) -> SimpleNamespace:
    """A ProjectConfig stand-in for _compose_shield_tiers: no remote, no content.

    Each test names only the field it is about; everything else stays at the
    "nothing authored" baseline so an added ProjectConfig field lands here once.
    """
    return SimpleNamespace(
        **{
            "upstream_url": None,
            "shield_sets": (),
            "known_family": None,
            "shield_allow": (),
            "shield_override": (),
            **overrides,
        }
    )


def test_compose_shield_tiers_authors_t40_and_t10() -> None:
    """t40 = git host + custom allow; t10 = every override, each carrying its expiry.

    Decision C: the expiry is shield's to enforce — a kernel timeout on the t10
    element — so an expiring override goes out as ``<host> %expires=<date>``.
    One already past its date goes out too: shield leaves it out of the tier
    and records it as ``override_expired``.  No expiry, no marker.
    """
    from datetime import date, timedelta

    from terok.lib.core.project_model import ShieldOverride
    from terok.lib.orchestration.task_runners.container import _compose_shield_tiers

    future = date.today() + timedelta(days=1)
    past = date.today() - timedelta(days=1)
    project = _tier_project(
        upstream_url="https://github.com/foo/bar.git",
        shield_allow=("pypi.org",),
        shield_override=(
            ShieldOverride(host="api.debug.example", reason="debug"),
            ShieldOverride(host="api.active.example", reason="soon", expires=future),
            ShieldOverride(host="api.expired.example", reason="old", expires=past),
        ),
    )

    project_allow, override = _compose_shield_tiers(project)

    assert project_allow == ("github.com", "pypi.org")  # git remote host + custom allow
    assert override == (
        "api.debug.example",
        f"api.active.example %expires={future.isoformat()}",
        f"api.expired.example %expires={past.isoformat()}",
    )


def test_compose_shield_tiers_keeps_one_line_per_override_host() -> None:
    """A host listed twice, in any case, keeps its first place and its longer-lived expiry.

    No expiry outlives every date.
    """
    from datetime import date, timedelta

    from terok.lib.core.project_model import ShieldOverride
    from terok.lib.orchestration.task_runners.container import _compose_shield_tiers

    soon, later = date.today() + timedelta(days=1), date.today() + timedelta(days=9)
    project = _tier_project(
        shield_override=(
            ShieldOverride(host="a.example", reason="r", expires=soon),
            ShieldOverride(host="b.example", reason="r", expires=later),
            ShieldOverride(host="a.example", reason="r", expires=later),
            ShieldOverride(host="b.example", reason="r", expires=soon),
            ShieldOverride(host="c.example", reason="r"),
            ShieldOverride(host="c.example", reason="r", expires=later),
            ShieldOverride(host="D.example", reason="r", expires=soon),
            ShieldOverride(host="d.example", reason="r", expires=later),
        ),
    )

    _, override = _compose_shield_tiers(project)

    assert override == (
        f"a.example %expires={later.isoformat()}",
        f"b.example %expires={later.isoformat()}",
        "c.example",
        f"d.example %expires={later.isoformat()}",  # one host, however it is spelled
    )


def test_an_override_line_is_shield_policy_grammar() -> None:
    """Drift guard: shield's own parser reads terok's line as the host valid through the date.

    Shield parses each t10 line as ``+<line>``; the deadline it derives must
    be the local midnight that ends the expiry day.
    """
    from datetime import date, datetime, time, timedelta

    from terok_shield.policy import EXPIRES_MARKER, entry_deadline, parse_policy

    from terok.lib.core.project_model import ShieldOverride
    from terok.lib.orchestration.task_runners.container import _compose_shield_tiers

    expires = date.today() + timedelta(days=3)
    project = _tier_project(
        shield_override=(ShieldOverride(host="api.vendor.example", reason="r", expires=expires),)
    )
    (line,) = _compose_shield_tiers(project)[1]

    (entry,) = parse_policy(f"+{line}")

    assert entry.target == "api.vendor.example"
    assert entry.meta == {EXPIRES_MARKER: expires.isoformat()}
    end_of_day = datetime.combine(expires + timedelta(days=1), time.min).astimezone()
    assert entry_deadline(entry) == end_of_day


def test_compose_shield_tiers_empty_without_upstream() -> None:
    """No upstream + no config yields empty tiers (nothing authored)."""
    from terok.lib.orchestration.task_runners.container import _compose_shield_tiers

    project = _tier_project()
    assert _compose_shield_tiers(project) == ((), ())


def test_a_built_in_set_is_filed_under_t30_and_never_under_t40() -> None:
    """A set terok ships reaches public destinations only: its hosts follow the roster's in t30.

    Shield pins a t40 entry to a private address, so t40 holds only what the
    operator wrote — here the git remote host and the custom allow.
    """
    from terok.lib.core.egress_sets import EGRESS_SETS, OS_PACKAGES_SET
    from terok.lib.orchestration.task_runners.container import (
        _compose_shield_tiers,
        _shipped_allow,
    )

    picked = next(n for n in EGRESS_SETS if n != OS_PACKAGES_SET)
    project = _tier_project(
        upstream_url="https://github.com/foo/bar.git",
        shield_sets=(picked,),
        shield_allow=("pypi.org",),
    )
    roster = SimpleNamespace(provider_allow=("telemetry.example", EGRESS_SETS[picked][0]))

    project_allow, _ = _compose_shield_tiers(project)

    assert project_allow == ("github.com", "pypi.org")
    # The roster's hosts first, then the set's, each host once.
    assert _shipped_allow(project, roster) == ("telemetry.example", *EGRESS_SETS[picked])


def test_an_own_set_is_filed_under_t40_with_what_the_operator_wrote() -> None:
    """The operator's own set is theirs like ``shield.allow``: t40, where a LAN host is reached."""
    from terok.lib.core.config import egress_sets_dir
    from terok.lib.orchestration.task_runners.container import (
        _compose_shield_tiers,
        _shipped_allow,
    )

    egress_sets_dir().mkdir(parents=True, exist_ok=True)
    (egress_sets_dir() / "lab.txt").write_text("buildbox.lan.example\n", encoding="utf-8")
    project = _tier_project(
        shield_sets=("lab", "python"),
        shield_allow=(f"{PRIVATE_LAN_IP}:{SSH_PORT}",),
    )

    project_allow, _ = _compose_shield_tiers(project)

    assert project_allow == ("buildbox.lan.example", f"{PRIVATE_LAN_IP}:{SSH_PORT}")
    assert "buildbox.lan.example" not in _shipped_allow(project, SimpleNamespace(provider_allow=()))


def test_compose_shield_tiers_unset_sets_author_no_curated_hosts() -> None:
    """Unset ``shield.sets`` grants no curated set: t40 holds only the git remote host."""
    from terok.lib.orchestration.task_runners.container import _compose_shield_tiers

    project = _tier_project(
        upstream_url="https://github.com/foo/bar.git", shield_sets=None, known_family="deb"
    )

    assert _compose_shield_tiers(project) == (("github.com",), ())


def test_compose_shield_tiers_recommended_includes_family_repos() -> None:
    """``[recommended]`` grants every curated set, keyed on the image family."""
    from terok.lib.core.egress_sets import RECOMMENDED_SET
    from terok.lib.integrations.executor import package_repo_hosts
    from terok.lib.orchestration.task_runners.container import _shipped_allow

    project = _tier_project(shield_sets=(RECOMMENDED_SET,), known_family="deb")

    shipped = _shipped_allow(project, SimpleNamespace(provider_allow=()))

    assert set(package_repo_hosts("deb")) <= set(shipped)
    # An rpm-only repo host must not leak into a deb image's allow tier
    # through the os-packages set (the 'containers' set may still carry
    # registry hosts — pick a repo-only one).
    assert "mirrors.fedoraproject.org" not in shipped


def test_compose_shield_tiers_scp_style_remote() -> None:
    """The documented ``git@host:path`` upstream form contributes its host to t40."""
    from terok.lib.orchestration.task_runners.container import _compose_shield_tiers

    project = _tier_project(upstream_url="git@github.com:user/cp2k.git")
    assert _compose_shield_tiers(project) == (("github.com",), ())


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        pytest.param("https://github.com/foo/bar.git", "github.com", id="https"),
        pytest.param("ssh://git@github.com/foo/bar.git", "github.com", id="ssh-scheme"),
        pytest.param("git@github.com:foo/bar.git", "github.com", id="scp-style"),
        pytest.param("GitLab.example.ORG:group/repo.git", "gitlab.example.org", id="scp-no-user"),
        pytest.param("/srv/git/repo.git", None, id="local-path"),
        pytest.param("../relative/repo", None, id="relative-path"),
        pytest.param("file:///srv/git/repo.git", None, id="file-scheme"),
    ],
)
def test_git_remote_host_forms(url: str, expected: str | None) -> None:
    """Host extraction covers scheme URLs and scp-like remotes; paths yield None."""
    from terok.lib.util.net import git_remote_host

    assert git_remote_host(url) == expected


def test_opt_out_via_shield_override() -> None:
    """The #566 opt-out lives in ``shield.override`` (t10), not in allow profiles.

    Successor to the deleted allow-profile opt-out test: a developer who
    needs direct access to a security-denied provider endpoint declares a
    break-glass override, which composes into the t10 tuple that
    ``launch_prepared``/``shield_refresh`` carry to shield — the only tier
    that outranks the deny.  A plain ``shield.allow`` entry stays in t40,
    *below* the deny, and must not surface in the override tuple.
    """
    from terok.lib.core.project_model import ShieldOverride
    from terok.lib.orchestration.task_runners.container import _compose_shield_tiers

    project = _tier_project(
        shield_allow=("api.anthropic.com",),  # below the deny — NOT an opt-out
        shield_override=(ShieldOverride(host="api.anthropic.com", reason="direct SDK testing"),),
    )

    project_allow, override = _compose_shield_tiers(project)

    assert override == ("api.anthropic.com",)
    assert project_allow == ("api.anthropic.com",)  # the allow stays t40; t10 is the opt-out


# ── _refresh_shield_tiers ─────────────────────────────────


class TestRefreshShieldTiers:
    """The restart path's policy-bundle recompute."""

    def _project(self) -> MagicMock:
        from terok.lib.core.project_model import ProjectConfig

        p = MagicMock(spec=ProjectConfig)
        p.runtime = "crun"
        p.upstream_url = "https://github.com/foo/bar.git"
        p.shield_sets = ()
        p.known_family = None
        p.shield_allow = ()
        p.shield_override = ()
        return p

    def test_refresh_threads_current_projection_and_authored_tiers(self, tmp_path: Path) -> None:
        """Recomputed t20/t30 (roster) + t40/t10 (config) reach Sandbox.shield_refresh."""
        from terok.lib.orchestration.task_runners.shield import _refresh_shield_tiers

        (tmp_path / "shield").mkdir()
        egress = SimpleNamespace(
            deny_to_vault=("api.anthropic.com",), provider_allow=("telemetry.example",)
        )
        roster = MagicMock()
        roster.compose_egress.return_value = egress
        project = self._project()
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield."
                "get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.integrations.executor.AgentRoster") as roster_cls,
            patch("terok.lib.core.config.exposed_credential_providers", return_value=frozenset()),
            patch("terok.lib.orchestration.task_runners.container._sandbox") as sandbox,
        ):
            roster_cls.shared.return_value = roster
            _refresh_shield_tiers(project, "ctr", tmp_path)

        sandbox.return_value.shield_refresh.assert_called_once_with(
            "ctr",
            tmp_path,
            runtime="crun",
            security_deny=("api.anthropic.com",),
            provider_allow=("telemetry.example",),
            project_allow=("github.com",),
            override=(),
        )

    def test_refresh_files_the_built_in_sets_under_t30(self, tmp_path: Path) -> None:
        """A restart files a built-in set where a launch does: in t30, after the roster's hosts."""
        from terok.lib.core.egress_sets import EGRESS_SETS
        from terok.lib.orchestration.task_runners.shield import _refresh_shield_tiers

        (tmp_path / "shield").mkdir()
        roster = MagicMock()
        roster.compose_egress.return_value = SimpleNamespace(
            deny_to_vault=(), provider_allow=("telemetry.example",)
        )
        project = self._project()
        project.shield_sets = ("python",)
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield."
                "get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.integrations.executor.AgentRoster") as roster_cls,
            patch("terok.lib.core.config.exposed_credential_providers", return_value=frozenset()),
            patch("terok.lib.orchestration.task_runners.container._sandbox") as sandbox,
        ):
            roster_cls.shared.return_value = roster
            _refresh_shield_tiers(project, "ctr", tmp_path)

        kwargs = sandbox.return_value.shield_refresh.call_args.kwargs
        assert kwargs["provider_allow"] == ("telemetry.example", *EGRESS_SETS["python"])
        assert kwargs["project_allow"] == ("github.com",)

    def test_refresh_carries_override_expiry_for_the_kernel(self, tmp_path: Path) -> None:
        """A restart hands shield the same ``%expires`` lines a launch does (decision C)."""
        from datetime import date, timedelta

        from terok.lib.core.project_model import ShieldOverride
        from terok.lib.orchestration.task_runners.shield import _refresh_shield_tiers

        (tmp_path / "shield").mkdir()
        until = date.today() + timedelta(days=2)
        project = self._project()
        project.shield_override = (ShieldOverride(host="api.x.example", reason="r", expires=until),)
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield."
                "get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.integrations.executor.AgentRoster"),
            patch("terok.lib.core.config.exposed_credential_providers", return_value=frozenset()),
            patch("terok.lib.orchestration.task_runners.container._sandbox") as sandbox,
        ):
            _refresh_shield_tiers(project, "ctr", tmp_path)

        kwargs = sandbox.return_value.shield_refresh.call_args.kwargs
        assert kwargs["override"] == (f"api.x.example %expires={until.isoformat()}",)

    def test_refresh_skips_unshielded_task(self, tmp_path: Path) -> None:
        """No shield state under the task dir (e.g. created under bypass) → no-op."""
        from terok.lib.orchestration.task_runners.shield import _refresh_shield_tiers

        with patch("terok.lib.orchestration.task_runners.container._sandbox") as sandbox:
            _refresh_shield_tiers(self._project(), "ctr", tmp_path)

        sandbox.return_value.shield_refresh.assert_not_called()

    def test_refresh_failure_aborts_with_system_exit(self, tmp_path: Path) -> None:
        """A refresh failure aborts the restart before anything is torn down."""
        from terok.lib.orchestration.task_runners.shield import _refresh_shield_tiers

        (tmp_path / "shield").mkdir()
        with (
            patch(
                "terok.lib.orchestration.task_runners.shield."
                "get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
            patch("terok.lib.integrations.executor.AgentRoster"),
            patch("terok.lib.core.config.exposed_credential_providers", return_value=frozenset()),
            patch("terok.lib.orchestration.task_runners.container._sandbox") as sandbox,
        ):
            sandbox.return_value.shield_refresh.side_effect = RuntimeError("no persisted DNS tier")
            project = self._project()
            with pytest.raises(SystemExit, match="Shield policy refresh failed"):
                _refresh_shield_tiers(project, "ctr", tmp_path)


# ── _refresh_clearance_mode ───────────────────────────────


class TestRefreshClearanceMode:
    """The resume rung's sidecar rewrite of ``services.clearance``."""

    def _project(self, clearance: str = "off") -> SimpleNamespace:
        """A project double resolved to *clearance*."""
        return SimpleNamespace(clearance=clearance)

    def test_refresh_hands_the_resolved_mode_to_sandbox(self) -> None:
        """The project's resolved mode — not the creation-time one — reaches the sidecar."""
        from terok.lib.orchestration.task_runners.restart import _refresh_clearance_mode

        with patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox:
            _refresh_clearance_mode(self._project("mute"), "ctr")

        sandbox.return_value.clearance_refresh.assert_called_once_with("ctr", clearance="mute")

    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(FileNotFoundError("no sidecar"), id="missing-sidecar"),
            pytest.param(PermissionError("not ours"), id="foreign-sidecar"),
            pytest.param(ValueError("not a JSON object"), id="malformed-sidecar"),
        ],
    )
    def test_a_sidecar_that_cannot_be_rewritten_warns_and_lets_the_restart_go_on(
        self, failure: Exception, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The shield refuses either way, so the change is lost, not the restart."""
        from terok.lib.orchestration.task_runners.restart import _refresh_clearance_mode

        with patch("terok.lib.orchestration.task_runners.restart._sandbox") as sandbox:
            sandbox.return_value.clearance_refresh.side_effect = failure
            _refresh_clearance_mode(self._project("off"), "ctr")

        err = capsys.readouterr().err
        assert "services.clearance 'off'" in err
        assert str(failure) in err
        assert "--recreate" in err


# ── _run_container ────────────────────────────────────────


class TestRunContainer:
    """Verify _run_container builds a correct RunSpec and delegates."""

    def _make_project(self) -> MagicMock:
        """Return a mock ProjectConfig for _run_container."""
        from terok.lib.core.project_model import ProjectConfig

        p = MagicMock(spec=ProjectConfig)
        p.name = "p1"
        p.gpus = None
        p.wayland = "none"
        p.root = MOCK_TASK_DIR
        p.isolation = "shared"
        p.is_sealed = False
        p.memory = None
        p.shm_size = None
        p.cpus = None
        p.nested_containers = False
        p.perf = False
        p.podman_args = []
        p.runtime = None
        p.upstream_url = None
        p.shield_sets = ()
        p.known_family = None
        p.shield_allow = ()
        p.shield_override = ()
        return p

    def test_builds_runspec_and_delegates(self) -> None:
        """_run_container constructs a RunSpec and calls sandbox.run()."""
        from terok_sandbox import VolumeSpec

        vol = VolumeSpec(Path("/a"), "/b")
        project = self._make_project()
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="test-ctr",
                image="alpine:latest",
                env={"FOO": "bar"},
                volumes=[vol],
                project=project,
                task_dir=MOCK_TASK_DIR,
                command=["bash", "-lc", "echo hi"],
            )

        sandbox_factory.return_value.launch_prepared.assert_called_once()
        spec = captured_runspec(sandbox_factory)
        assert spec.container_name == "test-ctr"
        assert spec.image == "alpine:latest"
        assert spec.env == {"FOO": "bar"}
        assert spec.volumes == (vol,)
        assert spec.command == ("bash", "-lc", "echo hi")
        assert spec.task_dir == MOCK_TASK_DIR
        assert spec.gpus is None
        assert spec.unrestricted is False  # FOO doesn't have TEROK_UNRESTRICTED

    def test_launch_carries_override_expiry_for_the_kernel(self) -> None:
        """A launch hands shield ``<host> %expires=<date>`` for an expiring override (decision C)."""
        from datetime import date, timedelta

        from terok.lib.core.project_model import ShieldOverride

        until = date.today() + timedelta(days=2)
        project = self._make_project()
        project.shield_override = (
            ShieldOverride(host="api.x.example", reason="r", expires=until),
            ShieldOverride(host="api.y.example", reason="r"),
        )
        with patch(
            "terok.lib.orchestration.task_runners.container._agent_runner"
        ) as sandbox_factory:
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="test-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )
        kwargs = sandbox_factory.return_value.launch_prepared.call_args.kwargs
        assert kwargs["override"] == (
            f"api.x.example %expires={until.isoformat()}",
            "api.y.example",
        )

    def test_launch_files_the_built_in_sets_under_t30(self) -> None:
        """A launch hands the executor the roster's projection with the built-in sets in t30.

        The security tier rides along untouched, and t40 holds only the
        operator's own entry.
        """
        from terok.lib.core.egress_sets import EGRESS_SETS
        from terok.lib.integrations.executor import EgressProjection

        project = self._make_project()
        project.shield_sets = ("python",)
        project.shield_allow = ("buildbox.lan.example",)
        with patch(
            "terok.lib.orchestration.task_runners.container._agent_runner"
        ) as sandbox_factory:
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="test-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
                egress=EgressProjection(
                    deny_to_vault=("api.vendor.example",), provider_allow=("telemetry.example",)
                ),
            )
        kwargs = sandbox_factory.return_value.launch_prepared.call_args.kwargs
        assert kwargs["egress"] == EgressProjection(
            deny_to_vault=("api.vendor.example",),
            provider_allow=("telemetry.example", *EGRESS_SETS["python"]),
        )
        assert kwargs["project_allow"] == ("buildbox.lan.example",)

    def test_allow_debugger_forwarded_to_launch_prepared(self) -> None:
        """``allow_debugger`` reaches ``launch_prepared``; default is False."""
        project = self._make_project()
        for requested, expected in ((True, True), (False, False)):
            with patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory:
                _run_container(
                    broker_context=BrokerContext("test", "task", "default"),
                    task_id="t1",
                    cname="test-ctr",
                    image="alpine:latest",
                    env={},
                    volumes=[],
                    project=project,
                    task_dir=MOCK_TASK_DIR,
                    allow_debugger=requested,
                )
            kwargs = sandbox_factory.return_value.launch_prepared.call_args.kwargs
            assert kwargs["allow_debugger"] is expected

    def test_unrestricted_flag_from_env(self) -> None:
        """unrestricted is True when TEROK_UNRESTRICTED is in env."""
        project = self._make_project()
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="test-ctr",
                image="alpine:latest",
                env={"TEROK_UNRESTRICTED": "1"},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )

        spec = captured_runspec(sandbox_factory)
        assert spec.unrestricted is True

    @pytest.mark.parametrize("wayland", ["none", "wl-mitm", "wl-direct"])
    def test_gpu_and_wayland_selectors_from_project(self, wayland: str) -> None:
        """Desktop access and GPU passthrough are independent explicit grants."""
        project = self._make_project()
        project.gpus = "all"
        project.wayland = wayland
        with (
            patch("terok.lib.core.config.is_experimental", return_value=True),
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="gpu-ctr",
                image="nvidia:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )

        spec = captured_runspec(sandbox_factory)
        assert spec.gpus == "all"
        assert spec.wayland == wayland

    def test_extra_args_and_command(self) -> None:
        """extra_args and command are converted to tuples in RunSpec."""
        project = self._make_project()
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="ctr",
                image="img:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
                extra_args=["-p", "8080:80"],
                command=["bash", "-lc", "toad --serve"],
            )

        spec = captured_runspec(sandbox_factory)
        # _run_container emits the dossier annotation through the typed
        # ``annotations=`` kwarg (sandbox validates against
        # SAFE_ANNOTATION_KEYS).  Caller-supplied extras land in
        # ``extra_args`` untouched.  The file at the annotated path *is*
        # the wire dossier (wire-shape JSON, ``{project, task, name}``);
        # the shield reader rereads it on every emit so renames surface
        # live.
        from terok.lib.orchestration.tasks import dossier_path, tasks_meta_dir

        expected_dossier_path = dossier_path(tasks_meta_dir("p1"), "t1")
        assert spec.annotations["dossier.meta_path"] == str(expected_dossier_path)
        assert spec.extra_args == ("-p", "8080:80")
        assert spec.command == ("bash", "-lc", "toad --serve")

    def test_resource_limits_from_project(self) -> None:
        """Resource limits flow from ProjectConfig to RunSpec."""
        project = self._make_project()
        project.memory = "4g"
        project.shm_size = "512m"
        project.cpus = "2.0"
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="rl-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )

        spec = captured_runspec(sandbox_factory)
        assert spec.memory == "4g"
        assert spec.shm_size == "512m"
        assert spec.cpus == "2.0"

    def test_resource_limits_default_none(self) -> None:
        """Resource limits are None when project has no limits set."""
        project = self._make_project()
        project.memory = None
        project.cpus = None
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )

        spec = captured_runspec(sandbox_factory)
        assert spec.memory is None
        assert spec.shm_size is None
        assert spec.cpus is None

    def test_krun_cpus_annotation_emitted_with_rounding(self) -> None:
        """Under krun, ``run.cpus`` also rides on the ``krun.cpus`` annotation
        — the standard ``--cpus`` flag only sets the cgroup quota; crun-krun
        ignores it for vCPU sizing.  Fractional cpus round up to whole vCPUs."""
        project = self._make_project()
        project.runtime = "krun"
        project.cpus = "2.5"
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
            patch(
                "terok.lib.orchestration.task_runners.container._project_runtime_flags",
                return_value=[],  # bypass krun port-reservation etc.
            ),
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="krun-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )

        spec = captured_runspec(sandbox_factory)
        assert spec.annotations["krun.cpus"] == "3"  # ceil(2.5)

    def test_krun_cpus_annotation_skipped_when_unset(self) -> None:
        """No ``krun.cpus`` annotation when ``run.cpus`` is unset — crun-krun
        falls back to host CPU affinity, which is the historical default."""
        project = self._make_project()
        project.runtime = "krun"
        project.cpus = None
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
            patch(
                "terok.lib.orchestration.task_runners.container._project_runtime_flags",
                return_value=[],
            ),
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="krun-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )

        spec = captured_runspec(sandbox_factory)
        assert "krun.cpus" not in spec.annotations

    def test_krun_cpus_annotation_not_emitted_under_crun(self) -> None:
        """``krun.cpus`` is krun-specific — under crun (or runtime=None),
        the annotation must not appear regardless of ``run.cpus``."""
        project = self._make_project()
        project.runtime = None  # crun default
        project.cpus = "2"
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="crun-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )

        spec = captured_runspec(sandbox_factory)
        assert "krun.cpus" not in spec.annotations

    def test_launch_build_error_becomes_system_exit(self) -> None:
        """BuildError from AgentRunner.launch_prepared() is surfaced as SystemExit.

        AgentRunner translates GpuConfigError from the sandbox into BuildError
        so terok's orchestration layer sees one failure type for a failed
        container launch.
        """
        project = self._make_project()
        broker_context = BrokerContext("test", "task", "default")
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
        ):
            sandbox_factory.return_value.launch_prepared.side_effect = BuildError("CDI broken")
            with pytest.raises(SystemExit, match="CDI broken"):
                _run_container(
                    broker_context=broker_context,
                    task_id="t1",
                    cname="gpu-ctr",
                    image="nvidia:latest",
                    env={},
                    volumes=[],
                    project=project,
                    task_dir=MOCK_TASK_DIR,
                )

    def test_missing_podman_becomes_system_exit(self) -> None:
        """FileNotFoundError from the executor boundary surfaces as a
        user-friendly SystemExit — matching the pattern in _podman_start,
        so any path through the sandbox that lets FileNotFoundError leak
        is caught here instead of crashing with a bare traceback.
        """
        project = self._make_project()
        broker_context = BrokerContext("test", "task", "default")
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
        ):
            sandbox_factory.return_value.launch_prepared.side_effect = FileNotFoundError(
                "[Errno 2] No such file or directory: 'podman'"
            )
            with pytest.raises(SystemExit, match="podman not found"):
                _run_container(
                    broker_context=broker_context,
                    task_id="t1",
                    cname="ctr",
                    image="img",
                    env={},
                    volumes=[],
                    project=project,
                    task_dir=MOCK_TASK_DIR,
                )

    def test_hooks_forwarded(self) -> None:
        """LifecycleHooks are passed through to sandbox.run()."""
        from terok_sandbox import LifecycleHooks

        hooks = LifecycleHooks(pre_start=lambda: None)
        project = self._make_project()
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="ctr",
                image="img",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
                hooks=hooks,
            )

        forwarded = sandbox_factory.return_value.launch_prepared.call_args.kwargs["hooks"]
        assert forwarded.pre_start is hooks.pre_start

    def test_returns_what_the_launch_warned_about(self) -> None:
        """Whatever hooks the caller brings, the launch's warnings come back for the repeat."""

        def launch_that_warns(**launch) -> None:
            launch["hooks"].warning("heed")

        with patch(
            "terok.lib.orchestration.task_runners.container._agent_runner"
        ) as sandbox_factory:
            sandbox_factory.return_value.launch_prepared.side_effect = launch_that_warns
            warnings = _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="ctr",
                image="img",
                env={},
                volumes=[],
                project=self._make_project(),
                task_dir=MOCK_TASK_DIR,
            )
        assert warnings == ["heed"]

    def test_none_command_becomes_empty_tuple(self) -> None:
        """command=None results in an empty tuple in the RunSpec."""
        project = self._make_project()
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
            patch(
                "terok.lib.orchestration.task_runners.shield.get_shield_disable_firewall_no_protection",
                return_value=False,
            ),
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="ctr",
                image="img",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
                command=None,
            )

        spec = captured_runspec(sandbox_factory)
        assert spec.command == ()

    def test_sealed_flag_propagated(self) -> None:
        """sealed=True when project.is_sealed is True."""
        project = self._make_project()
        project.isolation = "sealed"
        project.is_sealed = True

        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="sealed-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )

        spec = captured_runspec(sandbox_factory)
        assert spec.sealed is True

    def test_shared_flag_default(self) -> None:
        """sealed=False when project uses default shared isolation."""
        project = self._make_project()
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="shared-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )

        spec = captured_runspec(sandbox_factory)
        assert spec.sealed is False

    def test_nested_containers_adds_selinux_and_fuse_flags(self) -> None:
        """run.nested_containers=true appends label=nested + /dev/fuse on SELinux hosts."""
        project = self._make_project()
        project.nested_containers = True
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._selinux_enabled",
                return_value=True,
            ),
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="nested-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
                extra_args=["-p", "127.0.0.1:8080:8080"],
            )

        spec = captured_runspec(sandbox_factory)
        # Caller-supplied flags come first, project-derived flags append.
        assert "--security-opt" in spec.extra_args
        assert "label=nested" in spec.extra_args
        assert "--device" in spec.extra_args
        assert "/dev/fuse" in spec.extra_args
        assert "-p" in spec.extra_args
        assert "127.0.0.1:8080:8080" in spec.extra_args

    def test_nested_containers_omits_selinux_flag_without_selinux(self) -> None:
        """Non-SELinux hosts get /dev/fuse without podman's unsupported label=nested."""
        project = self._make_project()
        project.nested_containers = True
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._selinux_enabled",
                return_value=False,
            ),
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="nested-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )

        spec = captured_runspec(sandbox_factory)
        assert "--security-opt" not in spec.extra_args
        assert "label=nested" not in spec.extra_args
        assert "--device" in spec.extra_args
        assert "/dev/fuse" in spec.extra_args

    def test_nested_containers_default_adds_nothing(self) -> None:
        """run.nested_containers=false (default) leaves extra_args untouched."""
        project = self._make_project()  # nested_containers defaults False
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="plain-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )

        spec = captured_runspec(sandbox_factory)
        assert "label=nested" not in spec.extra_args
        assert "/dev/fuse" not in spec.extra_args

    def test_perf_grants_perfmon_cap(self) -> None:
        """run.perf=true rides executor's typed caps channel, not extra_args."""
        project = self._make_project()
        project.perf = True
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
            patch(
                "terok.lib.orchestration.task_runners.container._maybe_warn_perf_restricted"
            ) as warn,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="perf-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )

        warn.assert_called_once()
        spec = captured_runspec(sandbox_factory)
        assert spec.caps == ("perfmon",)
        assert "--cap-add" not in spec.extra_args

    def test_perf_default_grants_nothing(self) -> None:
        """run.perf=false (default) passes no caps and skips the sysctl probe."""
        project = self._make_project()
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
            patch(
                "terok.lib.orchestration.task_runners.container._maybe_warn_perf_restricted"
            ) as warn,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="plain-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )

        warn.assert_not_called()
        spec = captured_runspec(sandbox_factory)
        assert spec.caps == ()

    def test_podman_args_appended_to_extra_args(self) -> None:
        """run.podman_args land verbatim after caller-supplied extra_args."""
        project = self._make_project()
        project.podman_args = ["-e", "HTTPS_PROXY=http://host:8118", "--shm-size=2g"]
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="t1",
                cname="proxy-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
                extra_args=["-p", "127.0.0.1:8080:8080"],
            )

        spec = captured_runspec(sandbox_factory)
        p_idx = spec.extra_args.index("-p")
        e_idx = spec.extra_args.index("-e")
        assert p_idx < e_idx  # caller flags first, project passthrough appends
        assert "HTTPS_PROXY=http://host:8118" in spec.extra_args
        assert "--shm-size=2g" in spec.extra_args

    def test_podman_args_managed_flag_refused_at_launch(self) -> None:
        """The launch path re-runs sandbox's gate on programmatic configs."""
        project = self._make_project()
        broker_context = BrokerContext("test", "task", "default")
        project.podman_args = ["--cap-add", "perfmon"]
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
            pytest.raises(SystemExit, match="--cap-add"),
        ):
            _run_container(
                broker_context=broker_context,
                task_id="t1",
                cname="bad-ctr",
                image="alpine:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
            )
        sandbox_factory.return_value.launch_prepared.assert_not_called()


# ── _maybe_warn_perf_restricted ───────────────────────────


class TestPerfParanoidWarning:
    """Verify the warn-not-fail posture of the perf sysctl preflight."""

    def _run_with_sysctl(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
    ) -> None:
        from terok.lib.orchestration.task_runners import container as mod

        sysctl = tmp_path / "perf_event_paranoid"
        if content is not None:
            sysctl.write_text(content)
        monkeypatch.setattr(mod, "PERF_EVENT_PARANOID_PATH", str(sysctl))
        mod._maybe_warn_perf_restricted()

    def test_warns_when_paranoid_blocks_perf(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """A hardened host (paranoid > 2) earns a warning naming the fix."""
        self._run_with_sysctl(tmp_path, monkeypatch, "4\n")
        out = capsys.readouterr().out
        assert "perf_event_paranoid=4" in out
        assert "sysctl kernel.perf_event_paranoid=2" in out

    def test_silent_when_sysctl_usable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """A usable sysctl (≤ 2) produces no output at all."""
        self._run_with_sysctl(tmp_path, monkeypatch, "2\n")
        assert capsys.readouterr().out == ""

    def test_silent_when_sysctl_unreadable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """Missing sysctl (non-Linux, sandboxed CI) is not a misconfiguration."""
        self._run_with_sysctl(tmp_path, monkeypatch, None)
        assert capsys.readouterr().out == ""


# ── _apply_unrestricted_env ───────────────────────────────


class TestApplyUnrestrictedEnv:
    """Verify unrestricted env injection."""

    def test_sets_flag_and_auto_approve(self) -> None:
        """Injects TEROK_UNRESTRICTED and all agent auto-approve vars."""
        from terok_executor import AgentRoster

        env: dict[str, str] = {}
        _apply_unrestricted_env(env)

        assert env["TEROK_UNRESTRICTED"] == "1"
        # Every canonical auto-approve key from the registry must be present
        expected = AgentRoster.shared().collect_all_auto_approve_env()
        for key, value in expected.items():
            assert env[key] == value, f"missing or wrong auto-approve key {key}"


# ── resolve_container_uuid ────────────────────────────────


class TestResolveContainerUuid:
    """``resolve_container_uuid`` wraps ``podman inspect -f '{{.Id}}'``."""

    @pytest.fixture(autouse=True)
    def _podman_available(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Supply a discovered executable alongside these mocked Podman responses."""
        monkeypatch.setattr(
            "terok.lib.orchestration.task_runners.shield.require_host_tool",
            lambda _name: str(MOCK_BASE / "host-bin" / "podman"),
        )

    def test_returns_inspected_id(self) -> None:
        """A live container yields the full UUID."""
        from terok.lib.orchestration.task_runners.shield import resolve_container_uuid

        with patch(
            "terok.lib.orchestration.task_runners.shield.subprocess.check_output",
            return_value="0123456789abcdef\n",
        ):
            assert resolve_container_uuid("my-task") == "0123456789abcdef"

    def test_raises_on_missing_container(self) -> None:
        """A failed ``podman inspect`` surfaces as ``RuntimeError`` (no swallow)."""
        from subprocess import CalledProcessError

        from terok.lib.orchestration.task_runners.shield import resolve_container_uuid

        with patch(
            "terok.lib.orchestration.task_runners.shield.subprocess.check_output",
            side_effect=CalledProcessError(125, ["podman"], stderr="no such container"),
        ):
            with pytest.raises(RuntimeError, match="podman inspect failed"):
                resolve_container_uuid("gone")

    def test_raises_on_empty_id(self) -> None:
        """Empty stdout is treated as a probe failure."""
        from terok.lib.orchestration.task_runners.shield import resolve_container_uuid

        with patch(
            "terok.lib.orchestration.task_runners.shield.subprocess.check_output",
            return_value="\n",
        ):
            with pytest.raises(RuntimeError, match="empty Id"):
                resolve_container_uuid("empty")


# ── Identity plumbing into launch_prepared ────────────────


class TestLaunchPreparedIdentity:
    """``_run_container`` threads project/task identity into the sidecar.

    The supervisor reads the sidecar JSON at OCI prestart hook time, so
    every ``podman run`` issued by terok must carry ``project_name`` /
    ``task_id`` / ``dossier_path`` for the supervisor to scope its
    state correctly.
    """

    def _make_project(self) -> MagicMock:
        from terok.lib.core.project_model import ProjectConfig

        p = MagicMock(spec=ProjectConfig)
        p.name = "proj-id-x"
        p.gpus = None
        p.wayland = "none"
        p.root = MOCK_TASK_DIR
        p.isolation = "shared"
        p.is_sealed = False
        p.memory = None
        p.shm_size = None
        p.cpus = None
        p.nested_containers = False
        p.perf = False
        p.podman_args = []
        p.runtime = None
        p.upstream_url = None
        p.shield_sets = ()
        p.known_family = None
        p.shield_allow = ()
        p.shield_override = ()
        return p

    def test_identity_kwargs_passed_through(self) -> None:
        """``launch_prepared`` receives ``project_name``, ``task_id``, ``dossier_path``."""
        from terok.lib.orchestration.tasks import dossier_path, tasks_meta_dir

        project = self._make_project()
        with (
            patch(
                "terok.lib.orchestration.task_runners.container._agent_runner"
            ) as sandbox_factory,
        ):
            _run_container(
                broker_context=BrokerContext("test", "task", "default"),
                task_id="task-id-y",
                cname="proj-id-x-cli-y",
                image="img:latest",
                env={},
                volumes=[],
                project=project,
                task_dir=MOCK_TASK_DIR,
                command=["true"],
            )

        kwargs = sandbox_factory.return_value.launch_prepared.call_args.kwargs
        assert (
            kwargs["project_id"] == "proj-id-x"
        )  # executor API kwarg name (value is the project name)
        assert kwargs["task_id"] == "task-id-y"
        expected_dossier = dossier_path(tasks_meta_dir("proj-id-x"), "task-id-y")
        assert kwargs["dossier_path"] == expected_dossier
