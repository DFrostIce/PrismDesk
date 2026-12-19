"""DPI-aware multi-monitor canonical coordinate space and Win32 SendInput mapping."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import math
import os
import sys
from dataclasses import dataclass
from typing import Any

from . import ensure_dpi_aware

# System metrics constants
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

MONITORINFOF_PRIMARY = 0x00000001
MDT_EFFECTIVE_DPI = 0

MAX_CANONICAL_PIXELS = 8_000_000


def get_default_max_dim() -> int:
    """Read default canonical max dimension from PRISMDESK_MAX_DIM (default 1920)."""
    raw = os.environ.get("PRISMDESK_MAX_DIM", "1920")
    try:
        val = int(raw)
        return val if val >= 0 else 1920
    except ValueError:
        return 1920


DEFAULT_MAX_DIM: int = get_default_max_dim()


@dataclass(frozen=True)
class VirtualDesktop:
    """Bounding box of the entire Windows virtual desktop in physical pixels."""

    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    def to_dict(self) -> dict[str, int]:
        return {
            "left": self.left,
            "top": self.top,
            "width": self.width,
            "height": self.height,
        }


@dataclass(frozen=True)
class MonitorInfo:
    """Physical geometry and DPI info for a single Windows display."""

    index: int
    name: str
    is_primary: bool
    left: int
    top: int
    width: int
    height: int
    dpi_x: int = 96
    dpi_y: int = 96

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    @property
    def scale(self) -> float:
        return round(self.dpi_x / 96.0, 3)

    def to_dict(self, coord_space: CoordSpace | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {
            "index": self.index,
            "name": self.name,
            "is_primary": self.is_primary,
            "physical_rect": {
                "x": self.left,
                "y": self.top,
                "width": self.width,
                "height": self.height,
            },
            "dpi": self.dpi_x,
            "scale": self.scale,
        }
        if coord_space is not None:
            data["rect"] = physical_rect_to_canonical(
                coord_space, self.left, self.top, self.right, self.bottom
            )
        return data


@dataclass(frozen=True)
class CoordSpace:
    """Bijective mapping between canonical screenshot pixels and physical desktop pixels."""

    origin_x: int
    origin_y: int
    physical_width: int
    physical_height: int
    canonical_width: int
    canonical_height: int
    scale_x: float
    scale_y: float
    virtual_desktop: VirtualDesktop
    monitor_index: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "canonical_width": self.canonical_width,
            "canonical_height": self.canonical_height,
            "physical_origin": {"x": self.origin_x, "y": self.origin_y},
            "physical_width": self.physical_width,
            "physical_height": self.physical_height,
            "scale_x": round(self.scale_x, 6),
            "scale_y": round(self.scale_y, 6),
            "monitor_index": self.monitor_index,
        }


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", wt.DWORD),
        ("szDevice", wt.WCHAR * 32),
    ]


def get_virtual_desktop() -> VirtualDesktop:
    """Return the full Windows virtual screen bounding box in physical pixels."""
    ensure_dpi_aware()
    if sys.platform != "win32":
        return VirtualDesktop(0, 0, 1920, 1080)
    user32 = ctypes.windll.user32
    left = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    top = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    width = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    height = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    if width <= 0 or height <= 0:
        width = max(int(user32.GetSystemMetrics(0)), 1)
        height = max(int(user32.GetSystemMetrics(1)), 1)
        left, top = 0, 0
    return VirtualDesktop(left=left, top=top, width=width, height=height)


def list_monitors() -> list[MonitorInfo]:
    """Enumerate all active Windows monitors with physical rects and per-monitor DPI."""
    ensure_dpi_aware()
    if sys.platform != "win32":
        return [MonitorInfo(0, "DISPLAY0", True, 0, 0, 1920, 1080, 96, 96)]

    user32 = ctypes.windll.user32
    user32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.c_void_p]
    user32.GetMonitorInfoW.restype = wt.BOOL
    shcore = None
    try:
        shcore = ctypes.windll.shcore
        shcore.GetDpiForMonitor.argtypes = [
            wt.HMONITOR, ctypes.c_int, ctypes.POINTER(wt.UINT), ctypes.POINTER(wt.UINT)
        ]
        shcore.GetDpiForMonitor.restype = ctypes.c_long
    except Exception:
        shcore = None

    raw_monitors: list[tuple[int, str, bool, int, int, int, int, int, int]] = []

    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM
    )

    def _callback(hmonitor, _hdc, _lprect, _lparam):
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            r = info.rcMonitor
            w = max(int(r.right - r.left), 1)
            h = max(int(r.bottom - r.top), 1)
            is_primary = bool(info.dwFlags & MONITORINFOF_PRIMARY)
            dpi_x, dpi_y = 96, 96
            if shcore is not None:
                dx = wt.UINT(96)
                dy = wt.UINT(96)
                try:
                    hr = shcore.GetDpiForMonitor(
                        hmonitor, MDT_EFFECTIVE_DPI, ctypes.byref(dx), ctypes.byref(dy)
                    )
                    if hr == 0 and dx.value > 0 and dy.value > 0:
                        dpi_x, dpi_y = int(dx.value), int(dy.value)
                except Exception:
                    pass
            raw_monitors.append(
                (
                    len(raw_monitors),
                    info.szDevice.rstrip("\x00"),
                    is_primary,
                    int(r.left),
                    int(r.top),
                    w,
                    h,
                    dpi_x,
                    dpi_y,
                )
            )
        return True

    cb = MONITORENUMPROC(_callback)
    user32.EnumDisplayMonitors(None, None, cb, 0)

    # Sort deterministically: primary first (index 0), then left-to-right, top-to-bottom.
    raw_monitors.sort(key=lambda m: (not m[2], m[3], m[4]))
    monitors: list[MonitorInfo] = []
    for idx, (_orig_i, name, is_primary, left, top, w, h, dpi_x, dpi_y) in enumerate(
        raw_monitors
    ):
        monitors.append(
            MonitorInfo(
                index=idx,
                name=name or f"DISPLAY{idx + 1}",
                is_primary=is_primary,
                left=left,
                top=top,
                width=w,
                height=h,
                dpi_x=dpi_x,
                dpi_y=dpi_y,
            )
        )

    if not monitors:
        vd = get_virtual_desktop()
        monitors.append(
            MonitorInfo(0, "DISPLAY1", True, vd.left, vd.top, vd.width, vd.height, 96, 96)
        )
    return monitors


def compute_coord_space(
    monitors: list[MonitorInfo],
    virtual_desktop: VirtualDesktop,
    monitor_index: int | None = None,
    max_dim: int = DEFAULT_MAX_DIM,
    max_pixels: int = MAX_CANONICAL_PIXELS,
) -> CoordSpace:
    """Build a CoordSpace for the full virtual desktop or a specific monitor index."""
    if monitor_index is not None:
        if monitor_index < 0 or monitor_index >= len(monitors):
            raise ValueError(
                f"Invalid monitor index {monitor_index}; available monitors: 0..{len(monitors) - 1}"
            )
        m = monitors[monitor_index]
        origin_x, origin_y = m.left, m.top
        phys_w, phys_h = m.width, m.height
    else:
        origin_x, origin_y = virtual_desktop.left, virtual_desktop.top
        phys_w, phys_h = virtual_desktop.width, virtual_desktop.height

    scale = 1.0
    if max_dim > 0 and max(phys_w, phys_h) > max_dim:
        scale = min(scale, max_dim / float(max(phys_w, phys_h)))
    if max_pixels > 0 and (phys_w * scale) * (phys_h * scale) > max_pixels:
        scale = min(scale, math.sqrt(max_pixels / float(phys_w * phys_h)))

    canon_w = max(1, int(round(phys_w * scale)))
    canon_h = max(1, int(round(phys_h * scale)))

    return CoordSpace(
        origin_x=origin_x,
        origin_y=origin_y,
        physical_width=phys_w,
        physical_height=phys_h,
        canonical_width=canon_w,
        canonical_height=canon_h,
        scale_x=phys_w / float(canon_w),
        scale_y=phys_h / float(canon_h),
        virtual_desktop=virtual_desktop,
        monitor_index=monitor_index,
    )


def canonical_to_physical(cs: CoordSpace, cx: float, cy: float) -> tuple[int, int]:
    """Convert canonical screenshot (cx, cy) to clamped physical desktop (px, py)."""
    # Map pixel center (cx + 0.5) to physical pixel center to minimize rounding drift.
    px = cs.origin_x + int(math.floor((cx + 0.5) * cs.scale_x))
    py = cs.origin_y + int(math.floor((cy + 0.5) * cs.scale_y))
    px = max(cs.origin_x, min(cs.origin_x + cs.physical_width - 1, px))
    py = max(cs.origin_y, min(cs.origin_y + cs.physical_height - 1, py))
    return px, py


def physical_to_canonical(cs: CoordSpace, px: float, py: float) -> tuple[int, int]:
    """Convert physical desktop (px, py) to canonical screenshot (cx, cy)."""
    cx = int(math.floor((px - cs.origin_x + 0.5) / cs.scale_x))
    cy = int(math.floor((py - cs.origin_y + 0.5) / cs.scale_y))
    cx = max(0, min(cs.canonical_width - 1, cx))
    cy = max(0, min(cs.canonical_height - 1, cy))
    return cx, cy


def physical_rect_to_canonical(
    cs: CoordSpace, left: int, top: int, right: int, bottom: int
) -> dict[str, Any]:
    """Convert a physical (left, top, right, bottom) rectangle to canonical rect + center."""
    cx1 = int(round((left - cs.origin_x) / cs.scale_x))
    cy1 = int(round((top - cs.origin_y) / cs.scale_y))
    cx2 = int(round((right - cs.origin_x) / cs.scale_x))
    cy2 = int(round((bottom - cs.origin_y) / cs.scale_y))
    w = max(0, cx2 - cx1)
    h = max(0, cy2 - cy1)
    return {
        "x": cx1,
        "y": cy1,
        "width": w,
        "height": h,
        "center": {"x": cx1 + w // 2, "y": cy1 + h // 2},
    }


def physical_to_sendinput_abs(vd: VirtualDesktop, px: int, py: int) -> tuple[int, int]:
    """Convert physical desktop (px, py) to SendInput MOUSEEVENTF_VIRTUALDESK (0..65535).

    Windows maps SendInput absolute coordinates back to pixels via:
        px = vleft + floor(dx * vwidth / 65536)
    Targeting the pixel center `(px - vleft + 0.5) * 65536 / vwidth` avoids off-by-one drift.
    """
    clamped_x = max(vd.left, min(vd.right - 1, px))
    clamped_y = max(vd.top, min(vd.bottom - 1, py))
    dx = int(((clamped_x - vd.left) + 0.5) * 65536.0 / max(vd.width, 1))
    dy = int(((clamped_y - vd.top) + 0.5) * 65536.0 / max(vd.height, 1))
    dx = max(0, min(65535, dx))
    dy = max(0, min(65535, dy))
    return dx, dy
