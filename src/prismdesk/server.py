"""FastMCP server runtime for PrismDesk (Universal Windows Computer-Use MCP)."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, Optional

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import ImageContent, TextContent, ToolAnnotations
from pydantic import Field

from . import __version__, ensure_dpi_aware
from .background_win import (
    BgActionKind,
    background_window_action,
    background_window_batch,
    capture_window_background,
)
from .browser_cdp import BackgroundBrowserCDP
from .capture import (
    CaptureEngine,
    DEFAULT_IMAGE_FORMAT,
    ImageFormat,
    matches_excluded_app,
    parse_exclude_apps,
)
from .control_bar import FloatingCommandBar, parse_local_voice_command
from .coordination import ResourceLockManager, TaskLedger
from .remote_target import (
    DEFAULT_CHILD_PORT,
    RemoteTargetClient,
    child_autostart_installed,
    download_msrdpex,
    generate_sandbox_wsb,
    get_child_session_status,
    install_child_autostart,
    set_child_window_headless,
    uninstall_child_autostart,
)
from .coords import (
    DEFAULT_MAX_DIM,
    CoordSpace,
    canonical_to_physical,
    compute_coord_space,
    get_virtual_desktop,
    list_monitors,
    physical_to_canonical,
)
from .input_engine import (
    CursorSpeedPreset,
    Win32InputEngine,
    is_sensitive_launch_target,
    launch_application,
)
from .job_object import detect_client_name
from .overlay import ScreenOverlay, parse_capture_visible, pick_agent_color
from .safety import ControlMode, SafetyController, SafetySnapshot
from .tray import ActivityLog, TrayController, data_dir as prismdesk_data_dir, install_activity_logging, logs_dir
from .schemas import (
    Action,
    Button,
    ClickAction,
    ClipboardAction,
    DragAction,
    KeypressAction,
    OverlayItem,
    ScrollAction,
    ScrollDirection,
    TypeAction,
    TypeMethod,
    WaitAction,
)
from .uia import find_ui_elements, inspect_ui as uia_inspect_ui
from .windows_wm import (
    clipboard_clear,
    clipboard_get,
    clipboard_get_guarded,
    clipboard_set,
    focus_window as wm_focus_window,
    get_cursor_info,
    get_cursor_pos,
    get_foreground_window_info,
    get_window_process_name,
    list_windows as wm_list_windows,
)

DesktopDirection = Literal["left", "right", "new"]
BrowserToolAction = Literal[
    "click",
    "double_click",
    "move",
    "drag",
    "scroll",
    "type",
    "keypress",
    "wait",
    "wait_for",
    "if_exists",
    "wait_and_click",
    "fill_form",
    "batch",
    "reflex",
    "navigate",
    "back",
    "forward",
    "reload",
    "eval_js",
    "list_tabs",
    "list_sessions",
    "close",
]

ResourceLockAction = Literal["acquire", "release", "renew", "list"]
TaskRecordAction = Literal["start", "log", "finish", "get", "list", "export_html"]


def _parse_hex_rgb(color: str | None) -> tuple[int, int, int] | None:
    if not color:
        return None
    s = color.strip().lstrip("#")
    if len(s) != 6:
        raise ValueError(f"target_color must be '#RRGGBB', got {color!r}")
    return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
RemoteTargetAction = Literal[
    "status",
    "setup_msrdpex",
    "launch_child_session",
    "hide_child_window",
    "show_child_window",
    "install_child_autostart",
    "uninstall_child_autostart",
    "generate_sandbox",
    "launch_sandbox",
    "connect",
    "disconnect",
    "call",
]

# Reusable annotated parameter types
FormatParam = Annotated[
    ImageFormat,
    Field(
        default=DEFAULT_IMAGE_FORMAT,
        description=f"Image encoding: jpeg|webp|png (default '{DEFAULT_IMAGE_FORMAT}').",
    ),
]
QualityParam = Annotated[
    int,
    Field(default=82, ge=10, le=100, description="Compression quality 10..100 for jpeg/webp (default 82)."),
]
MaxDimParam = Annotated[
    int,
    Field(
        default=DEFAULT_MAX_DIM,
        ge=0,
        le=7680,
        description=f"Max canonical dimension px; 0=unscaled physical (default {DEFAULT_MAX_DIM}).",
    ),
]
MonitorParam = Annotated[
    Optional[int],
    Field(
        default=None,
        ge=0,
        description="Optional 0-based monitor index (0=primary). Omit for full virtual desktop.",
    ),
]
ActionScreenshotParam = Annotated[
    bool,
    Field(default=False, description="Capture and return a screenshot after the action (default false)."),
]
SettleMsParam = Annotated[
    int,
    Field(default=150, ge=0, le=5000, description="Wait ms before post-action screenshot (default 150)."),
]


DEFAULT_MAX_BATCH_ACTIONS = 4000
MAX_ALLOWED_BATCH_ACTIONS = 100000


def parse_max_batch_actions(value: int | str | None = None) -> int:
    """Resolve configurable max batch size (CLI -> PRISMDESK_MAX_BATCH_ACTIONS -> 4000)."""
    raw = value
    if raw is None:
        env_raw = os.environ.get("PRISMDESK_MAX_BATCH_ACTIONS", "").strip()
        if env_raw:
            raw = env_raw
    if raw is None:
        return DEFAULT_MAX_BATCH_ACTIONS
    try:
        parsed = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid max_batch_actions value: {raw!r}") from exc
    if parsed < 1 or parsed > MAX_ALLOWED_BATCH_ACTIONS:
        raise ValueError(
            f"max_batch_actions must be between 1 and {MAX_ALLOWED_BATCH_ACTIONS} (got {parsed})."
        )
    return parsed


class PrismDeskRuntime:
    """Owns DXGI capture, Win32 input, UIA, safety hooks, screen overlay, and Floating Command Bar."""

    def __init__(
        self,
        enable_overlay: bool = True,
        enable_hooks: bool = True,
        enable_control_bar: bool = True,
        show_bar_on_start: bool = False,
        exclude_overlay_from_capture: bool = True,
        capture_visible: str | list[str] | dict[str, bool] | None = None,
        dry_run: bool = False,
        mode: ControlMode = "supervised",
        cursor_speed: CursorSpeedPreset = "balanced",
        default_max_dim: int = DEFAULT_MAX_DIM,
        default_format: ImageFormat = DEFAULT_IMAGE_FORMAT,
        exclude_apps: str | list[str] | set[str] | None = None,
        include_default_exclude_apps: bool = True,
        max_batch_actions: int | None = None,
        allow_private_clipboard: bool = False,
    ) -> None:
        ensure_dpi_aware()
        self.allow_private_clipboard = bool(allow_private_clipboard)
        self.default_max_dim = default_max_dim
        self.default_format: ImageFormat = default_format
        self.max_batch_actions: int = parse_max_batch_actions(max_batch_actions)
        self._exclude_apps: set[str] = parse_exclude_apps(
            exclude_apps, include_defaults=include_default_exclude_apps
        )
        self.capture = CaptureEngine()
        self.input_engine = Win32InputEngine(
            dry_run=dry_run,
            cursor_speed=cursor_speed,
            exclude_apps_provider=lambda: self._exclude_apps,
        )
        self._browsers_lock = threading.RLock()
        self._browsers: dict[str, BackgroundBrowserCDP] = {}
        self.locks = ResourceLockManager()
        self.ledger = TaskLedger()
        self.remote = RemoteTargetClient()
        self.activity = ActivityLog()
        self._tray: TrayController | None = None
        self._tray_info: dict[str, Any] = {"transport": "stdio", "http_url": None, "log_path": None}
        self._show_bar_on_start = bool(show_bar_on_start)
        self._client_name = detect_client_name()
        self._started_at = time.time()
        self._capture_visible: dict[str, bool] = parse_capture_visible(
            capture_visible,
            include_overlay_in_capture=not exclude_overlay_from_capture,
        )
        self.overlay = ScreenOverlay(
            enabled=enable_overlay,
            exclude_from_capture=not (self._capture_visible["canvas"] or self._capture_visible["hud"]),
            exclude_canvas_from_capture=not self._capture_visible["canvas"],
            exclude_hud_from_capture=not self._capture_visible["hud"],
        )
        self.control_bar = FloatingCommandBar(
            enabled=enable_control_bar,
            exclude_from_capture=not self._capture_visible["bar"],
            exclude_bar_from_capture=not self._capture_visible["bar"],
            exclude_pip_from_capture=not self._capture_visible["pip"],
            initial_visible=show_bar_on_start,
            on_toggle_mode=self._bar_set_mode,
            on_set_speed=self._bar_set_speed,
            on_toggle_pause=self._bar_toggle_pause,
            on_clear_overlays=self._bar_clear_overlays,
            on_user_message=self._bar_user_message,
            on_stop_ai=self._bar_stop_ai,
            on_tray_command=self._on_embedded_tray_command,
        )
        self.safety = SafetyController(
            mode=mode,
            on_state_change=self._on_safety_change,
            on_summon_bar=self.control_bar.toggle_bar,
        )
        self._enable_hooks = enable_hooks
        self._state_lock = threading.Lock()
        self._started = False
        self._prev_call_ts: float | None = None
        self._last_action_ts: float | None = None
        self._mon_cache_ts: float = 0.0
        self._mon_cache: tuple[list, Any] | None = None
        self._active_frame_stream: asyncio.Task | None = None
        # Initialize default browser session entry
        self.get_browser("default", create=True)

    @property
    def browser(self) -> BackgroundBrowserCDP:
        """Backwards-compatible accessor for the default CDP browser session."""
        b = self.get_browser("default", create=True)
        assert b is not None
        return b

    def get_browser(
        self, session_id: str = "default", create: bool = True
    ) -> BackgroundBrowserCDP | None:
        """Return (or lazily create) an isolated CDP browser session from the pool."""
        sid = (session_id or "default").strip() or "default"
        with self._browsers_lock:
            existing = self._browsers.get(sid)
            if existing is not None or not create:
                return existing
            cb_stream = self._on_cdp_screencast if (sid == "default" and self.control_bar.enabled) else None
            inst = BackgroundBrowserCDP(
                session_id=sid,
                on_screencast_frame=cb_stream,
                on_virtual_cursor=self._on_cdp_virtual_cursor,
            )
            self._browsers[sid] = inst
            return inst

    def list_browser_sessions(self) -> list[dict[str, Any]]:
        with self._browsers_lock:
            return [b.session_info() for b in self._browsers.values()]

    def _on_cdp_virtual_cursor(
        self, session_id: str, screen_x: int, screen_y: int, clicked: bool, button: str
    ) -> None:
        """Project visible-session CDP pointer actions onto the desktop multi-cursor overlay."""
        if not self.overlay.enabled:
            return
        self.overlay.set_agent_cursor(session_id, screen_x, screen_y)
        if clicked:
            self.overlay.show_click_ripple(
                screen_x, screen_y, button=button, color=pick_agent_color(session_id)
            )

    def _auto_tile_window_rect(self, session_id: str) -> tuple[int, int, int, int] | None:
        """Auto-tile multiple visible (headless=False) CDP browser sessions into clean desktop quadrants."""
        mons = list_monitors()
        if not mons:
            return None
        pm = mons[0]
        with self._browsers_lock:
            visible_ids = [
                sid for sid, b in self._browsers.items() if b.is_running and not b.headless
            ]
            if session_id in visible_ids:
                slot = visible_ids.index(session_id)
            else:
                slot = len(visible_ids)
        # Only auto-tile when opening a 2nd+ visible session or a non-default named session
        if slot == 0 and session_id == "default":
            return None
        margin = 18
        usable_w = max(640, pm.width - margin * 3)
        usable_h = max(480, pm.height - 96 - margin * 3)
        half_w = usable_w // 2
        half_h = usable_h // 2
        col = slot % 2
        row = (slot // 2) % 2
        rx = pm.left + margin + col * (half_w + margin)
        ry = pm.top + margin + row * (half_h + margin)
        return (rx, ry, half_w, half_h)

    def _on_cdp_screencast(self, jpeg_bytes: bytes, meta: dict[str, Any]) -> None:
        """Zero-overhead push callback from Chrome Page.startScreencast -> Live PiP Viewport."""
        if not self.control_bar.enabled:
            return
        title = str(meta.get("title") or meta.get("url") or "CDP BROWSER")[:32]
        self.control_bar.push_pip_stream_frame(
            image_bytes=jpeg_bytes,
            source_label=f"LIVE CDP — {title}",
            cursor_xy=meta.get("cursor_xy"),
            source_size=meta.get("source_size"),
            clicked=bool(meta.get("clicked")),
            auto_show=False,
        )

    def capture_visible_dict(self) -> dict[str, bool]:
        return dict(self._capture_visible)

    def set_capture_visibility(
        self, spec: str | list[str] | dict[str, bool]
    ) -> dict[str, bool]:
        """Update per-surface screenshot/recording visibility dynamically."""
        vis = parse_capture_visible(spec)
        self._capture_visible = dict(vis)
        self.overlay.set_capture_visibility(
            canvas_visible=vis["canvas"],
            hud_visible=vis["hud"],
        )
        self.control_bar.set_capture_visibility(
            bar_visible=vis["bar"],
            pip_visible=vis["pip"],
        )
        return dict(vis)

    def _excluded_hwnds(self) -> set[int]:
        return self.overlay.hwnds | self.control_bar.hwnds

    def _bar_set_mode(self, mode: ControlMode) -> None:
        snap = self.safety.set_mode(mode)
        self.control_bar.sync_state(snap, self.input_engine.cursor_speed)

    def _bar_set_speed(self, speed: CursorSpeedPreset) -> None:
        self.input_engine.set_cursor_speed(speed)
        self.control_bar.sync_state(self.safety.snapshot(), speed)

    def _bar_toggle_pause(self) -> None:
        paused, _ = self.safety.is_paused()
        if paused:
            self.safety.resume()
        else:
            self.safety.trigger_interrupt("user_bar_pause", pause=True)

    def _bar_clear_overlays(self) -> None:
        self.overlay.clear_annotations()

    def _bar_user_message(self, text: str, source: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        # Intercept unambiguous ~1 ms local voice/bar control shortcuts without an LLM round-trip
        local_cmd = parse_local_voice_command(cleaned)
        if local_cmd is not None:
            cmd, arg = local_cmd
            if cmd == "stop_ai":
                self.safety.trigger_interrupt("user_voice_stop", pause=True)
                self.control_bar.set_ai_status("error", "Instant command: Stopped & paused")
                return
            if cmd == "pause":
                self.safety.trigger_interrupt("user_voice_pause", pause=True)
                self.control_bar.set_ai_status("error", "Instant command: Paused")
                return
            if cmd == "resume":
                self.safety.resume()
                self.control_bar.set_ai_status("done", "Instant command: Resumed control")
                return
            if cmd == "clear_overlays":
                self.overlay.clear_annotations()
                self.control_bar.set_ai_status("done", "Instant command: Cleared overlays")
                return
            if cmd == "set_bar_visible":
                self.control_bar.set_bar_visible(bool(arg))
                return
            if cmd == "set_pip_visible":
                self.control_bar.set_pip_visible(bool(arg))
                self.control_bar.set_ai_status(
                    "done", f"Instant command: {'Shown' if arg else 'Hidden'} PiP"
                )
                return
            if cmd == "set_mode" and arg in ("supervised", "guide", "hands_free"):
                snap = self.safety.set_mode(arg)
                self.control_bar.sync_state(snap, self.input_engine.cursor_speed)
                self.control_bar.set_ai_status("done", f"Instant command: Mode -> {arg}")
                return
            if cmd == "set_speed" and arg in ("fast", "balanced", "deliberate"):
                self.input_engine.set_cursor_speed(arg)
                self.control_bar.sync_state(self.safety.snapshot(), arg)
                self.control_bar.set_ai_status("done", f"Instant command: Speed -> {arg}")
                return

        active = self.safety.is_batch_active()
        self.safety.push_user_message(text=cleaned, source=source, interrupt_batch=active)
        if active or self.safety.has_active_listener():
            self.control_bar.set_ai_status("running", f'Sent to connected AI: "{cleaned[:56]}"')
        else:
            self.control_bar.set_ai_status("done", f'Queued for next MCP call: "{cleaned[:52]}"')

    def _bar_stop_ai(self) -> None:
        self.safety.trigger_interrupt("user_bar_stop", pause=True)

    def start(self) -> None:
        with self._state_lock:
            if self._started:
                return
            self._started = True
        self.overlay.start()
        self.control_bar.start()
        self.control_bar.sync_state(self.safety.snapshot(), self.input_engine.cursor_speed)
        if self._tray is not None and self.control_bar.is_qt_backend:
            self._tray.upgrade_to_embedded(self.control_bar.send_tray_status)
        if self._enable_hooks:
            self.safety.start()

    # ---- System tray icon ----

    def start_tray(
        self, transport: str = "stdio", http_url: str | None = None, log_path: str | None = None
    ) -> bool:
        """Show a single desktop-wide PrismDesk tray icon without eagerly booting Glass UI.

        Idle MCP clients avoid launching the ~130 MB PySide6 ``glass_ui`` subprocess until
        ``--show-bar`` is passed or an MCP tool invokes ``start()``. Multiple open MCP clients
        share one system tray icon via ``TrayController(single_instance=True)``.
        """
        self._tray_info = {"transport": transport, "http_url": http_url, "log_path": log_path}
        embedded_sink = None
        if self.control_bar.enabled:
            if self._show_bar_on_start and not self.control_bar.is_qt_backend:
                try:
                    self.control_bar.start()
                except Exception:
                    pass
            if self.control_bar.is_qt_backend:
                embedded_sink = self.control_bar.send_tray_status
        if self._tray is None:
            self._tray = TrayController(
                self.tray_status,
                self._on_tray_command,
                embedded_sink=embedded_sink,
                single_instance=True,
            )
        return self._tray.start()

    def tray_status(self) -> dict[str, Any]:
        """Snapshot shown by the tray icon (no tool arguments or screen content)."""
        snap = self.safety.snapshot()
        child_log = os.path.join(prismdesk_data_dir(), "child_worker.log")
        return {
            "version": __version__,
            "pid": os.getpid(),
            "client": self._client_name,
            "uptime_s": round(time.time() - self._started_at),
            "mode": snap.mode,
            "paused": snap.paused,
            "pause_reason": snap.pause_reason,
            "active_batch": snap.active_batch,
            "transport": self._tray_info.get("transport"),
            "http_url": self._tray_info.get("http_url"),
            "remote_url": self.remote.url,
            "bar_enabled": bool(self.control_bar.enabled),
            "autostart_installed": child_autostart_installed(),
            "log_path": self._tray_info.get("log_path"),
            "logs_dir": logs_dir(),
            "data_dir": prismdesk_data_dir(),
            "child_log_path": child_log,
            "child_log_exists": os.path.isfile(child_log),
            "activity": self.activity.snapshot(),
        }

    def _on_embedded_tray_command(self, cmd: str) -> None:
        """Route embedded tray commands through TrayController so Pause/Guide broadcasts to peers."""
        if self._tray is not None:
            self._tray.handle_embedded_command(cmd)
        else:
            self._on_tray_command(cmd)

    def _on_tray_command(self, cmd: str) -> None:
        """Handle tray menu commands. De-escalation and UI toggles only (never resume/hands-free)."""
        if cmd == "pause":
            self.safety.trigger_interrupt("user_tray_pause", pause=True)
        elif cmd == "guide":
            self.safety.set_mode("guide")
        elif cmd == "toggle_bar" and self.control_bar.enabled:
            self.start()
            self.control_bar.toggle_bar()

    def close(self) -> None:
        if self._tray is not None:
            self._tray.stop()
        stream_task = self._active_frame_stream
        self._active_frame_stream = None
        if stream_task is not None and not stream_task.done():
            try:
                stream_task.cancel()
            except Exception:
                pass
        self.remote.close()
        with self._browsers_lock:
            for b in list(self._browsers.values()):
                try:
                    b.close()
                except Exception:
                    pass
            self._browsers.clear()
        self.safety.stop()
        self.control_bar.stop()
        self.overlay.stop()
        self.capture.close()
        with self._state_lock:
            self._started = False

    def _on_safety_change(self, snap: SafetySnapshot) -> None:
        self.control_bar.sync_state(snap, self.input_engine.cursor_speed)
        if snap.paused:
            reason = snap.pause_reason or "paused"
            self.overlay.set_hud_status(
                "paused", f"Paused ({reason}) — Ctrl+Alt+Shift+R to resume"
            )
        elif snap.mode == "guide" and not snap.active_batch:
            self.overlay.set_hud_status(
                "guide", "Guide mode (read-only) — visual highlights only"
            )
        elif not snap.active_batch:
            self.overlay.set_hud_status("idle", "")

    def _guide_mode_error_text(self, action_name: str) -> TextContent:
        return self._text(
            {
                "ok": False,
                "action": action_name,
                "guide_mode": True,
                "reason": "guide_mode_read_only",
                "message": (
                    "PrismDesk is in Guide mode (read-only visual guidance; input injection is disabled). "
                    "Use overlay_draw to highlight, point, or explain where the user should act, "
                    "or request set_control_mode(mode='supervised')."
                ),
                **self._timing_meta(mark_action=False),
            }
        )

    def set_exclude_apps(
        self, spec: str | list[str] | set[str] | None, *, include_defaults: bool = False
    ) -> list[str]:
        self._exclude_apps = parse_exclude_apps(spec, include_defaults=include_defaults)
        return sorted(self._exclude_apps)

    def _get_redact_rects(self, cs: CoordSpace) -> list[tuple[int, int, int, int, str]]:
        """Find canonical rects of visible windows matching ``self._exclude_apps`` for capture masking."""
        if not self._exclude_apps:
            return []
        try:
            wins = wm_list_windows(
                cs, include_minimized=False, exclude_hwnds=self._excluded_hwnds()
            )
        except Exception:
            return []
        rects: list[tuple[int, int, int, int, str]] = []
        for w in wins:
            proc = str(w.get("process") or "")
            if matches_excluded_app(proc, self._exclude_apps):
                r = w.get("rect") or {}
                rw, rh = int(r.get("width", 0)), int(r.get("height", 0))
                if rw >= 4 and rh >= 4:
                    rects.append((int(r.get("x", 0)), int(r.get("y", 0)), rw, rh, proc))
        return rects

    def _approve_child_autostart(self, action_name: str, port: int) -> TextContent | None:
        """Require explicit user approval before adding PrismDesk to Windows Startup.

        Returns None when the install may proceed, otherwise an error TextContent.
        - Already installed: nothing new is persisted, so no prompt.
        - hands_free: auto-approved (consistent with Hands-Free confirmation semantics).
        - supervised with the Command Bar: Allow/Cancel popup.
        - supervised without any approval UI (--no-bar): refused; the user must run
          `prismdesk install-child-autostart` themselves.
        """
        if child_autostart_installed():
            return None
        if self.safety.mode == "hands_free":
            return None
        if not self.control_bar.enabled:
            return self._text(
                {
                    "ok": False,
                    "action": action_name,
                    "approved": False,
                    "reason": "approval_ui_unavailable",
                    "message": (
                        "Adding PrismDesk to Windows Startup requires user approval, but no approval UI is "
                        "available (--no-bar). Ask the user to run `prismdesk install-child-autostart` "
                        "themselves, then retry."
                    ),
                    **self._timing_meta(mark_action=False),
                }
            )
        conf = self.control_bar.request_confirmation(
            title="Add PrismDesk to Windows Startup",
            description=(
                "Allow PrismDesk to install a Child-Session worker that runs at every sign-in "
                f"(Startup shortcut + HKCU\\...\\Run\\PrismDeskChildSession, port {int(port)})? "
                "Remove anytime with `prismdesk uninstall-child-autostart`."
            ),
            timeout_ms=30000,
        )
        if conf.get("approved"):
            return None
        return self._text(
            {
                "ok": False,
                "action": action_name,
                "approved": False,
                "reason": conf.get("reason", "denied"),
                "message": "User did not approve adding PrismDesk to Windows Startup.",
                **self._timing_meta(mark_action=False),
            }
        )

    def _paused_error_text(self, action_name: str, reason: str | None) -> TextContent:
        return self._text(
            {
                "ok": False,
                "action": action_name,
                "paused": True,
                "interrupted_by": reason,
                "message": (
                    f"Control is paused ({reason}). Wait for the user to resume "
                    "(Ctrl+Alt+Shift+R or Resume button) before continuing."
                ),
                **self._timing_meta(mark_action=False),
            }
        )

    def _timing_meta(
        self, mark_action: bool = False, drain_messages: bool = True
    ) -> dict[str, Any]:
        now = time.monotonic()
        with self._state_lock:
            ms_prev = (
                round((now - self._prev_call_ts) * 1000.0, 1)
                if self._prev_call_ts is not None
                else None
            )
            ms_act = (
                round((now - self._last_action_ts) * 1000.0, 1)
                if self._last_action_ts is not None
                else None
            )
            self._prev_call_ts = now
            if mark_action:
                self._last_action_ts = now
        meta: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds"),
            "ms_since_prev_call": ms_prev,
            "ms_since_last_action": ms_act,
        }
        if drain_messages:
            pending = self.safety.drain_user_messages()
            if pending:
                meta["user_messages"] = pending
        return meta

    def _build_space(self, monitor: int | None, max_dim: int) -> tuple[CoordSpace, list]:
        now = time.monotonic()
        with self._state_lock:
            if self._mon_cache is not None and (now - self._mon_cache_ts) < 2.0:
                monitors, vd = self._mon_cache
            else:
                monitors = None
                vd = None
        if monitors is None or vd is None:
            monitors = list_monitors()
            vd = get_virtual_desktop()
            with self._state_lock:
                self._mon_cache = (monitors, vd)
                self._mon_cache_ts = now
        cs = compute_coord_space(
            monitors=monitors,
            virtual_desktop=vd,
            monitor_index=monitor,
            max_dim=max_dim,
        )
        return cs, monitors

    def _text(self, payload: dict[str, Any]) -> TextContent:
        return TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))

    def _screenshot_sync(
        self,
        monitor: int | None,
        fmt: ImageFormat,
        quality: int,
        max_dim: int,
        include_cursor: bool,
        grid: int,
        mark_x: int | None,
        mark_y: int | None,
        diff_only: bool = False,
        som: bool = False,
        som_max: int = 60,
    ) -> list[ImageContent | TextContent]:
        self.start()
        cs, monitors = self._build_space(monitor, max_dim)
        px, py = get_cursor_pos()
        cx, cy = physical_to_canonical(cs, px, py)

        fg_info = get_foreground_window_info(cs)
        fg_hwnd = fg_info.get("hwnd") if isinstance(fg_info, dict) else None
        diff_context = f"hwnd:{fg_hwnd}" if fg_hwnd else None

        som_elements: list[dict[str, Any]] | None = None
        if som:
            try:
                ui = uia_inspect_ui(
                    cs=cs,
                    hwnd=fg_hwnd,
                    max_depth=5,
                    max_elements=max(20, min(150, int(som_max) * 2)),
                    interactive_only=True,
                )
                som_elements = list(ui.get("elements") or [])
            except Exception:
                som_elements = []

        redact_rects = self._get_redact_rects(cs)
        cap_out = self.capture.capture_screenshot(
            cs=cs,
            monitors=monitors,
            fmt=fmt,
            quality=quality,
            include_cursor=include_cursor,
            cursor_canonical=(cx, cy),
            grid=grid,
            mark_x=mark_x,
            mark_y=mark_y,
            diff_only=diff_only,
            diff_key=f"desktop:{cs.monitor_index}:{cs.canonical_width}x{cs.canonical_height}",
            diff_context=diff_context,
            redact_rects=redact_rects,
            som_elements=som_elements,
            som_max=som_max,
        )
        frame, extra_meta = cap_out if isinstance(cap_out, tuple) else (cap_out, None)
        meta: dict[str, Any] = {
            "coord_space": cs.to_dict(),
            "cursor": {"x": cx, "y": cy, "physical_x": px, "physical_y": py},
            "active_window": fg_info,
            "image": {
                "format": frame.format,
                "width": frame.width,
                "height": frame.height,
                "bytes": len(frame.data),
                "backend": frame.backend,
                "capture_ms": frame.capture_ms,
                "encode_ms": frame.encode_ms,
            },
            "safety": self.safety.snapshot().to_dict(),
            **self._timing_meta(mark_action=False),
        }
        if redact_rects:
            meta["redacted_apps"] = sorted({r[4] for r in redact_rects})
        if som:
            marks = list(extra_meta.get("som_marks") or []) if isinstance(extra_meta, dict) else []
            meta["som_marks"] = marks
            meta["som_count"] = len(marks)
        if extra_meta is not None and diff_only and not som:
            meta["diff"] = extra_meta
        return [
            ImageContent(
                type="image",
                data=base64.b64encode(frame.data).decode("ascii"),
                mimeType=frame.mime_type,
            ),
            self._text(meta),
        ]

    def _zoom_sync(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        monitor: int | None,
        fmt: ImageFormat,
        quality: int,
        max_dim: int,
        crop_max_dim: int,
    ) -> list[ImageContent | TextContent]:
        self.start()
        cs, monitors = self._build_space(monitor, max_dim)
        redact_rects = self._get_redact_rects(cs)
        frame, crop_meta = self.capture.capture_zoom(
            cs=cs,
            x=x,
            y=y,
            width=width,
            height=height,
            monitors=monitors,
            fmt=fmt,
            quality=quality,
            max_dim=crop_max_dim,
            redact_rects=redact_rects,
        )
        meta: dict[str, Any] = {
            "coord_space": cs.to_dict(),
            "crop": crop_meta,
            "image": {
                "format": frame.format,
                "width": frame.width,
                "height": frame.height,
                "bytes": len(frame.data),
                "backend": frame.backend,
                "capture_ms": frame.capture_ms,
                "encode_ms": frame.encode_ms,
            },
            **self._timing_meta(mark_action=False),
        }
        if redact_rects:
            meta["redacted_apps"] = sorted({r[4] for r in redact_rects})
        return [
            ImageContent(
                type="image",
                data=base64.b64encode(frame.data).decode("ascii"),
                mimeType=frame.mime_type,
            ),
            self._text(meta),
        ]

    def _run_actions_sync(
        self,
        action_dicts: list[dict[str, Any]],
        monitor: int | None,
        screenshot: bool,
        settle_ms: int,
        wait_for_change: bool,
        fmt: ImageFormat,
        quality: int,
        max_dim: int,
        include_cursor: bool,
        diff_only: bool = False,
    ) -> list[ImageContent | TextContent]:
        self.start()
        if self.safety.mode == "guide":
            if any(str(a.get("type", "")).lower() != "wait" for a in action_dicts):
                return [self._guide_mode_error_text("act")]
        cs, monitors = self._build_space(monitor, max_dim)

        before_thumb = None
        if screenshot and wait_for_change:
            try:
                before_thumb = self.capture.grab_thumbnail(cs, monitors=monitors)
            except Exception:
                before_thumb = None

        exec_result = self.input_engine.execute_batch(
            actions=action_dicts,
            cs=cs,
            safety=self.safety,
            overlay=self.overlay,
            capture=self.capture,
            monitors=monitors,
        )

        settle_info: dict[str, Any] | None = None
        if screenshot and exec_result.get("ok"):
            settle_info = self.capture.wait_for_settle(
                cs=cs,
                settle_ms=settle_ms,
                wait_for_change=wait_for_change,
                monitors=monitors,
                before_thumb=before_thumb,
            )

        px, py = get_cursor_pos()
        cx, cy = physical_to_canonical(cs, px, py)

        fg_info = get_foreground_window_info(cs)
        fg_hwnd = fg_info.get("hwnd") if isinstance(fg_info, dict) else None

        meta: dict[str, Any] = {
            **exec_result,
            "coord_space": cs.to_dict(),
            "cursor": {"x": cx, "y": cy, "physical_x": px, "physical_y": py},
            "active_window": fg_info,
            "safety": self.safety.snapshot().to_dict(),
            **self._timing_meta(mark_action=True),
        }
        if settle_info is not None:
            meta["settle"] = settle_info

        if not screenshot:
            return [self._text(meta)]

        cap_out = self.capture.capture_screenshot(
            cs=cs,
            monitors=monitors,
            fmt=fmt,
            quality=quality,
            include_cursor=include_cursor,
            cursor_canonical=(cx, cy),
            diff_only=diff_only,
            diff_key=f"desktop:{cs.monitor_index}:{cs.canonical_width}x{cs.canonical_height}",
            diff_context=f"hwnd:{fg_hwnd}" if fg_hwnd else None,
            redact_rects=self._get_redact_rects(cs),
        )
        frame, diff_meta = cap_out if isinstance(cap_out, tuple) else (cap_out, None)
        meta["image"] = {
            "format": frame.format,
            "width": frame.width,
            "height": frame.height,
            "bytes": len(frame.data),
            "backend": frame.backend,
            "capture_ms": frame.capture_ms,
            "encode_ms": frame.encode_ms,
        }
        if diff_meta is not None and diff_only:
            meta["diff"] = diff_meta
        return [
            ImageContent(
                type="image",
                data=base64.b64encode(frame.data).decode("ascii"),
                mimeType=frame.mime_type,
            ),
            self._text(meta),
        ]

    def _get_state_sync(
        self, monitor: int | None, max_dim: int, drain_messages: bool = True
    ) -> list[TextContent]:
        self.start()
        cs, monitors = self._build_space(monitor, max_dim)
        payload = {
            "coord_space": cs.to_dict(),
            "monitors": [m.to_dict(cs) for m in monitors],
            "active_window": get_foreground_window_info(cs),
            "cursor": get_cursor_info(cs),
            "cursor_speed": self.input_engine.cursor_speed,
            "safety": self.safety.snapshot().to_dict(),
            "overlay": {
                "enabled": self.overlay.enabled,
                "active_annotations": self.overlay.active_annotation_count(),
                "capture_visible": self.capture_visible_dict(),
            },
            "exclude_apps": sorted(self._exclude_apps),
            "max_batch_actions": self.max_batch_actions,
            **self._timing_meta(mark_action=False, drain_messages=drain_messages),
        }
        return [self._text(payload)]

    def _list_windows_sync(
        self, monitor: int | None, max_dim: int, include_minimized: bool
    ) -> list[TextContent]:
        self.start()
        cs, _monitors = self._build_space(monitor, max_dim)
        wins = wm_list_windows(
            cs, include_minimized=include_minimized, exclude_hwnds=self._excluded_hwnds()
        )
        payload = {
            "coord_space": cs.to_dict(),
            "count": len(wins),
            "windows": wins,
            **self._timing_meta(mark_action=False),
        }
        return [self._text(payload)]

    def _focus_window_sync(
        self,
        hwnd: int | None,
        title_regex: str | None,
        process_name: str | None,
        pid: int | None,
        monitor: int | None,
        max_dim: int,
    ) -> list[TextContent]:
        self.start()
        if self.safety.mode == "guide":
            return [self._guide_mode_error_text("focus_window")]
        paused, reason = self.safety.is_paused()
        if paused:
            return [
                self._text(
                    {
                        "ok": False,
                        "paused": True,
                        "interrupted_by": reason,
                        "message": f"Control is paused ({reason}). Ask the user before resuming.",
                        **self._timing_meta(mark_action=False),
                    }
                )
            ]
        cs, _monitors = self._build_space(monitor, max_dim)
        try:
            res = wm_focus_window(
                cs,
                hwnd=hwnd,
                title_regex=title_regex,
                process_name=process_name,
                pid=pid,
                exclude_hwnds=self._excluded_hwnds(),
            )
            return [self._text({**res, **self._timing_meta(mark_action=True)})]
        except Exception as exc:
            return [
                self._text(
                    {
                        "ok": False,
                        "error": str(exc),
                        **self._timing_meta(mark_action=False),
                    }
                )
            ]

    def _clipboard_sync(self, action: ClipboardAction, text: str) -> list[TextContent]:
        self.start()
        if self.safety.mode == "guide" and action != "get":
            return [self._guide_mode_error_text(f"clipboard.{action}")]
        paused, reason = self.safety.is_paused()
        if paused:
            return [self._paused_error_text(f"clipboard.{action}", reason)]
        try:
            if action == "get":
                if self.allow_private_clipboard:
                    guarded = {"text": clipboard_get(), "withheld": False, "reason": None}
                else:
                    guarded = clipboard_get_guarded(self._exclude_apps)
                if guarded["withheld"]:
                    return [
                        self._text(
                            {
                                "ok": False,
                                "action": "get",
                                "withheld": True,
                                "reason": "clipboard_private",
                                "detail": guarded["reason"],
                                "message": (
                                    "The clipboard holds content the copying app marked private (or that came "
                                    "from an excluded app such as a password manager), so it was not shared."
                                ),
                                **self._timing_meta(mark_action=False),
                            }
                        )
                    ]
                content = guarded["text"]
                return [
                    self._text(
                        {
                            "ok": True,
                            "action": "get",
                            "text": content,
                            "length": len(content),
                            **self._timing_meta(mark_action=False),
                        }
                    )
                ]
            if action == "set":
                length = clipboard_set(text)
                return [
                    self._text(
                        {
                            "ok": True,
                            "action": "set",
                            "length": length,
                            **self._timing_meta(mark_action=True),
                        }
                    )
                ]
            clipboard_clear()
            return [
                self._text(
                    {
                        "ok": True,
                        "action": "clear",
                        **self._timing_meta(mark_action=True),
                    }
                )
            ]
        except Exception as exc:
            return [
                self._text(
                    {
                        "ok": False,
                        "action": action,
                        "error": str(exc),
                        **self._timing_meta(mark_action=False),
                    }
                )
            ]

    def _overlay_draw_sync(
        self,
        items: list[dict[str, Any]],
        replace: bool,
        monitor: int | None,
        max_dim: int,
    ) -> list[TextContent]:
        self.start()
        paused, reason = self.safety.is_paused()
        if paused:
            return [self._paused_error_text("overlay_draw", reason)]
        cs, _monitors = self._build_space(monitor, max_dim)
        ids = self.overlay.add_annotations(items=items, cs=cs, replace=replace)
        return [
            self._text(
                {
                    "ok": True,
                    "overlay_enabled": self.overlay.enabled,
                    "ids": ids,
                    "active_annotations": self.overlay.active_annotation_count(),
                    **self._timing_meta(mark_action=False),
                }
            )
        ]

    def _overlay_clear_sync(self, ids: list[str] | None) -> list[TextContent]:
        self.start()
        cleared = self.overlay.clear_annotations(ids=ids)
        return [
            self._text(
                {
                    "ok": True,
                    "cleared": cleared,
                    "active_annotations": self.overlay.active_annotation_count(),
                    **self._timing_meta(mark_action=False),
                }
            )
        ]

    def _resume_control_sync(self) -> list[TextContent]:
        self.start()
        paused, reason = self.safety.is_paused()
        if (
            paused
            and reason in ("double_escape", "user_bar_stop", "user_bar_pause")
            and self.control_bar.enabled
        ):
            conf = self.control_bar.request_confirmation(
                title="Resume AI Control",
                description=(
                    f"AI requested to resume control after emergency stop ({reason}). "
                    "Allow PrismDesk to resume automation?"
                ),
                timeout_ms=15000,
            )
            if not conf.get("approved"):
                return [
                    self._text(
                        {
                            "ok": False,
                            "approved": False,
                            "reason": conf.get("reason", "denied"),
                            "safety": self.safety.snapshot().to_dict(),
                            "message": (
                                "Resume denied. User can manually resume anytime with Ctrl+Alt+Shift+R "
                                "or the Resume button."
                            ),
                            **self._timing_meta(mark_action=False),
                        }
                    )
                ]
        snap = self.safety.resume()
        return [
            self._text(
                {
                    "ok": True,
                    "safety": snap.to_dict(),
                    **self._timing_meta(mark_action=False),
                }
            )
        ]

    def _listen_for_user_sync(self, timeout_ms: int) -> list[TextContent]:
        self.start()
        msgs = self.safety.wait_for_user_message(timeout_ms=timeout_ms)
        return [
            self._text(
                {
                    "ok": True,
                    "received": len(msgs) > 0,
                    "messages": msgs,
                    "safety": self.safety.snapshot().to_dict(),
                    **self._timing_meta(mark_action=False),
                }
            )
        ]

    # ---- Zero-Cursor-Steal Backend Sync Handlers ----

    def _bg_screenshot_sync(
        self,
        hwnd: int,
        fmt: ImageFormat,
        quality: int,
        max_dim: int,
        diff_only: bool = False,
        som: bool = False,
        som_max: int = 60,
    ) -> list[ImageContent | TextContent]:
        self.start()
        proc = get_window_process_name(hwnd)
        if self._exclude_apps and matches_excluded_app(proc, self._exclude_apps):
            return [
                self._text(
                    {
                        "ok": False,
                        "hwnd": hwnd,
                        "process": proc,
                        "reason": "app_excluded",
                        "message": (
                            f"Window '{proc}' is excluded from capture by exclude_apps privacy mask."
                        ),
                        **self._timing_meta(mark_action=False),
                    }
                )
            ]
        try:
            frame, meta = capture_window_background(
                hwnd=hwnd,
                fmt=fmt,
                quality=quality,
                max_dim=max_dim,
                diff_only=diff_only,
                capture_engine=self.capture,
                som=som,
                som_max=som_max,
            )
            self.control_bar.update_pip(
                image_bytes=frame.data,
                source_label=f"BG WINDOW (hwnd {hwnd})",
                action_text=f"bg_screenshot ({frame.width}x{frame.height})",
                source_size=(meta["window_width"], meta["window_height"]),
            )
            payload = {
                "ok": True,
                **meta,
                "image": {
                    "format": frame.format,
                    "width": frame.width,
                    "height": frame.height,
                    "bytes": len(frame.data),
                    "backend": frame.backend,
                    "capture_ms": frame.capture_ms,
                    "encode_ms": frame.encode_ms,
                },
                **self._timing_meta(mark_action=False),
            }
            return [
                ImageContent(
                    type="image",
                    data=base64.b64encode(frame.data).decode("ascii"),
                    mimeType=frame.mime_type,
                ),
                self._text(payload),
            ]
        except Exception as exc:
            return [
                self._text(
                    {
                        "ok": False,
                        "hwnd": hwnd,
                        "error": str(exc),
                        **self._timing_meta(mark_action=False),
                    }
                )
            ]

    def _bg_action_sync(
        self,
        hwnd: int,
        action: BgActionKind,
        name: str | None,
        name_regex: str | None,
        control_type: str | None,
        automation_id: str | None,
        text: str | None,
        x: int | None,
        y: int | None,
        button: Literal["left", "right"],
        key: str | None,
        screenshot: bool,
        fmt: ImageFormat,
        quality: int,
        max_dim: int,
        actions: list[dict[str, Any]] | None = None,
        pace_ms: int = 0,
        diff_only: bool = False,
        agent_id: str | None = None,
    ) -> list[ImageContent | TextContent]:
        self.start()
        if self.safety.mode == "guide":
            return [self._guide_mode_error_text(f"bg_action.{action}")]
        t0 = time.perf_counter()
        paused, reason = self.safety.is_paused()
        if paused:
            return [self._paused_error_text(f"bg_action.{action}", reason)]

        # Optional conflict guard when an agent_id is supplied (prevents silent clobbering of locked HWNDs)
        temp_lock_acquired = False
        res_key = f"hwnd:{int(hwnd)}"
        if agent_id:
            lock_res = self.locks.acquire(res_key, owner=agent_id, ttl_s=15.0, wait_ms=0)
            if not lock_res.get("ok"):
                if lock_res.get("reason") == "resource_locked":
                    self.ledger.log_lock_event_for_agent(
                        agent_id,
                        resource=res_key,
                        outcome="bounced",
                        held_by=lock_res.get("held_by"),
                        waited_ms=float(lock_res.get("waited_ms", 0.0)),
                        detail=f"bg_action.{action} bounced; held by {lock_res.get('held_by')} ({lock_res.get('expires_in_s')}s TTL)",
                    )
                return [self._text({**lock_res, "hwnd": hwnd, **self._timing_meta(mark_action=False)})]
            temp_lock_acquired = not bool(lock_res.get("renewed"))

        try:
            if action == "batch" or (actions is not None and len(actions) > 0):
                if not actions:
                    return [self._text({"ok": False, "error": "action='batch' requires a non-empty 'actions' list."})]
                res = background_window_batch(
                    hwnd=hwnd,
                    actions=actions,
                    pace_ms=pace_ms,
                    abort_check=self.safety.check_interrupted,
                )
                desc = f"bg batch ({res.get('completed_steps', 0)}/{res.get('total_steps', 0)} steps)"
            else:
                res = background_window_action(
                    hwnd=hwnd,
                    action=action,
                    name=name,
                    name_regex=name_regex,
                    control_type=control_type,
                    automation_id=automation_id,
                    text=text,
                    x=x,
                    y=y,
                    button=button,
                    key=key,
                )
                desc = f"bg {action}"
                if name:
                    desc += f' "{name[:28]}"'
                elif text:
                    desc += f" ({len(text)} chars)"
                elif x is not None and y is not None:
                    desc += f" ({x}, {y})"
                elif key:
                    desc += f" {key}"

            # Project virtual cursor onto visible desktop overlay when agent_id is active
            if res.get("ok") and agent_id and self.overlay.enabled and x is not None and y is not None:
                try:
                    import ctypes
                    import ctypes.wintypes as wt

                    rc = wt.RECT()
                    if ctypes.WinDLL("user32").GetWindowRect(wt.HWND(int(hwnd)), ctypes.byref(rc)):
                        sx = int(rc.left) + int(x)
                        sy = int(rc.top) + int(y)
                        self.overlay.set_agent_cursor(agent_id, sx, sy)
                        if action == "click_pos":
                            self.overlay.show_click_ripple(
                                sx, sy, button=button, color=pick_agent_color(agent_id)
                            )
                except Exception:
                    pass

            # Auto-log step if agent has an active task record
            self.ledger.log_for_agent(
                agent_id or "default",
                tool="bg_action",
                summary=desc,
                ok=bool(res.get("ok")),
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                target=res_key,
                resources=[res_key],
            )
        finally:
            if temp_lock_acquired and agent_id:
                self.locks.release(res_key, owner=agent_id)

        if res.get("ok") and self.control_bar.enabled:
            proc_bg = get_window_process_name(hwnd)
            if self._exclude_apps and matches_excluded_app(proc_bg, self._exclude_apps):
                self.control_bar.update_pip(
                    image_bytes=None,
                    source_label=f"BG WINDOW (redacted: {proc_bg})",
                    action_text=desc,
                )
            else:
                try:
                    time.sleep(0.05)
                    p_frame, p_meta = capture_window_background(
                        hwnd=hwnd, fmt="jpeg", quality=75, max_dim=960
                    )
                    cxy = (int(x), int(y)) if (x is not None and y is not None) else None
                    self.control_bar.update_pip(
                        image_bytes=p_frame.data,
                        source_label=f"BG WINDOW (hwnd {hwnd})",
                        action_text=desc,
                        cursor_xy=cxy,
                        source_size=(p_meta["window_width"], p_meta["window_height"]),
                        clicked=(action == "click_pos"),
                    )
                except Exception:
                    self.control_bar.update_pip(
                        image_bytes=None,
                        source_label=f"BG WINDOW (hwnd {hwnd})",
                        action_text=desc,
                    )

        if not screenshot or not res.get("ok"):
            return [self._text({**res, **self._timing_meta(mark_action=True)})]
        shot = self._bg_screenshot_sync(
            hwnd=hwnd, fmt=fmt, quality=quality, max_dim=max_dim, diff_only=diff_only
        )
        if len(shot) == 2 and isinstance(shot[1], TextContent):
            merged = {**res, **json.loads(shot[1].text)}
            shot[1] = self._text(merged)
        return shot

    def _browser_open_sync(
        self,
        url: str,
        headless: bool,
        width: int,
        height: int,
        wait_ms: int,
        screenshot: bool,
        fmt: ImageFormat,
        quality: int,
        session_id: str = "default",
        window_rect: list[int] | None = None,
        agent_id: str | None = None,
    ) -> list[ImageContent | TextContent]:
        self.start()
        if self.safety.mode == "guide":
            return [self._guide_mode_error_text("browser_open")]
        t0 = time.perf_counter()
        paused, reason = self.safety.is_paused()
        if paused:
            return [self._paused_error_text("browser_open", reason)]
        sid = (session_id or "default").strip() or "default"
        try:
            browser = self.get_browser(sid, create=True)
            assert browser is not None
            rect_tuple: tuple[int, int, int, int] | None = None
            if window_rect is not None and len(window_rect) == 4:
                rect_tuple = (int(window_rect[0]), int(window_rect[1]), int(window_rect[2]), int(window_rect[3]))
            elif not headless:
                rect_tuple = self._auto_tile_window_rect(sid)

            res = browser.open_url(
                url=url,
                headless=headless,
                width=width,
                height=height,
                wait_ms=wait_ms,
                window_rect=rect_tuple,
            )
            self.ledger.log_for_agent(
                agent_id or sid,
                tool="browser_open",
                summary=f"open {url[:80]} ({'headless' if headless else 'visible'})",
                ok=bool(res.get("ok")),
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                target=f"cdp:{sid}",
                resources=[f"cdp:{sid}"],
            )
            frame = None
            meta = {}
            if screenshot or (self.control_bar.enabled and sid == "default"):
                frame, meta = browser.screenshot(
                    fmt=fmt if screenshot else "jpeg",
                    quality=quality if screenshot else 72,
                    full_page=False,
                    capture_engine=self.capture,
                )
                if self.control_bar.enabled:
                    self.control_bar.update_pip(
                        image_bytes=frame.data,
                        source_label=f"CDP [{sid}] ({meta.get('title') or url[:24]})",
                        action_text=f"open {url[:56]}",
                        source_size=(frame.width, frame.height),
                    )
            if not screenshot or frame is None:
                return [self._text({**res, **self._timing_meta(mark_action=True)})]
            payload = {
                **res,
                **meta,
                "session_id": sid,
                "image": {
                    "format": frame.format,
                    "width": frame.width,
                    "height": frame.height,
                    "bytes": len(frame.data),
                    "backend": frame.backend,
                    "capture_ms": frame.capture_ms,
                },
                **self._timing_meta(mark_action=True),
            }
            return [
                ImageContent(
                    type="image",
                    data=base64.b64encode(frame.data).decode("ascii"),
                    mimeType=frame.mime_type,
                ),
                self._text(payload),
            ]
        except Exception as exc:
            return [
                self._text(
                    {
                        "ok": False,
                        "session_id": sid,
                        "error": str(exc),
                        **self._timing_meta(mark_action=False),
                    }
                )
            ]

    def _browser_screenshot_sync(
        self,
        fmt: ImageFormat,
        quality: int,
        full_page: bool,
        diff_only: bool = False,
        max_dim: int = 0,
        session_id: str = "default",
        som: bool = False,
        som_max: int = 60,
    ) -> list[ImageContent | TextContent]:
        self.start()
        sid = (session_id or "default").strip() or "default"
        try:
            browser = self.get_browser(sid, create=False)
            if browser is None:
                raise RuntimeError(f"Browser session {sid!r} is not open. Call browser_open(url, session_id={sid!r}) first.")
            frame, meta = browser.screenshot(
                fmt=fmt,
                quality=quality,
                full_page=full_page,
                diff_only=diff_only,
                max_dim=max_dim,
                capture_engine=self.capture,
                som=som,
                som_max=som_max,
            )
            self.control_bar.update_pip(
                image_bytes=frame.data,
                source_label=f"CDP [{sid}] ({meta.get('title') or meta.get('url', '')[:24]})",
                action_text="browser_screenshot",
                source_size=(frame.width, frame.height),
            )
            payload = {
                "ok": True,
                "session_id": sid,
                **meta,
                "image": {
                    "format": frame.format,
                    "width": frame.width,
                    "height": frame.height,
                    "bytes": len(frame.data),
                    "backend": frame.backend,
                    "capture_ms": frame.capture_ms,
                },
                **self._timing_meta(mark_action=False),
            }
            return [
                ImageContent(
                    type="image",
                    data=base64.b64encode(frame.data).decode("ascii"),
                    mimeType=frame.mime_type,
                ),
                self._text(payload),
            ]
        except Exception as exc:
            return [
                self._text(
                    {"ok": False, "session_id": sid, "error": str(exc), **self._timing_meta(mark_action=False)}
                )
            ]

    def _browser_dom_sync(self, max_elements: int, session_id: str = "default") -> list[TextContent]:
        self.start()
        sid = (session_id or "default").strip() or "default"
        try:
            browser = self.get_browser(sid, create=False)
            if browser is None:
                raise RuntimeError(f"Browser session {sid!r} is not open. Call browser_open(url, session_id={sid!r}) first.")
            res = browser.get_dom(max_elements=max_elements)
            self.control_bar.update_pip(
                image_bytes=None,
                source_label=f"CDP [{sid}] ({res.get('title') or ''})",
                action_text=f"inspect DOM ({res.get('count', 0)} elements)",
                auto_show=False,
            )
            return [self._text({"session_id": sid, **res, **self._timing_meta(mark_action=False)})]
        except Exception as exc:
            return [
                self._text(
                    {"ok": False, "session_id": sid, "error": str(exc), **self._timing_meta(mark_action=False)}
                )
            ]

    def _browser_act_sync(
        self,
        action: BrowserToolAction,
        x: int | None,
        y: int | None,
        selector: str | None,
        text: str | None,
        key: str | None,
        url: str | None,
        dx: int,
        dy: int,
        clear: bool,
        press_enter: bool,
        expression: str | None,
        screenshot: bool,
        fmt: ImageFormat,
        quality: int,
        actions: list[dict[str, Any]] | None = None,
        pace_ms: int = 0,
        timeout_ms: int = 5000,
        url_contains: str | None = None,
        ms: int = 100,
        reflex_action: str = "click",
        max_fires: int = 1,
        cooldown_ms: int = 80,
        fields: dict[str, str] | None = None,
        submit_selector: str | None = None,
        optional: bool = False,
        diff_only: bool = False,
        max_dim: int = 0,
        session_id: str = "default",
        agent_id: str | None = None,
    ) -> list[ImageContent | TextContent]:
        self.start()
        t0 = time.perf_counter()
        sid = (session_id or "default").strip() or "default"
        if action == "list_sessions":
            return [
                self._text(
                    {
                        "ok": True,
                        "action": "list_sessions",
                        "sessions": self.list_browser_sessions(),
                        **self._timing_meta(mark_action=False),
                    }
                )
            ]
        if action not in ("close", "list_tabs"):
            if self.safety.mode == "guide":
                return [self._guide_mode_error_text(f"browser_act.{action}")]
            paused, reason = self.safety.is_paused()
            if paused:
                return [self._paused_error_text(f"browser_act.{action}", reason)]
        try:
            if action == "close":
                with self._browsers_lock:
                    browser = self._browsers.get(sid)
                    if browser is not None:
                        browser.close()
                        if sid != "default":
                            self._browsers.pop(sid, None)
                self.overlay.end_agent_cursor(sid)
                self.control_bar.update_pip(
                    image_bytes=None,
                    source_label=f"CDP [{sid}] (closed)",
                    action_text=f"session {sid} closed (0 MB RAM)",
                    auto_show=False,
                    auto_hide_ms=2200,
                )
                return [
                    self._text(
                        {"ok": True, "action": "close", "session_id": sid, **self._timing_meta(mark_action=True)}
                    )
                ]
            browser = self.get_browser(sid, create=False)
            if browser is None:
                raise RuntimeError(f"Browser session {sid!r} is not open. Call browser_open(url, session_id={sid!r}) first.")
            if action == "list_tabs":
                tabs = browser.list_tabs()
                return [
                    self._text(
                        {
                            "ok": True,
                            "action": "list_tabs",
                            "session_id": sid,
                            "tabs": tabs,
                            **self._timing_meta(mark_action=False),
                        }
                    )
                ]
            if action == "batch" or (actions is not None and len(actions) > 0):
                if not actions:
                    raise ValueError("action='batch' requires a non-empty 'actions' list.")
                res = browser.act_batch(
                    actions=actions,
                    pace_ms=pace_ms,
                    stop_check=self.safety.check_interrupted,
                )
                desc = f"batch ({res.get('completed_steps', 0)}/{res.get('total_steps', 0)} steps in {res.get('elapsed_ms', 0)} ms)"
            elif action == "reflex":
                res = browser.reflex(
                    selector=selector,
                    js_condition=expression,
                    action=reflex_action,
                    key=key,
                    text=text,
                    timeout_ms=timeout_ms,
                    max_fires=max_fires,
                    cooldown_ms=cooldown_ms,
                    stop_check=self.safety.check_interrupted,
                )
                desc = f"reflex {reflex_action} ({res.get('fires', 0)} fires in {res.get('elapsed_ms', 0)} ms)"
            else:
                res = browser.act(
                    action=action,
                    x=x,
                    y=y,
                    selector=selector,
                    text=text,
                    key=key,
                    url=url,
                    dx=dx,
                    dy=dy,
                    clear=clear,
                    press_enter=press_enter,
                    expression=expression,
                    timeout_ms=timeout_ms,
                    url_contains=url_contains,
                    ms=ms,
                    fields=fields,
                    submit_selector=submit_selector,
                    optional=optional,
                )
                desc = f"{action}"
                if selector:
                    desc += f" {selector[:32]}"
                elif res.get("x") is not None and res.get("y") is not None:
                    desc += f" ({res['x']}, {res['y']})"
                if text:
                    desc += f" ({len(text)} chars)"
                elif url:
                    desc += f" {url[:36]}"
                elif key:
                    desc += f" {key}"

            self.ledger.log_for_agent(
                agent_id or sid,
                tool="browser_act",
                summary=desc,
                ok=bool(res.get("ok", True)),
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                target=f"cdp:{sid}",
                resources=[f"cdp:{sid}"],
            )

            cxy = (
                (int(res["x"]), int(res["y"]))
                if (res.get("x") is not None and res.get("y") is not None)
                else None
            )
            frame = None
            meta: dict[str, Any] = {}
            if screenshot:
                time.sleep(0.05)
                frame, meta = browser.screenshot(
                    fmt=fmt,
                    quality=quality,
                    full_page=False,
                    diff_only=diff_only,
                    max_dim=max_dim,
                    capture_engine=self.capture,
                )
                if self.control_bar.enabled:
                    self.control_bar.update_pip(
                        image_bytes=frame.data,
                        source_label=f"CDP [{sid}] ({meta.get('title') or meta.get('url', '')[:24]})",
                        action_text=desc,
                        cursor_xy=cxy,
                        source_size=(frame.width, frame.height),
                        clicked=(action in ("click", "double_click", "batch", "reflex")),
                    )
            elif self.control_bar.enabled and sid == "default":
                if browser.screencast_active:
                    cm = browser.cached_meta
                    vp = cm.get("viewport") or {}
                    self.control_bar.update_pip(
                        image_bytes=None,
                        source_label=f"LIVE CDP ({cm.get('title') or cm.get('url', '')[:28]})",
                        action_text=desc,
                        cursor_xy=cxy,
                        source_size=(int(vp.get("width", 1280)), int(vp.get("height", 800))),
                        clicked=(action in ("click", "double_click", "batch", "reflex")),
                    )
                else:
                    frame, meta = browser.screenshot(fmt="jpeg", quality=72, full_page=False)
                    self.control_bar.update_pip(
                        image_bytes=frame.data,
                        source_label=f"CDP BROWSER ({meta.get('title') or meta.get('url', '')[:28]})",
                        action_text=desc,
                        cursor_xy=cxy,
                        source_size=(frame.width, frame.height),
                        clicked=(action in ("click", "double_click", "batch", "reflex")),
                    )

            if not screenshot or frame is None:
                return [self._text({"session_id": sid, **res, **self._timing_meta(mark_action=True)})]
            payload = {
                "session_id": sid,
                **res,
                **meta,
                "image": {
                    "format": frame.format,
                    "width": frame.width,
                    "height": frame.height,
                    "bytes": len(frame.data),
                    "backend": frame.backend,
                    "capture_ms": frame.capture_ms,
                },
                **self._timing_meta(mark_action=True),
            }
            return [
                ImageContent(
                    type="image",
                    data=base64.b64encode(frame.data).decode("ascii"),
                    mimeType=frame.mime_type,
                ),
                self._text(payload),
            ]
        except Exception as exc:
            return [
                self._text(
                    {"ok": False, "action": action, "session_id": sid, "error": str(exc), **self._timing_meta(mark_action=False)}
                )
            ]

    def _remote_target_sync(
        self,
        action: RemoteTargetAction,
        remote_url: str | None,
        tool_name: str | None,
        arguments: dict[str, Any] | None,
        port: int,
        memory_mb: int,
        auth_token: str | None = None,
    ) -> list[ImageContent | TextContent]:
        self.start()
        if action in (
            "launch_child_session",
            "launch_sandbox",
            "install_child_autostart",
            "call",
        ):
            if self.safety.mode == "guide":
                return [self._guide_mode_error_text(f"remote_target.{action}")]
            paused, reason = self.safety.is_paused()
            if paused:
                return [self._paused_error_text(f"remote_target.{action}", reason)]
        try:
            if action == "status":
                return [
                    self._text(
                        {"ok": True, **self.remote.status(child_port=port), **self._timing_meta(mark_action=False)}
                    )
                ]
            if action == "setup_msrdpex":
                res = download_msrdpex()
                return [self._text({**res, **self._timing_meta(mark_action=False)})]
            if action == "install_child_autostart":
                denied = self._approve_child_autostart("remote_target.install_child_autostart", port)
                if denied is not None:
                    return [denied]
                res = install_child_autostart(port=port)
                return [self._text({**res, **self._timing_meta(mark_action=False)})]
            if action == "uninstall_child_autostart":
                res = uninstall_child_autostart()
                return [self._text({**res, **self._timing_meta(mark_action=False)})]
            if action == "launch_child_session":
                # Only prompt when the launch can actually proceed (Child Sessions enabled AND MsRdpEx ready).
                st = get_child_session_status(port=port)
                if st.get("child_sessions_enabled") and (
                    st.get("child_server_reachable") or st.get("msrdpex_installed", True)
                ):
                    denied = self._approve_child_autostart("remote_target.launch_child_session", port)
                    if denied is not None:
                        return [denied]
                res = self.remote.launch_child_session(port=port, headless=True)
                if res.get("ok") and res.get("connected"):
                    base_http = f"http://127.0.0.1:{int(port)}"
                    self.control_bar.update_pip(
                        image_bytes=None,
                        source_label="LIVE 10FPS — CHILD SESSION",
                        action_text="Connected to headless Child Session",
                        auto_show=True,
                        auto_hide_ms=45000,
                    )
                    self.control_bar.start_pip_stream(
                        f"{base_http}/stream/mjpeg?fps=10&max_dim=720&quality=68",
                        source_label="LIVE 10FPS — CHILD SESSION",
                        headers=self.remote.auth_headers,
                    )
                return [self._text({**res, **self._timing_meta(mark_action=True)})]
            if action == "hide_child_window":
                cnt = set_child_window_headless(True)
                return [self._text({"ok": True, "headless": True, "windows_updated": cnt, **self._timing_meta(mark_action=False)})]
            if action == "show_child_window":
                cnt = set_child_window_headless(False)
                return [self._text({"ok": True, "headless": False, "windows_updated": cnt, **self._timing_meta(mark_action=False)})]
            if action == "generate_sandbox":
                res = generate_sandbox_wsb(port=port, memory_mb=memory_mb, auth_token=auth_token)
                return [self._text({**res, **self._timing_meta(mark_action=False)})]
            if action == "launch_sandbox":
                res = self.remote.launch_sandbox(port=port, memory_mb=memory_mb)
                return [self._text({**res, **self._timing_meta(mark_action=True)})]
            if action == "connect":
                if not remote_url:
                    raise ValueError("remote_url is required for connect.")
                res = self.remote.connect(remote_url, auth_token=auth_token)
                if res.get("ok") and res.get("remote_url"):
                    base_http = str(res["remote_url"]).removesuffix("/mcp")
                    self.control_bar.start_pip_stream(
                        f"{base_http}/stream/mjpeg?fps=10&max_dim=720&quality=68",
                        source_label="LIVE 10FPS — REMOTE DESKTOP",
                        headers=self.remote.auth_headers,
                    )
                return [self._text({**res, **self._timing_meta(mark_action=False)})]
            if action == "disconnect":
                self.control_bar.stop_pip_stream()
                res = self.remote.disconnect()
                return [self._text({**res, **self._timing_meta(mark_action=False)})]
            if action == "call":
                if not tool_name:
                    raise ValueError("tool_name is required for call.")
                raw = self.remote.call_tool(tool_name, arguments or {})
                items: list[ImageContent | TextContent] = []
                pip_img: bytes | None = None
                for c in raw.get("content") or []:
                    if c.get("type") == "image" and c.get("data"):
                        if pip_img is None:
                            try:
                                pip_img = base64.b64decode(c["data"])
                            except Exception:
                                pip_img = None
                        items.append(
                            ImageContent(
                                type="image",
                                data=c["data"],
                                mimeType=c.get("mimeType", "image/jpeg"),
                            )
                        )
                    elif c.get("type") == "text":
                        items.append(TextContent(type="text", text=c.get("text", "")))
                self.control_bar.update_pip(
                    image_bytes=pip_img,
                    source_label=f"REMOTE ({self.remote.url or 'sandbox'})",
                    action_text=f"remote.{tool_name}",
                    auto_show=(pip_img is not None),
                )
                if not items:
                    items.append(self._text({"ok": True, "result": raw, **self._timing_meta(mark_action=True)}))
                return items
            raise ValueError(f"Unsupported remote_target action: {action!r}")
        except Exception as exc:
            return [
                self._text(
                    {"ok": False, "action": action, "error": str(exc), **self._timing_meta(mark_action=False)}
                )
            ]

    def _inspect_ui_sync(
        self,
        hwnd: int | None,
        x: int | None,
        y: int | None,
        max_depth: int,
        max_elements: int,
        interactive_only: bool,
        monitor: int | None,
        max_dim: int,
    ) -> list[TextContent]:
        self.start()
        cs, _monitors = self._build_space(monitor, max_dim)
        try:
            res = uia_inspect_ui(
                cs=cs,
                hwnd=hwnd,
                x=x,
                y=y,
                max_depth=max_depth,
                max_elements=max_elements,
                interactive_only=interactive_only,
            )
            return [
                self._text(
                    {
                        **res,
                        "coord_space": cs.to_dict(),
                        **self._timing_meta(mark_action=False),
                    }
                )
            ]
        except Exception as exc:
            return [
                self._text(
                    {
                        "ok": False,
                        "error": str(exc),
                        **self._timing_meta(mark_action=False),
                    }
                )
            ]

    def _click_element_sync(
        self,
        name: str | None,
        name_regex: str | None,
        control_type: str | None,
        automation_id: str | None,
        hwnd: int | None,
        button: Button,
        count: int,
        type_text: str | None,
        press_enter: bool,
        monitor: int | None,
        screenshot: bool,
        settle_ms: int,
        fmt: ImageFormat,
        quality: int,
        max_dim: int,
    ) -> list[ImageContent | TextContent]:
        self.start()
        if self.safety.mode == "guide":
            return [self._guide_mode_error_text("click_element")]
        cs, _monitors = self._build_space(monitor, max_dim)
        matches = find_ui_elements(
            cs=cs,
            name=name,
            name_regex=name_regex,
            control_type=control_type,
            automation_id=automation_id,
            hwnd=hwnd,
            limit=5,
        )
        if not matches:
            return [
                self._text(
                    {
                        "ok": False,
                        "error": "No matching UI Automation element found.",
                        "query": {
                            "name": name,
                            "name_regex": name_regex,
                            "control_type": control_type,
                            "automation_id": automation_id,
                        },
                        **self._timing_meta(mark_action=False),
                    }
                )
            ]
        target = matches[0]
        cx = target["rect"]["center"]["x"]
        cy = target["rect"]["center"]["y"]
        actions: list[dict[str, Any]] = [
            {"type": "click", "x": cx, "y": cy, "button": button, "count": count}
        ]
        if type_text is not None:
            actions.append({"type": "type", "text": type_text, "method": "auto"})
        if press_enter:
            actions.append({"type": "keypress", "keys": ["enter"]})

        out = self._run_actions_sync(
            action_dicts=actions,
            monitor=monitor,
            screenshot=screenshot,
            settle_ms=settle_ms,
            wait_for_change=False,
            fmt=fmt,
            quality=quality,
            max_dim=max_dim,
            include_cursor=True,
        )
        # Enrich text payload with matched UIA element info
        last_txt = out[-1]
        if isinstance(last_txt, TextContent):
            data = json.loads(last_txt.text)
            data["matched_element"] = target
            data["alternate_matches"] = len(matches) - 1
            out[-1] = self._text(data)
        return out

    def _confirm_action_sync(
        self,
        title: str,
        description: str,
        x: int | None,
        y: int | None,
        timeout_ms: int,
        require_human: bool,
        monitor: int | None,
        max_dim: int,
        agent_id: str | None = None,
    ) -> list[TextContent]:
        self.start()
        # In Hands-Free mode, auto-approve unless the caller explicitly demands human confirmation
        if self.safety.mode == "hands_free" and not require_human:
            return [
                self._text(
                    {
                        "ok": True,
                        "approved": True,
                        "reason": "hands_free_auto",
                        "agent_id": agent_id,
                        "mode": "hands_free",
                        "elapsed_ms": 0.0,
                        **self._timing_meta(mark_action=False),
                    }
                )
            ]
        px = py = None
        ring_id = f"_pd_confirm_ring_{agent_id or 'default'}"
        if x is not None and y is not None:
            cs, _monitors = self._build_space(monitor, max_dim)
            px, py = canonical_to_physical(cs, x, y)
            # Briefly highlight target while confirming
            self.overlay.add_annotations(
                [
                    {
                        "id": ring_id,
                        "kind": "circle",
                        "x": x,
                        "y": y,
                        "radius": 28,
                        "color": "orange",
                        "label": f"[{agent_id}] {title}" if agent_id else title,
                        "ttl_ms": timeout_ms,
                    }
                ],
                cs=cs,
                replace=False,
            )
        try:
            res = self.control_bar.request_confirmation(
                title=title,
                description=description,
                physical_x=px,
                physical_y=py,
                timeout_ms=timeout_ms,
                agent_id=agent_id,
            )
        finally:
            self.overlay.clear_annotations(ids=[ring_id])

        self.ledger.log_for_agent(
            agent_id or "default",
            tool="confirm_action",
            summary=f"{title} -> {'approved' if res.get('approved') else 'denied'} ({res.get('reason', '')})",
            ok=bool(res.get("approved")),
            elapsed_ms=float(res.get("elapsed_ms", 0.0)),
        )

        return [
            self._text(
                {
                    "ok": True,
                    "agent_id": agent_id,
                    **res,
                    "mode": self.safety.mode,
                    **self._timing_meta(mark_action=False),
                }
            )
        ]

    def _resource_lock_sync(
        self,
        action: ResourceLockAction,
        resource: str | None,
        agent_id: str,
        ttl_s: float,
        wait_ms: int,
        force: bool,
        metadata: dict[str, Any] | None,
    ) -> list[TextContent]:
        self.start()
        try:
            if action == "list":
                leases = self.locks.list_leases()
                return [
                    self._text(
                        {
                            "ok": True,
                            "action": "list",
                            "count": len(leases),
                            "leases": leases,
                            **self._timing_meta(mark_action=False),
                        }
                    )
                ]
            if not resource:
                raise ValueError(f"resource is required for resource_lock action={action!r}.")
            if action == "acquire":
                res = self.locks.acquire(
                    resource=resource,
                    owner=agent_id,
                    ttl_s=ttl_s,
                    wait_ms=wait_ms,
                    metadata=metadata,
                )
                if not res.get("ok") and res.get("reason") == "resource_locked":
                    self.ledger.log_lock_event_for_agent(
                        agent_id,
                        resource=str(res.get("resource") or resource),
                        outcome="bounced",
                        held_by=res.get("held_by"),
                        waited_ms=float(res.get("waited_ms", 0.0)),
                        detail=f"bounced by {res.get('held_by')} ({res.get('expires_in_s')}s TTL remaining)",
                    )
                elif res.get("ok") and res.get("contended_with"):
                    self.ledger.log_lock_event_for_agent(
                        agent_id,
                        resource=str(res.get("resource") or resource),
                        outcome="waited",
                        held_by=res.get("contended_with"),
                        waited_ms=float(res.get("waited_ms", 0.0)),
                        detail=f"waited {res.get('waited_ms', 0.0)} ms for {res.get('contended_with')} to release",
                    )
            elif action == "renew":
                res = self.locks.renew(resource=resource, owner=agent_id, ttl_s=ttl_s)
            elif action == "release":
                res = self.locks.release(resource=resource, owner=agent_id, force=force)
            else:
                raise ValueError(f"Unsupported resource_lock action: {action!r}")
            return [self._text({**res, "action": action, **self._timing_meta(mark_action=False)})]
        except Exception as exc:
            return [
                self._text(
                    {"ok": False, "action": action, "error": str(exc), **self._timing_meta(mark_action=False)}
                )
            ]

    def _task_record_sync(
        self,
        action: TaskRecordAction,
        task_id: str | None,
        agent_id: str,
        goal: str | None,
        tool_name: str | None,
        summary: str | None,
        ok: bool,
        elapsed_ms: float,
        target: str | None,
        files_touched: list[str] | None,
        verification: str | list[str] | None,
        cost_usd: float | None,
        tokens: dict[str, Any] | int | None,
        status: str,
        export_html: bool,
        limit: int,
    ) -> list[TextContent]:
        self.start()
        try:
            if action == "start":
                if not goal:
                    raise ValueError("goal is required for task_record(action='start').")
                res = self.ledger.start_task(goal=goal, agent_id=agent_id, task_id=task_id)
                return [self._text({**res, "action": "start", **self._timing_meta(mark_action=False)})]
            if action == "log":
                tid = task_id or self.ledger.active_task_id(agent_id)
                if not tid:
                    raise ValueError("No active task for this agent. Pass task_id or call task_record(action='start') first.")
                ver_str = (
                    "; ".join(str(v) for v in verification)
                    if isinstance(verification, list)
                    else verification
                )
                res = self.ledger.log_step(
                    task_id=tid,
                    tool=tool_name or "note",
                    summary=summary or "",
                    ok=ok,
                    elapsed_ms=elapsed_ms,
                    target=target,
                    files_touched=files_touched,
                    verification=ver_str,
                )
                return [self._text({**res, "action": "log", **self._timing_meta(mark_action=False)})]
            if action == "finish":
                tid = task_id or self.ledger.active_task_id(agent_id)
                if not tid:
                    raise ValueError("No active task to finish. Pass task_id.")
                res = self.ledger.finish_task(
                    task_id=tid,
                    status=status,
                    verification=verification,
                    summary=summary,
                    files_touched=files_touched,
                    cost_usd=cost_usd,
                    tokens=tokens,
                    export_html=export_html,
                )
                return [self._text({**res, "action": "finish", **self._timing_meta(mark_action=False)})]
            if action == "get":
                tid = task_id or self.ledger.active_task_id(agent_id)
                if not tid:
                    raise ValueError("task_id is required for task_record(action='get').")
                rec = self.ledger.get_task(tid)
                if rec is None:
                    return [self._text({"ok": False, "action": "get", "error": f"Task not found: {tid}"})]
                return [self._text({"ok": True, "action": "get", "record": rec, **self._timing_meta(mark_action=False)})]
            if action == "list":
                rows = self.ledger.list_tasks(
                    limit=limit,
                    agent_id=agent_id if agent_id and agent_id != "all" else None,
                )
                return [
                    self._text(
                        {
                            "ok": True,
                            "action": "list",
                            "count": len(rows),
                            "tasks": rows,
                            **self._timing_meta(mark_action=False),
                        }
                    )
                ]
            if action == "export_html":
                tid = task_id or self.ledger.active_task_id(agent_id)
                if not tid:
                    raise ValueError("task_id is required for task_record(action='export_html').")
                html_path = self.ledger.export_html(tid)
                return [
                    self._text(
                        {
                            "ok": True,
                            "action": "export_html",
                            "task_id": tid,
                            "html_path": html_path,
                            **self._timing_meta(mark_action=False),
                        }
                    )
                ]
            raise ValueError(f"Unsupported task_record action: {action!r}")
        except Exception as exc:
            return [
                self._text(
                    {"ok": False, "action": action, "error": str(exc), **self._timing_meta(mark_action=False)}
                )
            ]

    def _set_control_mode_sync(
        self,
        mode: ControlMode | None,
        cursor_speed: CursorSpeedPreset | None,
        keep_awake: bool | None,
        show_bar: bool | None,
        show_pip: bool | None = None,
        capture_visible: str | None = None,
        exclude_apps: str | None = None,
    ) -> list[TextContent]:
        self.start()
        if (
            self.safety.mode == "guide"
            and mode in ("supervised", "hands_free")
            and self.control_bar.enabled
        ):
            target_label = "Hands-Free autonomous" if mode == "hands_free" else "Supervised"
            conf = self.control_bar.request_confirmation(
                title=f"Leave Read-Only Guide Mode -> {target_label}",
                description=(
                    f"AI requested to switch from read-only Guide mode to {target_label} mode, "
                    "which re-enables mouse & keyboard input injection."
                ),
                timeout_ms=15000,
            )
            if not conf.get("approved"):
                return [
                    self._text(
                        {
                            "ok": False,
                            "approved": False,
                            "reason": conf.get("reason", "denied"),
                            "mode": self.safety.mode,
                            "safety": self.safety.snapshot().to_dict(),
                            **self._timing_meta(mark_action=False),
                        }
                    )
                ]
        elif (
            mode == "hands_free"
            and self.safety.mode != "hands_free"
            and self.control_bar.enabled
        ):
            conf = self.control_bar.request_confirmation(
                title="Switch to Hands-Free Mode",
                description=(
                    "AI requested to enable Hands-Free autonomous mode "
                    "(disables mouse-takeover pause & auto-approves confirmations; Double-Esc still stops)."
                ),
                timeout_ms=15000,
            )
            if not conf.get("approved"):
                return [
                    self._text(
                        {
                            "ok": False,
                            "approved": False,
                            "reason": conf.get("reason", "denied"),
                            "mode": self.safety.mode,
                            "safety": self.safety.snapshot().to_dict(),
                            **self._timing_meta(mark_action=False),
                        }
                    )
                ]
        if mode is not None:
            snap = self.safety.set_mode(mode, keep_awake=keep_awake)
        elif keep_awake is not None:
            snap = self.safety.set_mode(self.safety.mode, keep_awake=keep_awake)
        else:
            snap = self.safety.snapshot()

        if cursor_speed is not None:
            self.input_engine.set_cursor_speed(cursor_speed)
        if show_bar is not None:
            self.control_bar.set_bar_visible(show_bar)
        if show_pip is not None:
            self.control_bar.set_pip_visible(show_pip)
        if capture_visible is not None:
            self.set_capture_visibility(capture_visible)
        if exclude_apps is not None:
            low_ex = exclude_apps.strip().lower()
            if low_ex in ("defaults", "default"):
                self.set_exclude_apps(None, include_defaults=True)
            else:
                self.set_exclude_apps(exclude_apps, include_defaults=False)

        self.control_bar.sync_state(snap, self.input_engine.cursor_speed)
        return [
            self._text(
                {
                    "ok": True,
                    "mode": snap.mode,
                    "cursor_speed": self.input_engine.cursor_speed,
                    "keep_awake": snap.keep_awake,
                    "pip_visible": self.control_bar.pip_visible,
                    "capture_visible": self.capture_visible_dict(),
                    "exclude_apps": sorted(self._exclude_apps),
                    "safety": snap.to_dict(),
                    **self._timing_meta(mark_action=False),
                }
            )
        ]

    def _watch_screen_sync(
        self,
        timeout_ms: int,
        poll_ms: int,
        min_change_pct: float,
        settle_ms: int,
        return_screenshot: bool,
        crop_to_change: bool,
        monitor: int | None,
        fmt: ImageFormat,
        quality: int,
        max_dim: int,
        region: list[int] | None = None,
        target_color: str | None = None,
        color_tolerance: int = 24,
        on_trigger: list[dict[str, Any]] | None = None,
        max_fires: int = 1,
        cooldown_ms: int = 80,
    ) -> list[ImageContent | TextContent]:
        self.start()
        if self.safety.mode == "guide" and on_trigger:
            return [self._guide_mode_error_text("watch_screen.on_trigger")]
        cs, monitors = self._build_space(monitor, max_dim)
        roi = (int(region[0]), int(region[1]), int(region[2]), int(region[3])) if (region and len(region) == 4) else None
        rgb = _parse_hex_rgb(target_color)

        t0 = time.perf_counter()
        deadline = t0 + max(50, int(timeout_ms)) / 1000.0
        max_f = max(1, min(2000, int(max_fires)))
        cool_s = max(0.0, min(5.0, int(cooldown_ms) / 1000.0))
        fires = 0
        reflex_events: list[dict[str, Any]] = []
        watch_res: dict[str, Any] = {"changed": False, "change_pct": 0.0, "changed_rect": None, "match_center": None, "waited_ms": 0.0, "interrupted_by": None}

        while fires < max_f:
            rem_ms = int((deadline - time.perf_counter()) * 1000.0)
            if rem_ms <= 0:
                break
            watch_res = self.capture.watch_screen_change(
                cs=cs,
                timeout_ms=rem_ms,
                poll_ms=poll_ms,
                min_change_pct=min_change_pct,
                settle_after_change_ms=0 if on_trigger else settle_ms,
                monitors=monitors,
                stop_check=self.safety.check_interrupted,
                region=roi,
                target_rgb=rgb,
                color_tolerance=color_tolerance,
            )
            if not watch_res.get("changed") or watch_res.get("interrupted_by"):
                break
            fires += 1
            if on_trigger:
                mc = watch_res.get("match_center")
                resolved_actions: list[dict[str, Any]] = []
                for act in on_trigger:
                    copy_a = dict(act)
                    if (
                        isinstance(mc, dict)
                        and copy_a.get("x") == -1
                        and copy_a.get("y") == -1
                    ):
                        copy_a["x"] = int(mc["x"])
                        copy_a["y"] = int(mc["y"])
                    resolved_actions.append(copy_a)
                exec_res = self.input_engine.execute_batch(
                    resolved_actions,
                    cs,
                    safety=self.safety,
                    overlay=self.overlay,
                    capture=self.capture,
                    monitors=monitors,
                )
                reflex_events.append(
                    {
                        "fire": fires,
                        "at_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                        "match_center": mc,
                        "completed_steps": exec_res.get("completed_steps", 0),
                        "interrupted_by": exec_res.get("interrupted_by"),
                    }
                )
                if exec_res.get("interrupted_by"):
                    watch_res["interrupted_by"] = exec_res.get("interrupted_by")
                    break
            if fires < max_f and cool_s > 0:
                time.sleep(cool_s)

        meta: dict[str, Any] = {
            "ok": True,
            **watch_res,
            "fires": fires,
            "total_elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "coord_space": cs.to_dict(),
            "safety": self.safety.snapshot().to_dict(),
            **self._timing_meta(mark_action=bool(on_trigger and fires > 0)),
        }
        if reflex_events:
            meta["reflex_events"] = reflex_events[-20:]
        if not return_screenshot:
            return [self._text(meta)]

        redact_rects = self._get_redact_rects(cs)
        rect = watch_res.get("changed_rect")
        if crop_to_change and isinstance(rect, dict) and rect["width"] >= 20 and rect["height"] >= 20:
            # Pad changed region slightly for visual context
            pad = 24
            rx = max(0, rect["x"] - pad)
            ry = max(0, rect["y"] - pad)
            rw = min(cs.canonical_width - rx, rect["width"] + 2 * pad)
            rh = min(cs.canonical_height - ry, rect["height"] + 2 * pad)
            frame, crop_meta = self.capture.capture_zoom(
                cs=cs,
                x=rx,
                y=ry,
                width=rw,
                height=rh,
                monitors=monitors,
                fmt=fmt,
                quality=quality,
                redact_rects=redact_rects,
            )
            meta["crop"] = crop_meta
        else:
            px, py = get_cursor_pos()
            cx, cy = physical_to_canonical(cs, px, py)
            frame = self.capture.capture_screenshot(
                cs=cs,
                monitors=monitors,
                fmt=fmt,
                quality=quality,
                include_cursor=True,
                cursor_canonical=(cx, cy),
                redact_rects=redact_rects,
            )
        if redact_rects:
            meta["redacted_apps"] = sorted({r[4] for r in redact_rects})
        meta["image"] = {
            "format": frame.format,
            "width": frame.width,
            "height": frame.height,
            "bytes": len(frame.data),
            "backend": frame.backend,
            "capture_ms": frame.capture_ms,
            "encode_ms": frame.encode_ms,
        }
        return [
            ImageContent(
                type="image",
                data=base64.b64encode(frame.data).decode("ascii"),
                mimeType=frame.mime_type,
            ),
            self._text(meta),
        ]

    def _launch_app_sync(
        self, target: str, args: list[str] | None
    ) -> list[TextContent]:
        self.start()
        if self.safety.mode == "guide":
            return [self._guide_mode_error_text("launch_app")]
        paused, reason = self.safety.is_paused()
        if paused:
            return [
                self._text(
                    {
                        "ok": False,
                        "paused": True,
                        "interrupted_by": reason,
                        "message": f"Control is paused ({reason}).",
                        **self._timing_meta(mark_action=False),
                    }
                )
            ]
        if self.safety.mode == "supervised" and is_sensitive_launch_target(target, args):
            if not self.control_bar.enabled:
                return [
                    self._text(
                        {
                            "ok": False,
                            "approved": False,
                            "target": target,
                            "reason": "approval_ui_unavailable",
                            "message": (
                                "Launching this program needs user approval in supervised mode, but no approval "
                                "UI is available (--no-bar). Ask the user to launch it, or to switch to hands_free."
                            ),
                            **self._timing_meta(mark_action=False),
                        }
                    )
                ]
            conf = self.control_bar.request_confirmation(
                title="Launch Sensitive Command",
                description=f"Allow PrismDesk to launch: {target} {' '.join(args or [])}".strip(),
                timeout_ms=15000,
            )
            if not conf.get("approved"):
                return [
                    self._text(
                        {
                            "ok": False,
                            "approved": False,
                            "target": target,
                            "reason": conf.get("reason", "denied"),
                            **self._timing_meta(mark_action=False),
                        }
                    )
                ]
        try:
            res = launch_application(target=target, args=args)
            return [self._text({**res, **self._timing_meta(mark_action=True)})]
        except Exception as exc:
            return [
                self._text(
                    {
                        "ok": False,
                        "target": target,
                        "error": str(exc),
                        **self._timing_meta(mark_action=False),
                    }
                )
            ]

    def _switch_desktop_sync(
        self,
        direction: DesktopDirection,
        monitor: int | None,
        screenshot: bool,
        fmt: ImageFormat,
        quality: int,
        max_dim: int,
    ) -> list[ImageContent | TextContent]:
        chord = {
            "left": ["win", "ctrl", "left"],
            "right": ["win", "ctrl", "right"],
            "new": ["win", "ctrl", "d"],
        }[direction]
        return self._run_actions_sync(
            action_dicts=[{"type": "keypress", "keys": chord}],
            monitor=monitor,
            screenshot=screenshot,
            settle_ms=260,
            wait_for_change=False,
            fmt=fmt,
            quality=quality,
            max_dim=max_dim,
            include_cursor=True,
        )


def build_authenticated_http_app(
    mcp: FastMCP,
    auth_token: str | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
):
    """Build the FastMCP Streamable HTTP Starlette app wrapped with Bearer auth, Host/Origin CSRF & CORP guards."""
    app = mcp.streamable_http_app()
    expected_token = (auth_token or "").strip() or None
    is_loopback_bind = host in ("127.0.0.1", "localhost", "::1")

    allowed_hosts: set[str] = {
        f"127.0.0.1:{port}",
        f"localhost:{port}",
        f"[::1]:{port}",
        "127.0.0.1",
        "localhost",
        "[::1]",
    }
    if not is_loopback_bind:
        allowed_hosts.add(f"{host}:{port}")
        allowed_hosts.add(host)

    allowed_origins: set[str] = {
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
        f"http://[::1]:{port}",
        f"https://127.0.0.1:{port}",
        f"https://localhost:{port}",
    }

    async def _send_json_err(send, status: int, body: dict[str, Any], extra_headers: list[tuple[bytes, bytes]] | None = None):
        raw = json.dumps(body).encode("utf-8")
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(raw)).encode("ascii")),
            (b"cross-origin-resource-policy", b"same-origin"),
            (b"x-content-type-options", b"nosniff"),
        ]
        if extra_headers:
            headers.extend(extra_headers)
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": raw})

    async def _guarded_asgi(scope, receive, send):
        if scope["type"] != "http":
            await app(scope, receive, send)
            return

        hdrs = {k.lower(): v.decode("latin-1") for k, v in (scope.get("headers") or [])}

        # 1. Host header DNS-rebinding guard for loopback binds
        if is_loopback_bind:
            req_host = hdrs.get(b"host", "").strip().lower()
            if req_host and req_host not in allowed_hosts:
                await _send_json_err(send, 403, {"ok": False, "error": "Forbidden Host header"})
                return

        # 2. Cross-origin browser CSRF guard
        origin = hdrs.get(b"origin", "").strip().lower()
        if origin and origin not in allowed_origins:
            await _send_json_err(send, 403, {"ok": False, "error": "Cross-origin requests are forbidden"})
            return

        # 3. Constant-time Bearer token authentication on /mcp and all custom routes
        if expected_token is not None:
            auth_val = hdrs.get(b"authorization", "").strip()
            if not auth_val.startswith("Bearer "):
                await _send_json_err(
                    send,
                    401,
                    {"ok": False, "error": "Missing Bearer authorization token"},
                    extra_headers=[(b"www-authenticate", b"Bearer")],
                )
                return
            supplied = auth_val[7:].strip()
            if not hmac.compare_digest(supplied, expected_token):
                await _send_json_err(
                    send,
                    401,
                    {"ok": False, "error": "Invalid Bearer authorization token"},
                    extra_headers=[(b"www-authenticate", b"Bearer")],
                )
                return

        async def _send_with_sec_headers(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                existing = {k.lower() for k, _ in headers}
                if b"cross-origin-resource-policy" not in existing:
                    headers.append((b"cross-origin-resource-policy", b"same-origin"))
                if b"x-content-type-options" not in existing:
                    headers.append((b"x-content-type-options", b"nosniff"))
                message = {**message, "headers": headers}
            await send(message)

        await app(scope, receive, _send_with_sec_headers)

    return _guarded_asgi


def create_server(
    runtime: PrismDeskRuntime | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> tuple[FastMCP, PrismDeskRuntime]:
    """Create and configure the PrismDesk FastMCP server instance + optional live HTTP routes."""
    rt = runtime or PrismDeskRuntime()
    mcp = FastMCP(
        name="prismdesk",
        instructions=(
            "PrismDesk is a universal Windows desktop control & visual guidance MCP server with ZERO-INTERFERENCE background backends and parallel multi-agent coordination.\n"
            "AUTOMATIC BACKEND SELECTION (always pick the least intrusive backend so the user can keep using their mouse/keyboard!):\n"
            "1. WEB / BROWSER TASKS -> Use `browser_open`, `browser_dom`, `browser_act`, `browser_screenshot(som=True|diff_only=True)` (runs Chrome/Edge via CDP with a completely independent virtual cursor + live push screencast PiP; pass distinct `session_id` values to run multiple parallel browsers simultaneously—with `headless=False`, PrismDesk auto-tiles them on the desktop and renders simultaneous color-coded AI cursors + trails; use `browser_act(action='batch', actions=[...])` up to 4000 steps with `if_exists`, `wait_and_click`, `fill_form`, `wait_for`, `action='reflex'`, `action='list_sessions'`, and `action='close'` when finished).\n"
            "2. BACKGROUND NATIVE WINDOWS APPS -> Use `list_windows` -> `bg_screenshot(hwnd, som=True|diff_only=True)` + `bg_action(hwnd, action='batch', actions=[...], agent_id=...)` (PrintWindow + UIA Invoke/Value/Toggle/Select + PostMessageW — ZERO cursor movement and ZERO focus stealing, with live virtual cursor projection when `agent_id` is set).\n"
            "3. ISOLATED FULL WINDOWS DESKTOP (Native Windows Child Session, Sandbox, or VM) -> Call `remote_target(action='launch_child_session')` to open and auto-connect to a native Windows Child Session (100% independent cursor/focus on the same PC with zero VM overhead; run `prismdesk setup-msrdpex` or `remote_target(action='setup_msrdpex')` once to install verified Devolutions MsRdpEx), then proxy any tool via `remote_target(action='call', tool_name=..., arguments=...)`.\n"
            "4. LIVE FOREGROUND DESKTOP -> Use `screenshot(som=True|diff_only=True)`, `inspect_ui`, `click_element`, `act` (supports `path` continuous strokes/polygons, `wait_for_change`, `focus_window`, `wait_for_window`, and UIA `click_element`/`type_element` right inside batches up to the configured `max_batch_actions`), `overlay_draw` when helping directly on the user's active screen.\n"
            "- VISUAL GROUNDING & SPEED: Pass `som=True` on `screenshot`, `bg_screenshot`, or `browser_screenshot` to draw numbered Set-of-Mark badges `[1]..[N]` directly on interactive controls and receive their exact coordinates/names/selectors (`som_marks`) in one turn; use `diff_only=True` on follow-up captures (auto-resets to full frame whenever the active window or browser URL changes).\n"
            "5. PARALLEL MULTI-AGENT COORDINATION & AUDIT -> Use `resource_lock` to acquire cross-process leases on shared targets (`foreground`, `hwnd:<id>`, `cdp:<session_id>`, `file:<path>`) so parallel agents never clobber each other; pass `agent_id` on `confirm_action` so concurrent approvals batch cleanly into one Approval Tray; use `task_record` (`start`/`log`/`finish`/`get`/`list`/`export_html`) to produce verifiable per-task JSON + HTML audit records (goal, steps, files touched, verification, cost).\n"
            "- Use `watch_screen` at up to 60 Hz (`poll_ms=16`) with optional `region`, `target_color`, and `on_trigger` actions for instant local desktop reflexes without LLM round-trip latency.\n"
            "- Control modes: `supervised` (human-takeover pause + confirmations), `guide` (read-only visual coaching: AI can see and draw `overlay_draw` guides, but all clicks/keys/launches are blocked), and `hands_free` (unattended autonomous). Sensitive apps (e.g. password managers) are automatically redacted from captures via `exclude_apps`.\n"
            "- Always check `user_messages` in tool responses (live redirects from the `Ctrl+Alt+Space` Floating Command Bar)."
        ),
        host=host,
        port=port,
    )

    # ---- Optional Live HTTP Routes (active when launched with --http) ----
    _mjpeg_sem = asyncio.Semaphore(4)
    try:
        from starlette.requests import Request
        from starlette.responses import JSONResponse, StreamingResponse

        @mcp.custom_route("/api/state", methods=["GET"])
        async def http_state(_request: Request):
            # Never drain user_messages during HTTP health/state polls
            res = await anyio.to_thread.run_sync(
                rt._get_state_sync, None, rt.default_max_dim, False
            )
            return JSONResponse(json.loads(res[0].text))

        @mcp.custom_route("/api/steer", methods=["POST"])
        async def http_steer(request: Request):
            ctype = (request.headers.get("content-type") or "").lower()
            if "application/json" not in ctype:
                return JSONResponse(
                    {"ok": False, "error": "Content-Type must be application/json"},
                    status_code=415,
                )
            try:
                body = await request.json()
            except Exception:
                return JSONResponse({"ok": False, "error": "Invalid JSON body"}, status_code=400)
            if not isinstance(body, dict):
                return JSONResponse({"ok": False, "error": "JSON object required"}, status_code=400)
            text = str(body.get("text") or "").strip()
            source = str(body.get("source") or "typed")
            interrupt = bool(body.get("interrupt", True))
            if not text:
                return JSONResponse({"ok": False, "error": "text is required"}, status_code=400)
            rt.safety.push_user_message(text=text, source=source, interrupt_batch=interrupt)
            return JSONResponse({"ok": True, "queued": text, "source": source})

        @mcp.custom_route("/stream/mjpeg", methods=["GET"])
        async def http_mjpeg_stream(request: Request):
            try:
                fps = max(1.0, min(30.0, float(request.query_params.get("fps", "8"))))
                mon_raw = request.query_params.get("monitor")
                monitor = int(mon_raw) if mon_raw is not None and mon_raw != "" else 0
                quality = max(25, min(95, int(request.query_params.get("quality", "72"))))
                max_dim = max(320, min(1920, int(request.query_params.get("max_dim", "1280"))))
            except (TypeError, ValueError):
                return JSONResponse({"ok": False, "error": "Invalid query parameter"}, status_code=400)
            if _mjpeg_sem.locked():
                return JSONResponse(
                    {"ok": False, "error": "Too many concurrent MJPEG streams"},
                    status_code=429,
                )
            interval = 1.0 / fps

            async def _gen():
                async with _mjpeg_sem:
                    rt.start()
                    while True:
                        if await request.is_disconnected():
                            break
                        t0 = time.perf_counter()
                        cs, mons = await anyio.to_thread.run_sync(rt._build_space, monitor, max_dim)
                        px, py = await anyio.to_thread.run_sync(get_cursor_pos)
                        cx, cy = physical_to_canonical(cs, px, py)
                        redact_rects = await anyio.to_thread.run_sync(rt._get_redact_rects, cs)
                        frame = await anyio.to_thread.run_sync(
                            lambda: rt.capture.capture_screenshot(
                                cs=cs,
                                monitors=mons,
                                fmt="jpeg",
                                quality=quality,
                                include_cursor=True,
                                cursor_canonical=(cx, cy),
                                grid=0,
                                mark_x=None,
                                mark_y=None,
                                redact_rects=redact_rects,
                            )
                        )
                        yield (
                            b"--frame\r\nContent-Type: image/jpeg\r\n"
                            + f"Content-Length: {len(frame.data)}\r\n\r\n".encode("ascii")
                            + frame.data
                            + b"\r\n"
                        )
                        dt = time.perf_counter() - t0
                        await asyncio.sleep(max(0.005, interval - dt))

            return StreamingResponse(
                _gen(), media_type="multipart/x-mixed-replace; boundary=frame"
            )
    except Exception:
        pass

    # ---- Vision Tools ----

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def screenshot(
        monitor: MonitorParam = None,
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        max_dim: MaxDimParam = rt.default_max_dim,
        include_cursor: bool = Field(
            default=True, description="Draw a small red cursor marker on the screenshot (default true)."
        ),
        grid: int = Field(
            default=0,
            ge=0,
            le=500,
            description="Optional coordinate grid spacing in canonical px (e.g. 100 or 200; 0=off).",
        ),
        mark_x: Optional[int] = Field(
            default=None, description="Optional canonical X px to draw a verification crosshair."
        ),
        mark_y: Optional[int] = Field(
            default=None, description="Optional canonical Y px to draw a verification crosshair."
        ),
        diff_only: bool = Field(
            default=False,
            description="When true, crop to only the changed region since the previous screenshot (auto-resets to full frame if the active window changes) to cut vision tokens 3-5x.",
        ),
        som: bool = Field(
            default=False,
            description="Set-of-Mark visual grounding: overlay numbered prism badges [1]..[N] on interactive UIA controls and return their exact coordinates & names in `som_marks`.",
        ),
        som_max: int = Field(
            default=60,
            ge=5,
            le=120,
            description="Maximum number of Set-of-Mark badges to draw when som=true (default 60).",
        ),
    ) -> list[ImageContent | TextContent]:
        """Capture the Windows desktop (DXGI fast path) with optional Set-of-Mark badges or window-aware diff crop."""
        return await anyio.to_thread.run_sync(
            rt._screenshot_sync,
            monitor,
            format,
            quality,
            max_dim,
            include_cursor,
            grid,
            mark_x,
            mark_y,
            diff_only,
            som,
            som_max,
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def zoom(
        x: int = Field(..., description="Left canonical X px of crop region."),
        y: int = Field(..., description="Top canonical Y px of crop region."),
        width: int = Field(..., ge=10, description="Width of crop region in canonical px."),
        height: int = Field(..., ge=10, description="Height of crop region in canonical px."),
        monitor: MonitorParam = None,
        format: FormatParam = rt.default_format,
        quality: QualityParam = 88,
        max_dim: MaxDimParam = rt.default_max_dim,
        crop_max_dim: int = Field(
            default=1280,
            ge=0,
            le=4096,
            description="Max dimension px for returned crop image; 0=native physical pixels (default 1280).",
        ),
    ) -> list[ImageContent | TextContent]:
        """Capture a native-resolution physical crop of a canonical region to inspect small text/icons."""
        return await anyio.to_thread.run_sync(
            rt._zoom_sync,
            x,
            y,
            width,
            height,
            monitor,
            format,
            quality,
            max_dim,
            crop_max_dim,
        )

    frames = deque(maxlen=100)

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=False, openWorldHint=False),
    )
    async def frame_stream(
        action: Literal["start", "read", "stop"],
        region: tuple[int, int, int, int] | None = None,
        monitor: MonitorParam = None,
        max_dim: MaxDimParam = rt.default_max_dim,
        crop_max_dim: int = Field(default=640, ge=64, le=1280),
        fps: int = Field(default=30, ge=1, le=60),
        duration_s: int = Field(default=120, ge=1, le=600),
        count: int = Field(default=4, ge=1, le=12),
        after: int = Field(default=0, ge=0),
    ) -> list[ImageContent | TextContent]:
        """Start continuous JPEG capture of [x,y,width,height] in zoom coordinates.
        Read the latest count frames after a sequence number, oldest first. Capture
        continues during actions. Stop clears the 100-frame in-memory buffer.
        """
        stream = rt._active_frame_stream
        if action == "stop":
            if stream is not None:
                stream.cancel()
                await asyncio.gather(stream, return_exceptions=True)
                rt._active_frame_stream = None
            frames.clear()
            return [rt._text({"running": False})]

        if action == "start":
            if stream is not None and not stream.done():
                raise ValueError("Stop the active stream before starting another")
            if region is None or min(region[2:]) < 10:
                raise ValueError("Provide [x,y,width,height] with width and height >= 10")
            await anyio.to_thread.run_sync(rt.start)
            cs, monitors = await anyio.to_thread.run_sync(rt._build_space, monitor, max_dim)
            frames.clear()

            async def capture_loop():
                deadline = time.monotonic() + duration_s
                seq = 0
                last_redact_ts = 0.0
                cached_redact: list[tuple[int, int, int, int, str]] = []
                while time.monotonic() < deadline:
                    started = time.monotonic()
                    if started - last_redact_ts >= 0.4:
                        cached_redact = await anyio.to_thread.run_sync(rt._get_redact_rects, cs)
                        last_redact_ts = started
                    frame, _ = await anyio.to_thread.run_sync(
                        lambda: rt.capture.capture_zoom(
                            cs,
                            *region,
                            monitors=monitors,
                            fmt="jpeg",
                            quality=86,
                            max_dim=crop_max_dim,
                            redact_rects=cached_redact,
                        )
                    )
                    seq += 1
                    frames.append((seq, round(started * 1000), frame.data))
                    await asyncio.sleep(max(0, 1 / fps - (time.monotonic() - started)))

            rt._active_frame_stream = asyncio.create_task(capture_loop())
            stream = rt._active_frame_stream

        if stream is not None and stream.done():
            rt._active_frame_stream = None
            if not stream.cancelled():
                stream.result()
        batch = [f for f in frames if f[0] > after][-count:]
        return [
            rt._text({
                "running": rt._active_frame_stream is not None and not rt._active_frame_stream.done(),
                "frames": [{"seq": seq, "monotonic_ms": ms} for seq, ms, _ in batch],
            }),
            *(ImageContent(type="image", mimeType="image/jpeg",
                           data=base64.b64encode(data).decode("ascii")) for _, _, data in batch),
        ]

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def watch_screen(
        timeout_ms: int = Field(
            default=5000, ge=50, le=120000, description="Max ms to watch for screen changes or color match (default 5000, up to 120000)."
        ),
        poll_ms: int = Field(
            default=20, ge=10, le=1000, description="60 Hz DXGI polling interval ms (default 20; 16 = 60 fps)."
        ),
        min_change_pct: float = Field(
            default=0.25,
            ge=0.01,
            le=100.0,
            description="Minimum percent of pixels in region changed/matched to trigger (default 0.25).",
        ),
        settle_ms: int = Field(
            default=60, ge=0, le=2000, description="Wait ms after change detected before snapshot (default 60; ignored during reflexes)."
        ),
        screenshot: bool = Field(
            default=True, description="Return a screenshot once finished (default true)."
        ),
        crop_to_change: bool = Field(
            default=False,
            description="When true, return a native-resolution crop of just the changed bounding box (default false).",
        ),
        region: Optional[list[int]] = Field(
            default=None,
            min_length=4,
            max_length=4,
            description="Optional canonical ROI [x, y, width, height] to monitor at 60 Hz instead of full screen.",
        ),
        target_color: Optional[str] = Field(
            default=None,
            description="Optional '#RRGGBB' target color to trigger on (instead of pixel diff) for instant visual cues.",
        ),
        color_tolerance: int = Field(
            default=24, ge=1, le=200, description="Per-channel RGB tolerance for target_color match (default 24)."
        ),
        on_trigger: Optional[list[Action]] = Field(
            default=None,
            max_length=20,
            description="Optional local desktop reflex actions executed immediately (<5 ms) on trigger without LLM round-trip. Use x=-1, y=-1 in click to hit the detected match_center.",
        ),
        max_fires: int = Field(
            default=1, ge=1, le=2000, description="Max reflex trigger fires before returning (default 1, up to 2000)."
        ),
        cooldown_ms: int = Field(
            default=80, ge=0, le=5000, description="Cooldown ms between repeated reflex fires (default 80)."
        ),
        monitor: MonitorParam = None,
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[ImageContent | TextContent]:
        """60 Hz zero-PIL DXGI watcher & local reflex engine: triggers on pixel diff or RGB color in optional ROI and optionally acts immediately."""
        trigger_dicts = [a.model_dump(exclude_none=True) for a in on_trigger] if on_trigger else None
        return await anyio.to_thread.run_sync(
            rt._watch_screen_sync,
            timeout_ms,
            poll_ms,
            min_change_pct,
            settle_ms,
            screenshot,
            crop_to_change,
            monitor,
            format,
            quality,
            max_dim,
            region,
            target_color,
            color_tolerance,
            trigger_dicts,
            max_fires,
            cooldown_ms,
        )

    # ---- Windows UI Automation Tools ----

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def inspect_ui(
        hwnd: Optional[int] = Field(
            default=None, description="Optional window handle to inspect (default: active foreground window)."
        ),
        x: Optional[int] = Field(
            default=None, description="Optional canonical X px to inspect the element under a point."
        ),
        y: Optional[int] = Field(
            default=None, description="Optional canonical Y px to inspect the element under a point."
        ),
        max_depth: int = Field(default=5, ge=1, le=10, description="Tree walk depth 1..10 (default 5)."),
        max_elements: int = Field(
            default=120, ge=5, le=400, description="Max elements returned 5..400 (default 120)."
        ),
        interactive_only: bool = Field(
            default=True,
            description="Only return interactive controls like Button, Edit, TabItem, MenuItem (default true).",
        ),
        monitor: MonitorParam = None,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[TextContent]:
        """Inspect the live Windows UI Automation accessibility tree (exact names, roles, values, and canonical rects)."""
        return await anyio.to_thread.run_sync(
            rt._inspect_ui_sync,
            hwnd,
            x,
            y,
            max_depth,
            max_elements,
            interactive_only,
            monitor,
            max_dim,
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
    )
    async def click_element(
        name: Optional[str] = Field(
            default=None, description="Case-insensitive element name or substring e.g. 'Save' or 'Search'."
        ),
        name_regex: Optional[str] = Field(
            default=None, description="Optional case-insensitive regex matching element name."
        ),
        control_type: Optional[str] = Field(
            default=None, description="Optional UIA control type e.g. 'Button', 'Edit', 'TabItem', 'MenuItem'."
        ),
        automation_id: Optional[str] = Field(
            default=None, description="Optional exact UIA AutomationId."
        ),
        hwnd: Optional[int] = Field(
            default=None, description="Optional target window handle (default: active foreground window)."
        ),
        button: Button = Field(default="left", description="Mouse button: left|right|middle (default 'left')."),
        count: int = Field(default=1, ge=1, le=3, description="Click count 1..3 (default 1)."),
        type_text: Optional[str] = Field(
            default=None, description="Optional UTF-8 text to type immediately after clicking the element."
        ),
        press_enter: bool = Field(
            default=False, description="Press Enter after clicking/typing (default false)."
        ),
        monitor: MonitorParam = None,
        screenshot: ActionScreenshotParam = False,
        settle_ms: SettleMsParam = 150,
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[ImageContent | TextContent]:
        """Find a Windows UI Automation element by name/role/id and click (or type into) its exact center."""
        return await anyio.to_thread.run_sync(
            rt._click_element_sync,
            name,
            name_regex,
            control_type,
            automation_id,
            hwnd,
            button,
            count,
            type_text,
            press_enter,
            monitor,
            screenshot,
            settle_ms,
            format,
            quality,
            max_dim,
        )

    # ---- Batched & Single Input Action Tools ----

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
    )
    async def act(
        actions: list[Action] = Field(
            ...,
            min_length=1,
            max_length=rt.max_batch_actions,
            description=(
                f"Ordered batch of 1..{rt.max_batch_actions} desktop actions (including continuous `path` strokes/polygons) "
                "to execute in one fast round-trip (interruptible at any step by mouse takeover, Double-Esc, or Stop)."
            ),
        ),
        monitor: MonitorParam = None,
        screenshot: ActionScreenshotParam = False,
        settle_ms: SettleMsParam = 150,
        wait_for_change: bool = Field(
            default=False,
            description="When screenshot=true, poll briefly until desktop pixels change before snapping (default false).",
        ),
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        max_dim: MaxDimParam = rt.default_max_dim,
        diff_only: bool = Field(
            default=False,
            description="When screenshot=true, crop to only the changed region since the previous screenshot to cut vision tokens 3-5x.",
        ),
    ) -> list[ImageContent | TextContent]:
        """Execute batched mouse/keyboard/path/wait_for_change/click_element actions with smooth cursor motion, RELEASE_ALL, and user-takeover abort."""
        dicts = [a.model_dump(exclude_none=True) for a in actions]
        return await anyio.to_thread.run_sync(
            rt._run_actions_sync,
            dicts,
            monitor,
            screenshot,
            settle_ms,
            wait_for_change,
            format,
            quality,
            max_dim,
            True,
            diff_only,
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
    )
    async def click(
        x: int = Field(..., description="Canonical X px."),
        y: int = Field(..., description="Canonical Y px."),
        button: Button = Field(default="left", description="Button: left|right|middle (default 'left')."),
        count: int = Field(default=1, ge=1, le=3, description="Click count 1..3 (default 1)."),
        modifiers: Optional[list[str]] = Field(
            default=None, description="Optional held modifier keys e.g. ['ctrl']."
        ),
        monitor: MonitorParam = None,
        screenshot: ActionScreenshotParam = False,
        settle_ms: SettleMsParam = 150,
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[ImageContent | TextContent]:
        """Move to canonical (x, y) and click. Prefer act() for multi-step workflows."""
        validated = ClickAction(
            type="click", x=x, y=y, button=button, count=count, modifiers=modifiers
        )
        return await anyio.to_thread.run_sync(
            rt._run_actions_sync,
            [validated.model_dump(exclude_none=True)],
            monitor,
            screenshot,
            settle_ms,
            False,
            format,
            quality,
            max_dim,
            True,
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
    )
    async def drag(
        start_x: int = Field(..., description="Start canonical X px."),
        start_y: int = Field(..., description="Start canonical Y px."),
        end_x: int = Field(..., description="End canonical X px."),
        end_y: int = Field(..., description="End canonical Y px."),
        button: Button = Field(default="left", description="Button: left|right|middle (default 'left')."),
        steps: int = Field(default=12, ge=2, le=60, description="Interpolation steps 2..60 (default 12)."),
        duration_ms: int = Field(default=180, ge=0, le=5000, description="Duration ms (default 180)."),
        monitor: MonitorParam = None,
        screenshot: ActionScreenshotParam = False,
        settle_ms: SettleMsParam = 150,
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[ImageContent | TextContent]:
        """Drag from canonical (start_x, start_y) to (end_x, end_y)."""
        validated = DragAction(
            type="drag",
            start_x=start_x,
            start_y=start_y,
            end_x=end_x,
            end_y=end_y,
            button=button,
            steps=steps,
            duration_ms=duration_ms,
        )
        return await anyio.to_thread.run_sync(
            rt._run_actions_sync,
            [validated.model_dump(exclude_none=True)],
            monitor,
            screenshot,
            settle_ms,
            False,
            format,
            quality,
            max_dim,
            True,
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False),
    )
    async def scroll(
        direction: ScrollDirection = Field(
            default="down", description="Direction: up|down|left|right (default 'down')."
        ),
        amount: int = Field(default=3, ge=1, le=50, description="Wheel notches 1..50 (default 3)."),
        x: Optional[int] = Field(default=None, description="Optional canonical X px."),
        y: Optional[int] = Field(default=None, description="Optional canonical Y px."),
        monitor: MonitorParam = None,
        screenshot: ActionScreenshotParam = False,
        settle_ms: SettleMsParam = 150,
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[ImageContent | TextContent]:
        """Scroll the mouse wheel vertically or horizontally."""
        validated = ScrollAction(type="scroll", direction=direction, amount=amount, x=x, y=y)
        return await anyio.to_thread.run_sync(
            rt._run_actions_sync,
            [validated.model_dump(exclude_none=True)],
            monitor,
            screenshot,
            settle_ms,
            False,
            format,
            quality,
            max_dim,
            True,
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
    )
    async def type_text(
        text: str = Field(..., description="Literal UTF-8 text to type."),
        method: TypeMethod = Field(
            default="auto", description="Method: auto|keyboard|clipboard (default 'auto')."
        ),
        paste_combo: Optional[list[str]] = Field(
            default=None, description="Optional paste chord when method='clipboard' (default ['ctrl','v'])."
        ),
        monitor: MonitorParam = None,
        screenshot: ActionScreenshotParam = False,
        settle_ms: SettleMsParam = 150,
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[ImageContent | TextContent]:
        """Type literal UTF-8 text into the focused window (layout-independent Unicode input)."""
        validated = TypeAction(type="type", text=text, method=method, paste_combo=paste_combo)
        return await anyio.to_thread.run_sync(
            rt._run_actions_sync,
            [validated.model_dump(exclude_none=True)],
            monitor,
            screenshot,
            settle_ms,
            False,
            format,
            quality,
            max_dim,
            True,
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
    )
    async def keypress(
        keys: list[str] = Field(
            ...,
            min_length=1,
            max_length=6,
            description="Key or chord e.g. ['ctrl','l'], ['alt','tab'], ['enter'].",
        ),
        monitor: MonitorParam = None,
        screenshot: ActionScreenshotParam = False,
        settle_ms: SettleMsParam = 150,
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[ImageContent | TextContent]:
        """Press and release a key or keyboard shortcut chord."""
        validated = KeypressAction(type="keypress", keys=keys)
        return await anyio.to_thread.run_sync(
            rt._run_actions_sync,
            [validated.model_dump(exclude_none=True)],
            monitor,
            screenshot,
            settle_ms,
            False,
            format,
            quality,
            max_dim,
            True,
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def wait(
        ms: int = Field(default=500, ge=0, le=10000, description="Sleep ms 0..10000 (default 500)."),
        monitor: MonitorParam = None,
        screenshot: ActionScreenshotParam = False,
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[ImageContent | TextContent]:
        """Wait ms milliseconds (interruptible by human takeover), optionally returning a screenshot."""
        validated = WaitAction(type="wait", ms=ms)
        return await anyio.to_thread.run_sync(
            rt._run_actions_sync,
            [validated.model_dump(exclude_none=True)],
            monitor,
            screenshot,
            0,
            False,
            format,
            quality,
            max_dim,
            True,
        )

    # ---- Desktop, App & Workspace Tools ----

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def get_state(
        monitor: MonitorParam = None,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[TextContent]:
        """Query Windows desktop state (monitors, active window, cursor, cursor_speed, safety/mode, user messages) in <2 ms."""
        return await anyio.to_thread.run_sync(rt._get_state_sync, monitor, max_dim)

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def list_windows(
        monitor: MonitorParam = None,
        max_dim: MaxDimParam = rt.default_max_dim,
        include_minimized: bool = Field(
            default=False, description="Include minimized windows (default false)."
        ),
    ) -> list[TextContent]:
        """List visible top-level Windows applications with hwnd, process, title, and canonical rect."""
        return await anyio.to_thread.run_sync(
            rt._list_windows_sync, monitor, max_dim, include_minimized
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def focus_window(
        hwnd: Optional[int] = Field(default=None, description="Exact Win32 window handle from list_windows."),
        title_regex: Optional[str] = Field(
            default=None, description="Case-insensitive regex matching window title."
        ),
        process_name: Optional[str] = Field(
            default=None, description="Executable name e.g. 'chrome.exe' or 'Code'."
        ),
        pid: Optional[int] = Field(default=None, description="Process ID."),
        monitor: MonitorParam = None,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[TextContent]:
        """Restore (if minimized) and focus a matching window without clicking."""
        return await anyio.to_thread.run_sync(
            rt._focus_window_sync, hwnd, title_regex, process_name, pid, monitor, max_dim
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True),
    )
    async def launch_app(
        target: str = Field(
            ...,
            description="Executable name/path, file path, or URL/URI e.g. 'notepad.exe', 'https://github.com', 'ms-settings:display'.",
        ),
        args: Optional[list[str]] = Field(
            default=None, description="Optional CLI arguments for executable targets."
        ),
    ) -> list[TextContent]:
        """Launch a Windows application, file, settings URI, or URL directly."""
        return await anyio.to_thread.run_sync(rt._launch_app_sync, target, args)

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False),
    )
    async def switch_desktop(
        direction: DesktopDirection = Field(
            ..., description="Windows Virtual Desktop action: 'left', 'right', or 'new'."
        ),
        monitor: MonitorParam = None,
        screenshot: ActionScreenshotParam = False,
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[ImageContent | TextContent]:
        """Switch to the left/right Windows Virtual Desktop or create a new virtual desktop."""
        return await anyio.to_thread.run_sync(
            rt._switch_desktop_sync, direction, monitor, screenshot, format, quality, max_dim
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
    )
    async def clipboard(
        action: ClipboardAction = Field(
            default="get", description="Operation: get|set|clear (default 'get')."
        ),
        text: str = Field(
            default="", description="UTF-8 text to write when action='set'."
        ),
    ) -> list[TextContent]:
        """Read, write, or clear the Windows clipboard safely."""
        return await anyio.to_thread.run_sync(rt._clipboard_sync, action, text)

    # ---- Screen Overlay, Confirmations & Control Mode Tools ----

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False),
    )
    async def overlay_draw(
        items: list[OverlayItem] = Field(
            ...,
            min_length=1,
            max_length=40,
            description="Click-through screen annotations (box, rect, highlight, fill, platter, arrow, line, circle, arc, polyline, ink, label).",
        ),
        replace: bool = Field(
            default=False, description="Clear previous annotations before drawing these (default false)."
        ),
        monitor: MonitorParam = None,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[TextContent]:
        """Draw crisp, click-through luminous vector & ink visual guides on the user's screen (excluded from screenshots)."""
        dicts = [item.model_dump(exclude_none=True) for item in items]
        return await anyio.to_thread.run_sync(
            rt._overlay_draw_sync, dicts, replace, monitor, max_dim
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def overlay_clear(
        ids: Optional[list[str]] = Field(
            default=None, description="Optional list of specific annotation IDs to remove; omit to clear all."
        ),
    ) -> list[TextContent]:
        """Clear AI-drawn visual annotations from the screen."""
        return await anyio.to_thread.run_sync(rt._overlay_clear_sync, ids)

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=False, openWorldHint=False),
    )
    async def confirm_action(
        title: str = Field(..., description="Short action title e.g. 'Send Email' or 'Delete Folder'."),
        description: str = Field(..., description="Clear summary of what will happen if allowed."),
        x: Optional[int] = Field(default=None, description="Optional canonical X px near target."),
        y: Optional[int] = Field(default=None, description="Optional canonical Y px near target."),
        timeout_ms: int = Field(
            default=15000, ge=1000, le=120000, description="Auto-cancel timeout ms (default 15000)."
        ),
        require_human: bool = Field(
            default=False,
            description="Force popup even in hands_free mode (default false: auto-approves in hands_free mode).",
        ),
        agent_id: Optional[str] = Field(
            default=None,
            description="Optional agent identifier (e.g. 'agent-1', 'research') shown as a color-coded badge; concurrent requests batch into one Approval Tray.",
        ),
        monitor: MonitorParam = None,
        max_dim: MaxDimParam = rt.default_max_dim,
    ) -> list[TextContent]:
        """Show an interactive Allow/Cancel card (automatically batching parallel agents into one Approval Tray); auto-approves in hands_free mode."""
        return await anyio.to_thread.run_sync(
            rt._confirm_action_sync,
            title,
            description,
            x,
            y,
            timeout_ms,
            require_human,
            monitor,
            max_dim,
            agent_id,
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def set_control_mode(
        mode: Optional[ControlMode] = Field(
            default=None,
            description="'supervised' (mouse takeover + confirmations), 'guide' (read-only visual annotations only; input injection blocked), or 'hands_free' (unattended autonomous + keep-awake).",
        ),
        cursor_speed: Optional[CursorSpeedPreset] = Field(
            default=None,
            description="Cursor pacing preset: 'fast' (instant), 'balanced' (5200 pts/s), or 'deliberate' (2600 pts/s).",
        ),
        keep_awake: Optional[bool] = Field(
            default=None,
            description="Override Windows display/system keep-awake (defaults to true in hands_free, false in supervised/guide).",
        ),
        show_bar: Optional[bool] = Field(
            default=None,
            description="Show (true) or hide (false) the Floating Command Bar.",
        ),
        show_pip: Optional[bool] = Field(
            default=None,
            description="Show (true) or hide (false) the Live PiP Preview Viewport for background actions.",
        ),
        capture_visible: Optional[str] = Field(
            default=None,
            description=(
                "Comma-separated overlays visible in screenshots & screen recordings: "
                "'none', 'all', 'overlay' (canvas+hud), 'canvas' (drawings/cursor trail), "
                "'hud' (status pill), 'bar' (command bar & confirm popups), 'pip' (live PiP). "
                "Examples: 'all', 'none', 'canvas,pip', 'bar,pip'."
            ),
        ),
        exclude_apps: Optional[str] = Field(
            default=None,
            description=(
                "Comma-separated process names to mask/redact from screenshots & captures "
                "(e.g. '1password.exe,bitwarden.exe,signal.exe'), 'defaults' to restore built-in password manager masks, "
                "or 'none' to disable capture masking."
            ),
        ),
    ) -> list[TextContent]:
        """Configure Supervised/Guide/Hands-Free mode, cursor speed preset, keep-awake, Floating Bar, Live PiP, capture visibility, and capture privacy redaction."""
        return await anyio.to_thread.run_sync(
            rt._set_control_mode_sync,
            mode,
            cursor_speed,
            keep_awake,
            show_bar,
            show_pip,
            capture_visible,
            exclude_apps,
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def resume_control() -> list[TextContent]:
        """Clear a human-takeover or double-Esc pause so desktop actions can run again (prompts user for approval after emergency stops)."""
        return await anyio.to_thread.run_sync(rt._resume_control_sync)

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=False, openWorldHint=False),
    )
    async def listen_for_user(
        timeout_ms: int = Field(
            default=30000,
            ge=1000,
            le=120000,
            description="Max ms to wait for a live typed/spoken command from the Floating Command Bar (default 30000).",
        ),
    ) -> list[TextContent]:
        """Wait for the next typed or spoken command from the Floating Command Bar (Live Listener mode)."""
        return await anyio.to_thread.run_sync(rt._listen_for_user_sync, timeout_ms)

    # ---- Zero-Cursor-Steal Backend 1: Background Window Mode ----

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def bg_screenshot(
        hwnd: int = Field(..., description="Target Win32 window handle from list_windows."),
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        max_dim: int = Field(default=1600, ge=0, le=4096, description="Max image dimension px (default 1600)."),
        diff_only: bool = Field(
            default=False,
            description="When true, crop to only the changed region since the previous capture of this window (auto-resets if window title changes).",
        ),
        som: bool = Field(
            default=False,
            description="Set-of-Mark visual grounding: overlay numbered badges [1]..[N] on interactive UIA controls in this window and return exact window-relative coords in `som_marks`.",
        ),
        som_max: int = Field(
            default=60,
            ge=5,
            le=120,
            description="Maximum number of Set-of-Mark badges to draw when som=true (default 60).",
        ),
    ) -> list[ImageContent | TextContent]:
        """Capture a background/occluded window via PrintWindow WITHOUT stealing focus or moving the user's cursor."""
        return await anyio.to_thread.run_sync(
            rt._bg_screenshot_sync, hwnd, format, quality, max_dim, diff_only, som, som_max
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False),
    )
    async def bg_action(
        hwnd: int = Field(..., description="Target Win32 window handle from list_windows."),
        action: BgActionKind = Field(
            ...,
            description="Zero-steal action: 'invoke'|'set_value'|'toggle'|'select' (UIA patterns), 'click_pos'|'type_chars'|'keypress' (PostMessageW), 'wait', or 'batch'.",
        ),
        name: Optional[str] = Field(default=None, description="Element name/substring (for UIA patterns)."),
        name_regex: Optional[str] = Field(default=None, description="Optional regex matching element name."),
        control_type: Optional[str] = Field(
            default=None, description="Optional UIA control type e.g. 'Button', 'Edit', 'CheckBox', 'TabItem'."
        ),
        automation_id: Optional[str] = Field(default=None, description="Optional UIA AutomationId."),
        text: Optional[str] = Field(default=None, description="Text for 'set_value' or 'type_chars'."),
        x: Optional[int] = Field(default=None, description="Window-relative X px for 'click_pos'."),
        y: Optional[int] = Field(default=None, description="Window-relative Y px for 'click_pos'."),
        button: Literal["left", "right"] = Field(default="left", description="Button for 'click_pos': left|right."),
        key: Optional[str] = Field(default=None, description="Key name for 'keypress' e.g. 'enter', 'tab'."),
        actions: Optional[list[dict[str, Any]]] = Field(
            default=None,
            max_length=rt.max_batch_actions,
            description=f"Ordered batch of 1..{rt.max_batch_actions} zero-steal background actions for action='batch' (supports optional=true per step).",
        ),
        pace_ms: int = Field(default=0, ge=0, le=2000, description="Optional delay ms between batch steps (default 0)."),
        screenshot: ActionScreenshotParam = False,
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        max_dim: int = Field(default=1600, ge=0, le=4096, description="Max image dimension px (default 1600)."),
        diff_only: bool = Field(
            default=False,
            description="When screenshot=true, crop to only the changed region since the previous capture.",
        ),
        agent_id: Optional[str] = Field(
            default=None,
            description="Optional agent identifier for multi-cursor virtual pointer projection, HWND conflict checks, and auto task logging.",
        ),
    ) -> list[ImageContent | TextContent]:
        """Control a background Windows app (single or up to 4000-step batch) WITHOUT moving the user's cursor or stealing window focus."""
        return await anyio.to_thread.run_sync(
            rt._bg_action_sync,
            hwnd,
            action,
            name,
            name_regex,
            control_type,
            automation_id,
            text,
            x,
            y,
            button,
            key,
            screenshot,
            format,
            quality,
            max_dim,
            actions,
            pace_ms,
            diff_only,
            agent_id,
        )

    # ---- Zero-Cursor-Steal Backend 2: Independent Background Browser Pool (CDP) ----

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True),
    )
    async def browser_open(
        url: str = Field(..., description="URL to open in the isolated background browser e.g. 'https://example.com'."),
        headless: bool = Field(
            default=True,
            description="Run completely hidden in background (default true; false opens a visible tiled window with live desktop multi-cursor overlay).",
        ),
        width: int = Field(default=1280, ge=320, le=2560, description="Viewport width px (default 1280)."),
        height: int = Field(default=800, ge=240, le=1600, description="Viewport height px (default 800)."),
        wait_ms: int = Field(default=1000, ge=100, le=15000, description="Initial load wait ms (default 1000)."),
        screenshot: bool = Field(default=True, description="Return a screenshot after opening (default true)."),
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        session_id: str = Field(
            default="default",
            description="Isolated browser session ID (default 'default'). Pass distinct IDs like 'agent-1', 'agent-2' to run multiple parallel browsers simultaneously.",
        ),
        window_rect: Optional[list[int]] = Field(
            default=None,
            min_length=4,
            max_length=4,
            description="Optional [x, y, width, height] screen rect when headless=false (omit to auto-tile multiple visible sessions cleanly).",
        ),
        agent_id: Optional[str] = Field(
            default=None,
            description="Optional agent identifier for task audit logging (defaults to session_id).",
        ),
    ) -> list[ImageContent | TextContent]:
        """Open a URL in a dedicated Chrome/Edge CDP browser session with its own independent virtual cursor (supports parallel tiled sessions)."""
        return await anyio.to_thread.run_sync(
            rt._browser_open_sync,
            url,
            headless,
            width,
            height,
            wait_ms,
            screenshot,
            format,
            quality,
            session_id,
            window_rect,
            agent_id,
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def browser_screenshot(
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        full_page: bool = Field(default=False, description="Capture full scrollable page (default false)."),
        diff_only: bool = Field(
            default=False,
            description="When true, crop to only the changed region since the previous browser screenshot (auto-resets if the page URL changes).",
        ),
        max_dim: int = Field(
            default=0, ge=0, le=2560, description="Optional max dimension px to downscale for faster vision turns (0=native viewport)."
        ),
        session_id: str = Field(
            default="default",
            description="Target CDP browser session ID (default 'default').",
        ),
        som: bool = Field(
            default=False,
            description="Set-of-Mark visual grounding: overlay numbered badges [1]..[N] on interactive DOM elements and return exact viewport coords + CSS selectors in `som_marks`.",
        ),
        som_max: int = Field(
            default=60,
            ge=5,
            le=120,
            description="Maximum number of Set-of-Mark badges to draw when som=true (default 60).",
        ),
    ) -> list[ImageContent | TextContent]:
        """Capture a screenshot (with optional Set-of-Mark badges or URL-aware diff crop) of a background CDP browser session without touching the user's screen or cursor."""
        return await anyio.to_thread.run_sync(
            rt._browser_screenshot_sync,
            format,
            quality,
            full_page,
            diff_only,
            max_dim,
            session_id,
            som,
            som_max,
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
    )
    async def browser_dom(
        max_elements: int = Field(
            default=100, ge=5, le=300, description="Max interactive visible DOM elements to return (default 100)."
        ),
        session_id: str = Field(
            default="default",
            description="Target CDP browser session ID (default 'default').",
        ),
    ) -> list[TextContent]:
        """Extract visible interactive DOM elements (text, CSS selectors, bounding boxes) from a background CDP browser session."""
        return await anyio.to_thread.run_sync(rt._browser_dom_sync, max_elements, session_id)

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True),
    )
    async def browser_act(
        action: BrowserToolAction = Field(
            ...,
            description="Action: click|double_click|move|drag|scroll|type|keypress|wait|wait_for|if_exists|wait_and_click|fill_form|batch|reflex|navigate|back|forward|reload|eval_js|list_tabs|list_sessions|close.",
        ),
        x: Optional[int] = Field(default=None, description="Viewport X px for click/move/scroll."),
        y: Optional[int] = Field(default=None, description="Viewport Y px for click/move/scroll."),
        selector: Optional[str] = Field(
            default=None, description="CSS selector from browser_dom for click/double_click/type/wait_for/if_exists/wait_and_click/reflex."
        ),
        text: Optional[str] = Field(default=None, description="UTF-8 text for 'type', 'wait_for', or 'reflex'."),
        key: Optional[str] = Field(default=None, description="Key name for 'keypress' or 'reflex' e.g. 'Enter', 'Tab', 'Escape'."),
        url: Optional[str] = Field(default=None, description="URL for 'navigate'."),
        dx: int = Field(default=0, description="Horizontal scroll delta px for 'scroll' (default 0)."),
        dy: int = Field(default=400, description="Vertical scroll delta px for 'scroll' (positive=down, default 400)."),
        clear: bool = Field(default=False, description="Clear target input value before typing (default false)."),
        press_enter: bool = Field(default=False, description="Press Enter after typing/fill_form (default false)."),
        expression: Optional[str] = Field(
            default=None, description="JavaScript expression for 'eval_js', 'wait_for', or 'reflex' detector."
        ),
        fields: Optional[dict[str, str]] = Field(
            default=None,
            description="Map of {css_selector: text} for action='fill_form' e.g. {'#email':'a@b.com','#pw':'123'}.",
        ),
        submit_selector: Optional[str] = Field(
            default=None, description="Optional CSS selector of Submit button to click after action='fill_form'."
        ),
        optional: bool = Field(
            default=False, description="If true on 'wait_and_click', skip silently instead of failing on timeout."
        ),
        actions: Optional[list[dict[str, Any]]] = Field(
            default=None,
            max_length=rt.max_batch_actions,
            description=f"Ordered batch of 1..{rt.max_batch_actions} CDP actions for action='batch' (supports click, type, if_exists, wait_and_click, fill_form, wait_for, keypress, etc.).",
        ),
        pace_ms: int = Field(
            default=0, ge=0, le=2000, description="Optional delay ms between steps in action='batch' (default 0 = max speed)."
        ),
        timeout_ms: int = Field(
            default=5000, ge=50, le=120000, description="Timeout ms for 'wait_for', 'wait_and_click', or 'reflex' (default 5000, up to 120000)."
        ),
        url_contains: Optional[str] = Field(default=None, description="URL substring for action='wait_for'."),
        ms: int = Field(default=100, ge=0, le=10000, description="Sleep duration ms for action='wait'."),
        reflex_action: Literal["click", "keypress", "type"] = Field(
            default="click", description="Trusted CDP reaction for action='reflex' (default 'click')."
        ),
        max_fires: int = Field(
            default=1, ge=1, le=2000, description="Max trigger fires for action='reflex' (default 1, up to 2000; detector can return {stop:true} to exit immediately)."
        ),
        cooldown_ms: int = Field(
            default=80, ge=0, le=5000, description="Cooldown ms between repeated reflex fires (default 80)."
        ),
        screenshot: ActionScreenshotParam = False,
        format: FormatParam = rt.default_format,
        quality: QualityParam = 82,
        diff_only: bool = Field(
            default=False,
            description="When screenshot=true, crop to only the changed region since the previous browser screenshot.",
        ),
        max_dim: int = Field(
            default=0, ge=0, le=2560, description="Optional max dimension px for post-action screenshot (0=native viewport)."
        ),
        session_id: str = Field(
            default="default",
            description="Target CDP browser session ID (default 'default').",
        ),
        agent_id: Optional[str] = Field(
            default=None,
            description="Optional agent identifier for task audit logging (defaults to session_id).",
        ),
    ) -> list[ImageContent | TextContent]:
        """High-speed zero-interference CDP browser control across one or many parallel sessions with visible desktop multi-cursor projection."""
        return await anyio.to_thread.run_sync(
            rt._browser_act_sync,
            action,
            x,
            y,
            selector,
            text,
            key,
            url,
            dx,
            dy,
            clear,
            press_enter,
            expression,
            screenshot,
            format,
            quality,
            actions,
            pace_ms,
            timeout_ms,
            url_contains,
            ms,
            reflex_action,
            max_fires,
            cooldown_ms,
            fields,
            submit_selector,
            optional,
            diff_only,
            max_dim,
            session_id,
            agent_id,
        )

    # ---- Multi-Agent Coordination: Cross-Process Resource Locks & Task Audit Ledger ----

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False),
    )
    async def resource_lock(
        action: ResourceLockAction = Field(
            ...,
            description="Lease operation: 'acquire', 'renew', 'release', or 'list'.",
        ),
        resource: Optional[str] = Field(
            default=None,
            description="Resource key e.g. 'foreground', 'hwnd:12345', 'cdp:default', or 'file:C:/path/to/file.py'. Required except for 'list'.",
        ),
        agent_id: str = Field(
            default="default",
            description="Owner agent identifier holding or requesting the lease (default 'default').",
        ),
        ttl_s: float = Field(
            default=60.0,
            ge=1.0,
            le=3600.0,
            description="Lease time-to-live in seconds before automatic expiry (default 60).",
        ),
        wait_ms: int = Field(
            default=0,
            ge=0,
            le=30000,
            description="Optional max ms to wait if another agent holds the lease (default 0 = immediate conflict response).",
        ),
        force: bool = Field(
            default=False,
            description="When action='release', allow forcefully releasing another owner's stale lease (default false).",
        ),
        metadata: Optional[dict[str, Any]] = Field(
            default=None,
            description="Optional JSON context attached to the lease (e.g. {'task': 'edit README'}).",
        ),
    ) -> list[TextContent]:
        """Cross-process SQLite WAL resource lease manager so parallel AI agents never collide on the same file, window, foreground cursor, or browser session."""
        return await anyio.to_thread.run_sync(
            rt._resource_lock_sync, action, resource, agent_id, ttl_s, wait_ms, force, metadata
        )

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False),
    )
    async def task_record(
        action: TaskRecordAction = Field(
            ...,
            description="Audit ledger operation: 'start', 'log', 'finish', 'get', 'list', or 'export_html'.",
        ),
        task_id: Optional[str] = Field(
            default=None,
            description="Task ID (auto-generated on 'start'; defaults to active task for agent_id on 'log'/'finish'/'get'/'export_html').",
        ),
        agent_id: str = Field(
            default="default",
            description="Agent identifier owning this task (default 'default'; pass 'all' on action='list' to view all agents).",
        ),
        goal: Optional[str] = Field(
            default=None,
            description="Task goal description (required for action='start').",
        ),
        tool_name: Optional[str] = Field(
            default=None,
            description="Tool/step name when action='log' (default 'note').",
        ),
        summary: Optional[str] = Field(
            default=None,
            description="Step summary (for 'log') or final outcome summary (for 'finish').",
        ),
        ok: bool = Field(
            default=True,
            description="Whether the logged step succeeded (for action='log', default true).",
        ),
        elapsed_ms: float = Field(
            default=0.0,
            ge=0.0,
            description="Step duration in ms (for action='log', default 0).",
        ),
        target: Optional[str] = Field(
            default=None,
            description="Optional target identifier (e.g. file path, URL, hwnd) for action='log'.",
        ),
        files_touched: Optional[list[str]] = Field(
            default=None,
            description="List of files created/modified during the step or task.",
        ),
        verification: Optional[str | list[str]] = Field(
            default=None,
            description="Verification proof statement(s) describing how completion was checked (e.g. 'pytest 38/38 passed').",
        ),
        cost_usd: Optional[float] = Field(
            default=None,
            ge=0.0,
            description="Optional estimated model cost in USD (for action='finish').",
        ),
        tokens: Optional[dict[str, Any] | int] = Field(
            default=None,
            description="Optional token usage summary dict or total count (for action='finish').",
        ),
        status: Literal["completed", "failed", "cancelled", "partial"] = Field(
            default="completed",
            description="Final task status for action='finish' (default 'completed').",
        ),
        export_html: bool = Field(
            default=True,
            description="Also generate a standalone dark Liquid-Glass HTML proof report on action='finish' (default true).",
        ),
        limit: int = Field(
            default=20,
            ge=1,
            le=200,
            description="Max recent tasks to return on action='list' (default 20).",
        ),
    ) -> list[TextContent]:
        """Persistent per-task audit & proof ledger (JSON + standalone HTML report) tracking goal, steps taken, files touched, cost/tokens, and verification."""
        return await anyio.to_thread.run_sync(
            rt._task_record_sync,
            action,
            task_id,
            agent_id,
            goal,
            tool_name,
            summary,
            ok,
            elapsed_ms,
            target,
            files_touched,
            verification,
            cost_usd,
            tokens,
            status,
            export_html,
            limit,
        )

    # ---- Zero-Cursor-Steal Backend 3: Isolated Windows Sandbox / VM / Remote Target ----

    @mcp.tool(
        structured_output=False,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True),
    )
    async def remote_target(
        action: RemoteTargetAction = Field(
            ...,
            description=(
                "Operation: status|setup_msrdpex|launch_child_session|hide_child_window|show_child_window|"
                "install_child_autostart|uninstall_child_autostart|generate_sandbox|launch_sandbox|connect|disconnect|call. "
                "launch_child_session and install_child_autostart add a Windows Startup entry and require user approval "
                "in supervised mode."
            ),
        ),
        remote_url: Optional[str] = Field(
            default=None,
            description="Target PrismDesk HTTP URL for 'connect' e.g. 'http://127.0.0.1:8766/mcp'.",
        ),
        auth_token: Optional[str] = Field(
            default=None,
            description="Optional Bearer token for authenticated remote PrismDesk HTTP targets (auto-loaded for local Child Session).",
        ),
        tool_name: Optional[str] = Field(
            default=None,
            description="Remote PrismDesk tool to run for 'call' e.g. 'screenshot', 'act', 'inspect_ui', 'launch_app'.",
        ),
        arguments: Optional[dict[str, Any]] = Field(
            default=None,
            description="JSON argument dict passed to the remote tool when action='call'.",
        ),
        port: int = Field(
            default=DEFAULT_CHILD_PORT,
            ge=1024,
            le=65535,
            description=f"Child Session / Sandbox HTTP port (default {DEFAULT_CHILD_PORT}).",
        ),
        memory_mb: int = Field(
            default=4096, ge=2048, le=16384, description="Windows Sandbox RAM limit in MB (default 4096)."
        ),
    ) -> list[ImageContent | TextContent]:
        """Manage or proxy desktop calls to a native Windows Child Session, Windows Sandbox, or VM (100% separate cursor)."""
        return await anyio.to_thread.run_sync(
            rt._remote_target_sync, action, remote_url, tool_name, arguments, port, memory_mb, auth_token
        )

    install_activity_logging(mcp, rt.activity)
    return mcp, rt
