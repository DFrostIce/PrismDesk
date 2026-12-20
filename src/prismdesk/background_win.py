"""Zero-cursor-steal, zero-focus-steal Windows background window capture & interaction.

Combines:
1. Win32 PrintWindow(PW_RENDERFULLCONTENT) — captures occluded/background windows without focusing them.
2. Windows UI Automation Control Patterns (Invoke, Value, Toggle, SelectionItem, Scroll) — interacts
   directly with UI controls in background windows without moving the physical cursor or stealing focus.
3. Direct Win32 PostMessageW fallback (WM_LBUTTONDOWN/UP, WM_CHAR, WM_KEYDOWN/UP) for classic Win32 windows.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import re
import sys
import time
from typing import Any, Literal

from PIL import Image

from . import ensure_dpi_aware
from .capture import (
    CapturedFrame,
    DEFAULT_IMAGE_FORMAT,
    ImageFormat,
    draw_som_marks,
    encode_image,
)
from .input_engine import resolve_vk
from .uia import (
    CONTROL_TYPE_NAMES,
    TREE_SCOPE_SUBTREE,
    UIA_CONTROL_TYPE_PROPERTY_ID,
    UIA_INVOKE_PATTERN_ID,
    UIA_TOGGLE_PATTERN_ID,
    UIA_VALUE_PATTERN_ID,
    _get_uia,
)

PW_RENDERFULLCONTENT = 0x00000002
BI_RGB = 0
DIB_RGB_COLORS = 0

WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MOUSEMOVE = 0x0200
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002

UIA_SELECTION_ITEM_PATTERN_ID = 10010

BgActionKind = Literal[
    "invoke", "set_value", "toggle", "select", "click_pos", "type_chars", "keypress", "wait", "batch"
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


_WIN32_PROTOS: tuple[Any, Any] | None = None


def _setup_win32_protos():
    global _WIN32_PROTOS
    if _WIN32_PROTOS is not None:
        return _WIN32_PROTOS
    user32 = ctypes.WinDLL("user32")
    gdi32 = ctypes.WinDLL("gdi32")
    user32.IsWindow.argtypes = [wt.HWND]
    user32.IsWindow.restype = wt.BOOL
    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetWindowRect.restype = wt.BOOL
    user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetClientRect.restype = wt.BOOL
    user32.GetDC.argtypes = [wt.HWND]
    user32.GetDC.restype = wt.HDC
    user32.GetWindowDC.argtypes = [wt.HWND]
    user32.GetWindowDC.restype = wt.HDC
    user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    user32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
    user32.PrintWindow.restype = wt.BOOL
    user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.PostMessageW.restype = wt.BOOL
    user32.ChildWindowFromPointEx.argtypes = [wt.HWND, wt.POINT, wt.UINT]
    user32.ChildWindowFromPointEx.restype = wt.HWND
    user32.MapWindowPoints.argtypes = [wt.HWND, wt.HWND, ctypes.POINTER(wt.POINT), wt.UINT]
    user32.MapWindowPoints.restype = ctypes.c_int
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
    _WIN32_PROTOS = (user32, gdi32)
    return _WIN32_PROTOS


def capture_window_background(
    hwnd: int,
    fmt: ImageFormat = DEFAULT_IMAGE_FORMAT,
    quality: int = 82,
    max_dim: int = 1600,
    diff_only: bool = False,
    capture_engine: Any | None = None,
    som: bool = False,
    som_max: int = 60,
) -> tuple[CapturedFrame, dict[str, Any]]:
    """Capture a specific window via PrintWindow(PW_RENDERFULLCONTENT) without raising or focusing it."""
    ensure_dpi_aware()
    if sys.platform != "win32":
        raise RuntimeError("Background window capture is only supported on Windows.")

    user32, gdi32 = _setup_win32_protos()
    h = wt.HWND(int(hwnd))
    if not user32.IsWindow(h):
        raise ValueError(f"Window handle {hwnd} does not exist.")

    t0 = time.perf_counter()
    rect = wt.RECT()
    if not user32.GetWindowRect(h, ctypes.byref(rect)):
        raise RuntimeError(f"GetWindowRect failed for hwnd={hwnd}.")
    w = max(1, int(rect.right - rect.left))
    h_px = max(1, int(rect.bottom - rect.top))

    screen_dc = user32.GetDC(None)
    mem_dc = gdi32.CreateCompatibleDC(screen_dc)

    bmi = _BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h_px  # top-down DIB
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
        raise RuntimeError("CreateDIBSection failed for PrintWindow.")

    old_bmp = gdi32.SelectObject(mem_dc, hbmp)
    try:
        ok = bool(user32.PrintWindow(h, mem_dc, PW_RENDERFULLCONTENT))
        if not ok:
            ok = bool(user32.PrintWindow(h, mem_dc, 0))
        if not ok:
            raise RuntimeError(
                f"PrintWindow failed for hwnd={hwnd}. Window may be minimized or elevated."
            )
        raw_bytes = ctypes.string_at(bits_ptr, w * h_px * 4)
        img = Image.frombuffer("RGB", (w, h_px), raw_bytes, "raw", "BGRX", 0, 1).copy()
    finally:
        gdi32.SelectObject(mem_dc, old_bmp)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(None, screen_dc)

    orig_w, orig_h = img.size
    if max_dim > 0 and max(orig_w, orig_h) > max_dim:
        scale = max_dim / float(max(orig_w, orig_h))
        img = img.resize(
            (max(1, int(round(orig_w * scale))), max(1, int(round(orig_h * scale)))),
            Image.Resampling.BILINEAR,
        )
    full_scaled_w, full_scaled_h = img.size
    som_marks: list[dict[str, Any]] | None = None
    if som:
        try:
            from .coords import CoordSpace
            from .uia import inspect_ui as uia_inspect_ui

            # Build 1:1 physical CoordSpace anchored at window top-left so UIA rects are window-relative!
            win_cs = CoordSpace(
                monitor_index=None,
                origin_x=int(rect.left),
                origin_y=int(rect.top),
                physical_width=orig_w,
                physical_height=orig_h,
                canonical_width=orig_w,
                canonical_height=orig_h,
                scale_x=1.0,
                scale_y=1.0,
            )
            ui_res = uia_inspect_ui(
                cs=win_cs,
                hwnd=int(hwnd),
                max_depth=5,
                max_elements=max(60, int(som_max) * 2),
                interactive_only=True,
            )
            els = ui_res.get("elements") or []
            som_marks = draw_som_marks(
                img,
                els,
                max_marks=som_max,
                scale_x=full_scaled_w / float(max(1, orig_w)),
                scale_y=full_scaled_h / float(max(1, orig_h)),
            )
        except Exception:
            som_marks = []

    diff_meta: dict[str, Any] | None = None
    if capture_engine is not None and not som:
        tlen = user32.GetWindowTextLengthW(h)
        tbuf = ctypes.create_unicode_buffer(max(1, tlen + 1))
        if tlen > 0:
            user32.GetWindowTextW(h, tbuf, tlen + 1)
        win_title = tbuf.value[:120]
        img, diff_meta = capture_engine.apply_diff_crop(
            f"bg:{int(hwnd)}:{full_scaled_w}x{full_scaled_h}",
            img,
            diff_only=diff_only,
            context_id=f"hwnd:{int(hwnd)}:{win_title}",
        )
    t_cap = time.perf_counter()
    data, mime = encode_image(img, fmt=fmt, quality=quality)
    t_enc = time.perf_counter()

    frame = CapturedFrame(
        data=data,
        mime_type=mime,
        format=fmt,
        width=img.width,
        height=img.height,
        backend="printwindow",
        capture_ms=round((t_cap - t0) * 1000.0, 2),
        encode_ms=round((t_enc - t_cap) * 1000.0, 2),
    )
    meta: dict[str, Any] = {
        "hwnd": int(hwnd),
        "window_width": orig_w,
        "window_height": orig_h,
        "image_width": img.width,
        "image_height": img.height,
        "scale_x": round(orig_w / float(max(1, full_scaled_w)), 6),
        "scale_y": round(orig_h / float(max(1, full_scaled_h)), 6),
        "stole_focus": False,
        "moved_cursor": False,
    }
    if som_marks is not None:
        meta["som_marks"] = som_marks
    if diff_meta is not None:
        meta["diff"] = diff_meta
    return frame, meta


def _find_uia_element_raw(
    hwnd: int,
    name: str | None = None,
    name_regex: str | None = None,
    control_type: str | None = None,
    automation_id: str | None = None,
):
    uia, mod = _get_uia()
    root = uia.ElementFromHandle(wt.HWND(int(hwnd)))
    if not root:
        return None, mod

    name_lower = name.strip().lower() if name else None
    if name_regex and len(name_regex) > 256:
        raise ValueError("name_regex exceeds maximum length of 256 characters.")
    try:
        name_re = re.compile(name_regex, re.IGNORECASE) if name_regex else None
    except re.error as exc:
        raise ValueError(f"Invalid name_regex: {exc}") from exc
    ctype_lower = control_type.strip().lower() if control_type else None
    auto_lower = automation_id.strip().lower() if automation_id else None

    target_ct_id = None
    if ctype_lower:
        for cid, cname in CONTROL_TYPE_NAMES.items():
            if cname.lower() == ctype_lower:
                target_ct_id = cid
                break

    cond = (
        uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, target_ct_id)
        if target_ct_id is not None
        else uia.CreateTrueCondition()
    )
    arr = root.FindAll(TREE_SCOPE_SUBTREE, cond)
    if not arr:
        return None, mod

    total = int(arr.Length)
    for i in range(total):
        el = arr.GetElement(i)
        try:
            el_name = str(el.CurrentName or "").strip()
            el_auto = str(el.CurrentAutomationId or "").strip()
            el_ct = CONTROL_TYPE_NAMES.get(int(el.CurrentControlType), "")
        except Exception:
            continue
        if ctype_lower and el_ct.lower() != ctype_lower:
            continue
        if auto_lower and el_auto.lower() != auto_lower:
            continue
        if name_lower is not None:
            nl = el_name.lower()
            if nl != name_lower and name_lower not in nl:
                continue
        if name_re is not None and not name_re.search(el_name):
            continue
        return el, mod
    return None, mod


def _make_lparam(x: int, y: int) -> int:
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def background_window_action(
    hwnd: int,
    action: BgActionKind,
    name: str | None = None,
    name_regex: str | None = None,
    control_type: str | None = None,
    automation_id: str | None = None,
    text: str | None = None,
    x: int | None = None,
    y: int | None = None,
    button: Literal["left", "right"] = "left",
    key: str | None = None,
) -> dict[str, Any]:
    """Interact with a background window WITHOUT moving the physical cursor or stealing focus."""
    ensure_dpi_aware()
    if sys.platform != "win32":
        raise RuntimeError("background_window_action is only supported on Windows.")

    user32, _ = _setup_win32_protos()
    h = wt.HWND(int(hwnd))
    if not user32.IsWindow(h):
        return {"ok": False, "error": f"Window handle {hwnd} does not exist."}

    # ---- UI Automation Control Pattern actions (zero cursor, zero focus) ----
    if action in ("invoke", "set_value", "toggle", "select"):
        el, mod = _find_uia_element_raw(
            hwnd=hwnd,
            name=name,
            name_regex=name_regex,
            control_type=control_type,
            automation_id=automation_id,
        )
        if el is None:
            return {
                "ok": False,
                "action": action,
                "hwnd": int(hwnd),
                "error": "No matching UIA element found inside background window.",
            }
        el_name = str(getattr(el, "CurrentName", "") or "")
        el_ct = CONTROL_TYPE_NAMES.get(int(getattr(el, "CurrentControlType", 0) or 0), "")

        if action == "invoke":
            pat = el.GetCurrentPattern(UIA_INVOKE_PATTERN_ID)
            if not pat:
                return {
                    "ok": False,
                    "action": action,
                    "element": {"name": el_name, "control_type": el_ct},
                    "error": "Element does not support UIA InvokePattern (try 'toggle', 'select', 'click_pos', or browser_* for web pages).",
                }
            pat.QueryInterface(mod.IUIAutomationInvokePattern).Invoke()
            return {
                "ok": True,
                "action": "invoke",
                "hwnd": int(hwnd),
                "element": {"name": el_name, "control_type": el_ct},
                "moved_cursor": False,
                "stole_focus": False,
            }

        if action == "set_value":
            if text is None:
                return {"ok": False, "error": "text is required for set_value."}
            pat = el.GetCurrentPattern(UIA_VALUE_PATTERN_ID)
            if not pat:
                return {
                    "ok": False,
                    "action": action,
                    "element": {"name": el_name, "control_type": el_ct},
                    "error": "Element does not support UIA ValuePattern (try 'type_chars').",
                }
            pat.QueryInterface(mod.IUIAutomationValuePattern).SetValue(text)
            return {
                "ok": True,
                "action": "set_value",
                "hwnd": int(hwnd),
                "element": {"name": el_name, "control_type": el_ct},
                "length": len(text),
                "moved_cursor": False,
                "stole_focus": False,
            }

        if action == "toggle":
            pat = el.GetCurrentPattern(UIA_TOGGLE_PATTERN_ID)
            if not pat:
                return {
                    "ok": False,
                    "action": action,
                    "element": {"name": el_name, "control_type": el_ct},
                    "error": "Element does not support UIA TogglePattern.",
                }
            tp = pat.QueryInterface(mod.IUIAutomationTogglePattern)
            tp.Toggle()
            state = {0: "off", 1: "on", 2: "indeterminate"}.get(int(tp.CurrentToggleState), "unknown")
            return {
                "ok": True,
                "action": "toggle",
                "hwnd": int(hwnd),
                "element": {"name": el_name, "control_type": el_ct},
                "toggle_state": state,
                "moved_cursor": False,
                "stole_focus": False,
            }

        if action == "select":
            pat = el.GetCurrentPattern(UIA_SELECTION_ITEM_PATTERN_ID)
            if not pat:
                return {
                    "ok": False,
                    "action": action,
                    "element": {"name": el_name, "control_type": el_ct},
                    "error": "Element does not support UIA SelectionItemPattern.",
                }
            pat.QueryInterface(mod.IUIAutomationSelectionItemPattern).Select()
            return {
                "ok": True,
                "action": "select",
                "hwnd": int(hwnd),
                "element": {"name": el_name, "control_type": el_ct},
                "moved_cursor": False,
                "stole_focus": False,
            }

    # ---- Direct Win32 PostMessageW actions (zero cursor, zero focus) ----
    def _resolve_input_child() -> wt.HWND:
        target = h
        try:
            el, _ = _find_uia_element_raw(hwnd=hwnd, control_type="Edit")
            if el is None:
                el, _ = _find_uia_element_raw(hwnd=hwnd, control_type="Document")
            if el is not None:
                nh = int(getattr(el, "CurrentNativeWindowHandle", 0) or 0)
                if nh:
                    target = wt.HWND(nh)
        except Exception:
            pass
        return target

    def _hwnd_int(val: Any) -> int:
        if isinstance(val, int):
            return val
        return int(getattr(val, "value", 0) or 0)

    if action == "click_pos":
        if x is None or y is None:
            return {"ok": False, "error": "Window-relative x and y are required for click_pos."}
        target_h = h
        tx, ty = int(x), int(y)
        # Descend into direct child control at (x, y) and translate coordinates to child client space
        child = user32.ChildWindowFromPointEx(h, wt.POINT(tx, ty), 0x0001 | 0x0002)
        child_i = _hwnd_int(child)
        if child_i and child_i != int(hwnd):
            pt = wt.POINT(tx, ty)
            if user32.MapWindowPoints(h, wt.HWND(child_i), ctypes.byref(pt), 1):
                tx, ty = int(pt.x), int(pt.y)
                target_h = wt.HWND(child_i)
        lp = _make_lparam(tx, ty)
        user32.PostMessageW(target_h, WM_MOUSEMOVE, 0, lp)
        if button == "right":
            user32.PostMessageW(target_h, WM_RBUTTONDOWN, MK_RBUTTON, lp)
            time.sleep(0.015)
            user32.PostMessageW(target_h, WM_RBUTTONUP, 0, lp)
        else:
            user32.PostMessageW(target_h, WM_LBUTTONDOWN, MK_LBUTTON, lp)
            time.sleep(0.015)
            user32.PostMessageW(target_h, WM_LBUTTONUP, 0, lp)
        return {
            "ok": True,
            "action": "click_pos",
            "hwnd": int(hwnd),
            "target_hwnd": _hwnd_int(target_h),
            "x": int(x),
            "y": int(y),
            "moved_cursor": False,
            "stole_focus": False,
        }

    if action == "type_chars":
        if not text:
            return {"ok": False, "error": "text is required for type_chars."}
        target_h = _resolve_input_child()
        for ch in text:
            if ch == "\n":
                user32.PostMessageW(target_h, WM_KEYDOWN, 0x0D, 0)
                user32.PostMessageW(target_h, WM_KEYUP, 0x0D, 0)
            else:
                user32.PostMessageW(target_h, WM_CHAR, ord(ch), 0)
        return {
            "ok": True,
            "action": "type_chars",
            "hwnd": int(hwnd),
            "target_hwnd": _hwnd_int(target_h),
            "length": len(text),
            "moved_cursor": False,
            "stole_focus": False,
        }

    if action == "keypress":
        if not key:
            return {"ok": False, "error": "key is required for keypress."}
        vk = resolve_vk(key)
        target_h = _resolve_input_child()
        user32.PostMessageW(target_h, WM_KEYDOWN, vk, 0)
        time.sleep(0.015)
        user32.PostMessageW(target_h, WM_KEYUP, vk, 0)
        return {
            "ok": True,
            "action": "keypress",
            "hwnd": int(hwnd),
            "target_hwnd": _hwnd_int(target_h),
            "key": key,
            "moved_cursor": False,
            "stole_focus": False,
        }

    if action == "wait":
        ms = max(0, min(10000, int(x if x is not None else 100)))
        if ms > 0:
            time.sleep(ms / 1000.0)
        return {
            "ok": True,
            "action": "wait",
            "hwnd": int(hwnd),
            "ms": ms,
            "moved_cursor": False,
            "stole_focus": False,
        }

    return {"ok": False, "error": f"Unsupported background action: {action!r}"}


def background_window_batch(
    hwnd: int,
    actions: list[dict[str, Any]],
    pace_ms: int = 0,
    abort_check: Any | None = None,
) -> dict[str, Any]:
    """Execute 1..4000 zero-steal background window actions in a single MCP round-trip."""
    t0 = time.perf_counter()
    pace_s = max(0.0, min(2.0, int(pace_ms) / 1000.0))
    completed = 0
    step_results: list[dict[str, Any]] = []
    ok_all = True
    interrupted_by: str | None = None

    for idx, step in enumerate(actions):
        if abort_check is not None:
            reason = abort_check()
            if reason is not None:
                ok_all = False
                interrupted_by = str(reason)
                break
        act_kind = str(step.get("action") or step.get("type") or "").strip().lower()
        optional = bool(step.get("optional", False))
        if act_kind == "wait":
            ms = max(0, min(10000, int(step.get("ms", 100))))
            if ms > 0:
                time.sleep(ms / 1000.0)
            res = {"ok": True, "action": "wait", "ms": ms}
        else:
            res = background_window_action(
                hwnd=hwnd,
                action=act_kind,  # type: ignore[arg-type]
                name=step.get("name"),
                name_regex=step.get("name_regex"),
                control_type=step.get("control_type"),
                automation_id=step.get("automation_id"),
                text=step.get("text"),
                x=step.get("x"),
                y=step.get("y"),
                button=step.get("button", "left"),
                key=step.get("key"),
            )
        if not res.get("ok"):
            if optional:
                step_results.append({"step": idx, "skipped": True, **res})
                completed += 1
            else:
                ok_all = False
                step_results.append({"step": idx, **res})
                break
        else:
            completed += 1
            step_results.append({"step": idx, "action": act_kind, "ok": True})
        if pace_s > 0 and idx + 1 < len(actions):
            time.sleep(pace_s)

    out = {
        "ok": ok_all,
        "action": "batch",
        "hwnd": int(hwnd),
        "completed_steps": completed,
        "total_steps": len(actions),
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "step_results": step_results[-20:],
        "moved_cursor": False,
        "stole_focus": False,
    }
    if interrupted_by is not None:
        out["interrupted_by"] = interrupted_by
    return out
