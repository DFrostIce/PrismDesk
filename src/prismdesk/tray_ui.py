"""PrismDesk Luminous Aurora system tray icon (embedded in glass_ui OR standalone child process).

When the Liquid Glass UI subprocess (``glass_ui.py``) is active, :class:`PrismTrayWidget` runs
inside its existing ``QApplication`` so the tray adds zero extra process/RAM overhead. Under
``--no-bar`` (or Tkinter fallback), ``python -m prismdesk.tray_ui`` hosts the exact same widget:
- stdin:  one JSON status object per line from the PrismDesk process.
- stdout: one command per line (pause | guide | toggle_bar).
Opening logs and folders is handled locally. EOF on stdin (PrismDesk exited) quits.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from typing import Any, Callable

# Luminous Aurora Refraction palette (matches PrismDesk Liquid Glass bar & overlays)
MODE_COLORS = {
    "supervised": "#67e8f9",  # Ice Cyan
    "hands_free": "#fcd34d",  # Crystal Gold
    "guide": "#c084fc",       # Prism Violet
}
PAUSED_COLOR = "#f472b6"      # Solar Rose
MODE_LABELS = {"supervised": "Supervised", "hands_free": "Hands-Free", "guide": "Guide (read-only)"}
_TOOLTIP_MAX = 127  # Windows notification-area tooltip limit

TRAY_MENU_QSS = """
QMenu {
    background-color: #0b0f1a;
    color: #e2e8f0;
    border: 1px solid rgba(103, 232, 249, 0.34);
    border-radius: 10px;
    padding: 6px 4px;
    font-family: "Segoe UI", sans-serif;
    font-size: 9pt;
}
QMenu::item {
    padding: 6px 18px 6px 14px;
    margin: 1px 4px;
    border-radius: 6px;
    background-color: transparent;
}
QMenu::item:selected {
    background-color: rgba(103, 232, 249, 0.16);
    color: #f8fafc;
}
QMenu::item:disabled {
    color: #94a3b8;
    background-color: transparent;
}
QMenu::separator {
    height: 1px;
    background: rgba(103, 232, 249, 0.18);
    margin: 5px 10px;
}
QMenu::right-arrow {
    width: 8px;
    height: 8px;
    margin-right: 6px;
}
"""


def _ago(ts: float | None, now: float | None = None) -> str:
    if not ts:
        return "never"
    secs = max(0, int((now or time.time()) - float(ts)))
    if secs < 60:
        return f"{secs}s ago"
    if secs < 3600:
        return f"{secs // 60}m ago"
    return f"{secs // 3600}h ago"


def state_word(status: dict[str, Any], now: float | None = None) -> str:
    if status.get("paused"):
        return f"Paused ({status.get('pause_reason') or 'stopped'})"
    if status.get("active_batch"):
        return "Working"
    last = (status.get("activity") or {}).get("last_at")
    if last and (now or time.time()) - float(last) < 3:
        return "Working"
    return "Idle"


def build_tooltip(status: dict[str, Any], now: float | None = None) -> str:
    """Hover text: mode, state, transport, last activity (fits the 127-char Windows limit)."""
    if status.get("error"):
        return f"PrismDesk: {status['error']}"[:_TOOLTIP_MAX]
    mode = MODE_LABELS.get(str(status.get("mode")), str(status.get("mode") or "?"))
    inst_count = int(status.get("instance_count") or 1)
    if inst_count > 1:
        lines = [f"PrismDesk {status.get('version', '')} · {inst_count} clients · {state_word(status, now)}".strip()]
        insts = status.get("instances") or []
        names = list(dict.fromkeys(str(i.get("client") or f"PID {i.get('pid')}") for i in insts))
        if names:
            lines.append(", ".join(names))
    else:
        lines = [f"PrismDesk {status.get('version', '')} · {mode} · {state_word(status, now)}".strip()]
        transport = status.get("transport") or "stdio"
        if status.get("http_url"):
            transport = f"HTTP {status['http_url']}"
        if status.get("remote_url"):
            transport += " · remote connected"
        lines.append(transport)
    act = status.get("activity") or {}
    recent = act.get("recent") or []
    if recent:
        lines.append(f"Last: {recent[0]['label']} {_ago(recent[0].get('at'), now)}")
    text = "\n".join(lines)
    return text if len(text) <= _TOOLTIP_MAX else text[: _TOOLTIP_MAX - 1] + "…"


def build_menu_model(status: dict[str, Any], now: float | None = None) -> list[dict[str, Any]]:
    """Platform-neutral description of the tray menu (unit-testable without Qt).

    Items: {"kind": "info"|"action"|"separator"|"submenu", "text", "id", "enabled", "items"}.
    """
    mode = str(status.get("mode") or "supervised")
    paused = bool(status.get("paused"))
    inst_count = int(status.get("instance_count") or 1)
    instances = status.get("instances") or []
    if inst_count > 1 and instances:
        model: list[dict[str, Any]] = [
            {"kind": "info", "text": f"PrismDesk {status.get('version', '')} · {inst_count} active clients"},
            {"kind": "info", "text": f"State: {state_word(status, now)}"},
        ]
        client_items = []
        for inst in instances:
            cname = str(inst.get("client") or "MCP Client")
            ipid = inst.get("pid", "?")
            imode = MODE_LABELS.get(str(inst.get("mode")), str(inst.get("mode") or "Supervised"))
            istate = state_word(inst, now)
            calls = int((inst.get("activity") or {}).get("total", 0))
            client_items.append(
                {"kind": "info", "text": f"{cname} (PID {ipid}) · {imode} · {istate} · {calls} calls"}
            )
        model.append({"kind": "submenu", "text": f"Connected clients ({inst_count})", "items": client_items})
    else:
        model = [
            {"kind": "info", "text": f"PrismDesk {status.get('version', '')} (PID {status.get('pid', '?')})"},
            {"kind": "info", "text": f"Mode: {MODE_LABELS.get(mode, mode)} · {state_word(status, now)}"},
        ]
        if status.get("http_url"):
            model.append({"kind": "info", "text": f"Transport: HTTP {status['http_url']}"})
        else:
            model.append({"kind": "info", "text": f"Transport: {status.get('transport') or 'stdio'}"})
    if status.get("remote_url"):
        model.append({"kind": "info", "text": f"Remote target: {status['remote_url']}"})
    if status.get("autostart_installed"):
        model.append({"kind": "info", "text": "Child Session autostart: installed"})
    act = status.get("activity") or {}
    model.append({"kind": "info", "text": f"Tool calls: {act.get('total', 0)} · last {_ago(act.get('last_at'), now)}"})

    recent_items = [
        {"kind": "info", "text": f"{'✓' if r.get('ok') else '✗'} {r['label']} · {r.get('ms', 0)} ms · {_ago(r.get('at'), now)}"}
        for r in (act.get("recent") or [])
    ] or [{"kind": "info", "text": "No activity yet"}]
    model.append({"kind": "submenu", "text": "Recent activity", "items": recent_items})

    model.append({"kind": "separator"})
    model.append({"kind": "action", "id": "open_log", "text": "Open live activity log", "enabled": bool(status.get("log_path"))})
    if status.get("child_log_exists"):
        model.append({"kind": "action", "id": "open_child_log", "text": "Open Child Session worker log", "enabled": True})
    model.append({"kind": "action", "id": "open_logs_folder", "text": "Open logs folder", "enabled": True})

    model.append({"kind": "separator"})
    if status.get("bar_enabled"):
        model.append({"kind": "action", "id": "toggle_bar", "text": "Show/hide Command Bar (Ctrl+Alt+Space)", "enabled": True})
    if inst_count > 1:
        all_paused = bool(status.get("all_paused", paused))
        all_guide = bool(status.get("all_guide", mode == "guide"))
        model.append({"kind": "action", "id": "pause", "text": f"Pause all AI control ({inst_count})", "enabled": not all_paused})
        model.append({"kind": "action", "id": "guide", "text": f"Switch all to Guide mode (read-only)", "enabled": not all_guide})
        if all_paused:
            model.append({"kind": "info", "text": "Resume with Ctrl+Alt+Shift+R or the Command Bar"})
    else:
        model.append({"kind": "action", "id": "pause", "text": "Pause AI control", "enabled": not paused})
        model.append({"kind": "action", "id": "guide", "text": "Switch to Guide mode (read-only)", "enabled": mode != "guide"})
        if paused:
            model.append({"kind": "info", "text": "Resume with Ctrl+Alt+Shift+R or the Command Bar"})
    return model


def icon_color(status: dict[str, Any]) -> str:
    if status.get("paused"):
        return PAUSED_COLOR
    return MODE_COLORS.get(str(status.get("mode")), MODE_COLORS["supervised"])


def _powershell() -> str:
    exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    return exe if os.path.isfile(exe) else "powershell.exe"


def open_log_terminal(path: str, title: str) -> None:
    """Open a console window that follows ``path`` live (like `tail -f`)."""
    env = dict(os.environ, PRISMDESK_LOG_PATH=path, PRISMDESK_LOG_TITLE=title)
    script = (
        "$Host.UI.RawUI.WindowTitle = $env:PRISMDESK_LOG_TITLE; "
        "Write-Host ('Following ' + $env:PRISMDESK_LOG_PATH + '  (close this window to stop)') -ForegroundColor Cyan; "
        "Get-Content -LiteralPath $env:PRISMDESK_LOG_PATH -Tail 200 -Wait"
    )
    subprocess.Popen(
        [_powershell(), "-NoExit", "-NoProfile", "-Command", script],
        env=env,
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )


def make_luminous_prism_icon(color: str, paused: bool):
    """Render a faceted Luminous Aurora crystal prism QIcon (requires active QApplication)."""
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap

    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)

    accent = QColor(color)
    deep = QColor("#0b1022")

    # Outer faceted prism silhouette
    prism = QPainterPath()
    prism.moveTo(32, 4)
    prism.lineTo(59, 55)
    prism.lineTo(5, 55)
    prism.closeSubpath()

    # Iridescent refraction gradient fill
    grad = QLinearGradient(QPointF(10, 8), QPointF(56, 56))
    grad.setColorAt(0.0, accent.lighter(120))
    grad.setColorAt(0.52, accent)
    grad.setColorAt(1.0, QColor("#6366f1") if not paused else QColor("#be185d"))
    p.setPen(QPen(deep, 3.0, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(grad)
    p.drawPath(prism)

    # Bright crystalline left facet
    left_facet = QPainterPath()
    left_facet.moveTo(32, 6)
    left_facet.lineTo(32, 54)
    left_facet.lineTo(7, 54)
    left_facet.closeSubpath()
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(255, 255, 255, 78))
    p.drawPath(left_facet)

    # Lower internal refraction facet
    inner_facet = QPainterPath()
    inner_facet.moveTo(32, 24)
    inner_facet.lineTo(51, 54)
    inner_facet.lineTo(13, 54)
    inner_facet.closeSubpath()
    p.setBrush(QColor(11, 15, 26, 62))
    p.drawPath(inner_facet)

    # Specular top-edge highlight
    p.setPen(QPen(QColor(255, 255, 255, 190), 1.6, Qt.SolidLine, Qt.RoundCap))
    p.drawLine(QPointF(32, 7), QPointF(11, 47))

    if paused:
        # High-contrast dark halo + crisp white pause bars
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(11, 15, 26, 210))
        p.drawRoundedRect(19, 27, 26, 24, 5, 5)
        p.setBrush(QColor("#ffffff"))
        p.drawRoundedRect(23, 30, 6, 18, 2, 2)
        p.drawRoundedRect(35, 30, 6, 18, 2, 2)

    p.end()
    return QIcon(pm)


class PrismTrayWidget:
    """Reusable Luminous Aurora QSystemTrayIcon controller (works embedded in glass_ui or standalone)."""

    def __init__(self, on_command: Callable[[str], None] | None = None) -> None:
        from PySide6.QtWidgets import QMenu, QSystemTrayIcon

        self._on_command = on_command
        self._available = bool(QSystemTrayIcon.isSystemTrayAvailable())
        self._tray = QSystemTrayIcon() if self._available else None
        self._menu = QMenu() if self._available else None
        self._status: dict[str, Any] = {}
        self._icon_key: tuple[str, bool] | None = None
        self._tooltip_text: str | None = None
        self._submenus: list[Any] = []

        if self._available and self._tray is not None and self._menu is not None:
            self._menu.setStyleSheet(TRAY_MENU_QSS)
            self._menu.aboutToShow.connect(self._rebuild_menu)
            self._menu.triggered.connect(self._on_menu_triggered)
            self._tray.activated.connect(self._on_activated)
            self._tray.setContextMenu(self._menu)
            self._tray.setIcon(make_luminous_prism_icon(MODE_COLORS["supervised"], False))
            self._tray.setToolTip("PrismDesk: starting…")
            self._tray.show()

    @property
    def available(self) -> bool:
        return self._available

    def _do_action(self, action_id: str) -> None:
        st = self._status
        if action_id == "open_log" and st.get("log_path"):
            open_log_terminal(st["log_path"], "PrismDesk activity log")
        elif action_id == "open_child_log" and st.get("child_log_path"):
            open_log_terminal(st["child_log_path"], "PrismDesk Child Session worker log")
        elif action_id == "open_logs_folder":
            folder = st.get("logs_dir") or st.get("data_dir")
            if folder:
                os.makedirs(folder, exist_ok=True)
                os.startfile(folder)  # type: ignore[attr-defined]
        elif action_id in ("pause", "guide", "toggle_bar"):
            if self._on_command:
                self._on_command(action_id)

    def _on_menu_triggered(self, action: Any) -> None:
        action_id = action.data() if action is not None else None
        if isinstance(action_id, str) and action_id:
            self._do_action(action_id)

    def _clear_menu(self) -> None:
        """Explicitly detach and schedule C++ deletion of child QMenus/QActions (prevents Qt leaks)."""
        if self._menu is None:
            return
        for sub in self._submenus:
            try:
                for act in list(sub.actions()):
                    sub.removeAction(act)
                    act.setParent(None)
                    act.deleteLater()
                sub.clear()
                sub.setParent(None)
                sub.deleteLater()
            except Exception:
                pass
        self._submenus.clear()
        for act in list(self._menu.actions()):
            try:
                self._menu.removeAction(act)
                act.setParent(None)
                act.deleteLater()
            except Exception:
                pass
        self._menu.clear()

    def _fill_menu(self, qmenu: Any, items: list[dict[str, Any]]) -> None:
        from PySide6.QtGui import QAction

        for item in items:
            kind = item["kind"]
            if kind == "separator":
                qmenu.addSeparator()
            elif kind == "submenu":
                sub = qmenu.addMenu(item["text"])
                sub.setStyleSheet(TRAY_MENU_QSS)
                self._submenus.append(sub)
                self._fill_menu(sub, item["items"])
            else:
                act = QAction(item["text"], qmenu)
                if kind == "info":
                    act.setEnabled(False)
                else:
                    act.setEnabled(bool(item.get("enabled", True)))
                    act.setData(item["id"])
                qmenu.addAction(act)

    def _rebuild_menu(self) -> None:
        """Build the context menu on demand (only when opened by the user, never on idle ticks)."""
        if not self._available or self._menu is None:
            return
        self._clear_menu()
        self._fill_menu(self._menu, build_menu_model(self._status))

    def refresh(self) -> None:
        if not self._available or self._tray is None or self._menu is None:
            return
        st = self._status
        key = (icon_color(st), bool(st.get("paused")))
        if key != self._icon_key:
            self._tray.setIcon(make_luminous_prism_icon(*key))
            self._icon_key = key
        tip = build_tooltip(st)
        if tip != self._tooltip_text:
            self._tray.setToolTip(tip)
            self._tooltip_text = tip

    def update_status(self, status: dict[str, Any]) -> None:
        if isinstance(status, dict):
            self._status = status
            self.refresh()

    def _on_activated(self, reason: Any) -> None:
        from PySide6.QtGui import QCursor
        from PySide6.QtWidgets import QSystemTrayIcon

        if reason == QSystemTrayIcon.Trigger and self._menu is not None:
            self.refresh()
            # Use exec() rather than bare popup() so clicking outside dismisses reliably on Windows.
            # aboutToShow rebuilds the menu right before it opens.
            self._menu.exec(QCursor.pos())
        elif reason == QSystemTrayIcon.DoubleClick:
            self._do_action("open_log")

    def hide(self) -> None:
        self._clear_menu()
        if self._tray is not None:
            try:
                self._tray.hide()
            except Exception:
                pass


def main() -> int:
    try:
        from PySide6.QtCore import QObject, Signal
        from PySide6.QtWidgets import QApplication
    except Exception as exc:  # pragma: no cover - depends on install
        print(f"tray unavailable: {exc}", file=sys.stderr)
        return 1

    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)

    def send(cmd: str) -> None:
        try:
            sys.stdout.write(cmd + "\n")
            sys.stdout.flush()
        except Exception:
            pass

    widget = PrismTrayWidget(on_command=send)
    if not widget.available:
        return 2

    class Bridge(QObject):
        status = Signal(str)
        closed = Signal()

    bridge = Bridge()

    def on_status(line: str) -> None:
        try:
            data = json.loads(line)
        except Exception:
            return
        widget.update_status(data)

    def stdin_reader() -> None:
        for raw in sys.stdin:
            line = raw.strip()
            if line:
                bridge.status.emit(line)
        bridge.closed.emit()

    bridge.status.connect(on_status)
    bridge.closed.connect(app.quit)
    threading.Thread(target=stdin_reader, name="tray-stdin", daemon=True).start()
    rc = app.exec()
    widget.hide()
    return int(rc)


if __name__ == "__main__":
    raise SystemExit(main())
