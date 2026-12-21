"""Win32 window manager, cursor query, and thread-safe clipboard utilities."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import re
import sys
import time
from typing import Any

from . import ensure_dpi_aware
from .coords import CoordSpace, physical_rect_to_canonical, physical_to_canonical

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
SW_RESTORE = 9
SW_SHOW = 5
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    except Exception:
        _dwmapi = None

    _kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _kernel32.OpenProcess.restype = wt.HANDLE
    _kernel32.CloseHandle.argtypes = [wt.HANDLE]
    _kernel32.CloseHandle.restype = wt.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
    _kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    _kernel32.GlobalAlloc.restype = wt.HGLOBAL
    _kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalSize.argtypes = [wt.HGLOBAL]
    _kernel32.GlobalSize.restype = ctypes.c_size_t
    _kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
    _kernel32.GlobalUnlock.restype = wt.BOOL
    _kernel32.GlobalFree.argtypes = [wt.HGLOBAL]
    _kernel32.GlobalFree.restype = wt.HGLOBAL
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wt.HWND
    _user32.IsWindow.argtypes = [wt.HWND]
    _user32.IsWindow.restype = wt.BOOL
    _user32.IsWindowVisible.argtypes = [wt.HWND]
    _user32.IsWindowVisible.restype = wt.BOOL
    _user32.IsIconic.argtypes = [wt.HWND]
    _user32.IsIconic.restype = wt.BOOL
    _user32.IsZoomed.argtypes = [wt.HWND]
    _user32.IsZoomed.restype = wt.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = wt.LONG
    _user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _user32.GetWindowRect.restype = wt.BOOL
    _user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wt.BOOL
    _user32.BringWindowToTop.argtypes = [wt.HWND]
    _user32.BringWindowToTop.restype = wt.BOOL
    _user32.SetForegroundWindow.argtypes = [wt.HWND]
    _user32.SetForegroundWindow.restype = wt.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wt.DWORD
    _user32.GetClipboardData.argtypes = [wt.UINT]
    _user32.GetClipboardData.restype = wt.HANDLE
    _user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    _user32.SetClipboardData.restype = wt.HANDLE
    _user32.RegisterClipboardFormatW.argtypes = [wt.LPCWSTR]
    _user32.RegisterClipboardFormatW.restype = wt.UINT
    _user32.IsClipboardFormatAvailable.argtypes = [wt.UINT]
    _user32.IsClipboardFormatAvailable.restype = wt.BOOL
    _user32.GetClipboardOwner.argtypes = []
    _user32.GetClipboardOwner.restype = wt.HWND
    if _dwmapi is not None:
        _dwmapi.DwmGetWindowAttribute.argtypes = [
            wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD
        ]
        _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long


def get_cursor_pos() -> tuple[int, int]:
    """Return physical cursor (x, y) on the virtual desktop."""
    ensure_dpi_aware()
    if sys.platform != "win32":
        return (0, 0)
    pt = wt.POINT()
    if _user32.GetCursorPos(ctypes.byref(pt)):
        return (int(pt.x), int(pt.y))
    return (0, 0)


def _get_process_name(pid: int) -> str:
    if sys.platform != "win32" or pid <= 0:
        return ""
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf_len = wt.DWORD(512)
        buf = ctypes.create_unicode_buffer(buf_len.value)
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return os.path.basename(buf.value)
        return ""
    finally:
        _kernel32.CloseHandle(handle)


def get_window_process_name(hwnd: int) -> str:
    """Return executable basename (e.g. '1password.exe') for a Win32 HWND, or '' if unavailable."""
    if sys.platform != "win32" or not hwnd:
        return ""
    try:
        pid = wt.DWORD(0)
        _user32.GetWindowThreadProcessId(wt.HWND(int(hwnd)), ctypes.byref(pid))
        return _get_process_name(int(pid.value))
    except Exception:
        return ""


def _is_window_cloaked(hwnd: int) -> bool:
    if _dwmapi is None:
        return False
    cloaked = wt.DWORD(0)
    hr = _dwmapi.DwmGetWindowAttribute(
        wt.HWND(hwnd), DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
    )
    return hr == 0 and cloaked.value != 0


def _get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    rect = wt.RECT()
    if _dwmapi is not None:
        hr = _dwmapi.DwmGetWindowAttribute(
            wt.HWND(hwnd),
            DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
            return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    if _user32.GetWindowRect(wt.HWND(hwnd), ctypes.byref(rect)):
        return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    return None


def _describe_window(
    hwnd: int, cs: CoordSpace, fg_hwnd: int | None = None
) -> dict[str, Any] | None:
    if not hwnd or not _user32.IsWindow(wt.HWND(hwnd)):
        return None
    title_len = _user32.GetWindowTextLengthW(wt.HWND(hwnd))
    title_buf = ctypes.create_unicode_buffer(max(title_len + 1, 1))
    if title_len > 0:
        _user32.GetWindowTextW(wt.HWND(hwnd), title_buf, title_len + 1)
    title = title_buf.value

    cls_buf = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(wt.HWND(hwnd), cls_buf, 256)
    class_name = cls_buf.value

    pid = wt.DWORD(0)
    _user32.GetWindowThreadProcessId(wt.HWND(hwnd), ctypes.byref(pid))
    pid_int = int(pid.value)
    proc_name = _get_process_name(pid_int)

    rect = _get_window_rect(hwnd)
    if rect is None:
        rect = (0, 0, 0, 0)
    left, top, right, bottom = rect
    minimized = bool(_user32.IsIconic(wt.HWND(hwnd)))
    maximized = bool(_user32.IsZoomed(wt.HWND(hwnd)))

    return {
        "hwnd": int(hwnd),
        "title": title,
        "class_name": class_name,
        "process": proc_name,
        "pid": pid_int,
        "focused": (hwnd == fg_hwnd) if fg_hwnd is not None else False,
        "minimized": minimized,
        "maximized": maximized,
        "rect": physical_rect_to_canonical(cs, left, top, right, bottom),
        "physical_rect": {
            "x": left,
            "y": top,
            "width": max(0, right - left),
            "height": max(0, bottom - top),
        },
    }


def get_foreground_window_info(cs: CoordSpace) -> dict[str, Any] | None:
    """Return metadata for the currently focused Windows window."""
    ensure_dpi_aware()
    if sys.platform != "win32":
        return None
    hwnd = int(_user32.GetForegroundWindow() or 0)
    if not hwnd:
        return None
    return _describe_window(hwnd, cs, fg_hwnd=hwnd)


def list_windows(
    cs: CoordSpace,
    include_minimized: bool = False,
    exclude_hwnds: set[int] | None = None,
) -> list[dict[str, Any]]:
    """List visible top-level application windows in Z-order (front to back)."""
    ensure_dpi_aware()
    if sys.platform != "win32":
        return []

    fg_hwnd = int(_user32.GetForegroundWindow() or 0)
    excluded = exclude_hwnds or set()
    windows: list[dict[str, Any]] = []

    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _cb(hwnd, _lparam):
        h = int(hwnd)
        if h in excluded:
            return True
        if not _user32.IsWindowVisible(hwnd):
            return True
        if _is_window_cloaked(h):
            return True

        minimized = bool(_user32.IsIconic(hwnd))
        if minimized and not include_minimized:
            return True

        ex_style = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if ex_style & WS_EX_TOOLWINDOW:
            return True

        title_len = _user32.GetWindowTextLengthW(hwnd)
        if title_len <= 0:
            return True

        info = _describe_window(h, cs, fg_hwnd=fg_hwnd)
        if info is None:
            return True
        # Skip zero-area invisible helper windows unless minimized was explicitly requested
        if not minimized and (
            info["physical_rect"]["width"] <= 0 or info["physical_rect"]["height"] <= 0
        ):
            return True

        windows.append(info)
        return True

    cb = WNDENUMPROC(_cb)
    _user32.EnumWindows(cb, 0)
    return windows


def focus_window(
    cs: CoordSpace,
    hwnd: int | None = None,
    title_regex: str | None = None,
    process_name: str | None = None,
    pid: int | None = None,
    exclude_hwnds: set[int] | None = None,
) -> dict[str, Any]:
    """Restore (if minimized) and bring a matching window to the foreground."""
    ensure_dpi_aware()
    if sys.platform != "win32":
        raise RuntimeError("focus_window is only supported on Windows.")

    target_hwnd: int | None = None
    if hwnd is not None:
        if not _user32.IsWindow(wt.HWND(hwnd)):
            raise ValueError(f"Window handle {hwnd} does not exist.")
        target_hwnd = int(hwnd)
    else:
        candidates = list_windows(
            cs, include_minimized=True, exclude_hwnds=exclude_hwnds
        )
        if title_regex and len(title_regex) > 256:
            raise ValueError("title_regex exceeds maximum length of 256 characters.")
        try:
            title_re = re.compile(title_regex, re.IGNORECASE) if title_regex else None
        except re.error as exc:
            raise ValueError(f"Invalid title_regex: {exc}") from exc
        proc_lower = process_name.lower() if process_name else None
        for w in candidates:
            if pid is not None and w["pid"] != pid:
                continue
            if proc_lower is not None:
                p = w["process"].lower()
                if p != proc_lower and p != f"{proc_lower}.exe":
                    continue
            if title_re is not None and not title_re.search(w["title"]):
                continue
            target_hwnd = int(w["hwnd"])
            break
        if target_hwnd is None:
            raise LookupError(
                "No matching window found for the provided selector "
                f"(hwnd={hwnd}, title_regex={title_regex!r}, process_name={process_name!r}, pid={pid})."
            )

    th = wt.HWND(target_hwnd)
    if _user32.IsIconic(th):
        _user32.ShowWindow(th, SW_RESTORE)
    else:
        _user32.ShowWindow(th, SW_SHOW)

    # Reliably transfer foreground focus even if this server process is not currently foreground.
    fg = _user32.GetForegroundWindow()
    fg_tid = _user32.GetWindowThreadProcessId(fg, None) if fg else 0
    cur_tid = _kernel32.GetCurrentThreadId()
    target_tid = _user32.GetWindowThreadProcessId(th, None)

    attached_fg = False
    attached_target = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(_user32.AttachThreadInput(fg_tid, cur_tid, True))
        if target_tid and target_tid != cur_tid and target_tid != fg_tid:
            attached_target = bool(_user32.AttachThreadInput(target_tid, cur_tid, True))

        _user32.BringWindowToTop(th)
        ok = bool(_user32.SetForegroundWindow(th))
        if not ok:
            # Fallback: brief Alt press unlocks SetForegroundWindow on strict Windows policies
            VK_MENU = 0x12
            KEYEVENTF_KEYUP = 0x0002
            _user32.keybd_event(VK_MENU, 0, 0, 0)
            _user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
            _user32.SetForegroundWindow(th)
    finally:
        if attached_target:
            _user32.AttachThreadInput(target_tid, cur_tid, False)
        if attached_fg:
            _user32.AttachThreadInput(fg_tid, cur_tid, False)

    time.sleep(0.03)
    fg_after = int(_user32.GetForegroundWindow() or 0)
    info = _describe_window(target_hwnd, cs, fg_hwnd=fg_after)
    return {
        "ok": True,
        "focused_now": fg_after == target_hwnd,
        "window": info,
    }


def _open_clipboard_retry(attempts: int = 12, delay_s: float = 0.015) -> None:
    for _ in range(attempts):
        if _user32.OpenClipboard(None):
            return
        time.sleep(delay_s)
    raise RuntimeError("Could not open Windows clipboard (locked by another process).")


def clipboard_get() -> str:
    """Read UTF-16 text from the Windows clipboard."""
    if sys.platform != "win32":
        return ""
    _open_clipboard_retry()
    try:
        if not _user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        handle = _user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = _kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            _kernel32.GlobalUnlock(handle)
    finally:
        _user32.CloseClipboard()


# Clipboard formats that apps (notably password managers) add to mark content as private.
# Documented by Microsoft for clipboard monitors / Clipboard History; "Clipboard Viewer Ignore"
# is a widely used legacy convention (e.g. KeePass).
_PRIVATE_MARKER_FORMATS = (
    "ExcludeClipboardContentFromMonitorProcessing",
    "Clipboard Viewer Ignore",
)
# DWORD-valued formats; a value of 0 means "do not keep / sync this content".
_PRIVATE_DWORD_FORMATS = ("CanIncludeInClipboardHistory", "CanUploadToCloudClipboard")


def evaluate_clipboard_privacy(
    owner_process: str,
    exclude_apps: set[str] | None,
    marker_formats: list[str],
    zero_dword_formats: list[str],
) -> str | None:
    """Return a reason string if clipboard content should be withheld, else None (pure logic)."""
    if marker_formats:
        return f"marked private by the copying app ({marker_formats[0]})"
    if zero_dword_formats:
        return f"marked private by the copying app ({zero_dword_formats[0]}=0)"
    if owner_process and exclude_apps:
        from .capture import matches_excluded_app

        if matches_excluded_app(owner_process, exclude_apps):
            return f"copied from excluded app {owner_process}"
    return None


def clipboard_get_guarded(exclude_apps: set[str] | None = None) -> dict[str, Any]:
    """Read clipboard text unless it is marked private or owned by an excluded app.

    Returns {"text", "withheld", "reason", "owner_process"}. Withheld text is never read.
    """
    if sys.platform != "win32":
        return {"text": "", "withheld": False, "reason": None, "owner_process": ""}
    _open_clipboard_retry()
    try:
        owner_process = ""
        try:
            owner = _user32.GetClipboardOwner()
            if owner:
                owner_process = get_window_process_name(int(owner))
        except Exception:
            owner_process = ""

        markers: list[str] = []
        for name in _PRIVATE_MARKER_FORMATS:
            fmt = _user32.RegisterClipboardFormatW(name)
            if fmt and _user32.IsClipboardFormatAvailable(fmt):
                markers.append(name)

        zero_dwords: list[str] = []
        for name in _PRIVATE_DWORD_FORMATS:
            fmt = _user32.RegisterClipboardFormatW(name)
            if not fmt or not _user32.IsClipboardFormatAvailable(fmt):
                continue
            h = _user32.GetClipboardData(fmt)
            if not h:
                continue
            if int(_kernel32.GlobalSize(h) or 0) < 4:
                continue
            p = _kernel32.GlobalLock(h)
            if not p:
                continue
            try:
                if ctypes.c_uint32.from_address(p).value == 0:
                    zero_dwords.append(name)
            finally:
                _kernel32.GlobalUnlock(h)

        reason = evaluate_clipboard_privacy(owner_process, exclude_apps, markers, zero_dwords)
        if reason:
            return {"text": "", "withheld": True, "reason": reason, "owner_process": owner_process}

        text = ""
        if _user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            handle = _user32.GetClipboardData(CF_UNICODETEXT)
            if handle:
                ptr = _kernel32.GlobalLock(handle)
                if ptr:
                    try:
                        text = ctypes.wstring_at(ptr)
                    finally:
                        _kernel32.GlobalUnlock(handle)
        return {"text": text, "withheld": False, "reason": None, "owner_process": owner_process}
    finally:
        _user32.CloseClipboard()


def clipboard_set(text: str) -> int:
    """Write UTF-16 text to the Windows clipboard. Returns character length."""
    if sys.platform != "win32":
        return len(text)
    encoded = (text + "\x00").encode("utf-16-le")
    _open_clipboard_retry()
    try:
        if not _user32.EmptyClipboard():
            raise RuntimeError("EmptyClipboard failed.")
        hmem = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
        if not hmem:
            raise MemoryError("GlobalAlloc failed for clipboard text.")
        ptr = _kernel32.GlobalLock(hmem)
        if not ptr:
            _kernel32.GlobalFree(hmem)
            raise MemoryError("GlobalLock failed for clipboard text.")
        try:
            ctypes.memmove(ptr, encoded, len(encoded))
        finally:
            _kernel32.GlobalUnlock(hmem)
        if not _user32.SetClipboardData(CF_UNICODETEXT, hmem):
            _kernel32.GlobalFree(hmem)
            raise RuntimeError("SetClipboardData failed.")
        return len(text)
    finally:
        _user32.CloseClipboard()


def clipboard_clear() -> None:
    """Empty the Windows clipboard."""
    if sys.platform != "win32":
        return
    _open_clipboard_retry()
    try:
        _user32.EmptyClipboard()
    finally:
        _user32.CloseClipboard()


def get_cursor_info(cs: CoordSpace) -> dict[str, Any]:
    """Return cursor coordinates in both canonical and physical pixel spaces."""
    px, py = get_cursor_pos()
    cx, cy = physical_to_canonical(cs, px, py)
    return {
        "x": cx,
        "y": cy,
        "physical_x": px,
        "physical_y": py,
    }
