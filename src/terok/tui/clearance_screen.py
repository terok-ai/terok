# SPDX-FileCopyrightText: 2026 Jiri Vyskocil
# SPDX-License-Identifier: Apache-2.0

"""In-TUI clearance screen for live shield verdict handling.

Provides a ``ClearanceScreen`` backed by ``terok_clearance.CallbackNotifier``
plugged into ``terok_clearance.MultiSocketSubscriber``.  The subscriber
multiplexes events across every per-container clearance hub socket
(``$XDG_RUNTIME_DIR/terok/clearance/<container_id>.sock``) and routes the
fanned-in stream into one notifier; the callback notifier bridges the
events into Textual messages so the screen can render blocked connections
and route operator Allow/Deny actions back through varlink.

The screen sees every running container's events, with the container
name (and dossier-driven project / task identity) displayed on every
row.

Dual use:

* **Embedded** — pushed as a screen inside ``terok-tui``.
* **Standalone** — ``terok clearance`` launches ``ClearanceApp``, a
  minimal Textual app containing only this screen.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from terok.lib.api.clearance import Notification

from rich.style import Style
from rich.text import Text
from textual import events, screen
from textual.app import App, ComposeResult
from textual.message import Message
from textual.widgets import Footer, ListItem, ListView, RichLog, Static

from .screens import _footer_binding, _modal_binding

try:  # pragma: no cover - optional import for test stubs
    from textual.css.query import NoMatches
except Exception:  # pragma: no cover - textual may be a stub module
    NoMatches = Exception  # type: ignore[assignment,misc]

_log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Style constants
# ---------------------------------------------------------------------------

_STYLE_BLOCKED = Style(color="yellow", bold=True)
_STYLE_ALLOWED = Style(color="green")
_STYLE_DENIED = Style(color="red")
_STYLE_INFO = Style(color="blue")
_STYLE_ERROR = Style(color="red", bold=True)

_STATE_STYLES = {
    "pending": _STYLE_BLOCKED,
    "applying": _STYLE_BLOCKED,
    "unknown": _STYLE_ERROR,
    "allowed": _STYLE_ALLOWED,
    "denied": _STYLE_DENIED,
}
"""How a request looks in each state; a notification without one is plain information."""

_ID_PENDING = "#pending-list"
_ID_EVENT_LOG = "#event-log"

# ---------------------------------------------------------------------------
# Internal messages
# ---------------------------------------------------------------------------


@dataclass
class _PendingRequest:
    """One request on the list: its row, and the verdicts it takes now."""

    nid: int
    row: ListItem
    label: Static
    state: str
    actions: frozenset[str]
    """Empty while a verdict is on its way or not confirmed, and while the hub is gone."""
    container_id: str = ""
    """The 12-char short container id the event carried — the key the hub mutes by,
    and the name of the directory its socket sits in."""
    container_name: str = ""
    """The container's display name, for notices only: the hub has never seen it."""
    project: str = ""
    """The task's project, from the dossier the event carried; empty outside terok."""
    task_id: str = ""
    """The task's id, from the same dossier; empty outside terok."""


class NotificationPosted(Message):
    """Posted when ``CallbackNotifier`` fires its ``on_notify`` hook."""

    def __init__(
        self,
        nid: int,
        summary: str,
        body: str,
        actions: list[tuple[str, str]],
        replaces_id: int,
        container_id: str = "",
        container_name: str = "",
        project: str = "",
        task_id: str = "",
        task_name: str = "",
        state: str = "",
    ) -> None:
        """Store notification fields for the screen handler."""
        super().__init__()
        self.nid = nid
        self.summary = summary
        self.body = body
        self.actions = actions
        self.replaces_id = replaces_id
        self.container_id = container_id
        self.container_name = container_name
        self.project = project
        self.task_id = task_id
        self.task_name = task_name
        self.state = state


class NotificationClosed(Message):
    """Posted when ``CallbackNotifier`` fires its ``on_close`` hook: the request is over."""

    def __init__(self, nid: int) -> None:
        """Store the ID of the notification that closed."""
        super().__init__()
        self.nid = nid


class LifecyclePosted(Message):
    """Posted when ``CallbackNotifier`` fires a ``ContainerStarted``/``Exited`` hook.

    Rendered in the scrolling event log below the pending list — lifecycle
    events are purely informational and don't belong in the verdict queue.
    """

    def __init__(self, event: str, container: str, reason: str = "") -> None:
        """Store the event kind (``started``/``exited``) and its args."""
        super().__init__()
        self.event = event
        self.container = container
        self.reason = reason


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------


def _render_notification(message: NotificationPosted) -> str:
    """Format a notification for the TUI log + pending list.

    The subscriber's body already does dossier-aware identity rendering
    via ``_identity_label`` (``project/task · name`` or fall back to the
    bare container slug) — the TUI just concatenates the title and body
    so every consumer of the same event renders identically.  An earlier
    iteration here recomposed ``Container: {name} ({id})`` from the
    notifier's typed kwargs and silently diverged from the desktop
    popup; one renderer, one source of truth, no divergence.
    """
    return f"{message.summary}  {message.body}"


# ---------------------------------------------------------------------------
# ClearanceScreen
# ---------------------------------------------------------------------------


class ClearanceScreen(screen.Screen[None]):
    """Full-page screen for live D-Bus shield clearance verdicts."""

    #: The keys *are* this screen's interface — a verdict is what the
    #: operator came here to give — so they carry into the footer.  Only
    #: one of the two "Back" keys is shown; both in the bar would spend a
    #: third of it saying the same thing twice.
    BINDINGS = [
        _modal_binding("escape", "dismiss_screen", "Back"),
        _footer_binding("q", "dismiss_screen", "Back"),
        _footer_binding("a", "allow_selected", "Allow"),
        _footer_binding("x", "deny_selected", "Deny"),
        _footer_binding("m", "mute_selected", "Mute task"),
    ]

    CSS = """
    ClearanceScreen {
        layout: vertical;
        background: $background;
    }
    #clearance-header {
        height: 1;
        background: $primary;
        color: $text;
        padding: 0 1;
    }
    #pending-list {
        height: auto;
        max-height: 40%;
        border: round $primary;
        border-title-align: right;
        background: $surface;
    }
    #event-log {
        height: 1fr;
    }
    """

    def __init__(self) -> None:
        """Initialise clearance screen state."""
        super().__init__()
        self._notifier: Any = None  # CallbackNotifier
        self._subscriber: Any = None  # MultiSocketSubscriber
        self._pending: dict[int, _PendingRequest] = {}

    def _on_notify(self, notification: Notification) -> None:
        """Bridge ``CallbackNotifier`` hook into a Textual message."""
        self.post_message(
            NotificationPosted(
                nid=notification.nid,
                summary=notification.summary,
                body=notification.body,
                actions=notification.actions,
                replaces_id=notification.replaces_id,
                container_id=notification.container_id,
                container_name=notification.container_name,
                project=notification.project,
                task_id=notification.task_id,
                task_name=notification.task_name,
                state=notification.state,
            )
        )

    def _on_close(self, nid: int) -> None:
        """Bridge the end of a notification into a Textual message."""
        self.post_message(NotificationClosed(nid))

    def _on_container_started(self, container: str) -> None:
        """Bridge ``ContainerStarted`` into a Textual message for the event log."""
        self.post_message(LifecyclePosted(event="started", container=container))

    def _on_container_exited(self, container: str, reason: str) -> None:
        """Bridge ``ContainerExited`` into a Textual message for the event log."""
        self.post_message(LifecyclePosted(event="exited", container=container, reason=reason))

    def compose(self) -> ComposeResult:
        """Build header, pending list, event log.

        The footer is *not* composed here: when this screen is pushed
        inside the host ``terok-tui`` app its parent ``Footer`` already
        renders the active screen's bindings, and doubling up would
        produce two footer bars.  The standalone [`ClearanceApp`][terok.tui.clearance_screen.ClearanceApp]
        composes its own ``Footer`` so the bindings still show.
        """
        yield Static(" Shield Clearance", id="clearance-header")
        pending = ListView(id="pending-list")
        pending.border_title = "Pending (0)"
        yield pending
        yield RichLog(auto_scroll=True, max_lines=1000, id="event-log")

    async def on_mount(self) -> None:
        """Connect to every per-container clearance hub and start the multi-socket subscriber."""
        log = self.query_one(_ID_EVENT_LOG, RichLog)
        try:
            from terok.lib.api.clearance import CallbackNotifier, MultiSocketSubscriber

            self._notifier = CallbackNotifier(
                on_notify=self._on_notify,
                on_close=self._on_close,
                on_container_started=self._on_container_started,
                on_container_exited=self._on_container_exited,
            )
            # Identity resolution is no longer a TUI concern: the shield
            # reader resolves the orchestrator dossier at emit time and
            # ships it on every event, so the subscriber just reads it.
            # ``MultiSocketSubscriber`` globs the per-container hub
            # socket directory and reconciles its child subscribers as
            # supervisors come and go.
            self._subscriber = MultiSocketSubscriber(self._notifier)
            await self._subscriber.start()
            log.write(Text("Connected to per-container clearance hubs...", style=_STYLE_INFO))
        except Exception as exc:
            _log.debug("clearance hub connection failed: %s", exc)
            log.write(Text(f"clearance hub unavailable: {exc}", style=_STYLE_ERROR))
            if self._subscriber:
                try:
                    await self._subscriber.stop()
                except Exception:
                    _log.debug("Failed to stop subscriber during error cleanup", exc_info=True)
            if self._notifier:
                try:
                    await self._notifier.disconnect()
                except Exception:
                    _log.debug("Failed to disconnect notifier during error cleanup", exc_info=True)
            self._notifier = None
            self._subscriber = None

    def on_app_focus(self, _event: events.AppFocus) -> None:
        """Refocus hook — no-op under the multi-socket subscriber.

        The multi-socket subscriber carries no per-socket reconnect
        back-off for a refocus to cut short — its rescan loop reconciles
        disappeared sockets on its own short interval, and any child that
        fails on connect is dropped + retried on the next rescan
        automatically.
        """
        del _event

    async def on_unmount(self) -> None:
        """Stop the subscriber and release resources."""
        try:
            if self._subscriber:
                await self._subscriber.stop()
        except Exception as exc:
            _log.debug("Failed to stop subscriber: %s", exc)
        finally:
            if self._notifier:
                try:
                    await self._notifier.disconnect()
                except Exception as exc:
                    _log.debug("Failed to disconnect notifier: %s", exc)

    # -- message handler --

    async def on_notification_posted(self, message: NotificationPosted) -> None:
        """Handle notifications from the CallbackNotifier."""
        try:
            log = self.query_one(_ID_EVENT_LOG, RichLog)
            pending_list = self.query_one(_ID_PENDING, ListView)
        except NoMatches:
            return

        text = Text(
            _render_notification(message), style=_STATE_STYLES.get(message.state, _STYLE_INFO)
        )
        if message.state in {"pending", "applying", "unknown"}:
            actions = frozenset(key for key, _ in message.actions)
            if request := self._pending.get(message.nid):
                request.state = message.state
                request.actions = actions
                request.label.update(text)
            else:
                label = Static(text)
                row = ListItem(label)
                self._pending[message.nid] = _PendingRequest(
                    nid=message.nid,
                    row=row,
                    label=label,
                    state=message.state,
                    actions=actions,
                    container_id=message.container_id,
                    container_name=message.container_name,
                    project=message.project,
                    task_id=message.task_id,
                )
                pending_list.append(row)
            # Highlight the first arrival.  ``append`` leaves ``index`` at
            # ``None``, and every verdict goes to the highlighted row — so
            # without this the operator sees a request, presses Allow, and
            # is told nothing is selected.
            if getattr(pending_list, "index", None) is None:
                pending_list.index = 0
            self._count_requests(pending_list)
        elif message.state:
            await self._remove_request(message.nid)
        # The style alone communicates "this is a block" — drop the redundant
        # "BLOCKED  " prefix that used to double up with the "Blocked:" title.
        log.write(text)

    async def on_notification_closed(self, message: NotificationClosed) -> None:
        """Take a request that is over off the list."""
        await self._remove_request(message.nid)

    async def _remove_request(self, nid: int) -> None:
        """Take one request off the list, if it is still there, and keep the highlight in place.

        ``pop`` moves the list's index along with the highlighted row, but only
        for one removal at a time: hence the wait.
        """
        request = self._pending.pop(nid, None)
        try:
            pending_list = self.query_one(_ID_PENDING, ListView)
        except NoMatches:
            return
        if request and request.row in pending_list.children:
            await pending_list.pop(pending_list.children.index(request.row))
            self._count_requests(pending_list)

    def _count_requests(self, pending_list: ListView) -> None:
        """Say in the title how many requests wait, and how many verdicts nobody confirmed."""
        unknown = sum(request.state == "unknown" for request in self._pending.values())
        title = f"Pending ({len(self._pending) - unknown})"
        pending_list.border_title = f"{title}, not confirmed ({unknown})" if unknown else title

    def on_lifecycle_posted(self, message: LifecyclePosted) -> None:
        """Render container-lifecycle events in the scrolling log."""
        try:
            log = self.query_one(_ID_EVENT_LOG, RichLog)
        except NoMatches:
            return
        if message.event == "started":
            log.write(Text(f"Container connected: {message.container}", style=_STYLE_INFO))
        else:
            tail = f" ({message.reason})" if message.reason else ""
            log.write(Text(f"Container gone: {message.container}{tail}", style=_STYLE_INFO))

    # -- actions --

    def action_allow_selected(self) -> None:
        """Send an ``allow`` verdict for the highlighted pending request."""
        self._send_verdict("allow")

    def action_deny_selected(self) -> None:
        """Send a ``deny`` verdict for the highlighted pending request."""
        self._send_verdict("deny")

    def action_mute_selected(self) -> None:
        """Stop prompting for the highlighted request's task.

        Mute silences the question, not the shield: this connection stays
        refused, later ones stay refused, and every one of them is still
        recorded in the task's audit log.  Unmute from the task's action list.
        """
        request = self._highlighted_request()
        if request is None:
            return
        if self._subscriber is None or not request.container_id:
            self.app.notify("Clearance hub not connected — cannot mute.")
            return
        self.run_worker(
            self._mute(request),
            name=f"clearance-mute:{request.container_id}",
            group="clearance-mute",
            exit_on_error=False,
        )

    async def _mute(self, request: _PendingRequest) -> None:
        """Ask the request's hub to stop prompting, and say what happened.

        The hub is addressed by the short id the event carried — the only key
        it mutes by; the container name is for the notice alone.  ``None``
        from the subscriber means the call did not land (the hub is gone, or
        refused), so the notice says the state is unknown rather than guess.
        A mute that lands is checked against the task's audit flag, off the
        event loop: with audit off, nothing will record what it is refused.
        """
        from terok.lib.api.clearance import muted_notice, task_audit_enabled

        name = request.container_name or request.container_id
        muted = await self._subscriber.set_mute(request.container_id, True)
        if muted is None:
            self.app.notify(
                f"Could not mute {name}: its clearance hub did not answer, so whether it "
                "prompts is unknown",
                severity="error",
            )
            return
        if not muted:
            self.app.notify(
                f"The clearance hub of {name} still reports it unmuted", severity="error"
            )
            return
        audit_enabled = None
        if request.project and request.task_id:
            audit_enabled = await asyncio.to_thread(
                task_audit_enabled, request.project, request.task_id
            )
        notice = muted_notice(name, audit_enabled=audit_enabled)
        self.app.notify(notice.message, severity=notice.severity)

    def _highlighted_request(self) -> _PendingRequest | None:
        """Return the request the operator sees highlighted, or ``None`` with a notice."""
        request = next((r for r in self._pending.values() if r.row.highlighted), None)
        if request is None:
            self.app.notify("No pending request selected.")
        return request

    def _send_verdict(self, action: str) -> None:
        """Invoke the notifier callback for the highlighted request."""
        if (request := self._highlighted_request()) is None or not self._notifier:
            return
        if action not in request.actions:
            self.app.notify("This request takes no verdict now.")
            return
        try:
            self._notifier.invoke_action(request.nid, action)
        except Exception as exc:
            _log.debug("Failed to send %s verdict for %s: %s", action, request.nid, exc)
            self.app.notify(f"Failed to send verdict: {exc}")

    def action_dismiss_screen(self) -> None:
        """Close the clearance screen."""
        self.dismiss(None)


# ---------------------------------------------------------------------------
# Standalone app
# ---------------------------------------------------------------------------


class ClearanceApp(App):
    """Minimal Textual app containing only the ClearanceScreen.

    The app-level ``Footer`` auto-renders the pushed screen's bindings, so
    operators see ``a Allow  x Deny  Esc Back`` without us maintaining a
    hand-written hint string.  The command palette (``^p``) is disabled —
    this tool's surface is four verdict keys, and a palette prompt would
    just confuse.
    """

    TITLE = "terok clearance"
    ENABLE_COMMAND_PALETTE = False

    def compose(self) -> ComposeResult:
        """Pair an app-level ``Footer`` with the pushed clearance screen."""
        yield Footer()

    def on_mount(self) -> None:
        """Push the clearance screen on startup."""
        self.push_screen(ClearanceScreen(), callback=lambda _: self.exit())


def main() -> None:
    """Entry point for ``terok clearance`` standalone command."""
    ClearanceApp().run()
