# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Textual-native new-project wizard screens.

These drive the three modal screens via Textual's built-in ``Pilot``
harness.  The heavy semantic tests (question schema, validation,
rendering) live in ``tests/unit/lib/test_wizard.py`` — this module
just confirms the screens wire the right widgets to the shared
``validate_answer`` and dismiss with the expected results.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from textual.app import App
from textual.widgets import Button, Checkbox, Input, Label, RadioButton, RadioSet, Static, TextArea

from terok.lib.domain.wizards.new_project import QUESTIONS, Question
from terok.tui.wizard_screens import ProjectReviewScreen, WizardFormScreen


def _question(key: str) -> Question:
    for q in QUESTIONS:
        if q.key == key:
            return q
    raise AssertionError(f"No question with key {key!r}")


_SENTINEL_PENDING = object()


class _WizardHost(App):
    """Minimal test host that pushes a screen and stashes its dismissal result.

    Uses the callback form of ``push_screen`` because ``push_screen_wait``
    requires a running worker — Textual's ``run_test`` does not provide
    one out of the box.
    """

    def __init__(self, screen) -> None:
        super().__init__()
        self._screen_to_push = screen
        self.result: object = _SENTINEL_PENDING

    def on_mount(self) -> None:
        self.push_screen(self._screen_to_push, self._capture)

    def _capture(self, result: object) -> None:
        self.result = result


# ── WizardFormScreen ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_wizard_form_cancel_dismisses_with_none() -> None:
    """Pressing Cancel dismisses the form with ``None``."""
    app = _WizardHost(WizardFormScreen())
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.click("#wizard-form-cancel")
        await pilot.pause()
    assert app.result is None


@pytest.mark.asyncio
async def test_wizard_form_submit_blocks_on_validation_error() -> None:
    """Empty required project_name surfaces the shared ``validate_answer`` message."""
    app = _WizardHost(WizardFormScreen())
    async with app.run_test() as pilot:
        await pilot.pause()
        # Leave project_name empty and click Create — should NOT dismiss.
        await pilot.click("#wizard-form-create")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, WizardFormScreen)
        error_label = screen.query_one("#wizard-error-project_name", Label)
        rendered = error_label.render()
        assert "required" in str(rendered).lower()
    # Still showing the form when the test exited — no dismissal.
    assert app.result is _SENTINEL_PENDING


@pytest.mark.asyncio
async def test_wizard_form_submit_returns_collected_dict() -> None:
    """Valid inputs across every question dismiss with a complete values dict."""
    app = _WizardHost(WizardFormScreen())
    async with app.run_test() as pilot:
        await pilot.pause()
        # Fill project_name so validation passes.
        pid_input = app.screen.query_one("#wizard-field-project_name", Input)
        pid_input.value = "demo-proj"
        # Leave upstream + branch + snippet empty (all optional).
        await pilot.click("#wizard-form-create")
        await pilot.pause()
    assert isinstance(app.result, dict)
    assert app.result["project_name"] == "demo-proj"
    # First radio button is pre-selected on each choice; confirm it mapped
    # through to the slug, not the label.
    assert app.result["security_class"] == _question("security_class").resolve_choices()[0].slug
    assert app.result["base"] == _question("base").default
    # The wizard offers the recommended egress sets: their radio comes first.
    assert app.result["egress_sets"] == "recommended"
    assert app.result["shared_dir"] == "yes"
    # Optional fields default to empty strings.
    assert app.result["upstream_url"] == ""
    assert app.result["default_branch"] == ""
    assert app.result["user_snippet"] == ""
    # Default path: the user did not open the "Override agents…" modal, so
    # ``agents`` is absent — the project inherits the global default
    # written via ``terok agents set``.
    assert "agents" not in app.result


@pytest.mark.asyncio
async def test_shared_dir_defaults_on_and_stays_off_after_back() -> None:
    """Review → Back must not silently re-enable a declined project share."""
    app = _WizardHost(WizardFormScreen(initial={"project_name": "demo-proj"}))
    async with app.run_test() as pilot:
        share = app.screen.query_one("#wizard-field-shared_dir", Checkbox)
        assert share.value
        share.toggle()
        await pilot.click("#wizard-form-create")
        await pilot.pause()
    assert isinstance(app.result, dict)
    assert app.result["shared_dir"] == "no"
    restored = _WizardHost(WizardFormScreen(initial=app.result))
    async with restored.run_test():
        assert not restored.screen.query_one("#wizard-field-shared_dir", Checkbox).value


@pytest.mark.asyncio
async def test_wizard_form_lowercases_project_name() -> None:
    """``str.lower`` transform runs before validation on submit."""
    app = _WizardHost(WizardFormScreen())
    async with app.run_test() as pilot:
        await pilot.pause()
        app.screen.query_one("#wizard-field-project_name", Input).value = "MixedCaseID"
        await pilot.click("#wizard-form-create")
        await pilot.pause()
    assert isinstance(app.result, dict)
    assert app.result["project_name"] == "mixedcaseid"


@pytest.mark.asyncio
async def test_wizard_agents_button_default_label_is_override() -> None:
    """No override staged → button reads 'Override agents…' so users see the opt-in."""
    from textual.widgets import Button

    app = _WizardHost(WizardFormScreen())
    async with app.run_test() as pilot:
        await pilot.pause()
        label = str(app.screen.query_one("#wizard-form-agents", Button).label)
    assert label == "Override agents…"


@pytest.mark.asyncio
async def test_wizard_agents_button_label_shows_staged_selection() -> None:
    """A prefill ``agents`` value flips the button label to the staged value."""
    from textual.widgets import Button

    app = _WizardHost(WizardFormScreen(initial={"agents": "claude,vibe"}))
    async with app.run_test() as pilot:
        await pilot.pause()
        label = str(app.screen.query_one("#wizard-form-agents", Button).label)
    assert label == "Agents: claude,vibe"


@pytest.mark.asyncio
async def test_wizard_submit_includes_agents_only_when_overridden() -> None:
    """Form result carries ``agents`` only when the override modal returned a value."""
    from textual.widgets import Input

    app = _WizardHost(WizardFormScreen(initial={"agents": "claude"}))
    async with app.run_test() as pilot:
        await pilot.pause()
        app.screen.query_one("#wizard-field-project_name", Input).value = "demo"
        await pilot.click("#wizard-form-create")
        await pilot.pause()
    assert isinstance(app.result, dict)
    assert app.result["agents"] == "claude"


@pytest.mark.asyncio
async def test_wizard_modal_dismissal_updates_staged_override() -> None:
    """When the AgentsSelectScreen returns a value, the form captures it."""
    from textual.widgets import Button

    app = _WizardHost(WizardFormScreen())
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, WizardFormScreen)
        # modal integration covered by test_agents_screen.py
        screen._on_agents_dismissed("all,-vibe")
        await pilot.pause()
        label = str(screen.query_one("#wizard-form-agents", Button).label)
    assert label == "Agents: all,-vibe"


@pytest.mark.asyncio
async def test_wizard_form_radio_selection_picks_other_option() -> None:
    """Selecting the second radio on a choice question flips the dismissed slug."""
    app = _WizardHost(WizardFormScreen())
    async with app.run_test() as pilot:
        await pilot.pause()
        # Select the second option of security_class (gatekeeping).
        sec_radioset = app.screen.query_one("#wizard-field-security_class", RadioSet)
        buttons = list(sec_radioset.query(RadioButton))
        buttons[1].value = True
        app.screen.query_one("#wizard-field-project_name", Input).value = "p1"
        await pilot.click("#wizard-form-create")
        await pilot.pause()
    assert isinstance(app.result, dict)
    assert app.result["security_class"] == _question("security_class").resolve_choices()[1].slug


@pytest.mark.asyncio
async def test_base_dropdown_defaults_and_submits() -> None:
    """The base question renders as a defaulted dropdown; submit carries it."""
    from textual.widgets import Select

    app = _WizardHost(WizardFormScreen())
    async with app.run_test() as pilot:
        await pilot.pause()
        base_select = app.screen.query_one("#wizard-field-base", Select)
        assert base_select.value == "fedora"
        # The custom-image field exists but is hidden on the happy path.
        assert app.screen.query_one("#wizard-field-custom-image", Input).display is False
        app.screen.query_one("#wizard-field-project_name", Input).value = "p1"
        await pilot.click("#wizard-form-create")
        await pilot.pause()
    assert isinstance(app.result, dict)
    assert app.result["base"] == "fedora"
    assert app.result["gpus"] == ""


@pytest.mark.asyncio
async def test_custom_base_reveals_input_and_requires_image() -> None:
    """Custom base shows the image input; empty image blocks, value submits."""
    from textual.widgets import Select

    app = _WizardHost(WizardFormScreen())
    async with app.run_test() as pilot:
        await pilot.pause()
        app.screen.query_one("#wizard-field-base", Select).value = "custom"
        await pilot.pause()
        image_input = app.screen.query_one("#wizard-field-custom-image", Input)
        assert image_input.display is True
        app.screen.query_one("#wizard-field-project_name", Input).value = "p1"
        await pilot.click("#wizard-form-create")
        await pilot.pause()
        error = str(app.screen.query_one("#wizard-error-custom-image", Label).render())
        assert "required" in error
        image_input.value = "rockylinux:9"
        await pilot.pause(0.4)
        await pilot.click("#wizard-form-create")
        await pilot.pause()
    assert isinstance(app.result, dict)
    assert app.result["custom_image"] == "rockylinux:9"


@pytest.mark.asyncio
async def test_gpu_base_defaults_gpu_button_and_value() -> None:
    """Picking a GPU software-stack base defaults the GPU field to its vendor."""
    from textual.widgets import Select

    app = _WizardHost(WizardFormScreen())
    async with app.run_test() as pilot:
        await pilot.pause()
        base_select = app.screen.query_one("#wizard-field-base", Select)
        base_select.value = "rocm"
        await pilot.pause()
        label = str(app.screen.query_one("#wizard-form-gpus", Button).label)
        assert label == "GPU: amd"
        app.screen.query_one("#wizard-field-project_name", Input).value = "p1"
        await pilot.click("#wizard-form-create")
        await pilot.pause()
    assert isinstance(app.result, dict)
    assert app.result["gpus"] == "amd"


@pytest.mark.asyncio
async def test_restored_derived_gpu_default_stays_derived() -> None:
    """Back round-trip: a base-derived selector must keep following the base."""
    from textual.widgets import Select

    app = _WizardHost(WizardFormScreen(initial={"base": "rocm", "gpus": "amd"}))
    async with app.run_test() as pilot:
        await pilot.pause()
        app.screen.query_one("#wizard-field-base", Select).value = "nvidia"
        await pilot.pause()
        label = str(app.screen.query_one("#wizard-form-gpus", Button).label)
    assert label == "GPU: nvidia"


@pytest.mark.asyncio
async def test_restored_explicit_gpu_choice_survives_base_change() -> None:
    """Back round-trip: an explicit selector is not re-derived from the base."""
    from textual.widgets import Select

    app = _WizardHost(WizardFormScreen(initial={"base": "rocm", "gpus": "amd:1"}))
    async with app.run_test() as pilot:
        await pilot.pause()
        app.screen.query_one("#wizard-field-base", Select).value = "nvidia"
        await pilot.pause()
        label = str(app.screen.query_one("#wizard-form-gpus", Button).label)
    assert label == "GPU: amd:1"


@pytest.mark.asyncio
async def test_gpu_modal_selection_overrides_base_default() -> None:
    """An explicit GPU choice survives later base changes."""
    from textual.widgets import Select

    app = _WizardHost(WizardFormScreen())
    async with app.run_test() as pilot:
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, WizardFormScreen)
        screen._on_gpus_dismissed("nvidia:0,intel")
        await pilot.pause()
        assert str(screen.query_one("#wizard-form-gpus", Button).label) == "GPU: nvidia:0,intel"
        screen.query_one("#wizard-field-base", Select).value = "rocm"
        await pilot.pause()
        # Explicit selection is not clobbered by the base's implied vendor.
        assert str(screen.query_one("#wizard-form-gpus", Button).label) == "GPU: nvidia:0,intel"


# ── ProjectReviewScreen ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_review_screen_back_dismisses_with_sentinel() -> None:
    """Back button returns ``REVIEW_BACK`` — caller re-opens form with prefill."""
    from terok.tui.wizard_screens import REVIEW_BACK

    app = _WizardHost(ProjectReviewScreen("demo", "project:\n  id: demo\n"))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.click("#wizard-review-back")
        await pilot.pause()
    assert app.result is REVIEW_BACK


@pytest.mark.asyncio
async def test_review_screen_cancel_action_abandons_with_none() -> None:
    """The ``cancel`` action (Esc binding) abandons the wizard — distinct from Back."""
    app = _WizardHost(ProjectReviewScreen("demo", "project:\n  id: demo\n"))
    async with app.run_test() as pilot:
        await pilot.pause()
        # Pilot key-press forwarding to modal bindings is flaky across
        # Textual versions; invoke the bound action directly — the
        # binding itself is covered by the screen's BINDINGS list.
        screen = app.screen
        assert isinstance(screen, ProjectReviewScreen)
        screen.action_cancel()
        await pilot.pause()
    assert app.result is None


@pytest.mark.asyncio
async def test_review_screen_initialize_returns_edited_yaml() -> None:
    """Edits to the TextArea flow through to the dismissed string."""
    app = _WizardHost(ProjectReviewScreen("demo", "project:\n  id: demo\n"))
    async with app.run_test() as pilot:
        await pilot.pause()
        ta = app.screen.query_one("#wizard-review-yaml", TextArea)
        ta.text = "project:\n  id: demo\n  edited: true\n"
        await pilot.click("#wizard-review-init")
        await pilot.pause()
    assert app.result == "project:\n  id: demo\n  edited: true\n"


@pytest.mark.asyncio
async def test_review_screen_textarea_keeps_tab_on_focus_ring() -> None:
    """Tab cycles widgets — the project template uses 2-space indent.

    A literal tab inside the YAML would silently corrupt the file, and
    Shift-Tab to escape the editor was a UX wart that hid the
    "Initialize project" button from new users.  YAML language +
    coloured theme are also asserted here so a dependency upgrade
    that drops either is caught.
    """
    app = _WizardHost(ProjectReviewScreen("demo", "project:\n  id: demo\n"))
    async with app.run_test() as pilot:
        await pilot.pause()
        ta = app.screen.query_one("#wizard-review-yaml", TextArea)
        assert ta.tab_behavior == "focus"
        assert ta.language == "yaml"
        assert ta.theme == "vscode_dark"


@pytest.mark.asyncio
async def test_review_screen_refuses_to_initialize_an_invalid_text() -> None:
    """Initialize stays on the screen, with the reason, while the validator refuses the text."""
    from terok.tui.text_screens import ValidationErrorLine

    screen = ProjectReviewScreen(
        "demo",
        "project:\n  id: demo\n",
        validate=lambda text: "broken" if "bogus" in text else None,
    )
    app = _WizardHost(screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        ta = app.screen.query_one("#wizard-review-yaml", TextArea)
        ta.text = "project:\n  bogus: 1\n"
        await pilot.click("#wizard-review-init")
        await pilot.pause()
        assert app.result is _SENTINEL_PENDING
        assert app.screen.query_one(ValidationErrorLine).display

        ta.text = "project:\n  id: demo\n"
        # A second click within the button's press effect is debounced; press directly.
        app.screen.query_one("#wizard-review-init", Button).press()
        await pilot.pause()
    assert app.result == "project:\n  id: demo\n"


@pytest.mark.asyncio
async def test_review_screen_offers_editor_only_when_edits_go_there() -> None:
    app = _WizardHost(ProjectReviewScreen("demo", "project:\n  id: demo\n"))
    async with app.run_test() as pilot:
        await pilot.pause()
        assert not app.screen.query("#wizard-review-external")


@pytest.mark.asyncio
async def test_review_screen_editor_round_trip_replaces_the_text() -> None:
    """The text the operator accepts in ``$EDITOR`` lands back in the review pane."""
    from unittest.mock import AsyncMock

    edit_externally = AsyncMock(return_value="project:\n  id: demo\n  edited: true\n")
    screen = ProjectReviewScreen("demo", "project:\n  id: demo\n", edit_externally=edit_externally)
    app = _WizardHost(screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.click("#wizard-review-external")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        ta = app.screen.query_one("#wizard-review-yaml", TextArea)
        assert ta.text == "project:\n  id: demo\n  edited: true\n"
    edit_externally.assert_awaited_once_with("project:\n  id: demo\n")


@pytest.mark.asyncio
async def test_review_screen_abandoned_editor_round_trip_keeps_the_text() -> None:
    from unittest.mock import AsyncMock

    edit_externally = AsyncMock(return_value=None)
    screen = ProjectReviewScreen("demo", "project:\n  id: demo\n", edit_externally=edit_externally)
    app = _WizardHost(screen)
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.click("#wizard-review-external")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert app.screen.query_one("#wizard-review-yaml", TextArea).text == (
            "project:\n  id: demo\n"
        )
    edit_externally.assert_awaited_once_with("project:\n  id: demo\n")


@pytest.mark.asyncio
async def test_review_screen_editor_failure_is_reported() -> None:
    """A failing round-trip (a malformed ``$EDITOR``, say) shows why instead of vanishing."""
    from unittest.mock import AsyncMock, MagicMock

    screen = ProjectReviewScreen(
        "demo",
        "project:\n  id: demo\n",
        edit_externally=AsyncMock(side_effect=ValueError("No closing quotation")),
    )
    app = _WizardHost(screen)
    app.notify = MagicMock()  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.click("#wizard-review-external")
        await pilot.pause()
        await app.workers.wait_for_complete()
        assert app.screen.query_one("#wizard-review-yaml", TextArea).text == (
            "project:\n  id: demo\n"
        )
    message = app.notify.call_args.args[0]
    assert "project.yml — demo" in message
    assert "No closing quotation" in message
    assert app.notify.call_args.kwargs["severity"] == "error"
    assert app.notify.call_args.kwargs["markup"] is False


@pytest.mark.asyncio
async def test_form_offers_editor_for_the_snippet_only_when_edits_go_there() -> None:
    app = _WizardHost(WizardFormScreen())
    async with app.run_test() as pilot:
        await pilot.pause()
        assert not app.screen.query(".wizard-external-edit")


@pytest.mark.asyncio
async def test_form_snippet_round_trips_through_the_editor() -> None:
    """The Docker snippet field is edited in ``$EDITOR`` like every other text."""
    from unittest.mock import AsyncMock

    edit_externally = AsyncMock(return_value="RUN dnf install -y jq\n")
    app = _WizardHost(WizardFormScreen(edit_externally=edit_externally))
    async with app.run_test() as pilot:
        await pilot.pause()
        app.screen.query_one(".wizard-external-edit", Button).press()
        await pilot.pause()
        await app.workers.wait_for_complete()
        area = app.screen.query_one("#wizard-field-user_snippet", TextArea)
        assert area.text == "RUN dnf install -y jq\n"
    edit_externally.assert_awaited_once_with("")


# ── Registry-level smoke ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_form_renders_one_widget_per_question() -> None:
    """Each declared question produces a field with the expected ID."""
    app = _WizardHost(WizardFormScreen())
    async with app.run_test() as pilot:
        await pilot.pause()
        for q in QUESTIONS:
            # The field widget exists and has the deterministic ID the
            # read_raw loop relies on.
            assert app.screen.query_one(f"#wizard-field-{q.key}")


def test_touched_wizard_yaml_survives_roundtrip() -> None:
    """Integration: form dict → render → write_project_yaml round-trips content."""
    from terok.lib.domain.wizards.new_project import (
        render_project_yaml,
        write_project_yaml,
    )

    values = {
        "security_class": "online",
        "base": "ubuntu",
        "project_name": "roundtrip",
        "upstream_url": "",
        "default_branch": "main",
        "agents": "all",
        "user_snippet": "",
        "egress_sets": "recommended",
        "shared_dir": "yes",
    }
    rendered = render_project_yaml(values)
    with (
        tempfile.TemporaryDirectory() as td,
        patch("terok.lib.domain.wizards.new_project.user_projects_dir", return_value=Path(td)),
    ):
        path = write_project_yaml("roundtrip", rendered, overwrite=True)
        assert path.read_text() == rendered


# ── InitProgressScreen — SSH panel layout ─────────────────────────────


@pytest.mark.asyncio
async def test_ssh_panel_usable_on_80x24() -> None:
    """On short terminals the SSH panel claims the log's rows reactively —
    the continue button stays on-screen and the panel border closes."""
    from terok.tui.wizard_screens import InitProgressScreen

    with patch.object(InitProgressScreen, "_run_init_with_confirm", lambda self: None):
        app = _WizardHost(InitProgressScreen("demo"))
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, InitProgressScreen)
            screen.query_one("#wizard-init-ssh-key").styles.display = "block"
            screen._apply_ssh_layout()
            await pilot.pause()
            assert screen.query_one("#wizard-init-log").display is False
            cont = screen.query_one("#wizard-init-ssh-continue")
            assert cont.region.height > 0
            assert cont.region.y + cont.region.height <= 24
            panel = screen.query_one("#wizard-init-ssh-key")
            buttons = screen.query_one("#wizard-init-ssh-buttons")
            # The panel's bottom border renders below its last child.
            assert buttons.region.y + buttons.region.height < panel.region.y + panel.region.height
            screen.query_one("#wizard-init-ssh-key").styles.display = "none"
            screen._apply_ssh_layout()
            await pilot.pause()
            assert screen.query_one("#wizard-init-log").display is True


@pytest.mark.asyncio
async def test_ssh_panel_keeps_log_on_tall_terminals() -> None:
    """Plenty of rows: the log stays while the panel is up."""
    from terok.tui.wizard_screens import InitProgressScreen

    with patch.object(InitProgressScreen, "_run_init_with_confirm", lambda self: None):
        app = _WizardHost(InitProgressScreen("demo"))
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, InitProgressScreen)
            screen.query_one("#wizard-init-ssh-key").styles.display = "block"
            screen._apply_ssh_layout()
            await pilot.pause()
            assert screen.query_one("#wizard-init-log").display is True


# ── InitProgressScreen — error paths ──────────────────────────────────


@pytest.mark.asyncio
async def test_init_screen_write_failure_surfaces_in_log() -> None:
    """A failed ``write_project_yaml`` renders the error and enables Close.

    The worker's facade pipeline is *not* entered — a write that fails
    is a stale project.yml waiting to happen, and downstream steps
    would just fail secondarily on a confusing error.
    """
    from terok.tui.wizard_screens import InitOutcome, InitProgressScreen

    def _boom(*_args, **_kwargs):
        raise OSError("read-only filesystem")

    app = _WizardHost(InitProgressScreen("demo", "project:\n  id: demo\n"))
    with (
        patch("terok.tui.wizard_screens.write_project_yaml", side_effect=_boom),
        patch("terok.tui.wizard_screens.InitProgressScreen._run_init") as mock_run_init,
    ):
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, InitProgressScreen)
            close_button = screen.query_one("#wizard-init-close")
            # Close button is enabled so the user can dismiss cleanly.
            assert close_button.disabled is False
            # The worker was never invoked on the failed-write path.
            mock_run_init.assert_not_called()
            # The outcome is FAILED — a write error is a real failure.
            assert screen._outcome is InitOutcome.FAILED


@pytest.mark.asyncio
async def test_init_screen_decline_overwrite_distinguishes_from_failure() -> None:
    """User-declined overwrite sets ``DECLINED`` — not FAILED — so the caller doesn't warn.

    The InitProgressScreen only pushes the confirm modal when the
    project.yml already exists, so we fabricate that via a patched
    ``_existing_project_yaml_path`` and a patched overwrite confirmer
    that returns False.  No filesystem write happens on this path.
    """
    from terok.tui.wizard_screens import InitOutcome, InitProgressScreen

    app = _WizardHost(InitProgressScreen("demo", "project:\n  id: demo\n"))
    with (
        patch.object(
            InitProgressScreen,
            "_existing_project_yaml_path",
            return_value=Path("/tmp/terok-testing/demo/project.yml"),
        ),
        patch.object(InitProgressScreen, "_confirm_overwrite", return_value=False),
        patch("terok.tui.wizard_screens.write_project_yaml") as mock_write,
        patch.object(InitProgressScreen, "_run_init") as mock_run_init,
    ):
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, InitProgressScreen)
            # Neither the write nor the worker ran.
            mock_write.assert_not_called()
            mock_run_init.assert_not_called()
            # Outcome distinguishes decline from failure.
            assert screen._outcome is InitOutcome.DECLINED
            # Close button is enabled with the neutral variant.
            close_button = screen.query_one("#wizard-init-close")
            assert close_button.disabled is False
            assert close_button.variant == "default"


@pytest.mark.asyncio
async def test_failed_step_is_marked_without_widget_readback() -> None:
    """A step failure marks the running step via tracked state.

    Regression: the old path read the step text back through
    ``Static.renderable``, which newer Textual removed — every init
    failure then added an 'Unexpected wizard error' line and left the
    failed step showing the running spinner.
    """
    from terok.tui.wizard_screens import InitProgressScreen

    fake_project = MagicMock()
    fake_project.provision_ssh_key.side_effect = RuntimeError("boom")
    fake_project.suggested_ssh_key_comment.return_value = None

    with patch.object(InitProgressScreen, "on_mount", new=AsyncMock()):
        app = _WizardHost(InitProgressScreen("demo"))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, InitProgressScreen)
            with patch("terok.lib.api.get_project", return_value=fake_project):
                await screen._run_init()
            await pilot.pause()
            step = str(screen.query_one("#wizard-init-step-ssh", Static).render())
            assert "boom" in step
            assert "⋯" not in step


@pytest.mark.asyncio
async def test_init_reports_a_project_that_does_not_load() -> None:
    """A project.yml that fails to load is logged; the SystemExit must not end the TUI."""
    from terok.tui.wizard_screens import InitProgressScreen

    with patch.object(InitProgressScreen, "on_mount", new=AsyncMock()):
        app = _WizardHost(InitProgressScreen("demo"))
        async with app.run_test() as pilot:
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, InitProgressScreen)
            with patch("terok.lib.api.get_project", side_effect=SystemExit("Invalid project.yml")):
                await screen._run_init()
            await pilot.pause()
            log_text = "\n".join(str(line) for line in screen.query_one("#wizard-init-log").lines)
            assert "Invalid project.yml" in log_text


# ── Form prefill (Back round-trip preservation) ──────────────────────


@pytest.mark.asyncio
async def test_form_prefill_populates_widgets() -> None:
    """Re-opening the form with an *initial* dict restores every field."""
    initial = {
        "security_class": _question("security_class").resolve_choices()[1].slug,  # second choice
        "base": _question("base").resolve_choices()[2].slug,
        "project_name": "kept-from-back",
        "upstream_url": "https://example.com/r.git",
        "default_branch": "dev",
        "user_snippet": "RUN echo hi",
    }
    app = _WizardHost(WizardFormScreen(initial=initial))
    async with app.run_test() as pilot:
        await pilot.pause()
        # Text and editor fields carry the prefill verbatim.
        assert app.screen.query_one("#wizard-field-project_name", Input).value == "kept-from-back"
        assert (
            app.screen.query_one("#wizard-field-upstream_url", Input).value
            == "https://example.com/r.git"
        )
        assert app.screen.query_one("#wizard-field-default_branch", Input).value == "dev"
        assert app.screen.query_one("#wizard-field-user_snippet", TextArea).text == "RUN echo hi"
        # Radio preselection picks the prefilled slug, not the first option.
        sec_rs = app.screen.query_one("#wizard-field-security_class", RadioSet)
        pressed = sec_rs.pressed_button
        assert pressed is not None
        assert pressed.name == initial["security_class"]


# ── App-owned initialization action ──────────────────────────────────


@pytest.mark.asyncio
async def test_dispatched_init_replays_and_tails_ansi_output() -> None:
    """The view renders captured ANSI lines and releases every subscription on unmount."""
    from rich.text import Text

    from terok.tui.console_log import ConsoleLogEntry
    from terok.tui.wizard_screens import InitOutcome, InitProgressScreen

    screen = InitProgressScreen("demo")
    entry = ConsoleLogEntry(id=1, title="Init", argv=["x"], command="x")
    entry.append("already captured")
    fake_app = MagicMock()
    fake_app.dispatch_console_action.return_value = entry
    log = MagicMock()
    with (
        patch.object(InitProgressScreen, "app", new_callable=PropertyMock, return_value=fake_app),
        patch.object(screen, "query_one", return_value=log),
    ):
        screen._dispatch_initialization(None)
        entry.append("\x1b[90mSTEP 3/15: RUN pip install\x1b[0m done")
        assert screen._outcome is InitOutcome.BACKGROUND
        tailed = [c.args[0] for c in log.write.call_args_list if isinstance(c.args[0], Text)]
        assert [text.plain for text in tailed] == [
            "already captured",
            "STEP 3/15: RUN pip install done",
        ]
        assert tailed[1].spans
        screen.on_unmount()
        log.reset_mock()
        entry.append("completed after dismissal")
        entry.finish(0)
        log.write.assert_not_called()
        assert not entry._line_subs
        assert not entry._finish_subs
    fake_app.dispatch_console_action.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code", [0, 1])
async def test_dispatched_init_completion_updates_open_dialog(exit_code: int) -> None:
    """Finished actions update the visible badge and close outcome without another dispatch."""
    from terok.tui.console_log import ConsoleLogEntry
    from terok.tui.wizard_screens import InitOutcome, InitProgressScreen

    screen = InitProgressScreen("demo")
    entry = ConsoleLogEntry(id=1, title="Init", argv=["x"], command="x")
    app = _WizardHost(screen)
    with patch.object(InitProgressScreen, "on_mount", new=AsyncMock()):
        async with app.run_test() as pilot:
            app.dispatch_console_action = MagicMock(return_value=entry)
            screen._dispatch_initialization(None)
            entry.finish(exit_code)
            await pilot.pause()
            button = screen.query_one("#wizard-init-close", Button)
            assert str(button.label) == ("Done" if exit_code == 0 else "Close")
            assert not button.disabled
            await pilot.click(button)
            assert app.result is (InitOutcome.SUCCESS if exit_code == 0 else InitOutcome.FAILED)


@pytest.mark.asyncio
async def test_init_offers_pending_prompt_without_stealing_focus() -> None:
    """Input status reveals an explicit prompt button while preserving keyboard focus."""
    from terok.tui.console_log import ConsoleLogEntry
    from terok.tui.wizard_screens import InitProgressScreen

    screen = InitProgressScreen("demo")
    entry = ConsoleLogEntry(id=1, title="Init", argv=["x"], command="x")
    app = _WizardHost(screen)
    open_prompt = MagicMock()
    with patch.object(InitProgressScreen, "on_mount", new=AsyncMock()):
        async with app.run_test() as pilot:
            app.dispatch_console_action = MagicMock(return_value=entry)
            screen._dispatch_initialization(None)
            screen._finish_with_close_button()
            close = screen.query_one("#wizard-init-close", Button)
            close.focus()
            entry.add_input("ssh-question", open_prompt)
            await pilot.pause()
            answer = screen.query_one("#wizard-init-answer", Button)
            assert answer.display
            assert app.focused is close
            open_prompt.assert_not_called()
            await pilot.click(answer)
            open_prompt.assert_called_once()
            entry.remove_input("ssh-question")
            await pilot.pause()
            assert not answer.display


_SSH_RESULT = {
    "key_id": 7,
    "comment": "tk-main:demo",
    "public_line": "ssh-ed25519 AAAA tk-main:demo",
    "fingerprint": "SHA256:abc",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("dismiss", ["button", "escape"])
@pytest.mark.parametrize("registration", [False, True])
async def test_init_dismissal_keeps_single_background_action_running(
    dismiss: str, registration: bool
) -> None:
    """Dismissal after SSH preserves the app worker, full log and completion callback."""
    from terok.tui.console_log import ConsoleLogRegistry
    from terok.tui.wizard_screens import InitOutcome, InitProgressScreen

    project = MagicMock()
    project.needs_ssh_key_registration = registration
    project.provision_ssh_key.return_value = _SSH_RESULT
    project.suggested_ssh_key_comment.return_value = None
    complete = MagicMock()
    screen = InitProgressScreen("demo", on_complete=complete)
    release = asyncio.Event()
    registry = ConsoleLogRegistry()

    class _Host(_WizardHost):
        def dispatch_console_action(self, ref, *args, title, env, on_complete):
            """Model a captured app worker without starting Podman."""
            assert ref == "terok.tui.worker_actions:initialize_project"
            entry = registry.create(title, ["init"], "init")

            async def initialize():
                entry.append("=== Generate Dockerfiles ===")
                entry.append("=== Build images ===")
                await release.wait()
                entry.append("=== Sync git gate ===")
                entry.finish(0)
                on_complete(entry)

            self.run_worker(initialize())
            return entry

    with (
        patch("terok.lib.api.get_project", return_value=project),
        patch("terok.lib.api.summarize_ssh_init"),
        patch.object(
            InitProgressScreen, "_askpass_subprocess_env", new=AsyncMock(return_value=None)
        ),
    ):
        app = _Host(screen)
        async with app.run_test(size=(100, 40)) as pilot:
            for _ in range(40):
                await pilot.pause()
                if registry.entries or screen.query_one("#wizard-init-ssh-key").display:
                    break
            if registration:
                assert not registry.entries
                assert screen.query_one("#wizard-init-close", Button).disabled
                await pilot.click("#wizard-init-ssh-continue")
            for _ in range(40):
                await pilot.pause()
                if registry.entries:
                    break
            assert len(registry.entries) == 1
            entry = registry.entries[0]
            button = screen.query_one("#wizard-init-close", Button)
            assert not button.disabled
            assert str(button.label) == "Dismiss"
            if dismiss == "button":
                await pilot.click(button)
            else:
                await pilot.press("escape")
            await pilot.pause()
            assert app.result is InitOutcome.BACKGROUND
            assert entry.running
            assert not entry._line_subs
            assert not entry._finish_subs
            complete.assert_not_called()
            release.set()
            await app.workers.wait_for_complete()
            assert entry.ok
            assert "=== Sync git gate ===" in entry.lines
            complete.assert_called_once_with(entry)


@pytest.mark.asyncio
@pytest.mark.parametrize("accept", [False, True])
async def test_init_confirms_separate_storage_before_ssh(tmp_path: Path, accept: bool) -> None:
    """Declining must skip setup; approval travels alongside any askpass settings."""
    from terok.lib.api.agents import ImageBuilder
    from terok.lib.util.confirm import ASSUME_YES_ENV
    from terok.tui.wizard_screens import InitOutcome, InitProgressScreen

    project = MagicMock(needs_ssh_key_registration=False)
    project.config.agents = "opencode"
    project.suggested_ssh_key_comment.return_value = None
    project.provision_ssh_key.return_value = _SSH_RESULT
    screen = InitProgressScreen("demo")
    app = _WizardHost(screen)
    with (
        patch("terok.lib.api.get_project", return_value=project),
        patch("terok.lib.api.summarize_ssh_init"),
        patch("terok.lib.orchestration.image.project_mounts_dir", return_value=tmp_path),
        patch.object(
            ImageBuilder, "storage_transition_warning", return_value="New OpenCode storage"
        ),
        patch.object(app, "push_screen_wait", return_value=accept) as ask,
        patch.object(screen, "_askpass_subprocess_env", return_value={"SSH_ASKPASS": "helper"}),
        patch.object(screen, "_dispatch_initialization") as dispatch,
    ):
        async with app.run_test() as pilot:
            await pilot.pause()
            await screen.workers.wait_for_complete()
            ask.assert_awaited_once()
            if accept:
                dispatch.assert_called_once_with({"SSH_ASKPASS": "helper", ASSUME_YES_ENV: "1"})
            else:
                assert screen._outcome is InitOutcome.DECLINED
                project.provision_ssh_key.assert_not_called()
                dispatch.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["demo-1", "deploy", None])
async def test_init_offers_editable_key_comment_before_creating(choice: str | None) -> None:
    """Accepting a name provisions once; cancelling does not create a key."""
    from terok.tui.ssh_key_screens import SshKeyCommentScreen
    from terok.tui.wizard_screens import InitOutcome, InitProgressScreen

    project = MagicMock()
    project.suggested_ssh_key_comment.return_value = "demo-1"
    project.provision_ssh_key.return_value = _SSH_RESULT
    project.needs_ssh_key_registration = False
    project.config.gate_enabled = False
    screen = InitProgressScreen("demo")
    app = _WizardHost(screen)
    with (
        patch("terok.lib.api.get_project", return_value=project),
        patch("terok.lib.api.summarize_ssh_init"),
        patch("terok.lib.api.generate_dockerfiles"),
        patch.object(
            InitProgressScreen, "_askpass_subprocess_env", new=AsyncMock(return_value=None)
        ),
        patch.object(
            InitProgressScreen,
            "_dispatch_initialization",
            side_effect=lambda _env: setattr(screen, "_outcome", InitOutcome.SUCCESS),
        ),
    ):
        async with app.run_test() as pilot:
            for _ in range(20):
                await pilot.pause()
                if isinstance(app.screen, SshKeyCommentScreen):
                    break
            assert isinstance(app.screen, SshKeyCommentScreen)
            comment = app.screen.query_one(Input)
            assert comment.value == "demo-1"
            project.provision_ssh_key.assert_not_called()
            if choice is None:
                await pilot.press("escape")
            else:
                comment.value = choice
                await pilot.press("enter")
            for _ in range(20):
                await pilot.pause()
                if screen._outcome is not InitOutcome.FAILED:
                    break
            if choice is None:
                project.provision_ssh_key.assert_not_called()
                assert screen._outcome is InitOutcome.CANCELLED
            else:
                expected = None if choice == "demo-1" else choice
                project.provision_ssh_key.assert_called_once_with(comment=expected)
                assert screen._outcome is InitOutcome.SUCCESS


# ── SSH fingerprint display ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_ssh_panel_shows_fingerprint_alongside_pubkey() -> None:
    """When the ssh panel pops up, fingerprint + comment render beside the pubkey.

    GitHub and friends only show the SHA256 fingerprint on the deploy
    key settings page once the key is pasted — by then the raw pubkey
    is hidden.  Displaying the fingerprint at mint time is what lets
    the user verify they registered the right key.
    """
    import asyncio as _asyncio

    from terok.tui.wizard_screens import InitProgressScreen

    # Stub every downstream step so ``_run_init`` gets as far as
    # populating the SSH panel, then parks on ``_ssh_continue``.
    minted = {
        "key_id": 42,
        "key_type": "ed25519",
        "fingerprint": "SHA256:abcdefGHIJKLmnop1234567890",
        "comment": "terok@demo",
        "public_line": "ssh-ed25519 AAAAFAKE terok@demo",
    }
    project = MagicMock()
    project.needs_ssh_key_registration = True
    project.provision_ssh_key.return_value = minted
    project.suggested_ssh_key_comment.return_value = None
    app = _WizardHost(InitProgressScreen("demo", "project:\n  id: demo\n"))
    with (
        patch.object(InitProgressScreen, "_existing_project_yaml_path", return_value=None),
        patch("terok.tui.wizard_screens.write_project_yaml"),
        patch("terok.lib.api.get_project", return_value=project),
        patch("terok.lib.api.summarize_ssh_init"),
    ):
        async with app.run_test() as pilot:
            # Give the worker a chance to reach the ssh_continue wait.
            for _ in range(20):
                await pilot.pause()
                await _asyncio.sleep(0)
                screen = app.screen
                if not isinstance(screen, InitProgressScreen):
                    break
                panel = screen.query_one("#wizard-init-ssh-key")
                if panel.styles.display == "block":
                    break
            screen = app.screen
            assert isinstance(screen, InitProgressScreen)
            pubkey = screen.query_one("#wizard-init-ssh-pubkey", Static)
            fingerprint = screen.query_one("#wizard-init-ssh-fingerprint", Static)
            assert minted["public_line"] in str(pubkey.render())
            assert "SHA256:abcdefGHIJKLmnop1234567890" in str(fingerprint.render())
            assert "terok@demo" in str(fingerprint.render())
            # Unblock the worker so the test exits cleanly.
            screen._ssh_continue.set()
            await pilot.pause()


# ── Esc-cancels-wizard ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_init_screen_esc_cancels_mid_run() -> None:
    """Esc during an in-flight init sets CANCELLED and tears down cleanly.

    Drives the worker to the SSH-key ``continue`` gate — where it
    parks on ``await self._ssh_continue.wait()`` — then presses Esc
    to trigger [`InitProgressScreen.action_cancel`][terok.tui.wizard_screens.InitProgressScreen.action_cancel].  Two things
    must hold:

    * The outcome is [`InitOutcome.CANCELLED`][terok.tui.wizard_screens.InitOutcome.CANCELLED], not FAILED — a
      deliberate cancel is not a failure.
    * No teardown exception is raised.  The worker's ``finally``
      runs after the screen has been dismissed; the cleanup path
      early-returns on ``CANCELLED`` and tolerates a missing Close
      button via ``NoMatches``.  Either defence regressing would
      surface here as an uncaught worker error.
    """
    import asyncio as _asyncio

    from terok.tui.wizard_screens import InitOutcome, InitProgressScreen

    minted = {
        "key_id": 7,
        "key_type": "ed25519",
        "fingerprint": "SHA256:cancelme",
        "comment": "terok@cancel",
        "public_line": "ssh-ed25519 AAAAFAKE terok@cancel",
    }
    project = MagicMock()
    project.needs_ssh_key_registration = True
    project.provision_ssh_key.return_value = minted
    project.suggested_ssh_key_comment.return_value = None
    app = _WizardHost(InitProgressScreen("demo", "project:\n  id: demo\n"))
    with (
        patch.object(InitProgressScreen, "_existing_project_yaml_path", return_value=None),
        patch("terok.tui.wizard_screens.write_project_yaml"),
        patch("terok.lib.api.get_project", return_value=project),
        patch("terok.lib.api.summarize_ssh_init"),
    ):
        async with app.run_test() as pilot:
            # Let the worker reach the ssh_continue.wait() park state —
            # same readiness probe as the fingerprint test above.
            for _ in range(20):
                await pilot.pause()
                await _asyncio.sleep(0)
                screen = app.screen
                if not isinstance(screen, InitProgressScreen):
                    break
                panel = screen.query_one("#wizard-init-ssh-key")
                if panel.styles.display == "block":
                    break
            screen = app.screen
            assert isinstance(screen, InitProgressScreen)

            await pilot.press("escape")
            # Give the worker-cancel + dismiss + finally unwind time
            # to fully settle before we assert.
            for _ in range(10):
                await pilot.pause()
                await _asyncio.sleep(0)

            assert screen._outcome is InitOutcome.CANCELLED
            # The host's capture callback receives the dismissed outcome —
            # confirms dismiss() actually fired (not just the outcome set).
            assert app.result is InitOutcome.CANCELLED


@pytest.mark.asyncio
async def test_review_options_button_opens_the_reference() -> None:
    """The wizard's review is a project.yml editor, so it offers the same reference."""
    from terok.tui.text_screens import ConfigReferenceScreen
    from terok.tui.wizard_screens import ProjectReviewScreen

    screen = ProjectReviewScreen("demo", "project:\n  id: demo\n", reference=lambda: "## Section")
    async with _WizardHost(screen).run_test(size=(120, 40)) as pilot:
        await pilot.click("#wizard-review-options")
        await pilot.pause()
        assert isinstance(pilot.app.screen, ConfigReferenceScreen)


@pytest.mark.asyncio
async def test_review_without_a_reference_has_no_options_button() -> None:
    from terok.tui.wizard_screens import ProjectReviewScreen

    screen = ProjectReviewScreen("demo", "project:\n  id: demo\n")
    async with _WizardHost(screen).run_test() as pilot:
        assert not pilot.app.screen.query("#wizard-review-options")
