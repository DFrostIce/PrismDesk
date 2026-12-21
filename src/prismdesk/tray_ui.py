"""PrismDesk system tray icon (child process; see prismdesk.tray.TrayController).

stdin:  one JSON status object per line from the PrismDesk process.
stdout: one command per line (pause | guide | toggle_bar).
Opening logs and folders is handled here, locally. EOF on stdin (PrismDesk exited) quits.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from typing import Any

MODE_COLORS = {
    "supervised": "#38bdf8",  # sky
    "hands_free": "#f59e0b",  # amber
    "guide": "#a78bfa",  # violet
}
PAUSED_COLOR = "#ef4444"
MODE_LABELS = {"supervised": "Supervised", "hands_free": "Hands-Free", "guide": "Guide (read-only)"}
_TOOLTIP_MAX = 127  # Windows notification-area tooltip limit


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
    model: list[dict[str, Any]] = [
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


def main() -> int:
    try:
        from PySide6.QtCore import QObject, Qt, Signal
        from PySide6.QtGui import QAction, QColor, QCursor, QIcon, QPainter, QPainterPath, QPen, QPixmap
        from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon
    except Exception as exc:  # pragma: no cover - depends on install
        print(f"tray unavailable: {exc}", file=sys.stderr)
        return 1

    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    if not QSystemTrayIcon.isSystemTrayAvailable():
        return 2

    def make_icon(color: str, paused: bool) -> QIcon:
        pm = QPixmap(64, 64)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        prism = QPainterPath()
        prism.moveTo(32, 5)
        prism.lineTo(59, 55)
        prism.lineTo(5, 55)
        prism.closeSubpath()
        p.setPen(QPen(QColor("#0f172a"), 3))
        p.setBrush(QColor(color))
        p.drawPath(prism)
        facet = QPainterPath()
        facet.moveTo(32, 5)
        facet.lineTo(32, 55)
        facet.lineTo(5, 55)
        facet.closeSubpath()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(255, 255, 255, 70))
        p.drawPath(facet)
        if paused:
            p.setBrush(QColor("#ffffff"))
            p.drawRect(22, 30, 7, 18)
            p.drawRect(35, 30, 7, 18)
        p.end()
        return QIcon(pm)

    class Bridge(QObject):
        status = Signal(str)
        closed = Signal()

    bridge = Bridge()
    tray = QSystemTrayIcon()
    menu = QMenu()
    state: dict[str, Any] = {"status": {}, "icon_key": None}

    def send(cmd: str) -> None:
        try:
            sys.stdout.write(cmd + "\n")
            sys.stdout.flush()
        except Exception:
            pass

    def do_action(action_id: str) -> None:
        st = state["status"]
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
            send(action_id)

    def fill(qmenu: QMenu, items: list[dict[str, Any]]) -> None:
        for item in items:
            kind = item["kind"]
            if kind == "separator":
                qmenu.addSeparator()
            elif kind == "submenu":
                fill(qmenu.addMenu(item["text"]), item["items"])
            else:
                act = QAction(item["text"], qmenu)
                if kind == "info":
                    act.setEnabled(False)
                else:
                    act.setEnabled(bool(item.get("enabled", True)))
                    act.triggered.connect(lambda _=False, i=item["id"]: do_action(i))
                qmenu.addAction(act)

    def refresh() -> None:
        st = state["status"]
        key = (icon_color(st), bool(st.get("paused")))
        if key != state["icon_key"]:
            tray.setIcon(make_icon(*key))
            state["icon_key"] = key
        tray.setToolTip(build_tooltip(st))
        if not menu.isVisible():
            menu.clear()
            fill(menu, build_menu_model(st))

    def on_status(line: str) -> None:
        try:
            state["status"] = json.loads(line)
        except Exception:
            return
        refresh()

    def on_activated(reason) -> None:
        if reason == QSystemTrayIcon.Trigger:  # left click: same menu as right click
            refresh()
            menu.popup(QCursor.pos())
        elif reason == QSystemTrayIcon.DoubleClick:
            do_action("open_log")

    def stdin_reader() -> None:
        for raw in sys.stdin:
            line = raw.strip()
            if line:
                bridge.status.emit(line)
        bridge.closed.emit()

    bridge.status.connect(on_status)
    bridge.closed.connect(app.quit)
    tray.activated.connect(on_activated)
    tray.setContextMenu(menu)
    tray.setIcon(make_icon(MODE_COLORS["supervised"], False))
    tray.setToolTip("PrismDesk: starting…")
    tray.show()
    threading.Thread(target=stdin_reader, name="tray-stdin", daemon=True).start()
    rc = app.exec()
    tray.hide()
    return int(rc)


if __name__ == "__main__":
    raise SystemExit(main())
