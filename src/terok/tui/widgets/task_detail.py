# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""Task detail rendering widget and helper."""

from datetime import datetime
from typing import Any

from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.widgets import Static

from ...lib.api import (
    DEBUG_BADGE,
    STATUS_DISPLAY,
    TaskMeta,
    dns_tier_label,
    get_config,
    mode_info,
)
from ...lib.util.emoji import render_emoji
from ...lib.util.net import url_host
from ...ui_utils.terminal import wrap_with_hanging_indent


def _get_css_variables(widget: Static) -> dict[str, str]:
    """Extract CSS theme variables from a widget's parent app."""
    # widget.app is Optional at runtime even though textual's stubs declare
    # it non-None — pre-mount widgets and tests can still hit the None path.
    if widget.app is None:
        return {}  # type: ignore[unreachable]
    try:
        return widget.app.get_css_variables()
    except Exception as exc:
        from terok.lib.util.logging_utils import _log_debug

        _log_debug(f"task_detail: get_css_variables failed: {exc}")
        return {}


_INDENT = " " * 11
"""Continuation indent: under the value column of the ``Label:    value`` lines."""

_PROMPT_LINES: dict[str, tuple[str, str]] = {
    "asking": ("asking", ""),
    "muted": ("muted", " — refusals are still enforced, but nobody is asked"),
    "off": ("clearance off", " — nobody is asked: it started with services.clearance: off"),
    "unknown": ("unknown", " — the task's clearance hub did not say"),
}
"""How each ``TaskMeta.prompts`` value reads: the state, then what it means."""


def _bypass_line(closes_at: datetime, now: datetime, warning: Style) -> Text:
    """The open window: when it closes by the clock, and how long that is from *now*."""
    left = max(0, int((closes_at - now).total_seconds()))
    minutes, seconds = divmod(left, 60)
    countdown = f"{minutes}m {seconds:02d}s" if minutes else f"{seconds}s"
    return Text.assemble(
        "Bypass:    ",
        Text(
            f"open until {closes_at:%H:%M:%S} ({countdown} left) — what the allowlist "
            "refuses is accepted and logged",
            style=warning,
        ),
    )


def _prompts_line(prompts: str, warning: Style) -> Text:
    """The ``Prompts:`` line — loud when muted or unknown, since nobody is then asked."""
    state, meaning = _PROMPT_LINES.get(prompts, (prompts, ""))
    style = warning if prompts in ("muted", "unknown") else Style()
    return Text.assemble("Prompts:   ", Text(state + meaning, style=style))


def render_task_details(
    task: TaskMeta | None,
    project_name: str | None = None,
    image_old: bool | None = None,
    empty_message: str | None = None,
    css_variables: dict[str, str] | None = None,
    show_workspace: bool = True,
    shield_hooks_ok: bool | None = None,
    is_web: bool = False,
    width: int = 0,
    now: datetime | None = None,
) -> Text:
    """Render task details as a Rich Text object.

    *is_web* is the caller's ``app.is_web`` — when False (the TUI is
    running in a real terminal) we emit OSC 8 hyperlinks so wrapped
    URL lines stay one clickable link.  In web mode we skip OSC 8
    because xterm.js's link handler shows a "could be dangerous"
    confirmation dialog for every click; the ``@click`` meta below
    keeps that path working without the dialog.

    *now* is the clock the bypass countdown reads against — the local
    wall clock by default.  The window's close time was anchored to that
    clock when the shield was read, so re-rendering counts it down without
    asking the shield again.
    """
    if task is None:
        return Text(empty_message or "")

    variables = css_variables or {}
    accent_style = Style(color=variables.get("primary", "cyan"))
    warning_style = Style(color=variables.get("warning", "yellow"))

    m_info = mode_info(task.mode)
    m_emoji = render_emoji(m_info)
    # Empty label for an unset mode lets the cricket emoji speak for
    # itself — modes are picked via the Start CLI/Toad/Unattended menu,
    # not from this panel.
    mode_display = m_info.label

    s_info = STATUS_DISPLAY.get(task.status, STATUS_DISPLAY["created"])

    lines = [
        Text(f"Task ID:   {task.task_id}"),
    ]
    lines.append(Text(wrap_with_hanging_indent("Name:      ", task.name, "", width)))
    type_line = f"Type:      {m_emoji} {mode_display}".rstrip()
    lines += [
        Text(f"Status:    {render_emoji(s_info)} {s_info.label}"),
        Text(type_line),
    ]
    # Read-only debug marker (``terok task run --debug``) — surfaced here
    # as well as the task-list badge so the relaxed hardening floor is
    # visible from the detail pane and the details screen.
    if task.debug:
        lines.append(Text(f"Debug:     {render_emoji(DEBUG_BADGE)} enabled"))
    if task.work_status:
        work_text = task.work_status
        if task.work_message:
            work_text += f' \u2014 "{task.work_message}"'
        lines.append(Text(f"Work:      {work_text}"))
    if show_workspace:
        lines.append(Text(f"Workspace: {task.workspace}"))
    if task.status == "running" and image_old:
        lines.append(Text.assemble("Image:     ", Text("old", style=warning_style)))
    if task.web_port:
        host = get_config().public_host.for_task(task.project_name, task.task_id)
        base_url = f"http://{url_host(host)}:{task.web_port}/"  # NOSONAR - loopback link by design; TEROK_ALLOW_CLEARTEXT gates the rest
        # Token in the query is what Caddy trades for its auth cookie.
        # Render the full URL verbatim so users without OSC-8 support
        # (and copy-paste) still get the tokenised URL.
        link_url = f"{base_url}?token={task.web_token}" if task.web_token else base_url
        # ``@click`` meta is the in-Textual click dispatcher — it routes
        # through ``open_url`` and avoids xterm.js's OSC 8 confirm
        # dialog when the TUI is served via textual-serve.  Outside web
        # mode (real terminal underneath) we *also* attach Rich's
        # ``link=`` so the host terminal sees the OSC 8 hyperlink: with
        # the shared ``id=`` Rich emits, wrapped URL segments stitch
        # back into one clickable link instead of breaking at the panel
        # edge.
        click_style = accent_style + Style.from_meta({"@click": f"open_link({link_url!r})"})
        if not is_web:
            click_style = click_style + Style(link=link_url)
        lines.append(Text.assemble("Web URL:   ", Text(link_url, style=click_style)))
    if task.mode == "cli" and project_name:
        lines.append(
            Text.assemble(
                "Log in:    ",
                Text(f"terok login {project_name} {task.task_id}", style=accent_style),
            )
        )
    if task.unrestricted is not None:
        perm_label = "unrestricted" if task.unrestricted else "restricted"
        lines.append(Text(f"Perms:     {perm_label}"))
    if task.shield_state:
        primary_color = variables.get("primary", "blue")
        success_color = variables.get("success", "green")
        error_color = variables.get("error", "red")
        warning_color = variables.get("warning", "yellow")

        container_live = task.container_state == "running"
        # OFFLINE + container not running + hooks healthy → "ready" (no alarm)
        hooks_ok = shield_hooks_ok is not False  # True or unknown (None)
        if task.shield_state == "OFFLINE" and not container_live and hooks_ok:
            lines.append(
                Text.assemble(
                    "Shield:    ",
                    Text("ready", style=Style(dim=True)),
                )
            )
        else:
            # UP (enforcing): primary/blue — the normal, trusted state;
            # warning/yellow while a bypass window is open (below).
            # DOWN (relaxed): success/green — operator-chosen, safe by
            # virtue of private-range protection still in place.
            # DISENGAGED (nothing enforced — deny sets and private ranges
            # open): warning/yellow — operator consciously stepped further
            # out of the safe zone.
            # QUARANTINE/OFFLINE/DISABLED/ERROR: error/red — emergency
            # mode, not-present, or invalid.
            shield_colors = {
                "UP": primary_color,
                "DOWN": success_color,
                "DISENGAGED": warning_color,
                "QUARANTINE": error_color,
                "OFFLINE": error_color,
                "DISABLED": error_color,
            }
            shield_color = shield_colors.get(task.shield_state, error_color)
            # An open bypass window is UP accepting what the allowlist
            # refuses — not the trusted blue state, so it is not drawn as one.
            now = now or datetime.now()
            window_open = (
                task.shield_state == "UP"
                and task.bypass_closes_at is not None
                and task.bypass_closes_at > now
            )
            if window_open:
                shield_color = warning_color
            lines.append(
                Text.assemble(
                    "Shield:    ",
                    Text(task.shield_state.lower(), style=Style(color=shield_color)),
                )
            )
            if task.shield_state in {"DISABLED", "OFFLINE"}:
                lines.append(
                    Text(
                        f"           {get_config().shield_security_hint}",
                        style=Style(color=error_color),
                    )
                )
            if window_open and task.bypass_closes_at is not None:
                lines.append(_bypass_line(task.bypass_closes_at, now, warning_style))
    if task.prompts is not None:
        lines.append(_prompts_line(task.prompts, warning_style))
    if task.dns_tier is not None and not task.dns_tier.live:
        dns_error_color = variables.get("error", "red")
        lines.append(
            Text.assemble(
                "DNS:       ",
                Text(dns_tier_label(task.dns_tier), style=Style(color=dns_error_color, bold=True)),
            )
        )
        lines.append(Text(f"           {task.dns_tier.hint}", style=Style(color=dns_error_color)))
    # The rotation warning stands on its own: break-glass names are pinned on
    # every DNS tier, the live one included.  Shield words each line for the
    # posture it was read in; long ones wrap under the value column.
    for index, line in enumerate(task.rotation_lines):
        prefix = "Pinned:    " if index == 0 else _INDENT
        wrapped = wrap_with_hanging_indent(prefix, line, "", width)
        lines.append(Text.assemble(prefix, Text(wrapped[len(prefix) :], style=warning_style)))
    if task.mode == "run":
        if task.exit_code is not None:
            lines.append(Text(f"Exit code: {task.exit_code}"))
        if project_name:
            lines.append(
                Text.assemble(
                    "Logs:      ",
                    Text(
                        f"terok task logs {project_name} {task.task_id} -f",
                        style=accent_style,
                    ),
                )
            )

    return Text("\n").join(lines)


class TaskDetails(Static):
    """Panel showing details for the currently selected task."""

    def __init__(self, **kwargs: Any) -> None:
        """Initialize the task details panel."""
        super().__init__(**kwargs)
        self.current_project_name: str | None = None
        self._current_task: TaskMeta | None = None
        self._current_empty_message: str | None = None
        self._current_image_old: bool | None = None
        self._last_render_width = -1

    def compose(self) -> ComposeResult:
        """Yield the inner Static widget used for rendered task content."""
        yield Static(id="task-details-content")

    def set_task(
        self,
        task: TaskMeta | None,
        empty_message: str | None = None,
        image_old: bool | None = None,
    ) -> None:
        """Render and display details for the given task (or clear if None)."""
        if task is None:
            self.current_project_name = None
        else:
            # current_project_name lives on TerokTUI, not the base App[Any] type.
            self.current_project_name = (
                getattr(self.app, "current_project_name", None) if self.app else None
            )

        self._current_task = task
        self._current_empty_message = empty_message
        self._current_image_old = image_old
        self._last_render_width = -1  # task changed — force re-render
        self._redraw_content()

    def on_resize(self, event: events.Resize) -> None:
        """Re-render only when the panel's content width changes."""
        width = self.query_one("#task-details-content", Static).scrollable_content_region.size.width
        if width == self._last_render_width:
            return
        self._redraw_content()

    def _redraw_content(self) -> None:
        """Render the cached task into the inner Static at the current width.

        Named ``_redraw_content`` (not ``_render``) because Textual's
        [`Widget`][textual.widget.Widget] already defines ``_render(self) ->
        Visual`` as part of its rendering pipeline; shadowing that method
        crashes the renderer with ``'NoneType' has no attribute
        'render_strips'`` when this Widget gets repainted.
        """
        content = self.query_one("#task-details-content", Static)
        self._last_render_width = content.scrollable_content_region.size.width

        # Determine shield hook health from the cached project-level env check.
        hooks_ok: bool | None = None
        try:
            shield_env = getattr(self.app, "_last_shield_env", None)
            if shield_env is not None:
                hooks_ok = shield_env.health == "ok"
        except Exception as exc:
            from terok.lib.util.logging_utils import _log_debug

            _log_debug(f"task_detail: shield env probe failed: {exc}")

        rendered = render_task_details(
            self._current_task,
            self.current_project_name,
            self._current_image_old,
            self._current_empty_message,
            _get_css_variables(self),
            show_workspace=False,
            shield_hooks_ok=hooks_ok,
            is_web=bool(self.app and self.app.is_web),
            width=self._last_render_width,
        )
        content.update(rendered)

    def action_open_link(self, href: str) -> None:
        """Open *href* via the app's URL driver — no xterm.js confirm dialog."""
        self.app.open_url(href)
