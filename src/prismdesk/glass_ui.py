"""Liquid Frosted Glass Qt6 UI for PrismDesk.

Provides a translucent, anti-aliased PySide6 (Qt 6) desktop companion UI:
- Bottom-center Floating Command Pill (draggable anywhere across monitors with saved position;
  frosted dark acrylic, luminous specular rim, pulsing mode dot, segmented 1x/2x/3x speed switch,
  animated audio waveform Mic, prompt input, PiP toggle, Stop/Resume pill)
- Bottom-right Live PiP Preview Card (18px rounded frosted card, 60 Hz zero-backpressure video canvas,
  glowing cyan radial cursor & expanding click ripple, vector Pin/Expand/Close icons, bottom ticker)
- Amber-rimmed Frosted Confirmation Popover (soft edge glow, countdown bar, 500ms Enter grace guard,
  glowing emerald Allow + frosted glass Cancel pills)
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from typing import Any

from .coords import list_monitors
from .input_engine import CursorSpeedPreset
from .job_object import assign_child_to_job, direct_python_command
from .safety import ControlMode, SafetySnapshot

WDA_EXCLUDEFROMCAPTURE = 0x00000011


def get_ui_state_path() -> str:
    """Return path to persisted PrismDesk UI state JSON (positions, etc.)."""
    override = os.environ.get("PRISMDESK_UI_STATE_PATH", "").strip()
    if override:
        return override
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "PrismDesk", "ui_state.json")


def load_ui_state() -> dict[str, Any]:
    """Load persisted UI layout state (safe empty dict if absent or unreadable)."""
    path = get_ui_state_path()
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def save_ui_state(updates: dict[str, Any]) -> None:
    """Merge updates into persisted UI layout state (None values delete keys)."""
    path = get_ui_state_path()
    tmp = f"{path}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        state = load_ui_state()
        for k, v in updates.items():
            if v is None:
                state.pop(k, None)
            else:
                state[k] = v
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def clamp_window_pos(
    x: int,
    y: int,
    w: int,
    h: int,
    screen_bounds: list[tuple[int, int, int, int]],
    min_visible: int = 80,
) -> tuple[int, int]:
    """Keep a restored window reachable inside at least one connected screen."""
    if not screen_bounds:
        return (int(x), int(y))
    x_i, y_i = int(x), int(y)
    for sl, st, sr, sb in screen_bounds:
        ox = min(x_i + w, sr) - max(x_i, sl)
        oy = min(y_i + h, sb) - max(y_i, st)
        if ox >= min(min_visible, w) and oy >= min(min_visible, h):
            return (x_i, y_i)
    pl, pt, pr, pb = screen_bounds[0]
    cx = max(pl, min(pr - w, x_i))
    cy = max(pt, min(pb - h, y_i))
    return (cx, cy)


def _set_capture_excluded(hwnd: int, exclude: bool = True) -> None:
    if sys.platform != "win32" or not hwnd:
        return
    try:
        user32 = ctypes.WinDLL("user32")
        user32.SetWindowDisplayAffinity.argtypes = [wt.HWND, wt.DWORD]
        user32.SetWindowDisplayAffinity.restype = wt.BOOL
        user32.SetWindowDisplayAffinity(
            wt.HWND(int(hwnd)), WDA_EXCLUDEFROMCAPTURE if exclude else 0
        )
    except Exception:
        pass


def _enable_win11_rounded_shadow(hwnd: int) -> None:
    """Apply subtle Windows 11 DWM attributes when available (safe no-op on older Windows)."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        dwmapi = ctypes.WinDLL("dwmapi")
        dwmapi.DwmSetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        val = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(
            wt.HWND(int(hwnd)), 20, ctypes.byref(val), ctypes.sizeof(val)
        )
    except Exception:
        pass


def run_glass_qt_session(controller: Any) -> None:
    """Run the PySide6 Liquid Glass UI event loop inside the controller's UI process."""
    from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
    from PySide6.QtGui import (
        QBrush,
        QColor,
        QFont,
        QFontMetrics,
        QGuiApplication,
        QIcon,
        QImage,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
        QPixmap,
        QRadialGradient,
    )
    from PySide6.QtWidgets import (
        QApplication,
        QFrame,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QPushButton,
        QScrollArea,
        QSizePolicy,
        QVBoxLayout,
        QWidget,
    )

    from .control_bar import ContinuousVoiceDictation
    from .overlay import parse_color, pick_agent_color

    app = QApplication.instance()
    if app is None:
        app = QApplication(["prismdesk-ui"])
    app.setQuitOnLastWindowClosed(False)

    # ---- Shared Custom Painted Widgets ----

    def _soft_wrap_long_tokens(text: str, chunk: int = 34) -> str:
        """Insert zero-width breaks inside long unbroken tokens (URLs/paths) so QLabel wordWrap never overflows."""
        parts: list[str] = []
        for token in str(text or "").split(" "):
            if len(token) > chunk:
                parts.append("\u200b".join(token[i : i + chunk] for i in range(0, len(token), chunk)))
            else:
                parts.append(token)
        return " ".join(parts)

    class ElidedLabel(QLabel):
        """Single-line QLabel that pixel-elides overflowing text cleanly instead of clipping or stretching."""

        def __init__(self, text: str = "", extra_h_pad: int = 0, parent=None):
            super().__init__(parent)
            self._full_text = str(text or "")
            self._extra_h_pad = max(0, int(extra_h_pad))
            self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            self._refresh_elided()

        def setText(self, text: str) -> None:  # type: ignore[override]
            self._full_text = str(text or "")
            self._refresh_elided()

        def resizeEvent(self, ev):
            super().resizeEvent(ev)
            self._refresh_elided()

        def showEvent(self, ev):
            super().showEvent(ev)
            self._refresh_elided()

        def _refresh_elided(self) -> None:
            cr = self.contentsRect()
            avail = cr.width() - self._extra_h_pad - 4
            if avail <= 24:
                super().setText(self._full_text)
                return
            fm = QFontMetrics(self.font())
            elided = fm.elidedText(self._full_text, Qt.ElideRight, avail)
            super().setText(elided)
            self.setToolTip(self._full_text if elided != self._full_text else "")

    class GlassDragGrip(QWidget):
        """Subtle 6-dot vertical drag grip signaling that the bar can be placed anywhere."""

        def __init__(self, parent=None):
            super().__init__(parent)
            self.setFixedSize(12, 30)
            self.setCursor(Qt.OpenHandCursor)
            self.setToolTip("Drag to move bar anywhere · Double-click to reset to bottom")
            self._hovered = False

        def enterEvent(self, _ev):
            self._hovered = True
            self.update()

        def leaveEvent(self, _ev):
            self._hovered = False
            self.update()

        def paintEvent(self, _ev):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            col = QColor(186, 230, 253, 195) if self._hovered else QColor(148, 163, 184, 115)
            p.setBrush(QBrush(col))
            p.setPen(Qt.NoPen)
            for row_i in range(3):
                for col_i in range(2):
                    cx = 3.5 + col_i * 5.0
                    cy = 9.0 + row_i * 6.0
                    p.drawEllipse(QPointF(cx, cy), 1.35, 1.35)

    def _paint_prismdesk_logo(p: QPainter, rect: QRectF) -> None:
        """Paint the minimalist PrismDesk emblem (faceted crystal prism + mouse cursor inside)."""
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        s = min(rect.width(), rect.height())
        ox = rect.left() + (rect.width() - s) / 2.0
        oy = rect.top() + (rect.height() - s) / 2.0
        tile = QRectF(ox, oy, s, s)
        r = s * 0.232

        bg = QLinearGradient(tile.topLeft(), QPointF(tile.left() + s * 0.3, tile.bottom()))
        bg.setColorAt(0.0, QColor(44, 53, 70, 250))
        bg.setColorAt(0.5, QColor(28, 35, 48, 252))
        bg.setColorAt(1.0, QColor(17, 22, 34, 255))
        p.setBrush(QBrush(bg))
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(tile, r, r)

        rim = QLinearGradient(tile.topLeft(), tile.bottomRight())
        rim.setColorAt(0.0, QColor(226, 232, 240, 160))
        rim.setColorAt(1.0, QColor(148, 163, 184, 80))
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QBrush(rim), max(1.0, s * 0.022)))
        p.drawRoundedRect(tile.adjusted(1.0, 1.0, -1.0, -1.0), r, r)

        def pt(nx: float, ny: float) -> QPointF:
            return QPointF(ox + nx * s, oy + ny * s)

        # Faceted crystal prism triangle
        prism = QPainterPath()
        prism.moveTo(pt(0.50, 0.20))
        prism.lineTo(pt(0.81, 0.74))
        prism.lineTo(pt(0.19, 0.74))
        prism.closeSubpath()

        edge_grad = QLinearGradient(pt(0.15, 0.20), pt(0.85, 0.78))
        edge_grad.setColorAt(0.0, QColor(224, 242, 254, 255))
        edge_grad.setColorAt(0.4, QColor(56, 189, 248, 255))
        edge_grad.setColorAt(0.7, QColor(45, 212, 191, 255))
        edge_grad.setColorAt(1.0, QColor(165, 180, 252, 255))

        p.setBrush(QBrush(QColor(56, 189, 248, 24)))
        p.setPen(QPen(QBrush(edge_grad), max(1.8, s * 0.042), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(prism)

        # Minimalist mouse pointer cursor nested inside the prism
        cursor = QPainterPath()
        cursor.moveTo(pt(0.455, 0.43))
        cursor.lineTo(pt(0.455, 0.625))
        cursor.lineTo(pt(0.51, 0.575))
        cursor.lineTo(pt(0.545, 0.65))
        cursor.lineTo(pt(0.585, 0.63))
        cursor.lineTo(pt(0.55, 0.555))
        cursor.lineTo(pt(0.62, 0.55))
        cursor.closeSubpath()

        p.setBrush(QBrush(QColor(241, 245, 249, 245)))
        p.setPen(QPen(QColor(255, 255, 255, 255), max(1.0, s * 0.012), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPath(cursor)
        p.restore()

    def _make_logo_icon(size: int = 128) -> QIcon:
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        _paint_prismdesk_logo(p, QRectF(size * 0.04, size * 0.04, size * 0.92, size * 0.92))
        p.end()
        return QIcon(pm)

    app.setWindowIcon(_make_logo_icon(128))

    class WaveformMicButton(QWidget):
        """Glowing cyan audio waveform mic button that animates smoothly while listening."""

        clicked = Signal()

        def __init__(self, parent=None):
            super().__init__(parent)
            self.setFixedSize(38, 34)
            self.setCursor(Qt.PointingHandCursor)
            self.setToolTip("Click to start continuous voice steering (stays on until clicked again)")
            self._listening = False
            self._hovered = False
            self._phase = 0.0

        def set_listening(self, active: bool) -> None:
            self._listening = active
            self.setToolTip(
                "Mic ON — speak anytime to steer (click to stop)"
                if active
                else "Click to start continuous voice steering (stays on until clicked again)"
            )
            self.update()

        def tick(self) -> None:
            self._phase += 0.28 if self._listening else 0.07
            if self._listening or self._hovered:
                self.update()

        def enterEvent(self, _ev):
            self._hovered = True
            self.update()

        def leaveEvent(self, _ev):
            self._hovered = False
            self.update()

        def mousePressEvent(self, ev):
            if ev.button() == Qt.LeftButton:
                self.clicked.emit()

        def paintEvent(self, _ev):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            rect = QRectF(1, 1, self.width() - 2, self.height() - 2)
            if self._listening:
                bg = QColor(34, 48, 86, 130)
                rim_grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
                rim_grad.setColorAt(0.0, QColor(103, 232, 249, 235))
                rim_grad.setColorAt(0.5, QColor(244, 114, 182, 235))
                rim_grad.setColorAt(1.0, QColor(192, 132, 252, 235))
                pen = QPen(QBrush(rim_grad), 1.35)
            elif self._hovered:
                bg = QColor(255, 255, 255, 22)
                rim_grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
                rim_grad.setColorAt(0.0, QColor(103, 232, 249, 165))
                rim_grad.setColorAt(1.0, QColor(192, 132, 252, 165))
                pen = QPen(QBrush(rim_grad), 1.05)
            else:
                bg = QColor(16, 20, 40, 120)
                pen = QPen(QColor(167, 139, 250, 62), 1.0)
            p.setBrush(QBrush(bg))
            p.setPen(pen)
            p.drawRoundedRect(rect, 11, 11)

            # 7 spectral aurora equalizer bars (ice-cyan -> crystal-white -> prism-violet)
            cx = self.width() / 2.0
            cy = self.height() / 2.0
            base_h = [4.5, 9.0, 14.5, 18.0, 13.5, 8.5, 4.5]
            bar_w = 2.2
            gap = 4.1
            start_x = cx - 3 * gap
            palette = [
                QColor(103, 232, 249),
                QColor(125, 211, 252),
                QColor(186, 230, 253),
                QColor(240, 249, 255),
                QColor(216, 180, 254),
                QColor(192, 132, 252),
                QColor(167, 139, 250),
            ]
            for i, bh in enumerate(base_h):
                if self._listening:
                    amp = 0.35 + 0.65 * abs(math.sin(self._phase + i * 0.72))
                    h = max(4.0, 19.0 * amp)
                    col = QColor(palette[i].red(), palette[i].green(), palette[i].blue(), 255)
                else:
                    wobble = 1.0 + (0.14 * math.sin(self._phase + i * 0.85) if self._hovered else 0.0)
                    h = bh * wobble
                    col = QColor(palette[i].red(), palette[i].green(), palette[i].blue(), 235)
                x = start_x + i * gap - bar_w / 2.0
                y = cy - h / 2.0
                if self._listening or self._hovered:
                    p.setBrush(QBrush(QColor(col.red(), col.green(), col.blue(), 68 if self._listening else 38)))
                    p.setPen(Qt.NoPen)
                    p.drawRoundedRect(QRectF(x - 1.4, y - 1.4, bar_w + 2.8, h + 2.8), 3, 3)
                p.setBrush(QBrush(col))
                p.setPen(Qt.NoPen)
                p.drawRoundedRect(QRectF(x, y, bar_w, h), 1.2, 1.2)

            if self._listening:
                dot_a = int(175 + 80 * (0.5 + 0.5 * math.sin(self._phase * 1.3)))
                p.setBrush(QBrush(QColor(244, 63, 94, dot_a)))
                p.setPen(Qt.NoPen)
                p.drawEllipse(QPointF(self.width() - 6.0, 6.0), 2.5, 2.5)

    class VectorIconButton(QWidget):
        """Crisp anti-aliased vector icon button (pip, pin, expand, close)."""

        clicked = Signal()

        def __init__(self, kind: str, tooltip: str = "", size: int = 28, parent=None):
            super().__init__(parent)
            self._kind = kind
            self._active = False
            self._hovered = False
            self.setFixedSize(size, size)
            self.setCursor(Qt.PointingHandCursor)
            if tooltip:
                self.setToolTip(tooltip)

        def set_active(self, active: bool) -> None:
            if self._active != active:
                self._active = active
                self.update()

        def enterEvent(self, _ev):
            self._hovered = True
            self.update()

        def leaveEvent(self, _ev):
            self._hovered = False
            self.update()

        def mousePressEvent(self, ev):
            if ev.button() == Qt.LeftButton:
                self.clicked.emit()

        def paintEvent(self, _ev):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            r = QRectF(1, 1, self.width() - 2, self.height() - 2)
            if self._active:
                p.setBrush(QBrush(QColor(56, 189, 248, 56)))
                p.setPen(QPen(QColor(56, 189, 248, 170), 1.0))
                p.drawRoundedRect(r, 8, 8)
            elif self._hovered:
                p.setBrush(QBrush(QColor(255, 255, 255, 26)))
                p.setPen(QPen(QColor(255, 255, 255, 48), 1.0))
                p.drawRoundedRect(r, 8, 8)

            fg = QColor(125, 211, 252, 255) if self._active else QColor(226, 232, 240, 225 if self._hovered else 175)
            p.setPen(QPen(fg, 1.65, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            p.setBrush(Qt.NoBrush)
            w, h = self.width(), self.height()
            cx, cy = w / 2.0, h / 2.0

            if self._kind == "close":
                d = 4.2
                p.drawLine(QPointF(cx - d, cy - d), QPointF(cx + d, cy + d))
                p.drawLine(QPointF(cx + d, cy - d), QPointF(cx - d, cy + d))
            elif self._kind == "pip":
                p.drawRoundedRect(QRectF(cx - 7.5, cy - 5.5, 15.0, 11.0), 2.2, 2.2)
                p.setBrush(QBrush(fg))
                p.setPen(Qt.NoPen)
                p.drawRoundedRect(QRectF(cx + 0.5, cy - 0.3, 5.5, 4.2), 1.2, 1.2)
            elif self._kind == "pin":
                # Diagonal thumbtack glyph
                p.drawLine(QPointF(cx - 3.0, cy - 4.5), QPointF(cx + 4.5, cy + 3.0))
                p.drawLine(QPointF(cx + 0.8, cy - 5.2), QPointF(cx + 5.2, cy - 0.8))
                p.drawLine(QPointF(cx - 1.5, cy + 1.5), QPointF(cx - 5.2, cy + 5.2))
                p.drawLine(QPointF(cx - 2.2, cy - 3.2), QPointF(cx + 1.8, cy - 4.5))
                p.drawLine(QPointF(cx + 3.2, cy + 2.2), QPointF(cx + 4.5, cy - 1.8))
            elif self._kind == "expand":
                d = 4.8
                p.drawLine(QPointF(cx - d, cy + d), QPointF(cx + d, cy - d))
                p.drawLine(QPointF(cx + 0.8, cy - d), QPointF(cx + d, cy - d))
                p.drawLine(QPointF(cx + d, cy - d), QPointF(cx + d, cy - 0.8))
                p.drawLine(QPointF(cx - d, cy + d), QPointF(cx - 0.8, cy + d))
                p.drawLine(QPointF(cx - d, cy + d), QPointF(cx - d, cy + 0.8))

    class ModePillWidget(QWidget):
        """Pulsing status dot + mode text pill ('Hands-Free' / 'Supervised' / 'Paused')."""

        clicked = Signal()

        def __init__(self, parent=None):
            super().__init__(parent)
            self.setCursor(Qt.PointingHandCursor)
            self.setFixedHeight(32)
            self.setFixedSize(124, 32)
            self._mode: ControlMode = "supervised"
            self._paused = False
            self._hovered = False
            self._pulse = 0.0
            self.setToolTip("Click to cycle Supervised → Guide (no input) → Hands-Free")

        def update_state(self, mode: ControlMode, paused: bool) -> None:
            self._mode = mode
            self._paused = paused
            self.update()

        def tick(self) -> None:
            self._pulse += 0.14
            self.update()

        def enterEvent(self, _ev):
            self._hovered = True
            self.update()

        def leaveEvent(self, _ev):
            self._hovered = False
            self.update()

        def mousePressEvent(self, ev):
            if ev.button() == Qt.LeftButton:
                self.clicked.emit()

        def paintEvent(self, _ev):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            if self._paused:
                c_left = QColor(245, 158, 11)
                c_right = QColor(251, 146, 60)
                label = "Paused"
            elif self._mode == "hands_free":
                c_left = QColor(45, 212, 191)
                c_right = QColor(56, 189, 248)
                label = "Hands-Free"
            elif self._mode == "guide":
                c_left = QColor(99, 102, 241)
                c_right = QColor(192, 132, 252)
                label = "Guide"
            else:
                c_left = QColor(56, 189, 248)
                c_right = QColor(139, 92, 246)
                label = "Supervised"

            r = QRectF(1, 1, self.width() - 2, self.height() - 2)
            # Luminous aurora gradient capsule (Concept 3 style)
            fill_a = 108 if self._hovered else 78
            fill_grad = QLinearGradient(r.topLeft(), r.bottomRight())
            fill_grad.setColorAt(0.0, QColor(c_left.red(), c_left.green(), c_left.blue(), fill_a))
            fill_grad.setColorAt(1.0, QColor(c_right.red(), c_right.green(), c_right.blue(), fill_a))
            rim_grad = QLinearGradient(r.topLeft(), r.bottomRight())
            rim_grad.setColorAt(0.0, QColor(c_left.red(), c_left.green(), c_left.blue(), 220 if self._hovered else 185))
            rim_grad.setColorAt(0.5, QColor(240, 249, 255, 210))
            rim_grad.setColorAt(1.0, QColor(c_right.red(), c_right.green(), c_right.blue(), 220 if self._hovered else 185))
            p.setBrush(QBrush(fill_grad))
            p.setPen(QPen(QBrush(rim_grad), 1.15))
            p.drawRoundedRect(r, 15, 15)

            # Mini faceted crystal prism triangle icon inside the left of the pill
            cy = self.height() / 2.0
            cx = 16.5
            pr = 6.2 + 0.45 * math.sin(self._pulse)
            top = QPointF(cx, cy - pr)
            bl = QPointF(cx - pr * 0.92, cy + pr * 0.72)
            br = QPointF(cx + pr * 0.92, cy + pr * 0.72)
            mid = QPointF(cx, cy + pr * 0.22)

            p.setPen(Qt.NoPen)
            left_f = QPainterPath()
            left_f.moveTo(top)
            left_f.lineTo(bl)
            left_f.lineTo(mid)
            left_f.closeSubpath()
            p.setBrush(QBrush(QColor(186, 230, 253, 235)))
            p.drawPath(left_f)

            right_f = QPainterPath()
            right_f.moveTo(top)
            right_f.lineTo(br)
            right_f.lineTo(mid)
            right_f.closeSubpath()
            p.setBrush(QBrush(QColor(c_right.red(), c_right.green(), c_right.blue(), 230)))
            p.drawPath(right_f)

            bot_f = QPainterPath()
            bot_f.moveTo(bl)
            bot_f.lineTo(br)
            bot_f.lineTo(mid)
            bot_f.closeSubpath()
            p.setBrush(QBrush(QColor(c_left.red(), c_left.green(), c_left.blue(), 220)))
            p.drawPath(bot_f)

            tri = QPainterPath()
            tri.moveTo(top)
            tri.lineTo(br)
            tri.lineTo(bl)
            tri.closeSubpath()
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(248, 250, 252, 235), 0.9))
            p.drawPath(tri)

            font = QFont("Segoe UI Variable Text", 9)
            font.setWeight(QFont.DemiBold)
            p.setFont(font)
            p.setPen(QColor(248, 250, 252, 252))
            avail_w = max(20, int(self.width() - 34))
            lbl_fit = QFontMetrics(font).elidedText(label, Qt.ElideRight, avail_w)
            p.drawText(QRectF(28, 0, avail_w, self.height()), Qt.AlignVCenter | Qt.AlignLeft, lbl_fit)

    class SpeedSegmentWidget(QWidget):
        """Sleek frosted 1x / 2x / 3x segmented speed switch (Deliberate / Balanced / Fast)."""

        speed_selected = Signal(str)

        def __init__(self, parent=None):
            super().__init__(parent)
            self.setFixedSize(92, 32)
            self.setCursor(Qt.PointingHandCursor)
            self._speed: CursorSpeedPreset = "balanced"
            self._hover_idx = -1
            self.setToolTip("Cursor speed: 1x Deliberate · 2x Balanced · 3x Fast")

        def set_speed(self, speed: CursorSpeedPreset) -> None:
            self._speed = speed
            self.update()

        def _idx_from_x(self, x: float) -> int:
            seg = self.width() / 3.0
            return max(0, min(2, int(x // seg)))

        def mouseMoveEvent(self, ev):
            self._hover_idx = self._idx_from_x(ev.position().x())
            self.update()

        def leaveEvent(self, _ev):
            self._hover_idx = -1
            self.update()

        def mousePressEvent(self, ev):
            if ev.button() == Qt.LeftButton:
                idx = self._idx_from_x(ev.position().x())
                presets: list[CursorSpeedPreset] = ["deliberate", "balanced", "fast"]
                self._speed = presets[idx]
                self.update()
                self.speed_selected.emit(self._speed)

        def paintEvent(self, _ev):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            r = QRectF(1, 1, self.width() - 2, self.height() - 2)
            p.setBrush(QBrush(QColor(10, 15, 26, 145)))
            p.setPen(QPen(QColor(255, 255, 255, 36), 1.0))
            p.drawRoundedRect(r, 11, 11)

            active_idx = {"deliberate": 0, "balanced": 1, "fast": 2}.get(self._speed, 1)
            labels = ["1x", "2x", "3x"]
            seg_w = (self.width() - 6) / 3.0
            font = QFont("Segoe UI Variable Text", 8)
            font.setWeight(QFont.DemiBold)
            p.setFont(font)

            for i, lbl in enumerate(labels):
                sr = QRectF(3 + i * seg_w, 3, seg_w, self.height() - 6)
                if i == active_idx:
                    sg = QLinearGradient(sr.topLeft(), sr.bottomRight())
                    sg.setColorAt(0.0, QColor(103, 232, 249, 64))
                    sg.setColorAt(1.0, QColor(167, 139, 250, 56))
                    p.setBrush(QBrush(sg))
                    p.setPen(QPen(QColor(186, 230, 253, 175), 0.95))
                    p.drawRoundedRect(sr, 9, 9)
                    p.setPen(QColor(103, 232, 249, 255))
                else:
                    if i == self._hover_idx:
                        p.setBrush(QBrush(QColor(255, 255, 255, 18)))
                        p.setPen(Qt.NoPen)
                        p.drawRoundedRect(sr, 9, 9)
                    p.setPen(QColor(148, 163, 184, 215))
                p.drawText(sr, Qt.AlignCenter, lbl)

    class GlassVideoCanvas(QWidget):
        """Smooth anti-aliased live PiP video surface with glowing cyan cursor & ripple."""

        def __init__(self, parent=None):
            super().__init__(parent)
            self._pixmap: QPixmap | None = None
            self._cursor_xy: tuple[int, int] | None = None
            self._src_size: tuple[int, int] | None = None
            self._click_ts: float = 0.0
            self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

        def set_frame(
            self,
            image_bytes: bytes | None,
            cursor_xy: tuple[int, int] | None,
            source_size: tuple[int, int] | None,
            clicked: bool,
        ) -> None:
            if image_bytes:
                img = QImage.fromData(image_bytes)
                if not img.isNull():
                    self._pixmap = QPixmap.fromImage(img)
                    if source_size is None:
                        source_size = (img.width(), img.height())
            if cursor_xy is not None:
                self._cursor_xy = cursor_xy
            if source_size is not None:
                self._src_size = source_size
            if clicked:
                self._click_ts = time.monotonic()
            self.update()

        def paintEvent(self, _ev):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            p.setRenderHint(QPainter.SmoothPixmapTransform)

            rect = QRectF(0, 0, self.width(), self.height())
            clip = QPainterPath()
            clip.addRoundedRect(rect, 12, 12)
            p.setClipPath(clip)
            p.fillRect(rect, QColor(7, 11, 20, 245))

            if self._pixmap is None or self._pixmap.isNull():
                font = QFont("Segoe UI Variable Text", 9)
                p.setFont(font)
                p.setPen(QColor(148, 163, 184, 200))
                p.drawText(rect, Qt.AlignCenter, "Waiting for live background stream...")
                return

            pw, ph = self._pixmap.width(), self._pixmap.height()
            scale = min(rect.width() / max(1.0, float(pw)), rect.height() / max(1.0, float(ph)))
            nw, nh = pw * scale, ph * scale
            ox = (rect.width() - nw) / 2.0
            oy = (rect.height() - nh) / 2.0
            target = QRectF(ox, oy, nw, nh)
            p.drawPixmap(target, self._pixmap, QRectF(0, 0, pw, ph))

            # Faceted crystal virtual cursor & Direction 1 double-ring caustic click ripple
            if self._cursor_xy is not None and self._src_size is not None:
                sw, sh = self._src_size
                if sw > 0 and sh > 0:
                    cx = ox + self._cursor_xy[0] * nw / float(sw)
                    cy = oy + self._cursor_xy[1] * nh / float(sh)
                    age = time.monotonic() - self._click_ts
                    if age < 0.55:
                        prog = age / 0.55
                        ease = 1.0 - (1.0 - prog) ** 3
                        rr = 9.0 + 21.0 * ease
                        a = int(215 * (1.0 - prog))
                        # Outer lavender caustic halo + inner ice-cyan ring (Direction 1)
                        p.setBrush(Qt.NoBrush)
                        p.setPen(QPen(QColor(167, 139, 250, int(a * 0.55)), 1.6))
                        p.drawEllipse(QPointF(cx, cy), rr + 6.0, rr + 6.0)
                        p.setBrush(QBrush(QColor(103, 232, 249, int(a * 0.20))))
                        p.setPen(QPen(QColor(186, 230, 253, a), 1.8))
                        p.drawEllipse(QPointF(cx, cy), rr, rr)

                    # Soft aurora glow halo around crystal pointer tip
                    grad = QRadialGradient(QPointF(cx, cy), 15.0)
                    grad.setColorAt(0.0, QColor(103, 232, 249, 175))
                    grad.setColorAt(0.55, QColor(167, 139, 250, 62))
                    grad.setColorAt(1.0, QColor(167, 139, 250, 0))
                    p.setBrush(QBrush(grad))
                    p.setPen(Qt.NoPen)
                    p.drawEllipse(QPointF(cx, cy), 15.0, 15.0)

                    # Faceted crystal pointer arrow (Concept 3 PiP cursor)
                    tip = QPointF(cx, cy)
                    l_wing = QPointF(cx, cy + 15.5)
                    notch = QPointF(cx + 5.2, cy + 11.2)
                    r_wing = QPointF(cx + 12.2, cy + 10.2)
                    f1 = QPainterPath()
                    f1.moveTo(tip)
                    f1.lineTo(l_wing)
                    f1.lineTo(notch)
                    f1.closeSubpath()
                    p.setBrush(QBrush(QColor(224, 242, 254, 245)))
                    p.setPen(Qt.NoPen)
                    p.drawPath(f1)

                    f2 = QPainterPath()
                    f2.moveTo(tip)
                    f2.lineTo(r_wing)
                    f2.lineTo(notch)
                    f2.closeSubpath()
                    p.setBrush(QBrush(QColor(103, 232, 249, 240)))
                    p.drawPath(f2)

                    outline = QPainterPath()
                    outline.moveTo(tip)
                    outline.lineTo(l_wing)
                    outline.lineTo(notch)
                    outline.lineTo(r_wing)
                    outline.closeSubpath()
                    p.setBrush(Qt.NoBrush)
                    p.setPen(QPen(QColor(248, 250, 252, 250), 1.15))
                    p.drawPath(outline)

            # Subtle inner glass frame rim
            p.setClipping(False)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(255, 255, 255, 32), 1.0))
            p.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), 12, 12)

    # ---- Helper: Paint Frosted Glass Panel ----

    def _paint_glass_panel(
        p: QPainter,
        rect: QRectF,
        radius: float,
        accent: QColor,
        amber_edges: bool = False,
    ) -> None:
        # Multi-pass ambient drop shadow + subtle aurora underglow
        for i in range(6, 0, -1):
            expand = i * 2.2
            sr = rect.adjusted(-expand, -expand + 2.5, expand, expand + 4.5)
            alpha = max(3, int(24 - i * 3))
            p.setBrush(QBrush(QColor(4, 6, 22, alpha)))
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(sr, radius + expand * 0.4, radius + expand * 0.4)

        # Soft outer iridescent refraction halo
        halo_grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
        if amber_edges:
            halo_grad.setColorAt(0.0, QColor(251, 191, 36, 46))
            halo_grad.setColorAt(0.5, QColor(167, 139, 250, 34))
            halo_grad.setColorAt(1.0, QColor(245, 158, 11, 46))
        else:
            halo_grad.setColorAt(0.0, QColor(103, 232, 249, 44))
            halo_grad.setColorAt(0.5, QColor(94, 234, 212, 30))
            halo_grad.setColorAt(1.0, QColor(167, 139, 250, 48))
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QBrush(halo_grad), 3.6))
        p.drawRoundedRect(rect.adjusted(-1.2, -1.2, 1.2, 1.2), radius + 1.2, radius + 1.2)

        # Deep obsidian-indigo translucent liquid-crystal fill
        fill = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        fill.setColorAt(0.0, QColor(26, 30, 54, 226))
        fill.setColorAt(0.5, QColor(15, 19, 36, 234))
        fill.setColorAt(1.0, QColor(10, 13, 26, 242))
        p.setBrush(QBrush(fill))
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(rect, radius, radius)

        # Internal aurora corner caustics + top glass sheen clipped cleanly inside panel
        clip = QPainterPath()
        clip.addRoundedRect(rect, radius, radius)
        p.save()
        p.setClipPath(clip)

        # Left ice-cyan refraction caustic + right prism-violet refraction caustic
        g_left = QRadialGradient(QPointF(rect.left() + rect.width() * 0.10, rect.bottom()), max(rect.height(), 110.0) * 0.95)
        g_left.setColorAt(0.0, QColor(103, 232, 249, 44 if not amber_edges else 28))
        g_left.setColorAt(1.0, QColor(103, 232, 249, 0))
        p.fillRect(rect, QBrush(g_left))

        g_right = QRadialGradient(QPointF(rect.right() - rect.width() * 0.08, rect.top() + rect.height() * 0.25), max(rect.height(), 110.0) * 0.95)
        g_right.setColorAt(0.0, QColor(167, 139, 250, 46 if not amber_edges else 34))
        g_right.setColorAt(1.0, QColor(167, 139, 250, 0))
        p.fillRect(rect, QBrush(g_right))

        sheen = QLinearGradient(rect.topLeft(), QPointF(rect.left(), rect.top() + rect.height() * 0.46))
        sheen.setColorAt(0.0, QColor(240, 249, 255, 30))
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillRect(rect, QBrush(sheen))

        if amber_edges:
            # Warm luminous golden-amber edge caustics for Pending Approvals (Concept 3 style)
            for gx, gy in ((rect.left(), rect.top()), (rect.right(), rect.bottom())):
                ag = QRadialGradient(QPointF(gx, gy), max(rect.width(), rect.height()) * 0.55)
                ag.setColorAt(0.0, QColor(251, 191, 36, 72))
                ag.setColorAt(1.0, QColor(245, 158, 11, 0))
                p.fillRect(rect, QBrush(ag))
        p.restore()

        # Iridescent 5-stop Aurora Refraction specular border rim
        rim = QLinearGradient(rect.topLeft(), rect.bottomRight())
        if amber_edges:
            rim.setColorAt(0.0, QColor(252, 211, 77, 215))
            rim.setColorAt(0.32, QColor(240, 249, 255, 165))
            rim.setColorAt(0.65, QColor(167, 139, 250, 175))
            rim.setColorAt(1.0, QColor(245, 158, 11, 215))
        else:
            rim.setColorAt(0.0, QColor(103, 232, 249, 215))
            rim.setColorAt(0.28, QColor(94, 234, 212, 185))
            rim.setColorAt(0.50, QColor(240, 249, 255, 225))
            rim.setColorAt(0.75, QColor(167, 139, 250, 200))
            rim.setColorAt(1.0, QColor(accent.red(), accent.green(), accent.blue(), 195))
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QBrush(rim), 1.45))
        p.drawRoundedRect(rect.adjusted(0.7, 0.7, -0.7, -0.7), radius, radius)

    # ---- Window 1: Floating PrismDesk Command Bar (Bottom-Center Default, Freely Movable) ----

    def _qt_screen_bounds() -> list[tuple[int, int, int, int]]:
        out: list[tuple[int, int, int, int]] = []
        for sc in QGuiApplication.screens():
            g = sc.availableGeometry()
            out.append((g.left(), g.top(), g.right() + 1, g.bottom() + 1))
        return out

    class GlassCommandBar(QWidget):
        def __init__(self):
            super().__init__(
                None,
                Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool,
            )
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self._drag_offset: QPoint | None = None
            self._drag_moved = False
            self._accent = QColor(56, 189, 248)
            self._paused = False
            self._margin = 16

            outer = QVBoxLayout(self)
            outer.setContentsMargins(self._margin + 10, self._margin + 8, self._margin + 12, self._margin + 8)
            outer.setSpacing(6)

            row = QHBoxLayout()
            row.setSpacing(8)
            row.setContentsMargins(0, 0, 0, 0)

            self.grip = GlassDragGrip()
            row.addWidget(self.grip)

            self.mic_btn = WaveformMicButton()
            self.mic_btn.clicked.connect(self._on_mic)
            row.addWidget(self.mic_btn)

            self.mode_pill = ModePillWidget()
            self.mode_pill.clicked.connect(self._on_toggle_mode)
            row.addWidget(self.mode_pill)

            self.speed_seg = SpeedSegmentWidget()
            self.speed_seg.speed_selected.connect(self._on_speed)
            row.addWidget(self.speed_seg)

            self.input_box = QLineEdit()
            self.input_box.setPlaceholderText("Send a live steering note to your AI...")
            self.input_box.setMinimumWidth(265)
            self.input_box.setFixedHeight(34)
            self.input_box.setStyleSheet(
                """
                QLineEdit {
                    background: rgba(8, 13, 24, 150);
                    color: #f8fafc;
                    border: 1px solid rgba(255, 255, 255, 36);
                    border-radius: 11px;
                    padding: 0 12px;
                    font-family: "Segoe UI Variable Text", "Segoe UI";
                    font-size: 13px;
                    selection-background-color: rgba(56, 189, 248, 120);
                }
                QLineEdit:focus {
                    border: 1px solid rgba(56, 189, 248, 185);
                    background: rgba(8, 13, 24, 185);
                }
                """
            )
            self.input_box.returnPressed.connect(self._on_send)
            row.addWidget(self.input_box, 1)

            self.pip_btn = VectorIconButton("pip", "Toggle Live PiP Preview", size=32)
            self.pip_btn.clicked.connect(lambda: controller._queue.put(("toggle_pip", None)))
            row.addWidget(self.pip_btn)

            self.stop_btn = QPushButton("Stop")
            self.stop_btn.setCursor(Qt.PointingHandCursor)
            self.stop_btn.setFixedSize(84, 34)
            self.stop_btn.clicked.connect(self._on_stop_or_resume)
            self._style_stop_btn(paused=False)
            row.addWidget(self.stop_btn)

            self.hide_btn = VectorIconButton("close", "Hide bar (Ctrl+Alt+Space)", size=26)
            self.hide_btn.clicked.connect(self.hide)
            row.addWidget(self.hide_btn)

            outer.addLayout(row)

            self.status_lbl = ElidedLabel("", extra_h_pad=14)
            self.status_lbl.setVisible(False)
            self.status_lbl.setStyleSheet(
                """
                QLabel {
                    color: #93c5fd;
                    font-family: "Segoe UI Variable Text", "Segoe UI";
                    font-size: 11px;
                    padding: 2px 6px 0px 6px;
                    background: transparent;
                }
                """
            )
            outer.addWidget(self.status_lbl)

            self._voice_session = ContinuousVoiceDictation(
                on_ready=lambda: controller._queue.put(("mic_ready", None)),
                on_partial=lambda t: controller._queue.put(("mic_partial", t)),
                on_final=lambda t: controller._queue.put(("mic_final", t)),
                on_error=lambda e: controller._queue.put(("mic_error", e)),
                on_stopped=lambda: controller._queue.put(("mic_stopped", None)),
            )
            self._mic_last_error: str = ""

            self.setFixedWidth(776)
            self.adjustSize()

        def _style_stop_btn(self, paused: bool) -> None:
            if paused:
                self.stop_btn.setText("Resume")
                self.stop_btn.setStyleSheet(
                    """
                    QPushButton {
                        background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #34d399, stop:1 #059669);
                        color: #ffffff;
                        border: 1px solid rgba(167, 243, 208, 180);
                        border-radius: 17px;
                        padding: 0 8px;
                        font-family: "Segoe UI Variable Text", "Segoe UI";
                        font-size: 12px;
                        font-weight: 600;
                    }
                    QPushButton:hover {
                        background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #6ee7b7, stop:1 #10b981);
                    }
                    """
                )
            else:
                self.stop_btn.setText("Stop")
                self.stop_btn.setStyleSheet(
                    """
                    QPushButton {
                        background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #f87171, stop:1 #dc2626);
                        color: #ffffff;
                        border: 1px solid rgba(254, 202, 202, 160);
                        border-radius: 17px;
                        padding: 0 8px;
                        font-family: "Segoe UI Variable Text", "Segoe UI";
                        font-size: 12px;
                        font-weight: 600;
                    }
                    QPushButton:hover {
                        background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #fca5a5, stop:1 #ef4444);
                    }
                    """
                )

        def position_bottom_center(self) -> None:
            sc = QGuiApplication.primaryScreen()
            if sc is not None:
                avail = sc.availableGeometry()
                x = avail.left() + (avail.width() - self.width()) // 2
                # Keep the visible glass pill 10 px above the taskbar while shadow feathers cleanly below
                y = avail.bottom() - self.height() + self._margin - 10
                self.move(x, y)
                return
            mons = list_monitors()
            pm = mons[0]
            dpr = max(1.0, float(self.devicePixelRatioF()))
            lw = self.width()
            lh = self.height()
            x = int(pm.left / dpr + (pm.width / dpr - lw) / 2.0)
            y = int(pm.bottom / dpr - lh + self._margin - 58)
            self.move(x, y)

        def position_initial(self) -> None:
            saved = load_ui_state().get("bar_pos")
            if isinstance(saved, (list, tuple)) and len(saved) == 2:
                try:
                    sx, sy = int(saved[0]), int(saved[1])
                    cx, cy = clamp_window_pos(sx, sy, self.width(), self.height(), _qt_screen_bounds())
                    self.move(cx, cy)
                    return
                except Exception:
                    pass
            self.position_bottom_center()

        def set_status_line(self, text: str, color: str = "#93c5fd") -> None:
            old_h = self.height()
            txt = text.strip()
            if not txt:
                self.status_lbl.setVisible(False)
            else:
                self.status_lbl.setStyleSheet(
                    f'QLabel {{ color: {color}; font-family: "Segoe UI Variable Text", "Segoe UI"; font-size: 11px; padding: 2px 6px 0px 6px; background: transparent; }}'
                )
                self.status_lbl.setVisible(True)
                self.status_lbl.setText(txt[:260])
            self.adjustSize()
            if txt:
                self.status_lbl._refresh_elided()
            new_h = self.height()
            if new_h != old_h:
                # When docked in the bottom half of the screen, expand upward so the bar never clips into the taskbar
                sc = self.screen() or QGuiApplication.primaryScreen()
                if sc is not None:
                    avail = sc.availableGeometry()
                    if self.y() + old_h // 2 > avail.center().y():
                        self.move(self.x(), self.y() + (old_h - new_h))

        def apply_sync(self, snap: SafetySnapshot, speed: CursorSpeedPreset) -> None:
            self._paused = snap.paused
            self.mode_pill.update_state(snap.mode, snap.paused)
            self.speed_seg.set_speed(speed)
            self._style_stop_btn(paused=snap.paused)
            if snap.paused:
                self._accent = QColor(245, 158, 11)
            elif snap.mode == "hands_free":
                self._accent = QColor(52, 211, 153)
            elif snap.mode == "guide":
                self._accent = QColor(129, 140, 248)
            else:
                self._accent = QColor(56, 189, 248)
            self.update()

        def _on_toggle_mode(self) -> None:
            order: tuple[ControlMode, ...] = ("supervised", "guide", "hands_free")
            try:
                nxt = order[(order.index(controller._mode) + 1) % len(order)]
            except ValueError:
                nxt = "supervised"
            if controller._on_toggle_mode:
                controller._on_toggle_mode(nxt)

        def _on_speed(self, spd: str) -> None:
            if controller._on_set_speed:
                controller._on_set_speed(spd)

        def _on_send(self) -> None:
            txt = self.input_box.text().strip()
            if not txt:
                return
            self.input_box.clear()
            self.set_status_line(f'Sent: "{txt[:62]}"', "#38bdf8")
            if controller._on_user_message:
                controller._on_user_message(txt, "typed")

        def _on_stop_or_resume(self) -> None:
            if self._paused:
                if controller._on_toggle_pause:
                    controller._on_toggle_pause()
            else:
                if controller._on_stop_ai:
                    controller._on_stop_ai()

        def _on_mic(self) -> None:
            if self._voice_session.is_active or self.mic_btn._listening:
                self.set_status_line("Stopping microphone...", "#94a3b8")
                self._voice_session.stop()
                return
            self._mic_last_error = ""
            self.mic_btn.set_listening(True)
            self.set_status_line("Starting continuous microphone...", "#38bdf8")
            self._voice_session.start()

        def stop_mic(self) -> None:
            self._voice_session.stop()

        def mousePressEvent(self, ev):
            if ev.button() == Qt.LeftButton:
                self._drag_offset = ev.globalPosition().toPoint() - self.frameGeometry().topLeft()
                self._drag_moved = False
                self.setCursor(Qt.ClosedHandCursor)

        def mouseMoveEvent(self, ev):
            if self._drag_offset is not None and (ev.buttons() & Qt.LeftButton):
                self._drag_moved = True
                self.move(ev.globalPosition().toPoint() - self._drag_offset)

        def mouseReleaseEvent(self, _ev):
            if self._drag_offset is not None:
                moved = self._drag_moved
                self._drag_offset = None
                self._drag_moved = False
                self.unsetCursor()
                if moved:
                    save_ui_state({"bar_pos": [int(self.x()), int(self.y())]})

        def mouseDoubleClickEvent(self, ev):
            if ev.button() == Qt.LeftButton:
                self.position_bottom_center()
                save_ui_state({"bar_pos": None})

        def paintEvent(self, _ev):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            m = self._margin
            rect = QRectF(m, m, self.width() - 2 * m, self.height() - 2 * m)
            radius = min(26.0, rect.height() / 2.0)
            _paint_glass_panel(p, rect, radius=radius, accent=self._accent)

    # ---- Window 2: Bottom-Right Frosted Live PiP Viewport ----

    class GlassPiPWindow(QWidget):
        def __init__(self):
            super().__init__(
                None,
                Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool,
            )
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self._margin = 16
            self._drag_offset: QPoint | None = None
            self._drag_moved = False
            self._user_positioned = False
            self._sizes = [(512, 368), (748, 512)]
            self._size_idx = 0
            self._pinned = False
            self._hovered = False
            self._last_hide_ms = 45000
            self._pulse = 0.0
            self._hide_timer = QTimer(self)
            self._hide_timer.setSingleShot(True)
            self._hide_timer.timeout.connect(self.hide_pip)

            outer = QVBoxLayout(self)
            outer.setContentsMargins(self._margin + 12, self._margin + 10, self._margin + 12, self._margin + 10)
            outer.setSpacing(8)

            hdr = QHBoxLayout()
            hdr.setSpacing(6)
            hdr.setContentsMargins(2, 0, 0, 0)

            self.title_lbl = ElidedLabel("Live PiP", extra_h_pad=22)
            self.title_lbl.setStyleSheet(
                """
                QLabel {
                    color: #e0f2fe;
                    font-family: "Segoe UI Variable Text", "Segoe UI";
                    font-size: 11px;
                    font-weight: 700;
                    letter-spacing: 0.4px;
                    padding-left: 19px;
                    background: transparent;
                }
                """
            )
            hdr.addWidget(self.title_lbl, 1)

            self.pin_btn = VectorIconButton("pin", "Pin PiP open", size=24)
            self.pin_btn.clicked.connect(self.toggle_pin)
            hdr.addWidget(self.pin_btn)

            self.size_btn = VectorIconButton("expand", "Toggle Compact / Large", size=24)
            self.size_btn.clicked.connect(self.toggle_size)
            hdr.addWidget(self.size_btn)

            self.close_btn = VectorIconButton("close", "Hide PiP", size=24)
            self.close_btn.clicked.connect(self.hide_pip)
            hdr.addWidget(self.close_btn)

            outer.addLayout(hdr)

            self.canvas = GlassVideoCanvas()
            outer.addWidget(self.canvas, 1)

            self.ticker_lbl = ElidedLabel("Ready for background actions...", extra_h_pad=24)
            self.ticker_lbl.setFixedHeight(28)
            self.ticker_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
            self.ticker_lbl.setStyleSheet(
                """
                QLabel {
                    background: rgba(8, 13, 24, 150);
                    color: #cbd5e1;
                    border: 1px solid rgba(255, 255, 255, 28);
                    border-radius: 9px;
                    padding: 0 10px;
                    font-family: "Segoe UI Variable Text", "Segoe UI";
                    font-size: 11px;
                }
                """
            )
            outer.addWidget(self.ticker_lbl)

            w, h = self._sizes[self._size_idx]
            self.resize(w, h)

        def position_bottom_right(self, avoid_rect: QRect | None = None) -> None:
            sc = QGuiApplication.primaryScreen()
            if sc is not None:
                avail = sc.availableGeometry()
                x = avail.right() - self.width() + self._margin - 12
                y = avail.bottom() - self.height() + self._margin - 12
                if avoid_rect is not None:
                    candidate = QRect(x, y, self.width(), self.height())
                    inner_cand = candidate.adjusted(self._margin, self._margin, -self._margin, -self._margin)
                    inner_bar = avoid_rect.adjusted(16, 16, -16, -16)
                    if inner_cand.intersects(inner_bar):
                        y = max(avail.top(), inner_bar.top() - (self.height() - self._margin) - 10)
                self.move(max(avail.left(), x), max(avail.top(), y))
                return
            mons = list_monitors()
            pm = mons[0]
            dpr = max(1.0, float(self.devicePixelRatioF()))
            x = int(pm.right / dpr - self.width() - 12)
            y = int(pm.bottom / dpr - self.height() - 48)
            self.move(max(int(pm.left / dpr), x), max(int(pm.top / dpr), y))

        def position_initial(self, avoid_rect: QRect | None = None) -> None:
            saved = load_ui_state().get("pip_pos")
            if isinstance(saved, (list, tuple)) and len(saved) == 2:
                try:
                    sx, sy = int(saved[0]), int(saved[1])
                    cx, cy = clamp_window_pos(sx, sy, self.width(), self.height(), _qt_screen_bounds())
                    self._user_positioned = True
                    self.move(cx, cy)
                    return
                except Exception:
                    pass
            self.position_bottom_right(avoid_rect=avoid_rect)

        def toggle_pin(self) -> None:
            self._pinned = not self._pinned
            self.pin_btn.set_active(self._pinned)
            if self._pinned:
                self._hide_timer.stop()

        def toggle_size(self) -> None:
            self._size_idx = (self._size_idx + 1) % len(self._sizes)
            w, h = self._sizes[self._size_idx]
            self.size_btn.set_active(self._size_idx == 1)
            self.resize(w, h)
            if not self._user_positioned:
                self.position_bottom_right(avoid_rect=bar.geometry())

        def schedule_hide(self, delay_ms: int) -> None:
            self._last_hide_ms = delay_ms
            self._hide_timer.stop()
            if self._pinned or self._hovered or delay_ms <= 0:
                return
            self._hide_timer.start(delay_ms)

        def show_pip(self) -> None:
            self._hide_timer.stop()
            self.show()
            self.raise_()
            controller._pip_visible = True
            bar.pip_btn.set_active(True)
            if hasattr(controller, "_on_pip_visible_changed") and controller._on_pip_visible_changed:
                controller._on_pip_visible_changed(True)

        def hide_pip(self) -> None:
            self._hide_timer.stop()
            self.hide()
            controller._pip_visible = False
            bar.pip_btn.set_active(False)
            if hasattr(controller, "_on_pip_visible_changed") and controller._on_pip_visible_changed:
                controller._on_pip_visible_changed(False)

        def enterEvent(self, _ev):
            self._hovered = True
            self._hide_timer.stop()

        def leaveEvent(self, _ev):
            self._hovered = False
            if controller._pip_visible and not self._pinned:
                self.schedule_hide(self._last_hide_ms)

        def tick(self) -> None:
            if self.isVisible():
                self._pulse += 0.14
                self.update()

        def mousePressEvent(self, ev):
            if ev.button() == Qt.LeftButton:
                self._drag_offset = ev.globalPosition().toPoint() - self.frameGeometry().topLeft()
                self._drag_moved = False
                self.setCursor(Qt.ClosedHandCursor)

        def mouseMoveEvent(self, ev):
            if self._drag_offset is not None and (ev.buttons() & Qt.LeftButton):
                self._drag_moved = True
                self.move(ev.globalPosition().toPoint() - self._drag_offset)

        def mouseReleaseEvent(self, _ev):
            if self._drag_offset is not None:
                moved = self._drag_moved
                self._drag_offset = None
                self._drag_moved = False
                self.unsetCursor()
                if moved:
                    self._user_positioned = True
                    save_ui_state({"pip_pos": [int(self.x()), int(self.y())]})

        def mouseDoubleClickEvent(self, ev):
            if ev.button() == Qt.LeftButton:
                self._user_positioned = False
                self.position_bottom_right(avoid_rect=bar.geometry())
                save_ui_state({"pip_pos": None})

        def paintEvent(self, _ev):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            m = self._margin
            rect = QRectF(m, m, self.width() - 2 * m, self.height() - 2 * m)
            _paint_glass_panel(p, rect, radius=18.0, accent=QColor(56, 189, 248))

            # Pulsing cyan live indicator dot inside header
            dx = m + 20.0
            dy = m + 22.0
            r_glow = 5.5 + 2.0 * (0.5 + 0.5 * math.sin(self._pulse))
            grad = QRadialGradient(QPointF(dx, dy), r_glow)
            grad.setColorAt(0.0, QColor(56, 189, 248, 170))
            grad.setColorAt(1.0, QColor(56, 189, 248, 0))
            p.setBrush(QBrush(grad))
            p.setPen(Qt.NoPen)
            p.drawEllipse(QPointF(dx, dy), r_glow, r_glow)
            p.setBrush(QBrush(QColor(56, 189, 248, 255)))
            p.drawEllipse(QPointF(dx, dy), 3.3, 3.3)

    # ---- Window 3: Unified Batched Approval Tray (Single-Card & Multi-Agent Queue) ----

    class _ApprovalItemCard(QFrame):
        """Compact frosted approval card for one pending agent request inside GlassApprovalTray."""

        def __init__(self, entry: dict[str, Any], on_decide, compact: bool = False):
            super().__init__()
            self.entry = entry
            self._on_decide = on_decide
            self._compact = compact
            self.setObjectName("ApprovalItemCard")
            self.setStyleSheet(
                """
                QFrame#ApprovalItemCard {
                    background: rgba(16, 20, 40, 178);
                    border: 1px solid rgba(167, 139, 250, 58);
                    border-radius: 14px;
                }
                """
            )

            lay = QVBoxLayout(self)
            lay.setContentsMargins(14, 10, 14, 10)
            lay.setSpacing(6)

            top = QHBoxLayout()
            top.setSpacing(8)
            top.setContentsMargins(0, 0, 0, 0)

            agent_id = entry.get("agent_id")
            if agent_id:
                r, g, b, _ = parse_color(pick_agent_color(str(agent_id)))
                badge = QLabel(str(agent_id)[:22])
                badge.setStyleSheet(
                    f"""
                    QLabel {{
                        background: rgba({r}, {g}, {b}, 220);
                        color: #0b1020;
                        border: 1px solid rgba(255, 255, 255, 160);
                        border-radius: 9px;
                        padding: 2px 9px;
                        font-family: "Segoe UI Variable Text", "Segoe UI";
                        font-size: 10px;
                        font-weight: 700;
                    }}
                    """
                )
                top.addWidget(badge, 0)

            title_lbl = QLabel(_soft_wrap_long_tokens(str(entry["req"].get("title") or "Action"), chunk=28))
            title_lbl.setWordWrap(True)
            title_lbl.setStyleSheet(
                """
                QLabel {
                    color: #f8fafc;
                    font-family: "Segoe UI Variable Display", "Segoe UI";
                    font-size: 13px;
                    font-weight: 700;
                    background: transparent;
                }
                """
            )
            top.addWidget(title_lbl, 1)

            self.timer_lbl = QLabel("")
            self.timer_lbl.setStyleSheet(
                'QLabel { color: #fbbf24; font-family: "Segoe UI Variable Text", "Segoe UI"; font-size: 10px; font-weight: 600; background: transparent; }'
            )
            top.addWidget(self.timer_lbl, 0)
            lay.addLayout(top)

            desc_lbl = QLabel(_soft_wrap_long_tokens(str(entry["req"].get("description") or ""), chunk=38))
            desc_lbl.setWordWrap(True)
            desc_lbl.setStyleSheet(
                """
                QLabel {
                    color: #cbd5e1;
                    font-family: "Segoe UI Variable Text", "Segoe UI";
                    font-size: 11.5px;
                    background: transparent;
                }
                """
            )
            lay.addWidget(desc_lbl)

            if compact:
                btn_row = QHBoxLayout()
                btn_row.setSpacing(8)
                btn_row.setContentsMargins(0, 2, 0, 0)
                btn_row.addStretch(1)

                allow_btn = QPushButton("Allow")
                allow_btn.setCursor(Qt.PointingHandCursor)
                allow_btn.setFixedHeight(28)
                allow_btn.setMinimumWidth(78)
                allow_btn.clicked.connect(lambda: self._on_decide(entry, True, "user_clicked_allow"))
                allow_btn.setStyleSheet(
                    """
                    QPushButton {
                        background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #4ade80, stop:1 #16a34a);
                        color: #052e16;
                        border: 1px solid rgba(187, 247, 208, 210);
                        border-radius: 14px;
                        padding: 0 12px;
                        font-family: "Segoe UI Variable Text", "Segoe UI";
                        font-size: 11.5px;
                        font-weight: 700;
                    }
                    QPushButton:hover {
                        background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #86efac, stop:1 #22c55e);
                    }
                    """
                )
                btn_row.addWidget(allow_btn)

                deny_btn = QPushButton("Deny")
                deny_btn.setCursor(Qt.PointingHandCursor)
                deny_btn.setFixedHeight(28)
                deny_btn.setMinimumWidth(72)
                deny_btn.clicked.connect(lambda: self._on_decide(entry, False, "user_clicked_cancel"))
                deny_btn.setStyleSheet(
                    """
                    QPushButton {
                        background: rgba(255, 255, 255, 22);
                        color: #f1f5f9;
                        border: 1px solid rgba(255, 255, 255, 60);
                        border-radius: 14px;
                        padding: 0 12px;
                        font-family: "Segoe UI Variable Text", "Segoe UI";
                        font-size: 11.5px;
                        font-weight: 600;
                    }
                    QPushButton:hover {
                        background: rgba(248, 113, 113, 60);
                        border-color: rgba(248, 113, 113, 170);
                    }
                    """
                )
                btn_row.addWidget(deny_btn)
                lay.addLayout(btn_row)

        def update_remaining(self, rem: float) -> None:
            self.timer_lbl.setText(f"{max(0.0, rem):.1f}s")

    class GlassApprovalTray(QWidget):
        """Unified amber-rimmed Liquid Glass confirmation tray supporting both single and batched parallel approvals."""

        def __init__(self):
            super().__init__(
                None,
                Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool,
            )
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self._margin = 18
            self._hwnd = 0
            self._entries: list[dict[str, Any]] = []
            self._cards: dict[int, _ApprovalItemCard] = {}
            self._progress = 1.0
            self._drag_offset: QPoint | None = None
            self._user_moved = False

            outer = QVBoxLayout(self)
            outer.setContentsMargins(self._margin + 20, self._margin + 16, self._margin + 20, self._margin + 18)
            outer.setSpacing(10)

            # Header row
            hdr = QHBoxLayout()
            hdr.setSpacing(8)
            self.hdr_title = QLabel("Confirm Action")
            self.hdr_title.setStyleSheet(
                """
                QLabel {
                    color: #f8fafc;
                    font-family: "Segoe UI Variable Display", "Segoe UI";
                    font-size: 15px;
                    font-weight: 700;
                    background: transparent;
                }
                """
            )
            hdr.addWidget(self.hdr_title, 1)

            self.count_badge = QLabel("")
            self.count_badge.setStyleSheet(
                """
                QLabel {
                    background: rgba(245, 158, 11, 52);
                    color: #fde68a;
                    border: 1px solid rgba(251, 191, 36, 170);
                    border-radius: 10px;
                    padding: 2px 9px;
                    font-family: "Segoe UI Variable Text", "Segoe UI";
                    font-size: 11px;
                    font-weight: 700;
                }
                """
            )
            self.count_badge.hide()
            hdr.addWidget(self.count_badge, 0)
            outer.addLayout(hdr)

            # Scrollable cards stack
            self.scroll = QScrollArea()
            self.scroll.setWidgetResizable(True)
            self.scroll.setFrameShape(QFrame.NoFrame)
            self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self.scroll.setStyleSheet(
                """
                QScrollArea { background: transparent; border: none; }
                QScrollArea > QWidget > QWidget { background: transparent; }
                QScrollBar:vertical {
                    background: rgba(15, 23, 42, 80); width: 6px; border-radius: 3px;
                }
                QScrollBar::handle:vertical {
                    background: rgba(148, 163, 184, 110); border-radius: 3px; min-height: 24px;
                }
                QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
                """
            )
            self._list_host = QWidget()
            self._list_layout = QVBoxLayout(self._list_host)
            self._list_layout.setContentsMargins(0, 0, 2, 0)
            self._list_layout.setSpacing(8)
            self.scroll.setWidget(self._list_host)
            outer.addWidget(self.scroll)

            # Footer primary / batch buttons
            self.countdown_lbl = QLabel("")
            self.countdown_lbl.setAlignment(Qt.AlignCenter)
            self.countdown_lbl.setStyleSheet(
                'QLabel { color: #fbbf24; font-family: "Segoe UI Variable Text", "Segoe UI"; font-size: 10px; background: transparent; }'
            )
            outer.addWidget(self.countdown_lbl)

            btn_row = QHBoxLayout()
            btn_row.setSpacing(10)
            btn_row.setContentsMargins(2, 2, 2, 0)

            self.primary_allow_btn = QPushButton("Allow (Enter)")
            self.primary_allow_btn.setCursor(Qt.PointingHandCursor)
            self.primary_allow_btn.setFixedHeight(36)
            self.primary_allow_btn.clicked.connect(self._on_primary_allow)
            self.primary_allow_btn.setStyleSheet(
                """
                QPushButton {
                    background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #4ade80, stop:1 #16a34a);
                    color: #052e16;
                    border: 1px solid rgba(187, 247, 208, 210);
                    border-radius: 18px;
                    padding: 0 14px;
                    font-family: "Segoe UI Variable Text", "Segoe UI";
                    font-size: 12.5px;
                    font-weight: 700;
                }
                QPushButton:hover {
                    background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #86efac, stop:1 #22c55e);
                }
                """
            )
            btn_row.addWidget(self.primary_allow_btn, 1)

            self.primary_deny_btn = QPushButton("Cancel (Esc)")
            self.primary_deny_btn.setCursor(Qt.PointingHandCursor)
            self.primary_deny_btn.setFixedHeight(36)
            self.primary_deny_btn.clicked.connect(self._on_primary_deny)
            self.primary_deny_btn.setStyleSheet(
                """
                QPushButton {
                    background: rgba(255, 255, 255, 24);
                    color: #f1f5f9;
                    border: 1px solid rgba(255, 255, 255, 65);
                    border-radius: 18px;
                    padding: 0 14px;
                    font-family: "Segoe UI Variable Text", "Segoe UI";
                    font-size: 12.5px;
                    font-weight: 600;
                }
                QPushButton:hover {
                    background: rgba(255, 255, 255, 42);
                }
                """
            )
            btn_row.addWidget(self.primary_deny_btn, 1)
            outer.addLayout(btn_row)

            self._timer = QTimer(self)
            self._timer.timeout.connect(self._tick)

        def add_request(self, req: dict[str, Any]) -> None:
            now = time.monotonic()
            total_s = max(1.0, float(req.get("timeout_ms", 15000)) / 1000.0)
            entry = {
                "uid": id(req),
                "req": req,
                "agent_id": req.get("agent_id"),
                "created_at": now,
                "total_s": total_s,
                "deadline": now + total_s,
                "done": False,
            }
            self._entries.append(entry)
            was_visible = self.isVisible()
            self._rebuild_ui(anchor_px=req.get("px"), anchor_py=req.get("py"), reposition=not was_visible)
            if not self._timer.isActive():
                self._timer.start(40)
            if not was_visible:
                self._show_tray()
            else:
                self.raise_()

        def _show_tray(self) -> None:
            self.show()
            self.raise_()
            self.activateWindow()
            hwnd = int(self.winId())
            if hwnd:
                self._hwnd = hwnd
                _enable_win11_rounded_shadow(hwnd)
                ex_bar = getattr(controller, "exclude_bar_from_capture", controller.exclude_from_capture)
                _set_capture_excluded(hwnd, bool(ex_bar))
                controller._hwnds.add(hwnd)
                if hasattr(controller, "_on_hwnds_changed") and controller._on_hwnds_changed:
                    controller._on_hwnds_changed(set(controller._hwnds))

        def _hide_tray(self) -> None:
            self._timer.stop()
            self._user_moved = False
            self.hide()
            if self._hwnd:
                controller._hwnds.discard(self._hwnd)
                if hasattr(controller, "_on_hwnds_changed") and controller._on_hwnds_changed:
                    controller._on_hwnds_changed(set(controller._hwnds))

        def _rebuild_ui(
            self,
            anchor_px: int | None = None,
            anchor_py: int | None = None,
            reposition: bool = False,
        ) -> None:
            # Clear existing cards
            while self._list_layout.count():
                item = self._list_layout.takeAt(0)
                w = item.widget()
                if w is not None:
                    w.setParent(None)
                    w.deleteLater()
            self._cards.clear()

            n = len(self._entries)
            if n == 0:
                self._hide_tray()
                return

            batched = n > 1
            if batched:
                self.hdr_title.setText("Pending Approvals")
                self.count_badge.setText(f"{n} Tasks")
                self.count_badge.show()
                self.primary_allow_btn.setText(f"Allow All ({n})")
                self.primary_deny_btn.setText("Deny All")
                tray_w = 500
            else:
                self.hdr_title.setText("Confirm Action")
                self.count_badge.hide()
                self.primary_allow_btn.setText("Allow (Enter)")
                self.primary_deny_btn.setText("Cancel (Esc)")
                tray_w = 440
            self.setFixedWidth(tray_w)

            inner_w = tray_w - 2 * (self._margin + 20) - 10
            total_card_h = 0
            for idx, entry in enumerate(self._entries):
                card = _ApprovalItemCard(entry, self._resolve_one, compact=batched)
                card.setMaximumWidth(inner_w)
                card.resize(inner_w, 10)
                if card.layout() is not None:
                    card.layout().activate()
                ch = max(72, card.sizeHint().height(), card.heightForWidth(inner_w))
                card.setMinimumHeight(ch)
                self._cards[entry["uid"]] = card
                self._list_layout.addWidget(card)
                total_card_h += ch + (8 if idx > 0 else 0)

            self._list_layout.activate()
            self._list_host.adjustSize()
            content_h = max(total_card_h + 6, self._list_host.sizeHint().height())
            max_scroll_h = 440 if batched else 240
            self.scroll.setFixedHeight(min(max_scroll_h, max(82, content_h + 4)))
            self.adjustSize()

            if reposition and not self._user_moved:
                mons = list_monitors()
                pm = mons[0]
                dpr = max(1.0, float(self.devicePixelRatioF()))
                if anchor_px is None or anchor_py is None or batched:
                    dx = int(pm.left / dpr + (pm.width / dpr - self.width()) / 2.0)
                    dy = int(pm.top / dpr + (pm.height / dpr - self.height()) / 2.0)
                else:
                    dx = max(
                        int(pm.left / dpr + 12),
                        min(int(pm.right / dpr - self.width() - 12), int(anchor_px / dpr + 18)),
                    )
                    dy = max(
                        int(pm.top / dpr + 12),
                        min(int(pm.bottom / dpr - self.height() - 12), int(anchor_py / dpr + 18)),
                    )
                self.move(dx, dy)
            self._tick()

        def _resolve_one(self, entry: dict[str, Any], approved: bool, reason: str) -> None:
            if entry["done"]:
                return
            entry["done"] = True
            req = entry["req"]
            req["holder"]["approved"] = approved
            req["holder"]["reason"] = reason
            req["done"].set()
            self._entries = [e for e in self._entries if not e["done"]]
            self._rebuild_ui(reposition=False)

        def _on_primary_allow(self) -> None:
            if len(self._entries) > 1:
                self.resolve_all(True, "user_clicked_allow_all")
            elif self._entries:
                self._resolve_one(self._entries[0], True, "user_clicked_allow")

        def _on_primary_deny(self) -> None:
            if len(self._entries) > 1:
                self.resolve_all(False, "user_clicked_deny_all")
            elif self._entries:
                self._resolve_one(self._entries[0], False, "user_clicked_cancel")

        def resolve_all(self, approved: bool, reason: str) -> None:
            items = list(self._entries)
            self._entries.clear()
            for entry in items:
                if not entry["done"]:
                    entry["done"] = True
                    entry["req"]["holder"]["approved"] = approved
                    entry["req"]["holder"]["reason"] = reason
                    entry["req"]["done"].set()
            self._rebuild_ui(reposition=False)

        def _tick(self) -> None:
            if not self._entries:
                return
            now = time.monotonic()
            expired: list[dict[str, Any]] = []
            min_rem = 9999.0
            min_prog = 1.0
            for entry in self._entries:
                rem = entry["deadline"] - now
                if rem <= 0:
                    expired.append(entry)
                    continue
                min_rem = min(min_rem, rem)
                min_prog = min(min_prog, max(0.0, min(1.0, rem / entry["total_s"])))
                card = self._cards.get(entry["uid"])
                if card is not None:
                    card.update_remaining(rem)
            if expired:
                for entry in expired:
                    if not entry["done"]:
                        entry["done"] = True
                        entry["req"]["holder"]["approved"] = False
                        entry["req"]["holder"]["reason"] = "timeout"
                        entry["req"]["done"].set()
                self._entries = [e for e in self._entries if not e["done"]]
                self._rebuild_ui(reposition=False)
                return
            self._progress = min_prog
            if len(self._entries) == 1:
                self.countdown_lbl.setText(f"Auto-cancels in {min_rem:.1f}s")
            else:
                self.countdown_lbl.setText(f"Next timeout in {min_rem:.1f}s · Click individual items or batch below")
            self.update()

        def keyPressEvent(self, ev):
            if not self._entries:
                return
            if ev.key() in (Qt.Key_Return, Qt.Key_Enter):
                # 500 ms grace delay on newest entry prevents accidental Enter-approval while typing
                newest = max(e["created_at"] for e in self._entries)
                if (time.monotonic() - newest) >= 0.5:
                    if len(self._entries) == 1:
                        self._resolve_one(self._entries[0], True, "user_pressed_enter")
                    else:
                        self.resolve_all(True, "user_pressed_enter_all")
            elif ev.key() == Qt.Key_Escape:
                if len(self._entries) == 1:
                    self._resolve_one(self._entries[0], False, "user_pressed_escape")
                else:
                    self.resolve_all(False, "user_pressed_escape_all")

        def mousePressEvent(self, ev):
            if ev.button() == Qt.LeftButton:
                self._drag_offset = ev.globalPosition().toPoint() - self.frameGeometry().topLeft()
                self.setCursor(Qt.ClosedHandCursor)

        def mouseMoveEvent(self, ev):
            if self._drag_offset is not None and (ev.buttons() & Qt.LeftButton):
                self._user_moved = True
                self.move(ev.globalPosition().toPoint() - self._drag_offset)

        def mouseReleaseEvent(self, _ev):
            if self._drag_offset is not None:
                self._drag_offset = None
                self.unsetCursor()

        def paintEvent(self, _ev):
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing)
            m = self._margin
            rect = QRectF(m, m, self.width() - 2 * m, self.height() - 2 * m)
            _paint_glass_panel(p, rect, radius=20.0, accent=QColor(245, 158, 11), amber_edges=True)

            # Sleek bottom countdown bar inside the glass card
            bar_y = rect.bottom() - 5.5
            bar_x = rect.left() + 22.0
            bar_w = rect.width() - 44.0
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(QColor(255, 255, 255, 26)))
            p.drawRoundedRect(QRectF(bar_x, bar_y, bar_w, 2.5), 1.2, 1.2)
            p.setBrush(QBrush(QColor(251, 191, 36, 210)))
            p.drawRoundedRect(QRectF(bar_x, bar_y, bar_w * self._progress, 2.5), 1.2, 1.2)

    # ---- Instantiate Windows & Register HWNDs ----

    bar = GlassCommandBar()
    bar.position_initial()
    pip = GlassPiPWindow()
    pip.position_initial(avoid_rect=bar.geometry())
    approval_tray = GlassApprovalTray()

    bar_hwnd = int(bar.winId())
    pip_hwnd = int(pip.winId())
    _enable_win11_rounded_shadow(bar_hwnd)
    _enable_win11_rounded_shadow(pip_hwnd)
    ex_bar_init = bool(getattr(controller, "exclude_bar_from_capture", controller.exclude_from_capture))
    ex_pip_init = bool(getattr(controller, "exclude_pip_from_capture", False))
    if bar_hwnd:
        _set_capture_excluded(bar_hwnd, ex_bar_init)
        controller._hwnds.add(bar_hwnd)
    if pip_hwnd:
        _set_capture_excluded(pip_hwnd, ex_pip_init)
        controller._hwnds.add(pip_hwnd)
    if hasattr(controller, "_on_hwnds_changed") and controller._on_hwnds_changed:
        controller._on_hwnds_changed(set(controller._hwnds))

    if controller._initial_visible:
        bar.show()

    # ---- 60 Hz Poll Loop (Queue + Coalesced PiP Frames + Smooth Animations) ----

    def _poll() -> None:
        try:
            while True:
                cmd, payload = controller._queue.get_nowait()
                if cmd == "quit":
                    bar.stop_mic()
                    approval_tray.resolve_all(False, "shutdown")
                    pip.hide()
                    bar.hide()
                    app.quit()
                    return
                elif cmd == "toggle_bar":
                    if bar.isVisible():
                        bar.hide()
                    else:
                        bar.show()
                        bar.raise_()
                        bar.activateWindow()
                        bar.input_box.setFocus()
                elif cmd == "set_visible":
                    if payload:
                        bar.show()
                        bar.raise_()
                    else:
                        bar.hide()
                elif cmd == "toggle_pip":
                    if pip.isVisible():
                        pip.hide_pip()
                    else:
                        pip.show_pip()
                elif cmd == "set_pip_visible":
                    if payload:
                        pip.show_pip()
                    else:
                        pip.hide_pip()
                elif cmd == "set_capture_visibility":
                    ex_bar = bool(payload.get("exclude_bar", getattr(controller, "exclude_bar_from_capture", True)))
                    ex_pip = bool(payload.get("exclude_pip", getattr(controller, "exclude_pip_from_capture", False)))
                    controller.exclude_bar_from_capture = ex_bar
                    controller.exclude_from_capture = ex_bar
                    controller.exclude_pip_from_capture = ex_pip
                    if bar_hwnd:
                        _set_capture_excluded(bar_hwnd, ex_bar)
                    if pip_hwnd:
                        _set_capture_excluded(pip_hwnd, ex_pip)
                    if approval_tray._hwnd:
                        _set_capture_excluded(approval_tray._hwnd, ex_bar)
                elif cmd == "pip_update":
                    src = str(payload.get("source_label") or "LIVE BACKGROUND").upper()
                    act_txt = str(payload.get("action_text") or "").strip()
                    pip.title_lbl.setText(src[:120])
                    if act_txt:
                        pip.ticker_lbl.setText(act_txt[:220])
                    pip.canvas.set_frame(
                        image_bytes=payload.get("image_bytes"),
                        cursor_xy=payload.get("cursor_xy"),
                        source_size=payload.get("source_size"),
                        clicked=bool(payload.get("clicked")),
                    )
                    if payload.get("auto_show") and not pip.isVisible():
                        pip.show_pip()
                    hide_ms = int(payload.get("auto_hide_ms", 45000))
                    if controller._pip_visible and hide_ms > 0:
                        pip.schedule_hide(hide_ms)
                elif cmd == "sync":
                    bar.apply_sync(*payload)
                elif cmd == "ai_status":
                    st, txt = payload
                    col = {
                        "running": "#38bdf8",
                        "done": "#4ade80",
                        "error": "#f87171",
                    }.get(st, "#94a3b8")
                    bar.set_status_line(txt, col)
                elif cmd == "confirm":
                    approval_tray.add_request(payload)
                elif cmd == "tray_status":
                    if embedded_tray[0] is None:
                        try:
                            from .tray_ui import PrismTrayWidget

                            embedded_tray[0] = PrismTrayWidget(
                                on_command=getattr(controller, "_on_tray_command", None)
                            )
                        except Exception:
                            embedded_tray[0] = False
                    if embedded_tray[0] not in (None, False):
                        embedded_tray[0].update_status(payload)
                elif cmd == "mic_ready":
                    bar.mic_btn.set_listening(True)
                    bar.set_status_line(
                        "Mic ON — speak anytime to steer hands-free (click mic to stop)", "#38bdf8"
                    )
                elif cmd == "mic_partial":
                    part = str(payload or "").strip()
                    if part and bar.mic_btn._listening:
                        bar.set_status_line(f'Hearing: "{part}"', "#7dd3fc")
                elif cmd == "mic_final":
                    heard = str(payload or "").strip()
                    if heard:
                        suffix = "  •  Mic ON" if bar.mic_btn._listening else ""
                        bar.set_status_line(f'Voice sent: "{heard}"{suffix}', "#4ade80")
                        if controller._on_user_message:
                            controller._on_user_message(heard, "voice")
                elif cmd == "mic_error":
                    msg = str(payload or "Microphone error").strip()
                    bar._mic_last_error = msg
                    bar.set_status_line(msg, "#f87171")
                elif cmd == "mic_stopped":
                    bar.mic_btn.set_listening(False)
                    if not bar._mic_last_error:
                        bar.set_status_line("Mic off.", "#94a3b8")
        except queue.Empty:
            pass

        # Drain 1-slot coalesced live video frame (zero backpressure, 60 Hz)
        latest = None
        with controller._pip_frame_lock:
            if controller._pip_latest_frame is not None:
                latest = controller._pip_latest_frame
                controller._pip_latest_frame = None
        if latest is not None:
            if latest.get("auto_show") and not pip.isVisible():
                pip.show_pip()
            if pip.isVisible() and latest.get("image_bytes"):
                if latest.get("source_label"):
                    pip.title_lbl.setText(str(latest["source_label"]).upper()[:120])
                pip.canvas.set_frame(
                    image_bytes=latest["image_bytes"],
                    cursor_xy=latest.get("cursor_xy"),
                    source_size=latest.get("source_size"),
                    clicked=bool(latest.get("clicked")),
                )

        # Smooth subtle pulse & waveform animation ticks
        if bar.isVisible():
            bar.mode_pill.tick()
            bar.mic_btn.tick()
        if pip.isVisible():
            pip.tick()

    embedded_tray: list[Any] = [None]
    timer = QTimer()
    timer.timeout.connect(_poll)
    timer.start(16)

    controller._running = True
    controller._ready.set()
    try:
        app.exec()
    finally:
        bar.stop_mic()
        timer.stop()
        if embedded_tray[0] not in (None, False):
            try:
                embedded_tray[0].hide()
            except Exception:
                pass
        try:
            approval_tray.resolve_all(False, "shutdown")
            approval_tray.close()
            pip.close()
            bar.close()
            approval_tray.deleteLater()
            pip.deleteLater()
            bar.deleteLater()
            app.processEvents()
        except Exception:
            pass


def run_glass_subprocess_bridge(controller: Any) -> None:
    """Spawn PySide6 Liquid Glass UI in a dedicated main-thread subprocess (zero GIL lag, exit code 0)."""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    ex_bar = bool(getattr(controller, "exclude_bar_from_capture", controller.exclude_from_capture))
    ex_pip = bool(getattr(controller, "exclude_pip_from_capture", False))
    cmd, env = direct_python_command([
        "-u",
        "-m",
        "prismdesk.glass_ui",
        "--exclude-capture",
        "1" if ex_bar else "0",
        "--exclude-pip-capture",
        "1" if ex_pip else "0",
        "--initial-visible",
        "1" if controller._initial_visible else "0",
    ])
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        text=True,
        encoding="utf-8",
        bufsize=1,
        creationflags=creationflags,
    )
    assign_child_to_job(proc)
    assert proc.stdin is not None and proc.stdout is not None

    confirm_waiters: dict[str, dict[str, Any]] = {}
    confirm_lock = threading.Lock()
    stop_evt = threading.Event()
    ready_evt = threading.Event()

    def _emit_to_child(msg: dict[str, Any]) -> bool:
        if proc.poll() is not None or proc.stdin is None:
            return False
        try:
            proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            return True
        except Exception:
            return False

    def _stdout_reader() -> None:
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                etype = ev.get("event")
                if etype == "ready":
                    with controller._hwnds_lock:
                        for h in ev.get("hwnds") or []:
                            controller._hwnds.add(int(h))
                    ready_evt.set()
                elif etype == "hwnds":
                    with controller._hwnds_lock:
                        controller._hwnds.clear()
                        for h in ev.get("hwnds") or []:
                            controller._hwnds.add(int(h))
                elif etype == "pip_visible":
                    controller._pip_visible = bool(ev.get("visible"))
                elif etype == "toggle_mode":
                    if controller._on_toggle_mode:
                        controller._on_toggle_mode(ev.get("mode", "supervised"))
                elif etype == "set_speed":
                    if controller._on_set_speed:
                        controller._on_set_speed(ev.get("speed", "balanced"))
                elif etype == "toggle_pause":
                    if controller._on_toggle_pause:
                        controller._on_toggle_pause()
                elif etype == "clear_overlays":
                    if controller._on_clear_overlays:
                        controller._on_clear_overlays()
                elif etype == "user_message":
                    if controller._on_user_message:
                        controller._on_user_message(str(ev.get("text", "")), str(ev.get("source", "typed")))
                elif etype == "stop_ai":
                    if controller._on_stop_ai:
                        controller._on_stop_ai()
                elif etype == "tray_command":
                    cmd_str = str(ev.get("command") or "").strip()
                    if cmd_str in ("pause", "guide", "toggle_bar"):
                        cb = getattr(controller, "_on_tray_command", None)
                        if cb:
                            cb(cmd_str)
                elif etype == "confirm_done":
                    cid = str(ev.get("id", ""))
                    with confirm_lock:
                        req = confirm_waiters.pop(cid, None)
                    if req is not None:
                        with req["lock"]:
                            if not req["done"].is_set():
                                req["holder"]["approved"] = bool(ev.get("approved"))
                                req["holder"]["reason"] = str(ev.get("reason") or "resolved")
                                req["done"].set()
        finally:
            stop_evt.set()
            ready_evt.set()
            with confirm_lock:
                for req in confirm_waiters.values():
                    with req["lock"]:
                        if not req["done"].is_set():
                            req["holder"]["approved"] = False
                            req["holder"]["reason"] = "ui_closed"
                            req["done"].set()
                confirm_waiters.clear()

    reader = threading.Thread(target=_stdout_reader, name="prismdesk-glass-reader", daemon=True)
    reader.start()

    if not ready_evt.wait(timeout=5.0) or proc.poll() is not None:
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        reader.join(timeout=1.0)
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
        raise RuntimeError("Glass Qt6 UI subprocess failed to initialize.")

    controller._running = True
    controller._ready.set()

    try:
        while not stop_evt.is_set() and proc.poll() is None:
            # 1. Drain control commands
            drained_any = False
            while True:
                try:
                    cmd_name, payload = controller._queue.get_nowait()
                except queue.Empty:
                    break
                drained_any = True
                if cmd_name == "quit":
                    _emit_to_child({"cmd": "quit"})
                    stop_evt.set()
                    break
                elif cmd_name in ("toggle_bar", "toggle_pip"):
                    _emit_to_child({"cmd": cmd_name})
                elif cmd_name in ("set_visible", "set_pip_visible"):
                    _emit_to_child({"cmd": cmd_name, "value": bool(payload)})
                elif cmd_name == "set_capture_visibility":
                    _emit_to_child(
                        {
                            "cmd": "set_capture_visibility",
                            "exclude_bar": bool(payload.get("exclude_bar", True)),
                            "exclude_pip": bool(payload.get("exclude_pip", False)),
                        }
                    )
                elif cmd_name == "sync":
                    snap, speed = payload
                    _emit_to_child({"cmd": "sync", "snap": snap.to_dict(), "speed": speed})
                elif cmd_name == "ai_status":
                    st, txt = payload
                    _emit_to_child({"cmd": "ai_status", "state": st, "text": txt})
                elif cmd_name == "tray_status":
                    _emit_to_child({"cmd": "tray_status", "status": payload})
                elif cmd_name == "pip_update":
                    img_b = payload.get("image_bytes")
                    _emit_to_child(
                        {
                            "cmd": "pip_update",
                            "image_b64": base64.b64encode(img_b).decode("ascii") if img_b else None,
                            "source_label": payload.get("source_label"),
                            "action_text": payload.get("action_text"),
                            "cursor_xy": list(payload["cursor_xy"]) if payload.get("cursor_xy") else None,
                            "source_size": list(payload["source_size"]) if payload.get("source_size") else None,
                            "clicked": bool(payload.get("clicked")),
                            "auto_show": bool(payload.get("auto_show")),
                            "auto_hide_ms": int(payload.get("auto_hide_ms", 45000)),
                        }
                    )
                elif cmd_name == "confirm":
                    cid = uuid.uuid4().hex[:10]
                    with confirm_lock:
                        confirm_waiters[cid] = payload
                    _emit_to_child(
                        {
                            "cmd": "confirm",
                            "id": cid,
                            "title": payload["title"],
                            "description": payload["description"],
                            "agent_id": payload.get("agent_id"),
                            "px": payload.get("px"),
                            "py": payload.get("py"),
                            "timeout_ms": int(payload["timeout_ms"]),
                        }
                    )

            if stop_evt.is_set():
                break

            # 2. Drain coalesced 1-slot live video frame (zero backpressure)
            latest = None
            with controller._pip_frame_lock:
                if controller._pip_latest_frame is not None:
                    latest = controller._pip_latest_frame
                    controller._pip_latest_frame = None
            if latest is not None and latest.get("image_bytes"):
                drained_any = True
                _emit_to_child(
                    {
                        "cmd": "pip_stream_frame",
                        "image_b64": base64.b64encode(latest["image_bytes"]).decode("ascii"),
                        "source_label": latest.get("source_label"),
                        "cursor_xy": list(latest["cursor_xy"]) if latest.get("cursor_xy") else None,
                        "source_size": list(latest["source_size"]) if latest.get("source_size") else None,
                        "clicked": bool(latest.get("clicked")),
                        "auto_show": bool(latest.get("auto_show")),
                    }
                )

            if not drained_any:
                time.sleep(0.014)
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        reader.join(timeout=1.0)
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass


def _run_subprocess_main() -> None:
    """Entry point when launched as `python -m prismdesk.glass_ui` on its own OS main thread."""
    import argparse

    from . import ensure_dpi_aware

    ensure_dpi_aware()
    parser = argparse.ArgumentParser()
    parser.add_argument("--exclude-capture", default="1")
    parser.add_argument("--exclude-pip-capture", default="0")
    parser.add_argument("--initial-visible", default="0")
    ns = parser.parse_args()

    out_lock = threading.Lock()

    def _send(obj: dict[str, Any]) -> None:
        with out_lock:
            sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
            sys.stdout.flush()

    class _LocalProxyController:
        def __init__(self) -> None:
            self.exclude_from_capture = ns.exclude_capture == "1"
            self.exclude_bar_from_capture = ns.exclude_capture == "1"
            self.exclude_pip_from_capture = ns.exclude_pip_capture == "1"
            self._initial_visible = ns.initial_visible == "1"
            self._queue: queue.Queue[tuple[str, Any]] = queue.Queue()
            self._pip_frame_lock = threading.Lock()
            self._pip_latest_frame: dict[str, Any] | None = None
            self._hwnds: set[int] = set()
            self._mode: ControlMode = "supervised"
            self._speed: CursorSpeedPreset = "balanced"
            self._pip_visible: bool = False
            self._running: bool = False
            self._ready = threading.Event()
            self._on_toggle_mode = lambda m: _send({"event": "toggle_mode", "mode": m})
            self._on_set_speed = lambda s: _send({"event": "set_speed", "speed": s})
            self._on_toggle_pause = lambda: _send({"event": "toggle_pause"})
            self._on_clear_overlays = lambda: _send({"event": "clear_overlays"})
            self._on_user_message = lambda t, src: _send({"event": "user_message", "text": t, "source": src})
            self._on_stop_ai = lambda: _send({"event": "stop_ai"})
            self._on_tray_command = lambda cmd: _send({"event": "tray_command", "command": cmd})
            self._on_hwnds_changed = lambda hs: _send({"event": "hwnds", "hwnds": sorted(hs)})
            self._on_pip_visible_changed = lambda v: _send({"event": "pip_visible", "visible": bool(v)})

    proxy = _LocalProxyController()

    def _stdin_pump() -> None:
        try:
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                c = msg.get("cmd")
                if c == "quit":
                    proxy._queue.put(("quit", None))
                    return
                elif c in ("toggle_bar", "toggle_pip"):
                    proxy._queue.put((c, None))
                elif c in ("set_visible", "set_pip_visible"):
                    proxy._queue.put((c, bool(msg.get("value"))))
                elif c == "set_capture_visibility":
                    proxy._queue.put(
                        (
                            "set_capture_visibility",
                            {
                                "exclude_bar": bool(msg.get("exclude_bar", True)),
                                "exclude_pip": bool(msg.get("exclude_pip", False)),
                            },
                        )
                    )
                elif c == "sync":
                    sd = msg.get("snap") or {}
                    snap = SafetySnapshot(
                        mode=sd.get("mode", "supervised"),
                        paused=bool(sd.get("paused", False)),
                        pause_reason=sd.get("pause_reason"),
                        active_batch=bool(sd.get("active_batch", False)),
                        hooks_running=bool(sd.get("hooks_running", False)),
                        keep_awake=bool(sd.get("keep_awake", False)),
                        pending_user_messages=int(sd.get("pending_user_messages", 0)),
                        last_interrupt_at=sd.get("last_interrupt_at"),
                    )
                    proxy._mode = snap.mode
                    proxy._speed = msg.get("speed", "balanced")
                    proxy._queue.put(("sync", (snap, proxy._speed)))
                elif c == "ai_status":
                    proxy._queue.put(("ai_status", (msg.get("state", "idle"), msg.get("text", ""))))
                elif c == "tray_status":
                    proxy._queue.put(("tray_status", msg.get("status") or {}))
                elif c == "pip_update":
                    b64 = msg.get("image_b64")
                    img_b = base64.b64decode(b64) if b64 else None
                    cxy = tuple(msg["cursor_xy"]) if msg.get("cursor_xy") else None
                    ssz = tuple(msg["source_size"]) if msg.get("source_size") else None
                    proxy._queue.put(
                        (
                            "pip_update",
                            {
                                "image_bytes": img_b,
                                "source_label": msg.get("source_label"),
                                "action_text": msg.get("action_text"),
                                "cursor_xy": cxy,
                                "source_size": ssz,
                                "clicked": bool(msg.get("clicked")),
                                "auto_show": bool(msg.get("auto_show")),
                                "auto_hide_ms": int(msg.get("auto_hide_ms", 45000)),
                            },
                        )
                    )
                elif c == "pip_stream_frame":
                    b64 = msg.get("image_b64")
                    if b64:
                        img_b = base64.b64decode(b64)
                        cxy = tuple(msg["cursor_xy"]) if msg.get("cursor_xy") else None
                        ssz = tuple(msg["source_size"]) if msg.get("source_size") else None
                        with proxy._pip_frame_lock:
                            proxy._pip_latest_frame = {
                                "image_bytes": img_b,
                                "source_label": msg.get("source_label"),
                                "cursor_xy": cxy,
                                "source_size": ssz,
                                "clicked": bool(msg.get("clicked")),
                                "auto_show": bool(msg.get("auto_show")),
                            }
                elif c == "confirm":
                    cid = str(msg.get("id", ""))
                    done = threading.Event()
                    holder: dict[str, Any] = {"approved": False, "reason": "timeout"}

                    def _wait_and_report(c_id=cid, ev_done=done, h=holder):
                        ev_done.wait()
                        _send(
                            {
                                "event": "confirm_done",
                                "id": c_id,
                                "approved": bool(h.get("approved")),
                                "reason": str(h.get("reason") or "resolved"),
                            }
                        )

                    threading.Thread(target=_wait_and_report, daemon=True).start()
                    proxy._queue.put(
                        (
                            "confirm",
                            {
                                "title": msg.get("title", ""),
                                "description": msg.get("description", ""),
                                "agent_id": msg.get("agent_id"),
                                "px": msg.get("px"),
                                "py": msg.get("py"),
                                "timeout_ms": int(msg.get("timeout_ms", 15000)),
                                "done": done,
                                "holder": holder,
                            },
                        )
                    )
        finally:
            proxy._queue.put(("quit", None))

    def _notify_ready() -> None:
        if proxy._ready.wait(timeout=12.0):
            _send({"event": "ready", "hwnds": sorted(proxy._hwnds)})
            # Start stdin pump ONLY after Qt + all imports finish initializing to avoid
            # Windows synchronous pipe lock contention during startup.
            threading.Thread(target=_stdin_pump, daemon=True).start()

    threading.Thread(target=_notify_ready, daemon=True).start()
    run_glass_qt_session(proxy)


if __name__ == "__main__":
    _run_subprocess_main()
