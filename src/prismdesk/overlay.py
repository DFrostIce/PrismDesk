"""Click-through Win32 layered screen overlay (floating HUD pill, click ripples, cursor aura, annotations)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import math
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from . import ensure_dpi_aware
from .coords import CoordSpace, VirtualDesktop, canonical_to_physical, get_virtual_desktop, list_monitors

WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4

WM_QUIT = 0x0012
WM_USER = 0x0400
WM_PD_REDRAW = WM_USER + 1
WM_PD_AFFINITY = WM_USER + 2
WM_TIMER = 0x0113

CAPTURE_VISIBLE_DEFAULT = "pip"
_CAPTURE_VISIBLE_SURFACES = ("canvas", "hud", "bar", "pip")


def parse_capture_visible(
    spec: str | list[str] | dict[str, bool] | None,
    *,
    include_overlay_in_capture: bool = False,
) -> dict[str, bool]:
    """Parse per-surface screenshot/recording visibility specification.

    Surfaces:
      - ``canvas``: on-screen drawings (``overlay_draw``), AI cursor halo/trail, click ripples
      - ``hud``: floating top status HUD pill (AI ACTIVE / PAUSED / HANDS-FREE)
      - ``bar``: Floating Command Bar (``Ctrl+Alt+Space``) and Allow/Cancel confirmation dialogs
      - ``pip``: Live Picture-in-Picture preview viewport

    Shortcuts:
      - ``none``: hide all surfaces from screenshots & screen recordings (WDA_EXCLUDEFROMCAPTURE)
      - ``all``: make all surfaces visible in screenshots & screen recordings
      - ``overlay``: shorthand for ``canvas,hud``

    Default when omitted: ``{"canvas": False, "hud": False, "bar": False, "pip": True}``
    (or all ``True`` if ``include_overlay_in_capture=True``).
    """
    if isinstance(spec, dict):
        base = parse_capture_visible(None, include_overlay_in_capture=include_overlay_in_capture)
        for k, v in spec.items():
            key = str(k).strip().lower()
            if key not in _CAPTURE_VISIBLE_SURFACES:
                raise ValueError(
                    f"Unknown capture_visible surface {k!r}; expected one of {', '.join(_CAPTURE_VISIBLE_SURFACES)}"
                )
            base[key] = bool(v)
        return base

    if spec is None or (isinstance(spec, str) and not spec.strip()):
        if include_overlay_in_capture:
            return {k: True for k in _CAPTURE_VISIBLE_SURFACES}
        return {"canvas": False, "hud": False, "bar": False, "pip": True}

    raw_tokens = spec.split(",") if isinstance(spec, str) else list(spec)
    tokens = [str(t).strip().lower() for t in raw_tokens if str(t).strip()]
    if not tokens:
        return {"canvas": False, "hud": False, "bar": False, "pip": True}

    out = {k: False for k in _CAPTURE_VISIBLE_SURFACES}
    for tok in tokens:
        if tok == "none":
            for k in _CAPTURE_VISIBLE_SURFACES:
                out[k] = False
        elif tok == "all":
            for k in _CAPTURE_VISIBLE_SURFACES:
                out[k] = True
        elif tok == "overlay":
            out["canvas"] = True
            out["hud"] = True
        elif tok in _CAPTURE_VISIBLE_SURFACES:
            out[tok] = True
        else:
            raise ValueError(
                f"Invalid capture_visible token {tok!r}. "
                "Valid values: none, all, overlay, canvas, hud, bar, pip."
            )
    return out

ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
DIB_RGB_COLORS = 0
BI_RGB = 0
WDA_EXCLUDEFROMCAPTURE = 0x00000011

LRESULT = ctypes.c_ssize_t
# ctypes.WINFUNCTYPE is Windows-only; CFUNCTYPE keeps this module importable elsewhere (tests).
_WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
WNDPROC = _WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

NAMED_COLORS: dict[str, tuple[int, int, int]] = {
    "cyan": (103, 232, 249),     # Ice Cyan (PrismDesk primary)
    "blue": (96, 165, 250),      # Electric Sky
    "green": (94, 234, 212),     # Aurora Mint
    "yellow": (252, 211, 77),    # Crystal Gold
    "orange": (251, 146, 60),    # Solar Amber
    "red": (248, 113, 113),      # Coral Red
    "purple": (192, 132, 252),   # Prism Violet
    "pink": (244, 114, 182),     # Solar Rose
    "white": (240, 249, 255),    # Crystal White
    "black": (12, 16, 28),       # Deep Obsidian
    "gray": (148, 163, 184),
    "primary": (103, 232, 249),
    "secondary": (192, 132, 252),
}

# Luminous Aurora Refraction spectral stops (lifted from PrismDesk crystal logo)
AURORA_CYAN = (103, 232, 249)
AURORA_MINT = (94, 234, 212)
AURORA_WHITE = (240, 249, 255)
AURORA_VIOLET = (167, 139, 250)
AURORA_INDIGO = (129, 140, 248)


def parse_color(color: str | None, alpha: int = 230) -> tuple[int, int, int, int]:
    """Parse a named color or '#RRGGBB' hex string into an RGBA tuple."""
    if not color:
        return (56, 189, 248, alpha)
    c = color.strip().lower()
    if c in NAMED_COLORS:
        r, g, b = NAMED_COLORS[c]
        return (r, g, b, alpha)
    if c.startswith("#") and len(c) in (7, 9):
        try:
            r = int(c[1:3], 16)
            g = int(c[3:5], 16)
            b = int(c[5:7], 16)
            a = int(c[7:9], 16) if len(c) == 9 else alpha
            return (r, g, b, a)
        except ValueError:
            pass
    return (0, 212, 255, alpha)


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HANDLE),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HANDLE),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HANDLE),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wt.DWORD * 3),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


@dataclass
class AnnotationItem:
    id: str
    kind: str  # box, arrow, line, circle, label, highlight
    coords: dict[str, int]  # physical desktop coordinates
    color: str = "cyan"
    label: str = ""
    thickness: int = 3
    expires_at: float | None = None


TRAIL_LIFETIME_S = 0.16


AGENT_PALETTE: tuple[str, ...] = ("cyan", "purple", "green", "pink", "yellow", "blue")


def pick_agent_color(agent_id: str) -> str:
    """Deterministically map an agent/session ID to a Liquid Glass accent color."""
    if not agent_id:
        return "cyan"
    h = 0
    for ch in str(agent_id):
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    return AGENT_PALETTE[h % len(AGENT_PALETTE)]


@dataclass
class ClickRipple:
    px: int
    py: int
    button: str
    started_at: float = field(default_factory=time.monotonic)
    duration_s: float = 0.28
    color: str | None = None


@dataclass
class CursorTrailPoint:
    px: int
    py: int
    ts: float = field(default_factory=time.monotonic)


@dataclass
class AICursorState:
    px: int
    py: int
    active: bool = True
    mode: str = "acting"
    ended_at: float | None = None
    fade_s: float = 0.16


@dataclass
class AgentCursorState:
    agent_id: str
    px: int
    py: int
    color: str = "cyan"
    label: str = ""
    active: bool = True
    updated_at: float = field(default_factory=time.monotonic)
    ended_at: float | None = None
    idle_ttl_s: float = 4.0
    fade_s: float = 0.25


@lru_cache(maxsize=16)
def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    fonts_dir = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")
    candidates = (
        [os.path.join(fonts_dir, "segoeuib.ttf"), os.path.join(fonts_dir, "arialbd.ttf")]
        if bold
        else [os.path.join(fonts_dir, "segoeui.ttf"), os.path.join(fonts_dir, "arial.ttf")]
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _rgba_to_premultiplied_bgra(img: Image.Image) -> np.ndarray:
    """Convert PIL RGBA image into premultiplied BGRA byte array for UpdateLayeredWindow."""
    if img.mode != "RGBA":
        img = img.convert("RGBA")
    arr = np.asarray(img, dtype=np.uint8)
    alpha = arr[..., 3:4].astype(np.uint16)
    rgb_pre = ((arr[..., :3].astype(np.uint16) * alpha + 127) // 255).astype(np.uint8)
    bgra = np.empty_like(arr)
    bgra[..., 0] = rgb_pre[..., 2]
    bgra[..., 1] = rgb_pre[..., 1]
    bgra[..., 2] = rgb_pre[..., 0]
    bgra[..., 3] = arr[..., 3]
    return np.ascontiguousarray(bgra)


def _draw_mini_prism_emblem(canvas: Image.Image, cx: int, cy: int, radius: int) -> None:
    """Alpha-composite a faceted luminous crystal prism triangle (matching the PrismDesk logo)."""
    r = max(5, int(radius))
    pad = max(4, r // 2)
    sz = 2 * (r + pad) + 2
    layer = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    mc = r + pad

    top = (mc, mc - r)
    bl = (mc - int(round(r * 0.96)), mc + int(round(r * 0.78)))
    br = (mc + int(round(r * 0.96)), mc + int(round(r * 0.78)))
    mid = (mc, mc + int(round(r * 0.22)))

    # Soft outer prismatic glow
    d.ellipse((mc - r - 2, mc - r - 2, mc + r + 2, mc + r + 2), fill=(103, 232, 249, 44))
    # Faceted crystal planes: left ice-cyan, right amethyst-violet, base aurora-mint
    d.polygon([top, bl, mid], fill=(103, 232, 249, 215))
    d.polygon([top, br, mid], fill=(167, 139, 250, 215))
    d.polygon([bl, br, mid], fill=(94, 234, 212, 200))
    # Specular white inner ridge highlight
    d.line([top, mid], fill=(248, 250, 252, 235), width=max(1, r // 7))
    d.line([mid, bl], fill=(186, 230, 253, 180), width=max(1, r // 9))
    d.line([mid, br], fill=(221, 214, 254, 180), width=max(1, r // 9))
    # Crisp crystal rim
    d.polygon([top, br, bl], outline=(240, 249, 255, 245))
    canvas.alpha_composite(layer, (max(0, cx - mc), max(0, cy - mc)))


def render_hud_image(mode: str, detail: str, width: int = 440, height: int = 46) -> Image.Image:
    """Render a crisp 2x-supersampled Luminous Aurora Refraction floating status HUD pill."""
    s = 2
    img = Image.new("RGBA", (width * s, height * s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    if mode == "paused":
        accent = (251, 191, 36, 255)
        rim_left = (245, 158, 11, 215)
        rim_right = (252, 211, 77, 195)
        top_bg = (34, 26, 18, 226)
        bot_bg = (16, 12, 10, 240)
        status_label = "Paused"
    elif mode == "stopped":
        accent = (248, 113, 113, 255)
        rim_left = (248, 113, 113, 220)
        rim_right = (244, 114, 182, 195)
        top_bg = (36, 18, 24, 226)
        bot_bg = (18, 10, 14, 240)
        status_label = "Stopped"
    elif mode == "hands_free":
        accent = (94, 234, 212, 255)
        rim_left = (94, 234, 212, 215)
        rim_right = (103, 232, 249, 210)
        top_bg = (16, 30, 38, 226)
        bot_bg = (10, 16, 26, 240)
        status_label = "Hands-Free"
    elif mode == "guide":
        accent = (192, 132, 252, 255)
        rim_left = (103, 232, 249, 210)
        rim_right = (192, 132, 252, 225)
        top_bg = (24, 22, 46, 226)
        bot_bg = (12, 12, 28, 240)
        status_label = "Guide"
    else:
        accent = (103, 232, 249, 255)
        rim_left = (103, 232, 249, 215)
        rim_right = (167, 139, 250, 215)
        top_bg = (24, 28, 50, 226)
        bot_bg = (11, 14, 28, 240)
        status_label = "Active"

    pad = 6 * s
    radius = (height * s - 2 * pad) // 2
    _composite_glass_rect(
        img,
        pad,
        pad,
        width * s - pad,
        height * s - pad,
        radius=radius,
        top_rgba=top_bg,
        bot_rgba=bot_bg,
        rim_rgba=rim_left,
        rim_rgba_right=rim_right,
        sheen_top_alpha=30,
        rim_w=max(2, int(round(1.5 * s))),
        ice_rgba=(240, 249, 255, 195),
        aurora_bloom=True,
        shadow_passes=True,
        scale=s,
    )

    # Mini faceted crystal prism emblem on the left
    emblem_cx = pad + 20 * s
    emblem_cy = (height * s) // 2
    _draw_mini_prism_emblem(img, emblem_cx, emblem_cy, radius=8 * s)

    # Glowing status indicator dot on the far right (Concept 3 style)
    dot_cx = width * s - pad - 16 * s
    dot_cy = (height * s) // 2
    dot_l = Image.new("RGBA", (22 * s, 22 * s), (0, 0, 0, 0))
    dd = ImageDraw.Draw(dot_l)
    dc = 11 * s
    dd.ellipse((dc - 8 * s, dc - 8 * s, dc + 8 * s, dc + 8 * s), fill=(accent[0], accent[1], accent[2], 78))
    dd.ellipse((dc - 4 * s, dc - 4 * s, dc + 4 * s, dc + 4 * s), fill=accent)
    dd.ellipse((dc - 2 * s, dc - 2 * s, dc + 2 * s, dc + 2 * s), fill=(248, 250, 252, 220))
    img.alpha_composite(dot_l, (max(0, dot_cx - dc), max(0, dot_cy - dc)))

    font_brand = _load_font(12 * s, bold=True)
    font_reg = _load_font(12 * s, bold=False)

    brand = "PRISMDESK"
    text_x = emblem_cx + 15 * s
    ty_brand = pad + 10 * s
    draw.text((text_x, ty_brand), brand, fill=(248, 250, 252, 252), font=font_brand)
    bbox = draw.textbbox((text_x, ty_brand), brand, font=font_brand)
    sep_x = bbox[2] + 8 * s

    sub_raw = detail.strip() if detail else status_label
    if mode != "acting" and status_label.lower() not in sub_raw.lower():
        sub_full = f"{status_label} · {sub_raw}"
    else:
        sub_full = sub_raw
    max_sub_w = max(40, (dot_cx - 12 * s) - sep_x)
    sub_text = f"·  {sub_full}"
    sb = draw.textbbox((0, 0), sub_text, font=font_reg)
    if (sb[2] - sb[0]) > max_sub_w:
        trimmed = sub_full
        while len(trimmed) > 4:
            trimmed = trimmed[:-1]
            cand = f"·  {trimmed}..."
            cb = draw.textbbox((0, 0), cand, font=font_reg)
            if (cb[2] - cb[0]) <= max_sub_w:
                sub_text = cand
                break
        else:
            sub_text = "·  ..."
    sub_col = (210, 226, 248, 242) if mode in ("acting", "guide", "hands_free") else accent
    draw.text((sep_x, ty_brand), sub_text, fill=sub_col, font=font_reg)

    return img.resize((width, height), Image.Resampling.LANCZOS)


def _mix_ice(rgb: tuple[int, int, int], t: float = 0.45) -> tuple[int, int, int]:
    """Blend an accent RGB toward cool specular ice-white (#e0f2fe) for Liquid Glass catchlights."""
    return (
        int(round(rgb[0] + (224 - rgb[0]) * t)),
        int(round(rgb[1] + (242 - rgb[1]) * t)),
        int(round(rgb[2] + (254 - rgb[2]) * t)),
    )


def _composite_glass_rect(
    canvas: Image.Image,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    radius: int,
    top_rgba: tuple[int, int, int, int],
    bot_rgba: tuple[int, int, int, int],
    rim_rgba: tuple[int, int, int, int],
    sheen_top_alpha: int = 24,
    rim_w: int = 2,
    ice_rgba: tuple[int, int, int, int] | None = None,
    shadow_passes: bool = True,
    scale: int = 1,
    rim_rgba_right: tuple[int, int, int, int] | None = None,
    aurora_bloom: bool = False,
) -> None:
    """Alpha-composite a Luminous Aurora Refraction rounded glass panel onto ``canvas``.

    Supports horizontal iridescent spectral rims (e.g. ice-cyan -> pearl -> amethyst-violet)
    and soft internal corner refraction blooms matching ``_paint_glass_panel`` in ``glass_ui.py``.
    """
    cw, ch = canvas.size
    pad = (10 * scale) if shadow_passes else (3 * scale)
    rx1 = max(0, x1 - pad)
    ry1 = max(0, y1 - pad)
    rx2 = min(cw, x2 + pad)
    ry2 = min(ch, y2 + pad + (4 * scale if shadow_passes else 0))
    pw, ph = rx2 - rx1, ry2 - ry1
    if pw <= 2 or ph <= 2:
        return

    lx1, ly1 = x1 - rx1, y1 - ry1
    lx2, ly2 = x2 - rx1, y2 - ry1
    bw, bh = max(1, lx2 - lx1), max(1, ly2 - ly1)
    rad = max(0, min(radius, bw // 2, bh // 2))

    # 1. Soft multi-pass ambient drop shadow (+ subtle outer spectral aura when aurora_bloom=True)
    if shadow_passes:
        sh_layer = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
        sd = ImageDraw.Draw(sh_layer)
        for sh_i, sh_a in ((4, 16), (2, 28), (1, 44)):
            ex = sh_i * scale
            sd.rounded_rectangle(
                (lx1 - ex, ly1 - ex // 2 + 2 * scale, lx2 + ex, ly2 + ex + 3 * scale),
                radius=rad + ex if rad else 2 * scale,
                fill=(4, 6, 20, sh_a),
            )
        if aurora_bloom:
            ex = 3 * scale
            sd.rounded_rectangle(
                (lx1 - ex, ly1 - ex, lx2 + ex, ly2 + ex),
                radius=rad + ex if rad else 2 * scale,
                outline=(rim_rgba[0], rim_rgba[1], rim_rgba[2], 42),
                width=max(2, 3 * scale),
            )
        canvas.alpha_composite(sh_layer, (rx1, ry1))

    # 2. Smooth vertical gradient fill + optional horizontal aurora refraction tint + top glass sheen
    t = np.linspace(0.0, 1.0, bh, dtype=np.float32)[:, None]
    grad = np.empty((bh, bw, 4), dtype=np.uint8)
    for ch_i in range(4):
        vals = top_rgba[ch_i] * (1.0 - t) + bot_rgba[ch_i] * t
        grad[..., ch_i] = np.clip(np.broadcast_to(vals, (bh, bw)), 0, 255).astype(np.uint8)

    if aurora_bloom and bw >= 8 and bh >= 6:
        # Subtle internal iridescent edge sheen: ice-cyan left -> amethyst-violet right
        u = np.linspace(0.0, 1.0, bw, dtype=np.float32)[None, :]
        edge_w = np.maximum(0.0, 1.0 - 2.4 * np.minimum(u, 1.0 - u)) * 0.14
        r_r = rim_rgba_right if rim_rgba_right is not None else (AURORA_VIOLET[0], AURORA_VIOLET[1], AURORA_VIOLET[2], rim_rgba[3])
        for ch_i in range(3):
            tint_c = rim_rgba[ch_i] * (1.0 - u) + r_r[ch_i] * u
            base_c = grad[:, :, ch_i].astype(np.float32)
            grad[:, :, ch_i] = np.clip(base_c * (1.0 - edge_w) + tint_c * edge_w, 0, 255).astype(np.uint8)

    if sheen_top_alpha > 0 and bh >= 4:
        sheen_h = max(2, int(bh * 0.48))
        st = np.linspace(1.0, 0.0, sheen_h, dtype=np.float32)[:, None]
        sa = (sheen_top_alpha / 255.0) * st
        for ch_i in range(3):
            base_c = grad[:sheen_h, :, ch_i].astype(np.float32)
            grad[:sheen_h, :, ch_i] = np.clip(base_c * (1.0 - sa) + 255.0 * sa, 0, 255).astype(np.uint8)
        base_a = grad[:sheen_h, :, 3].astype(np.float32) / 255.0
        out_a = base_a + sa * (1.0 - base_a)
        grad[:sheen_h, :, 3] = np.clip(out_a * 255.0, 0, 255).astype(np.uint8)

    mask = Image.new("L", (bw, bh), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle((0, 0, bw - 1, bh - 1), radius=rad, fill=255)
    body = Image.fromarray(grad, mode="RGBA")
    body_a = np.asarray(body, dtype=np.uint8).copy()
    mask_arr = np.asarray(mask, dtype=np.uint16)
    body_a[..., 3] = ((body_a[..., 3].astype(np.uint16) * mask_arr + 127) // 255).astype(np.uint8)
    body = Image.fromarray(body_a, mode="RGBA")
    canvas.alpha_composite(body, (x1, y1))

    # 3. Iridescent gradient specular border rim + delicate crystal-white top catchlight
    if rim_rgba_right is not None and bw >= 8 and bh >= 8:
        rim_mask = Image.new("L", (bw, bh), 0)
        rmd = ImageDraw.Draw(rim_mask)
        rmd.rounded_rectangle((0, 0, bw - 1, bh - 1), radius=rad, outline=255, width=max(1, rim_w))
        u = np.linspace(0.0, 1.0, bw, dtype=np.float32)[None, :]
        # 3-stop horizontal aurora rim: rim_rgba -> pearl/white midpoint -> rim_rgba_right
        mid_c = (
            min(255, (rim_rgba[0] + rim_rgba_right[0]) // 2 + 55),
            min(255, (rim_rgba[1] + rim_rgba_right[1]) // 2 + 55),
            min(255, (rim_rgba[2] + rim_rgba_right[2]) // 2 + 55),
            min(255, max(rim_rgba[3], rim_rgba_right[3]) + 20),
        )
        rim_arr = np.empty((bh, bw, 4), dtype=np.uint8)
        rm_a = np.asarray(rim_mask, dtype=np.float32) / 255.0
        left_w = np.clip(1.0 - 2.0 * u, 0.0, 1.0)
        mid_w = np.clip(1.0 - np.abs(2.0 * u - 1.0), 0.0, 1.0)
        right_w = np.clip(2.0 * u - 1.0, 0.0, 1.0)
        for ch_i in range(3):
            col_1d = rim_rgba[ch_i] * left_w + mid_c[ch_i] * mid_w + rim_rgba_right[ch_i] * right_w
            rim_arr[..., ch_i] = np.clip(np.broadcast_to(col_1d, (bh, bw)), 0, 255).astype(np.uint8)
        alpha_1d = rim_rgba[3] * left_w + mid_c[3] * mid_w + rim_rgba_right[3] * right_w
        rim_arr[..., 3] = np.clip(np.broadcast_to(alpha_1d, (bh, bw)) * rm_a, 0, 255).astype(np.uint8)
        canvas.alpha_composite(Image.fromarray(rim_arr, mode="RGBA"), (x1, y1))
    else:
        rim_layer = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
        rd = ImageDraw.Draw(rim_layer)
        rd.rounded_rectangle((lx1, ly1, lx2, ly2), radius=rad, outline=rim_rgba, width=max(1, rim_w))
        canvas.alpha_composite(rim_layer, (rx1, ry1))

    if ice_rgba is not None and bw > 2 * rad + 8 * scale:
        catch = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
        cd = ImageDraw.Draw(catch)
        inset = max(rad, 8 * scale)
        cd.line((lx1 + inset, ly1 + max(1, rim_w // 2), lx2 - inset, ly1 + max(1, rim_w // 2)), fill=ice_rgba, width=max(1, scale))
        canvas.alpha_composite(catch, (rx1, ry1))


def render_canvas_image(
    vd: VirtualDesktop,
    annotations: list[AnnotationItem],
    ripples: list[ClickRipple],
    now: float,
    cursor_trail: list[CursorTrailPoint] | None = None,
    cursor_state: AICursorState | None = None,
    agent_cursors: list[AgentCursorState] | None = None,
    agent_trails: dict[str, list[CursorTrailPoint]] | None = None,
) -> Image.Image:
    """Render all active annotations, ripples, foreground cursor, and multi-agent virtual cursors.

    Uses 2x supersampling when static annotations are present for razor-sharp Liquid Glass
    anti-aliasing matching the PySide6 Floating Command Bar and PiP Card, while keeping
    pure cursor-trail motion frames at 1x (~0.9 ms/frame).
    """
    s = 2 if (annotations and (vd.width * vd.height) <= 2_400_000) else 1
    img = Image.new("RGBA", (vd.width * s, vd.height * s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = _load_font(13 * s, bold=True)
    agent_font = _load_font(11 * s, bold=True)

    ox, oy = vd.left, vd.top

    for item in annotations:
        rgba = parse_color(item.color, alpha=235)
        rgb = rgba[:3]
        ice = _mix_ice(rgb, 0.55)
        w = max(1, min(10, item.thickness))
        c = item.coords
        kind = item.kind

        if kind in ("box", "rect", "highlight", "fill"):
            x1 = (c["x"] - ox) * s
            y1 = (c["y"] - oy) * s
            x2 = x1 + c["width"] * s
            y2 = y1 + c["height"] * s
            bw, bh = x2 - x1, y2 - y1
            rad = 0 if kind == "rect" else min(16 * s, max(6 * s, min(bw, bh) // 5))
            border_w = max(1, int(round(max(1.25, w * 0.55) * s)))

            if kind == "fill":
                top_c = (rgb[0], rgb[1], rgb[2], 88)
                bot_c = (rgb[0], rgb[1], rgb[2], 64)
                sheen_a = 20
            elif kind == "highlight":
                top_c = (rgb[0], rgb[1], rgb[2], 46)
                bot_c = (rgb[0], rgb[1], rgb[2], 24)
                sheen_a = 22
            else:
                top_c = (24, 34, 52, 58)
                bot_c = (12, 18, 30, 38)
                sheen_a = 16

            # Complementary iridescent right-side refraction color (ice-cyan -> prism-violet by default)
            sec_rgb = AURORA_VIOLET if item.color.strip().lower() in ("cyan", "primary", "blue", "") else _mix_ice(rgb, 0.35)
            _composite_glass_rect(
                img,
                x1,
                y1,
                x2,
                y2,
                radius=rad,
                top_rgba=top_c,
                bot_rgba=bot_c,
                rim_rgba=(rgb[0], rgb[1], rgb[2], 215 if kind != "highlight" else 225),
                rim_rgba_right=(sec_rgb[0], sec_rgb[1], sec_rgb[2], 215),
                sheen_top_alpha=sheen_a,
                rim_w=max(border_w, int(round(1.8 * s))),
                ice_rgba=(ice[0], ice[1], ice[2], 185),
                aurora_bloom=True,
                shadow_passes=True,
                scale=s,
            )

            # Sleek glowing corner precision arcs for 'box'
            if kind == "box" and bw >= 64 * s and bh >= 48 * s:
                arm = min(18 * s, bw // 6, bh // 5)
                cr = rad
                cw = max(2, int(round(2.0 * s)))
                corner_col = (ice[0], ice[1], ice[2], 230)
                draw.arc((x1, y1, x1 + 2 * cr, y1 + 2 * cr), 180, 270, fill=corner_col, width=cw)
                draw.line((x1 + cr, y1 + cw // 2, x1 + cr + arm, y1 + cw // 2), fill=corner_col, width=cw)
                draw.line((x1 + cw // 2, y1 + cr, x1 + cw // 2, y1 + cr + arm), fill=corner_col, width=cw)
                draw.arc((x2 - 2 * cr, y1, x2, y1 + 2 * cr), 270, 360, fill=corner_col, width=cw)
                draw.line((x2 - cr - arm, y1 + cw // 2, x2 - cr, y1 + cw // 2), fill=corner_col, width=cw)
                draw.line((x2 - cw // 2, y1 + cr, x2 - cw // 2, y1 + cr + arm), fill=corner_col, width=cw)
                draw.arc((x1, y2 - 2 * cr, x1 + 2 * cr, y2), 90, 180, fill=corner_col, width=cw)
                draw.line((x1 + cr, y2 - cw // 2, x1 + cr + arm, y2 - cw // 2), fill=corner_col, width=cw)
                draw.line((x1 + cw // 2, y2 - cr - arm, x1 + cw // 2, y2 - cr), fill=corner_col, width=cw)
                draw.arc((x2 - 2 * cr, y2 - 2 * cr, x2, y2), 0, 90, fill=corner_col, width=cw)
                draw.line((x2 - cr - arm, y2 - cw // 2, x2 - cr, y2 - cw // 2), fill=corner_col, width=cw)
                draw.line((x2 - cw // 2, y2 - cr - arm, x2 - cw // 2, y2 - cr), fill=corner_col, width=cw)

            if item.label:
                _draw_tag(img, draw, x1, max(4 * s, y1 - 38 * s), item.label, rgba, font, scale=s)

        elif kind == "platter":
            x1 = (c["x"] - ox) * s
            y1 = (c["y"] - oy) * s
            x2 = x1 + c["width"] * s
            y2 = y1 + c["height"] * s
            rad = max(12 * s, c.get("radius", 18) * s)
            sec_rgb = AURORA_VIOLET if item.color.strip().lower() in ("cyan", "primary", "blue", "") else _mix_ice(rgb, 0.35)
            _composite_glass_rect(
                img,
                x1,
                y1,
                x2,
                y2,
                radius=rad,
                top_rgba=(24, 28, 50, 228),
                bot_rgba=(11, 14, 28, 240),
                rim_rgba=(rgb[0], rgb[1], rgb[2], 195),
                rim_rgba_right=(sec_rgb[0], sec_rgb[1], sec_rgb[2], 195),
                sheen_top_alpha=28,
                rim_w=max(1, int(round(1.4 * s))),
                ice_rgba=(240, 249, 255, 190),
                aurora_bloom=True,
                shadow_passes=True,
                scale=s,
            )
            if item.label:
                dot_x = x1 + 18 * s
                dot_y = y1 + 21 * s
                draw.ellipse((dot_x - 6 * s, dot_y - 6 * s, dot_x + 6 * s, dot_y + 6 * s), fill=(rgb[0], rgb[1], rgb[2], 65))
                draw.ellipse((dot_x - 3 * s, dot_y - 3 * s, dot_x + 3 * s, dot_y + 3 * s), fill=rgba)
                draw.text((x1 + 30 * s, y1 + 12 * s), item.label, fill=(241, 245, 249, 250), font=font)

        elif kind == "circle":
            cx = (c["x"] - ox) * s
            cy = (c["y"] - oy) * s
            r = max(4, c.get("radius", 24)) * s
            # Alpha-composited translucent frosted circle
            circ_pad = 6 * s
            cw_c = 2 * (r + circ_pad) + 1
            cl = Image.new("RGBA", (cw_c, cw_c), (0, 0, 0, 0))
            cd = ImageDraw.Draw(cl)
            cc = r + circ_pad
            cd.ellipse((cc - r - 3 * s, cc - r - 3 * s, cc + r + 3 * s, cc + r + 3 * s), outline=(rgb[0], rgb[1], rgb[2], 42), width=max(2, 2 * s))
            cd.ellipse((cc - r, cc - r, cc + r, cc + r), fill=(20, 28, 42, 46), outline=(rgb[0], rgb[1], rgb[2], 185), width=max(1, int(round(max(1.5, w * 0.6) * s))))
            if r > 8 * s:
                cd.ellipse((cc - r + 2 * s, cc - r + 2 * s, cc + r - 2 * s, cc + r - 2 * s), outline=(ice[0], ice[1], ice[2], 110), width=max(1, s))
            img.alpha_composite(cl, (max(0, cx - cc), max(0, cy - cc)))
            if item.label:
                _draw_tag(img, draw, cx + r + 12 * s, cy - 15 * s, item.label, rgba, font, scale=s)

        elif kind == "arc":
            cx = (c["x"] - ox) * s
            cy = (c["y"] - oy) * s
            r = max(4, c.get("radius", 32)) * s
            start_deg = float(c.get("start_degrees", 0))
            end_deg = float(c.get("end_degrees", 180))
            sw = max(1, int(round(max(1.5, w * 0.65) * s)))
            draw.arc(
                (cx - r - 2 * s, cy - r - 2 * s, cx + r + 2 * s, cy + r + 2 * s),
                start=start_deg,
                end=end_deg,
                fill=(rgb[0], rgb[1], rgb[2], 48),
                width=sw + 4 * s,
            )
            draw.arc((cx - r, cy - r, cx + r, cy + r), start=start_deg, end=end_deg, fill=(ice[0], ice[1], ice[2], 225), width=sw)
            if item.label:
                _draw_tag(img, draw, cx + r + 12 * s, cy - 15 * s, item.label, rgba, font, scale=s)

        elif kind in ("polyline", "ink"):
            pts_raw = c.get("points") or []
            pts = [((int(px) - ox) * s, (int(py) - oy) * s) for px, py in pts_raw]
            if len(pts) >= 2:
                stroke_w = max(2, int(round(max(1.8, w * 0.75) * s)))
                draw.line(pts, fill=(rgb[0], rgb[1], rgb[2], 36), width=stroke_w + 6 * s, joint="curve")
                draw.line(pts, fill=(rgb[0], rgb[1], rgb[2], 195), width=stroke_w, joint="curve")
                draw.line(pts, fill=(ice[0], ice[1], ice[2], 140), width=max(1, stroke_w // 2), joint="curve")
                if kind == "ink":
                    cap_r = max(1, stroke_w // 2)
                    for px_i, py_i in pts:
                        draw.ellipse(
                            (px_i - cap_r, py_i - cap_r, px_i + cap_r, py_i + cap_r),
                            fill=(rgb[0], rgb[1], rgb[2], 195),
                        )
                if item.label:
                    mx, my = pts[len(pts) // 2]
                    _draw_tag(img, draw, mx + 10 * s, max(4 * s, my - 34 * s), item.label, rgba, font, scale=s)

        elif kind in ("line", "arrow"):
            x1, y1 = (c["x1"] - ox) * s, (c["y1"] - oy) * s
            x2, y2 = (c["x2"] - ox) * s, (c["y2"] - oy) * s
            core_w = max(1, int(round(max(1.75, w * 0.65) * s)))
            if kind == "arrow":
                dx_a, dy_a = x2 - x1, y2 - y1
                dist = math.hypot(dx_a, dy_a)
                draw.ellipse((x1 - 7 * s, y1 - 7 * s, x1 + 7 * s, y1 + 7 * s), fill=(rgb[0], rgb[1], rgb[2], 46))
                draw.ellipse((x1 - 3 * s, y1 - 3 * s, x1 + 3 * s, y1 + 3 * s), fill=(ice[0], ice[1], ice[2], 235))
                if dist >= 36 * s:
                    c1 = (x1 + dx_a * 0.45, y1)
                    c2 = (x2 - dx_a * 0.45, y2)
                    curve = [
                        (
                            int(round((1 - u) ** 3 * x1 + 3 * (1 - u) ** 2 * u * c1[0] + 3 * (1 - u) * u ** 2 * c2[0] + u ** 3 * x2)),
                            int(round((1 - u) ** 3 * y1 + 3 * (1 - u) ** 2 * u * c1[1] + 3 * (1 - u) * u ** 2 * c2[1] + u ** 3 * y2)),
                        )
                        for u in (k / 32.0 for k in range(33))
                    ]
                    draw.line(curve, fill=(rgb[0], rgb[1], rgb[2], 38), width=core_w + 6 * s, joint="curve")
                    draw.line(curve, fill=(rgb[0], rgb[1], rgb[2], 195), width=core_w, joint="curve")
                    draw.line(curve, fill=(ice[0], ice[1], ice[2], 145), width=max(1, core_w // 2), joint="curve")
                    angle = math.atan2(curve[-1][1] - curve[-4][1], curve[-1][0] - curve[-4][0])
                else:
                    draw.line((x1, y1, x2, y2), fill=(rgb[0], rgb[1], rgb[2], 38), width=core_w + 6 * s)
                    draw.line((x1, y1, x2, y2), fill=(rgb[0], rgb[1], rgb[2], 195), width=core_w)
                    angle = math.atan2(y2 - y1, x2 - x1)
                head_len = max(11 * s, int(round(core_w * 4.5)))
                spread = math.pi / 7.2
                p1 = (
                    x2 - head_len * math.cos(angle - spread),
                    y2 - head_len * math.sin(angle - spread),
                )
                p2 = (
                    x2 - head_len * math.cos(angle + spread),
                    y2 - head_len * math.sin(angle + spread),
                )
                notch = (
                    x2 - head_len * 0.68 * math.cos(angle),
                    y2 - head_len * 0.68 * math.sin(angle),
                )
                draw.polygon([(x2, y2), p1, notch, p2], fill=(ice[0], ice[1], ice[2], 245))
            else:
                draw.line((x1, y1, x2, y2), fill=(rgb[0], rgb[1], rgb[2], 40), width=core_w + 4 * s)
                draw.line((x1, y1, x2, y2), fill=(ice[0], ice[1], ice[2], 210), width=core_w)
            if item.label:
                lx = x1 + 12 * s if kind == "arrow" else (x1 + x2) // 2 + 8 * s
                ly = y1 - 15 * s if kind == "arrow" else (y1 + y2) // 2 - 24 * s
                _draw_tag(img, draw, lx, max(4 * s, ly), item.label, rgba, font, scale=s)

        elif kind == "label":
            x1, y1 = (c["x"] - ox) * s, (c["y"] - oy) * s
            _draw_tag(img, draw, x1, y1, item.label or "Note", rgba, font, scale=s)

    # Direction 1: Clean double-ring optical caustic click ripples (ice-cyan inner + lavender outer halo)
    for rip in ripples:
        t = (now - rip.started_at) / max(rip.duration_s, 0.05)
        if t < 0.0 or t > 1.0:
            continue
        ease = 1.0 - (1.0 - t) ** 3
        cx, cy = (rip.px - ox) * s, (rip.py - oy) * s
        r = int((10 + 26 * ease) * s)
        alpha = int(225 * (1.0 - t))
        if rip.color:
            base = parse_color(rip.color, alpha=255)[:3]
        else:
            base = (249, 115, 22) if rip.button == "right" else AURORA_CYAN
        ice_rip = _mix_ice(base, 0.65)
        outer_rgb = AURORA_VIOLET if base == AURORA_CYAN else _mix_ice(base, 0.35)

        # Wide soft outer lavender/refraction halo ring
        r_halo = r + 10 * s
        draw.ellipse(
            (cx - r_halo, cy - r_halo, cx + r_halo, cy + r_halo),
            fill=(outer_rgb[0], outer_rgb[1], outer_rgb[2], max(0, int(alpha * 0.10))),
            outline=(outer_rgb[0], outer_rgb[1], outer_rgb[2], max(0, int(alpha * 0.52))),
            width=max(2, int(round(1.6 * s))),
        )
        # Mid soft chromatic glow ring
        r_mid = r + 4 * s
        draw.ellipse(
            (cx - r_mid, cy - r_mid, cx + r_mid, cy + r_mid),
            outline=(base[0], base[1], base[2], max(0, int(alpha * 0.65))),
            width=max(2, int(round(1.8 * s))),
        )
        # Crisp bright crystal-white/ice inner caustic ring
        draw.ellipse(
            (cx - r, cy - r, cx + r, cy + r),
            fill=(base[0], base[1], base[2], max(0, int(alpha * 0.18))),
            outline=(ice_rip[0], ice_rip[1], ice_rip[2], max(0, alpha)),
            width=max(2, int(round(1.8 * s))),
        )
        if t < 0.42:
            dot_a = int(235 * (1.0 - t / 0.42))
            draw.ellipse((cx - 4 * s, cy - 4 * s, cx + 4 * s, cy + 4 * s), fill=(248, 250, 252, dot_a))

    def _draw_direction2_chromatic_beam(
        pts_list: list[CursorTrailPoint],
        base_rgb: tuple[int, int, int],
        fade_mul: float = 1.0,
    ) -> None:
        """Direction 2 trail: razor-clean white-core tapered laser beam with subtle cyan/violet dispersion."""
        n_pts = len(pts_list)
        if n_pts < 2:
            return
        fringe_l = AURORA_CYAN
        fringe_r = AURORA_VIOLET
        for idx in range(n_pts - 1):
            p0, p1 = pts_list[idx], pts_list[idx + 1]
            age_f = max(0.0, 1.0 - (now - p1.ts) / TRAIL_LIFETIME_S)
            pos_f = (idx + 1) / float(n_pts - 1)
            st = (age_f * age_f) * (0.14 + 0.86 * pos_f) * fade_mul
            if st <= 0.02:
                continue
            x0, y0 = (p0.px - ox) * s, (p0.py - oy) * s
            x1, y1 = (p1.px - ox) * s, (p1.py - oy) * s
            dx_t, dy_t = x1 - x0, y1 - y0
            seg_len = math.hypot(dx_t, dy_t)
            nx, ny = ((-dy_t / seg_len, dx_t / seg_len) if seg_len > 0.5 else (0.0, 0.0))
            disp = (1.3 + 1.1 * st) * s

            # Soft outer glow in agent/mode jewel tone
            draw.line(
                (x0, y0, x1, y1),
                fill=(base_rgb[0], base_rgb[1], base_rgb[2], int(52 * st)),
                width=max(2, int(round((3.0 + 7.5 * st) * s))),
            )
            # Subtle dual-side chromatic prism fringes (ice-cyan left, amethyst-violet right)
            fw = max(1, int(round((1.0 + 1.8 * st) * s)))
            draw.line(
                (int(x0 + nx * disp), int(y0 + ny * disp), int(x1 + nx * disp), int(y1 + ny * disp)),
                fill=(fringe_l[0], fringe_l[1], fringe_l[2], int(145 * st)),
                width=fw,
            )
            draw.line(
                (int(x0 - nx * disp), int(y0 - ny * disp), int(x1 - nx * disp), int(y1 - ny * disp)),
                fill=(fringe_r[0], fringe_r[1], fringe_r[2], int(135 * st)),
                width=fw,
            )
            # Razor-sharp pure crystal-white laser core tapering toward the pointer tip
            core_w = max(1, int(round((0.9 + 2.8 * st) * s)))
            draw.line(
                (x0, y0, x1, y1),
                fill=(248, 250, 252, int(242 * st)),
                width=core_w,
            )

    # Direction 2 chromatic laser trail behind foreground AI cursor
    mode_rgb = (
        AURORA_MINT
        if (cursor_state is not None and cursor_state.mode == "hands_free")
        else AURORA_CYAN
    )
    if cursor_trail and len(cursor_trail) >= 2:
        pts_live = [pt for pt in cursor_trail if (now - pt.ts) <= TRAIL_LIFETIME_S]
        _draw_direction2_chromatic_beam(pts_live, mode_rgb, fade_mul=1.0)

    # Live luminous aurora AI cursor halo (subtle cyan->violet dual refraction ring)
    if cursor_state is not None:
        fade = 1.0
        if not cursor_state.active and cursor_state.ended_at is not None:
            fade = max(0.0, 1.0 - (now - cursor_state.ended_at) / max(0.05, cursor_state.fade_s))
        if fade > 0.02:
            cx = (cursor_state.px - ox) * s
            cy = (cursor_state.py - oy) * s
            pulse = 1.6 * math.sin(now * 9.0)
            r_outer = int(round((23 + pulse) * s))
            r_mid = int(round((15 + pulse * 0.55) * s))
            r_ring = int(round((10 + pulse * 0.3) * s))
            draw.ellipse(
                (cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer),
                fill=(AURORA_VIOLET[0], AURORA_VIOLET[1], AURORA_VIOLET[2], int(26 * fade)),
                outline=(AURORA_VIOLET[0], AURORA_VIOLET[1], AURORA_VIOLET[2], int(62 * fade)),
                width=max(2, 2 * s),
            )
            draw.ellipse(
                (cx - r_mid, cy - r_mid, cx + r_mid, cy + r_mid),
                fill=(mode_rgb[0], mode_rgb[1], mode_rgb[2], int(46 * fade)),
                outline=(mode_rgb[0], mode_rgb[1], mode_rgb[2], int(145 * fade)),
                width=max(2, 2 * s),
            )
            draw.ellipse(
                (cx - r_ring, cy - r_ring, cx + r_ring, cy + r_ring),
                outline=(248, 250, 252, int(235 * fade)),
                width=max(2, int(round(1.6 * s))),
            )

    # Multi-Agent Simultaneous Faceted Crystal Cursors (Direction 3 pointers + Direction 2 laser trails)
    if agent_cursors:
        trails_map = agent_trails or {}
        for ac in agent_cursors:
            fade = 1.0
            if not ac.active and ac.ended_at is not None:
                fade = max(0.0, 1.0 - (now - ac.ended_at) / max(0.05, ac.fade_s))
            elif ac.idle_ttl_s > 0:
                idle_age = now - ac.updated_at
                if idle_age > ac.idle_ttl_s:
                    fade = max(0.0, 1.0 - (idle_age - ac.idle_ttl_s) / max(0.1, ac.fade_s))
            if fade <= 0.02:
                continue

            ac_rgb = parse_color(ac.color, alpha=255)[:3]
            ac_ice = _mix_ice(ac_rgb, 0.68)
            ac_deep = (max(0, ac_rgb[0] - 42), max(0, ac_rgb[1] - 42), max(0, ac_rgb[2] - 28))

            # Per-agent Direction 2 white-core chromatic laser trail
            at_pts = [pt for pt in trails_map.get(ac.agent_id, []) if (now - pt.ts) <= TRAIL_LIFETIME_S]
            _draw_direction2_chromatic_beam(at_pts, ac_rgb, fade_mul=fade)

            cx = (ac.px - ox) * s
            cy = (ac.py - oy) * s
            # Luminous optical halo around virtual crystal pointer tip
            draw.ellipse(
                (cx - 13 * s, cy - 13 * s, cx + 13 * s, cy + 13 * s),
                fill=(ac_rgb[0], ac_rgb[1], ac_rgb[2], int(38 * fade)),
                outline=(ac_ice[0], ac_ice[1], ac_ice[2], int(105 * fade)),
                width=max(1, s),
            )
            # Faceted 2-tone crystal pointer anchored at (cx, cy) — mirrors PrismDesk logo cursor!
            tip = (cx, cy)
            left_wing = (cx, int(cy + 19 * s))
            notch = (int(cx + 6.5 * s), int(cy + 13.5 * s))
            right_wing = (int(cx + 15 * s), int(cy + 12.5 * s))
            tail_l = (int(cx + 8.5 * s), int(cy + 21.5 * s))
            tail_r = (int(cx + 11.8 * s), int(cy + 19.8 * s))
            full_poly = [tip, left_wing, (int(cx + 4.8 * s), int(cy + 14.5 * s)), tail_l, tail_r, (int(cx + 8.2 * s), int(cy + 12.8 * s)), right_wing]

            # Subtle depth shadow
            sh_pts = [(px_i + 1 * s, py_i + 2 * s) for px_i, py_i in full_poly]
            draw.polygon(sh_pts, fill=(4, 6, 20, int(135 * fade)))
            # Left crystal facet (bright ice-tinted refraction)
            draw.polygon([tip, left_wing, notch], fill=(ac_ice[0], ac_ice[1], ac_ice[2], int(242 * fade)))
            # Right crystal facet (rich jewel tone)
            draw.polygon([tip, right_wing, notch], fill=(ac_rgb[0], ac_rgb[1], ac_rgb[2], int(242 * fade)))
            # Tail stem facet
            draw.polygon([(int(cx + 4.8 * s), int(cy + 14.5 * s)), tail_l, tail_r, (int(cx + 8.2 * s), int(cy + 12.8 * s))], fill=(ac_deep[0], ac_deep[1], ac_deep[2], int(240 * fade)))
            # Specular central crystal ridge + crisp white outline
            draw.line([tip, notch], fill=(255, 255, 255, int(235 * fade)), width=max(1, s))
            draw.polygon(full_poly, outline=(248, 250, 252, int(250 * fade)))

            # Jewel-tinted frosted agent pill tucked below-right of the pointer (Concept 3 style)
            badge = (ac.label or ac.agent_id).strip()[:22]
            if badge:
                bb = draw.textbbox((0, 0), badge, font=agent_font)
                btw, bth = bb[2] - bb[0], bb[3] - bb[1]
                bx1 = cx + 15 * s
                by1 = cy + 16 * s
                bh_b = max(21 * s, bth + 9 * s)
                bw_b = btw + 18 * s
                bx2, by2 = bx1 + bw_b, by1 + bh_b
                if bx2 < vd.width * s - 2 and by2 < vd.height * s - 2:
                    _composite_glass_rect(
                        img,
                        bx1,
                        by1,
                        bx2,
                        by2,
                        radius=bh_b // 2,
                        top_rgba=(min(255, 24 + ac_rgb[0] // 5), min(255, 28 + ac_rgb[1] // 5), min(255, 48 + ac_rgb[2] // 5), int(232 * fade)),
                        bot_rgba=(12, 16, 30, int(244 * fade)),
                        rim_rgba=(ac_rgb[0], ac_rgb[1], ac_rgb[2], int(215 * fade)),
                        rim_rgba_right=(ac_ice[0], ac_ice[1], ac_ice[2], int(215 * fade)),
                        sheen_top_alpha=int(24 * fade),
                        rim_w=max(1, int(round(1.2 * s))),
                        ice_rgba=(248, 250, 252, int(175 * fade)),
                        aurora_bloom=True,
                        shadow_passes=True,
                        scale=s,
                    )
                    tx = bx1 + 9 * s - bb[0]
                    ty = by1 + (bh_b - bth) // 2 - bb[1]
                    draw.text((tx, ty), badge, fill=(248, 250, 252, int(252 * fade)), font=agent_font)

    if s > 1:
        resample = Image.Resampling.LANCZOS if (vd.width * vd.height) <= 900_000 else Image.Resampling.BILINEAR
        return img.resize((vd.width, vd.height), resample)
    return img


def _draw_tag(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    accent: tuple[int, int, int, int],
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    scale: int = 1,
) -> None:
    """Draw a Liquid Frosted Glass pill badge matching the PrismDesk Command Bar & PiP aesthetic."""
    s = max(1, int(scale))
    rgb = accent[:3]
    ice = _mix_ice(rgb, 0.55)
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    dot_space = 15 * s
    pad_l = 12 * s
    pad_r = 14 * s
    pad_y = 7 * s
    h = max(28 * s, th + 2 * pad_y)
    w = pad_l + dot_space + tw + pad_r
    x2, y2 = x + w, y + h
    rad = h // 2

    sec_rgb = AURORA_VIOLET if rgb == AURORA_CYAN else _mix_ice(rgb, 0.35)
    _composite_glass_rect(
        canvas,
        x,
        y,
        x2,
        y2,
        radius=rad,
        top_rgba=(24, 28, 50, 228),
        bot_rgba=(11, 14, 28, 242),
        rim_rgba=(rgb[0], rgb[1], rgb[2], 195),
        rim_rgba_right=(sec_rgb[0], sec_rgb[1], sec_rgb[2], 195),
        sheen_top_alpha=28,
        rim_w=max(1, int(round(1.35 * s))),
        ice_rgba=(240, 249, 255, 190),
        aurora_bloom=True,
        shadow_passes=True,
        scale=s,
    )

    # Glowing status dot on the left (matches ModePillWidget & PiP header dot)
    dot_cx = x + pad_l + 4 * s
    dot_cy = y + h // 2
    dot_layer = Image.new("RGBA", (18 * s, 18 * s), (0, 0, 0, 0))
    dd = ImageDraw.Draw(dot_layer)
    dc = 9 * s
    dd.ellipse((dc - 6 * s, dc - 6 * s, dc + 6 * s, dc + 6 * s), fill=(rgb[0], rgb[1], rgb[2], 70))
    dd.ellipse((dc - 3 * s, dc - 3 * s, dc + 3 * s, dc + 3 * s), fill=(rgb[0], rgb[1], rgb[2], 255))
    canvas.alpha_composite(dot_layer, (max(0, dot_cx - dc), max(0, dot_cy - dc)))

    # Vertically centered crisp text
    tx = x + pad_l + dot_space - bbox[0]
    ty = y + (h - th) // 2 - bbox[1]
    draw.text((tx, ty), text, fill=(241, 245, 249, 250), font=font)


def compute_canvas_bounds(
    vd: VirtualDesktop,
    annotations: list[AnnotationItem],
    ripples: list[ClickRipple],
    cursor_trail: list[CursorTrailPoint],
    cursor_state: AICursorState | None,
    agent_cursors: list[AgentCursorState] | None = None,
    agent_trails: dict[str, list[CursorTrailPoint]] | None = None,
) -> VirtualDesktop | None:
    """Compute a tight physical bounding box around all active overlay graphics.

    Avoids allocating and uploading a full 14-30 MB multi-monitor DIB on every frame
    when only a small cursor halo, trail, ripple, or annotation is visible.
    """
    min_x = 10**9
    min_y = 10**9
    max_x = -10**9
    max_y = -10**9

    def _include(x1: int, y1: int, x2: int, y2: int) -> None:
        nonlocal min_x, min_y, max_x, max_y
        if x1 < min_x:
            min_x = x1
        if y1 < min_y:
            min_y = y1
        if x2 > max_x:
            max_x = x2
        if y2 > max_y:
            max_y = y2

    for item in annotations:
        c = item.coords
        kind = item.kind
        pad = max(24, item.thickness * 3 + 16)
        lbl_pad_r = 420 if item.label else 0
        lbl_pad_t = 54 if item.label else 0
        if kind in ("box", "rect", "highlight", "fill", "platter"):
            x1 = int(c["x"])
            y1 = int(c["y"])
            x2 = x1 + int(c["width"])
            y2 = y1 + int(c["height"])
            _include(x1 - pad, y1 - pad - lbl_pad_t, max(x2 + pad, x1 + lbl_pad_r), y2 + pad)
        elif kind in ("circle", "arc"):
            cx, cy, r = int(c["x"]), int(c["y"]), int(c["radius"])
            _include(cx - r - pad, cy - r - pad - lbl_pad_t, max(cx + r + pad, cx + lbl_pad_r), cy + r + pad)
        elif kind in ("line", "arrow"):
            x1, y1, x2, y2 = int(c["x1"]), int(c["y1"]), int(c["x2"]), int(c["y2"])
            # Include curved arrow quadratic control-point bulge
            bulge = max(36, int(math.hypot(x2 - x1, y2 - y1) * 0.16) + 28)
            _include(
                min(x1, x2) - bulge,
                min(y1, y2) - bulge - lbl_pad_t,
                max(x1, x2) + bulge + lbl_pad_r,
                max(y1, y2) + bulge,
            )
        elif kind in ("polyline", "ink"):
            pts = c.get("points") or []
            if pts:
                xs = [int(pt[0]) for pt in pts]
                ys = [int(pt[1]) for pt in pts]
                _include(
                    min(xs) - pad,
                    min(ys) - pad - lbl_pad_t,
                    max(xs) + pad + lbl_pad_r,
                    max(ys) + pad,
                )
        elif kind == "label":
            lx, ly = int(c["x"]), int(c["y"])
            _include(lx - 20, ly - 20, lx + 420, ly + 60)

    for r in ripples:
        _include(r.px - 44, r.py - 44, r.px + 44, r.py + 44)

    for pt in (cursor_trail or []):
        _include(pt.px - 22, pt.py - 22, pt.px + 22, pt.py + 22)

    if cursor_state is not None:
        _include(cursor_state.px - 36, cursor_state.py - 36, cursor_state.px + 36, cursor_state.py + 36)

    if agent_trails:
        for pts in agent_trails.values():
            for pt in pts:
                _include(pt.px - 20, pt.py - 20, pt.px + 20, pt.py + 20)

    if agent_cursors:
        for ac in agent_cursors:
            _include(ac.px - 24, ac.py - 24, ac.px + 220, ac.py + 58)

    if max_x <= min_x or max_y <= min_y:
        return None

    vd_right = vd.left + vd.width
    vd_bottom = vd.top + vd.height
    bx1 = max(vd.left, min_x)
    by1 = max(vd.top, min_y)
    bx2 = min(vd_right, max_x)
    by2 = min(vd_bottom, max_y)
    if bx2 <= bx1 or by2 <= by1:
        return None
    return VirtualDesktop(left=bx1, top=by1, width=bx2 - bx1, height=by2 - by1)


class ScreenOverlay:
    """Manages two click-through capture-excluded Win32 layered windows (HUD pill + Canvas)."""

    def __init__(
        self,
        enabled: bool = True,
        exclude_from_capture: bool = True,
        exclude_canvas_from_capture: bool | None = None,
        exclude_hud_from_capture: bool | None = None,
    ) -> None:
        self.enabled = enabled and (sys.platform == "win32")
        self.exclude_canvas_from_capture = (
            bool(exclude_from_capture)
            if exclude_canvas_from_capture is None
            else bool(exclude_canvas_from_capture)
        )
        self.exclude_hud_from_capture = (
            bool(exclude_from_capture)
            if exclude_hud_from_capture is None
            else bool(exclude_hud_from_capture)
        )
        self.exclude_from_capture = self.exclude_canvas_from_capture and self.exclude_hud_from_capture
        self._lock = threading.Lock()
        self._hud_mode: str = "idle"
        self._hud_detail: str = ""
        self._hud_dirty: bool = False
        self._canvas_dirty: bool = False
        self._redraw_pending: bool = False

        self._annotations: dict[str, AnnotationItem] = {}
        self._ripples: list[ClickRipple] = []
        self._cursor_trail: list[CursorTrailPoint] = []
        self._cursor_state: AICursorState | None = None
        self._agent_cursors: dict[str, AgentCursorState] = {}
        self._agent_trails: dict[str, list[CursorTrailPoint]] = {}

        self._thread: threading.Thread | None = None
        self._tid: int = 0
        self._ready = threading.Event()
        self._hud_hwnd: int = 0
        self._canvas_hwnd: int = 0
        self._wndproc = None

    @property
    def hwnds(self) -> set[int]:
        with self._lock:
            out = set()
            if self._hud_hwnd:
                out.add(self._hud_hwnd)
            if self._canvas_hwnd:
                out.add(self._canvas_hwnd)
            return out

    def start(self) -> bool:
        if not self.enabled:
            return False
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return True
            self._ready.clear()
            t = threading.Thread(
                target=self._window_loop,
                name="prismdesk-overlay",
                daemon=True,
            )
            self._thread = t
        t.start()
        self._ready.wait(timeout=2.0)
        return bool(self._hud_hwnd and self._canvas_hwnd)

    def stop(self) -> None:
        with self._lock:
            tid = self._tid
            t = self._thread
        if sys.platform == "win32" and tid:
            try:
                user32 = ctypes.WinDLL("user32")
                user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
                user32.PostThreadMessageW.restype = wt.BOOL
                user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if t is not None and t.is_alive():
            t.join(timeout=1.5)
        with self._lock:
            self._hud_hwnd = 0
            self._canvas_hwnd = 0

    def set_capture_visibility(
        self,
        *,
        canvas_visible: bool | None = None,
        hud_visible: bool | None = None,
    ) -> None:
        """Update WDA_EXCLUDEFROMCAPTURE dynamically for the canvas and/or HUD layered windows."""
        with self._lock:
            if canvas_visible is not None:
                self.exclude_canvas_from_capture = not bool(canvas_visible)
            if hud_visible is not None:
                self.exclude_hud_from_capture = not bool(hud_visible)
            self.exclude_from_capture = self.exclude_canvas_from_capture and self.exclude_hud_from_capture
            hud_hwnd = self._hud_hwnd
        if self.enabled and sys.platform == "win32" and hud_hwnd:
            try:
                user32 = ctypes.WinDLL("user32")
                user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
                user32.PostMessageW.restype = wt.BOOL
                user32.PostMessageW(wt.HWND(hud_hwnd), WM_PD_AFFINITY, 0, 0)
            except Exception:
                pass

    def _request_redraw(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            hud_hwnd = self._hud_hwnd
            if not hud_hwnd or self._redraw_pending:
                return
            self._redraw_pending = True
        try:
            user32 = ctypes.WinDLL("user32")
            user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
            user32.PostMessageW.restype = wt.BOOL
            user32.PostMessageW(wt.HWND(hud_hwnd), WM_PD_REDRAW, 0, 0)
        except Exception:
            with self._lock:
                self._redraw_pending = False

    def set_hud_status(self, mode: str, detail: str = "") -> None:
        """Update floating HUD pill ('idle', 'acting', 'paused', 'stopped')."""
        with self._lock:
            if self._hud_mode == mode and self._hud_detail == detail:
                return
            self._hud_mode = mode
            self._hud_detail = detail
            self._hud_dirty = True
        self._request_redraw()

    def show_click_ripple(
        self,
        physical_x: int,
        physical_y: int,
        button: str = "left",
        color: str | None = None,
    ) -> None:
        """Spawn a short expanding click ripple at physical (x, y)."""
        if not self.enabled:
            return
        with self._lock:
            self._ripples.append(
                ClickRipple(px=physical_x, py=physical_y, button=button, color=color)
            )
            self._canvas_dirty = True
        self._request_redraw()

    def set_agent_cursor(
        self,
        agent_id: str,
        physical_x: int,
        physical_y: int,
        color: str | None = None,
        label: str | None = None,
        add_trail: bool = True,
        idle_ttl_s: float = 4.0,
    ) -> None:
        """Update an independent virtual cursor for a parallel agent/session on the desktop overlay."""
        if not self.enabled:
            return
        aid = str(agent_id or "agent").strip() or "agent"
        col = color or pick_agent_color(aid)
        now = time.monotonic()
        with self._lock:
            self._agent_cursors[aid] = AgentCursorState(
                agent_id=aid,
                px=int(physical_x),
                py=int(physical_y),
                color=col,
                label=str(label or aid),
                active=True,
                updated_at=now,
                ended_at=None,
                idle_ttl_s=max(0.5, float(idle_ttl_s)),
            )
            if add_trail:
                tr = self._agent_trails.setdefault(aid, [])
                if (
                    not tr
                    or abs(tr[-1].px - physical_x) >= 4
                    or abs(tr[-1].py - physical_y) >= 4
                ):
                    tr.append(CursorTrailPoint(px=int(physical_x), py=int(physical_y), ts=now))
                    if len(tr) > 16:
                        self._agent_trails[aid] = tr[-16:]
            self._canvas_dirty = True
        self._request_redraw()

    def end_agent_cursor(self, agent_id: str | None = None, immediate: bool = False) -> None:
        """Fade out (or clear) one or all parallel agent virtual cursors."""
        if not self.enabled:
            return
        now = time.monotonic()
        with self._lock:
            if agent_id is None:
                if immediate:
                    self._agent_cursors.clear()
                    self._agent_trails.clear()
                else:
                    for ac in self._agent_cursors.values():
                        ac.active = False
                        ac.ended_at = now
            else:
                aid = str(agent_id).strip()
                if immediate:
                    self._agent_cursors.pop(aid, None)
                    self._agent_trails.pop(aid, None)
                elif aid in self._agent_cursors:
                    self._agent_cursors[aid].active = False
                    self._agent_cursors[aid].ended_at = now
            self._canvas_dirty = True
        self._request_redraw()

    def set_ai_cursor(
        self,
        physical_x: int,
        physical_y: int,
        mode: str = "acting",
        add_trail: bool = True,
        ts_offset_s: float = 0.0,
    ) -> None:
        """Update the live glowing AI cursor aura and append to the tapered comet trail."""
        if not self.enabled:
            return
        now = time.monotonic() + float(ts_offset_s)
        with self._lock:
            self._cursor_state = AICursorState(
                px=int(physical_x),
                py=int(physical_y),
                active=True,
                mode=mode,
                ended_at=None,
            )
            if add_trail:
                if (
                    not self._cursor_trail
                    or abs(self._cursor_trail[-1].px - physical_x) >= 4
                    or abs(self._cursor_trail[-1].py - physical_y) >= 4
                ):
                    self._cursor_trail.append(
                        CursorTrailPoint(px=int(physical_x), py=int(physical_y), ts=now)
                    )
                    if len(self._cursor_trail) > 18:
                        self._cursor_trail = self._cursor_trail[-18:]
            self._canvas_dirty = True
        self._request_redraw()

    def end_ai_cursor(self, immediate: bool = False) -> None:
        """Smoothly fade out the AI cursor aura & comet trail (or clear instantly on interrupt)."""
        if not self.enabled:
            return
        now = time.monotonic()
        with self._lock:
            if immediate:
                self._cursor_state = None
                self._cursor_trail.clear()
            elif self._cursor_state is not None:
                self._cursor_state.active = False
                self._cursor_state.ended_at = now
            self._canvas_dirty = True
        self._request_redraw()

    def add_annotations(
        self,
        items: list[dict[str, Any]],
        cs: CoordSpace,
        replace: bool = False,
    ) -> list[str]:
        """Add visual screen annotations in canonical coordinates. Returns annotation IDs."""
        now = time.monotonic()
        ids: list[str] = []
        with self._lock:
            if replace:
                self._annotations.clear()
            for spec in items:
                item_id = str(spec.get("id") or f"ann_{uuid.uuid4().hex[:8]}")
                kind = str(spec["kind"])
                ttl_ms = spec.get("ttl_ms")
                expires_at = (now + ttl_ms / 1000.0) if (ttl_ms is not None and ttl_ms > 0) else None
                phys_coords: dict[str, int] = {}

                if kind in ("box", "rect", "highlight", "fill", "platter"):
                    x1, y1 = canonical_to_physical(cs, int(spec["x"]), int(spec["y"]))
                    x2, y2 = canonical_to_physical(
                        cs, int(spec["x"]) + int(spec["width"]), int(spec["y"]) + int(spec["height"])
                    )
                    phys_coords = {
                        "x": min(x1, x2),
                        "y": min(y1, y2),
                        "width": max(2, abs(x2 - x1)),
                        "height": max(2, abs(y2 - y1)),
                    }
                    if kind == "platter" and spec.get("radius") is not None:
                        phys_coords["radius"] = max(4, int(round(int(spec["radius"]) * cs.scale_x)))
                elif kind in ("circle", "arc"):
                    cx, cy = canonical_to_physical(cs, int(spec["x"]), int(spec["y"]))
                    r_phys = max(4, int(round(int(spec.get("radius", 24)) * cs.scale_x)))
                    phys_coords = {"x": cx, "y": cy, "radius": r_phys}
                    if kind == "arc":
                        phys_coords["start_degrees"] = int(spec.get("start_degrees", 0))
                        phys_coords["end_degrees"] = int(spec.get("end_degrees", 180))
                elif kind in ("polyline", "ink"):
                    raw_pts = spec.get("points") or []
                    if len(raw_pts) < 2:
                        raise ValueError(f"{kind} requires at least 2 [x, y] points.")
                    phys_pts = [
                        list(canonical_to_physical(cs, int(pt[0]), int(pt[1])))
                        for pt in raw_pts
                    ]
                    phys_coords = {"points": phys_pts}  # type: ignore[assignment]
                elif kind in ("line", "arrow"):
                    x1, y1 = canonical_to_physical(cs, int(spec["x1"]), int(spec["y1"]))
                    x2, y2 = canonical_to_physical(cs, int(spec["x2"]), int(spec["y2"]))
                    phys_coords = {"x1": x1, "y1": y1, "x2": x2, "y2": y2}
                elif kind == "label":
                    lx, ly = canonical_to_physical(cs, int(spec["x"]), int(spec["y"]))
                    phys_coords = {"x": lx, "y": ly}
                else:
                    raise ValueError(f"Unknown overlay kind: {kind!r}")

                self._annotations[item_id] = AnnotationItem(
                    id=item_id,
                    kind=kind,
                    coords=phys_coords,
                    color=str(spec.get("color") or "cyan"),
                    label=str(spec.get("label") or ""),
                    thickness=int(spec.get("thickness", 3)),
                    expires_at=expires_at,
                )
                ids.append(item_id)
            self._canvas_dirty = True
        self._request_redraw()
        return ids

    def clear_annotations(self, ids: list[str] | None = None) -> int:
        """Clear all annotations (or specific IDs). Returns count cleared."""
        with self._lock:
            if not ids:
                count = len(self._annotations)
                self._annotations.clear()
            else:
                count = 0
                for i in ids:
                    if i in self._annotations:
                        del self._annotations[i]
                        count += 1
            self._canvas_dirty = True
        self._request_redraw()
        return count

    def active_annotation_count(self) -> int:
        with self._lock:
            return len(self._annotations)

    # ---- Win32 Layered Window Thread ----

    def _present_rgba(self, hwnd: int, x: int, y: int, img: Image.Image) -> None:
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32

        w, h = img.size
        bgra = _rgba_to_premultiplied_bgra(img)

        screen_dc = user32.GetDC(None)
        mem_dc = gdi32.CreateCompatibleDC(screen_dc)

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        bits_ptr = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(
            mem_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0
        )
        if not hbmp or not bits_ptr:
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(None, screen_dc)
            return

        old_bmp = gdi32.SelectObject(mem_dc, hbmp)
        try:
            ctypes.memmove(bits_ptr, bgra.ctypes.data, bgra.nbytes)
            pt_dst = wt.POINT(x, y)
            size = wt.SIZE(w, h)
            pt_src = wt.POINT(0, 0)
            blend = _BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
            user32.UpdateLayeredWindow(
                wt.HWND(hwnd),
                screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(size),
                mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                ULW_ALPHA,
            )
        finally:
            gdi32.SelectObject(mem_dc, old_bmp)
            gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(None, screen_dc)

    def _window_loop(self) -> None:
        ensure_dpi_aware()
        user32 = ctypes.WinDLL("user32")
        kernel32 = ctypes.WinDLL("kernel32")
        gdi32 = ctypes.WinDLL("gdi32")

        # Proper 64-bit ctypes argtypes/restypes so handles are never truncated on x64
        kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wt.HMODULE
        user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.DefWindowProcW.restype = LRESULT
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
        user32.RegisterClassExW.restype = wt.ATOM
        user32.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
        user32.UnregisterClassW.restype = wt.BOOL
        user32.CreateWindowExW.argtypes = [
            wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
        ]
        user32.CreateWindowExW.restype = wt.HWND
        user32.DestroyWindow.argtypes = [wt.HWND]
        user32.DestroyWindow.restype = wt.BOOL
        user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wt.BOOL
        user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.PostMessageW.restype = wt.BOOL
        user32.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, ctypes.c_void_p]
        user32.SetTimer.restype = ctypes.c_size_t
        user32.KillTimer.argtypes = [wt.HWND, ctypes.c_size_t]
        user32.KillTimer.restype = wt.BOOL
        user32.UpdateLayeredWindow.argtypes = [
            wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE),
            wt.HDC, ctypes.POINTER(wt.POINT), wt.COLORREF,
            ctypes.POINTER(_BLENDFUNCTION), wt.DWORD,
        ]
        user32.UpdateLayeredWindow.restype = wt.BOOL
        user32.GetDC.argtypes = [wt.HWND]
        user32.GetDC.restype = wt.HDC
        user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
        gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
        gdi32.CreateCompatibleDC.restype = wt.HDC
        gdi32.CreateDIBSection.argtypes = [
            wt.HDC,
            ctypes.c_void_p,
            wt.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wt.HANDLE,
            wt.DWORD,
        ]
        gdi32.CreateDIBSection.restype = wt.HBITMAP
        gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
        gdi32.SelectObject.restype = wt.HGDIOBJ
        gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
        gdi32.DeleteDC.argtypes = [wt.HDC]
        user32.SetWindowDisplayAffinity.argtypes = [wt.HWND, wt.DWORD]
        user32.SetWindowDisplayAffinity.restype = wt.BOOL

        self._tid = int(kernel32.GetCurrentThreadId())
        hinstance = kernel32.GetModuleHandleW(None)
        class_name = f"PrismDeskOverlay_{self._tid}"

        def _repaint_all() -> None:
            now = time.monotonic()
            with self._lock:
                self._redraw_pending = False
                # Prune expired annotations & finished ripples
                expired = [
                    k for k, v in self._annotations.items() if v.expires_at is not None and now >= v.expires_at
                ]
                for k in expired:
                    del self._annotations[k]
                    self._canvas_dirty = True

                before_rip = len(self._ripples)
                self._ripples = [r for r in self._ripples if (now - r.started_at) <= r.duration_s]
                if before_rip > 0:
                    self._canvas_dirty = True

                before_trail = len(self._cursor_trail)
                self._cursor_trail = [pt for pt in self._cursor_trail if (now - pt.ts) <= TRAIL_LIFETIME_S]
                if before_trail > 0:
                    self._canvas_dirty = True

                if self._cursor_state is not None:
                    self._canvas_dirty = True
                    if (
                        not self._cursor_state.active
                        and self._cursor_state.ended_at is not None
                        and (now - self._cursor_state.ended_at) > self._cursor_state.fade_s
                    ):
                        self._cursor_state = None

                # Prune expired multi-agent trails & faded agent cursors
                dead_agents: list[str] = []
                for aid, ac in self._agent_cursors.items():
                    self._canvas_dirty = True
                    if not ac.active and ac.ended_at is not None and (now - ac.ended_at) > ac.fade_s:
                        dead_agents.append(aid)
                    elif ac.idle_ttl_s > 0 and (now - ac.updated_at) > (ac.idle_ttl_s + ac.fade_s):
                        dead_agents.append(aid)
                for aid in dead_agents:
                    self._agent_cursors.pop(aid, None)
                    self._agent_trails.pop(aid, None)
                for aid in list(self._agent_trails.keys()):
                    prev_len = len(self._agent_trails[aid])
                    self._agent_trails[aid] = [
                        pt for pt in self._agent_trails[aid] if (now - pt.ts) <= TRAIL_LIFETIME_S
                    ]
                    if prev_len > 0:
                        self._canvas_dirty = True
                    if not self._agent_trails[aid] and aid not in self._agent_cursors:
                        del self._agent_trails[aid]

                hud_dirty = self._hud_dirty
                hud_mode = self._hud_mode
                hud_detail = self._hud_detail
                self._hud_dirty = False

                canvas_dirty = self._canvas_dirty
                anns = list(self._annotations.values())
                rips = list(self._ripples)
                trail = list(self._cursor_trail)
                c_state = (
                    AICursorState(
                        px=self._cursor_state.px,
                        py=self._cursor_state.py,
                        active=self._cursor_state.active,
                        mode=self._cursor_state.mode,
                        ended_at=self._cursor_state.ended_at,
                        fade_s=self._cursor_state.fade_s,
                    )
                    if self._cursor_state is not None
                    else None
                )
                a_cursors = [
                    AgentCursorState(
                        agent_id=ac.agent_id,
                        px=ac.px,
                        py=ac.py,
                        color=ac.color,
                        label=ac.label,
                        active=ac.active,
                        updated_at=ac.updated_at,
                        ended_at=ac.ended_at,
                        idle_ttl_s=ac.idle_ttl_s,
                        fade_s=ac.fade_s,
                    )
                    for ac in self._agent_cursors.values()
                ]
                a_trails = {aid: list(pts) for aid, pts in self._agent_trails.items()}
                self._canvas_dirty = False

            if hud_dirty and self._hud_hwnd:
                if hud_mode == "idle":
                    user32.ShowWindow(wt.HWND(self._hud_hwnd), SW_HIDE)
                else:
                    mons = list_monitors()
                    pm = mons[0]
                    hud_w, hud_h = 440, 46
                    hx = pm.left + (pm.width - hud_w) // 2
                    hy = pm.top + 14
                    hud_img = render_hud_image(hud_mode, hud_detail, width=hud_w, height=hud_h)
                    self._present_rgba(self._hud_hwnd, hx, hy, hud_img)
                    user32.ShowWindow(wt.HWND(self._hud_hwnd), SW_SHOWNOACTIVATE)

            if canvas_dirty and self._canvas_hwnd:
                if not anns and not rips and not trail and c_state is None and not a_cursors:
                    user32.ShowWindow(wt.HWND(self._canvas_hwnd), SW_HIDE)
                else:
                    vd = get_virtual_desktop()
                    bounds = compute_canvas_bounds(
                        vd,
                        anns,
                        rips,
                        trail,
                        c_state,
                        agent_cursors=a_cursors,
                        agent_trails=a_trails,
                    )
                    if bounds is None:
                        user32.ShowWindow(wt.HWND(self._canvas_hwnd), SW_HIDE)
                    else:
                        canvas_img = render_canvas_image(
                            bounds,
                            anns,
                            rips,
                            now,
                            cursor_trail=trail,
                            cursor_state=c_state,
                            agent_cursors=a_cursors,
                            agent_trails=a_trails,
                        )
                        self._present_rgba(self._canvas_hwnd, bounds.left, bounds.top, canvas_img)
                        user32.ShowWindow(wt.HWND(self._canvas_hwnd), SW_SHOWNOACTIVATE)

        def _apply_affinities() -> None:
            with self._lock:
                ex_hud = self.exclude_hud_from_capture
                ex_canvas = self.exclude_canvas_from_capture
            if self._hud_hwnd:
                user32.SetWindowDisplayAffinity(
                    wt.HWND(self._hud_hwnd), WDA_EXCLUDEFROMCAPTURE if ex_hud else 0
                )
            if self._canvas_hwnd:
                user32.SetWindowDisplayAffinity(
                    wt.HWND(self._canvas_hwnd), WDA_EXCLUDEFROMCAPTURE if ex_canvas else 0
                )

        def _wnd_proc(hwnd, msg, wparam, lparam):
            if msg in (WM_PD_REDRAW, WM_TIMER):
                try:
                    _repaint_all()
                except Exception:
                    pass
                return 0
            if msg == WM_PD_AFFINITY:
                try:
                    _apply_affinities()
                except Exception:
                    pass
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc = WNDPROC(_wnd_proc)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinstance
        wc.lpszClassName = class_name
        user32.RegisterClassExW(ctypes.byref(wc))

        ex_style = (
            WS_EX_LAYERED
            | WS_EX_TRANSPARENT
            | WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
        )

        self._hud_hwnd = int(
            user32.CreateWindowExW(
                ex_style, class_name, "PrismDesk HUD", WS_POPUP,
                0, 0, 1, 1, None, None, hinstance, None
            )
        )
        self._canvas_hwnd = int(
            user32.CreateWindowExW(
                ex_style, class_name, "PrismDesk Canvas", WS_POPUP,
                0, 0, 1, 1, None, None, hinstance, None
            )
        )

        _apply_affinities()

        # 16 ms (~60 fps) timer drives silky cursor trails, ripples & TTL expiration only when dirty
        if self._hud_hwnd:
            user32.SetTimer(wt.HWND(self._hud_hwnd), 1, 16, None)

        self._ready.set()

        msg = wt.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._hud_hwnd:
                user32.KillTimer(wt.HWND(self._hud_hwnd), 1)
                user32.DestroyWindow(wt.HWND(self._hud_hwnd))
            if self._canvas_hwnd:
                user32.DestroyWindow(wt.HWND(self._canvas_hwnd))
            user32.UnregisterClassW(class_name, hinstance)
            self._hud_hwnd = 0
            self._canvas_hwnd = 0
            self._tid = 0
