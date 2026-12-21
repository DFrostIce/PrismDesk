"""Win32 SendInput engine with layout-independent Unicode typing and fail-fast RELEASE_ALL."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import math
import ntpath
import os
import subprocess
import sys
import threading
import time
from typing import Any, Literal

from . import ensure_dpi_aware
from .coords import CoordSpace, canonical_to_physical, physical_to_sendinput_abs
from .safety import INPUT_MAGIC_EXTRA_INFO, SafetyController
from .windows_wm import clipboard_get_guarded, clipboard_set, get_cursor_pos

CursorSpeedPreset = Literal["fast", "balanced", "deliberate"]

CURSOR_PRESET_RATES: dict[str, float] = {
    "deliberate": 2600.0,
    "balanced": 5200.0,
    "fast": float("inf"),
}


def compute_move_duration_s(
    dist_px: float,
    preset: CursorSpeedPreset = "fast",
    speed_override: float | None = None,
) -> float:
    """Compute calibrated cursor travel duration in seconds.

    - Explicit speed_override > 5200 pts/s or preset == 'fast' -> instant (0.0s).
    - Explicit finite speed_override -> linear distance / speed (capped at 1.5s).
    - 'balanced' (5200 pts/s) & 'deliberate' (2600 pts/s) -> logarithmic curve calibrated at 600px.
    """
    if dist_px <= 2.0:
        return 0.0
    if speed_override is not None:
        if speed_override > 5200.0 or speed_override <= 0:
            return 0.0
        return min(1.5, dist_px / float(speed_override))
    if preset == "fast":
        return 0.0
    rate = CURSOR_PRESET_RATES.get(preset, 5200.0)
    # Logarithmic pacing calibrated so dist=600 takes 600/rate seconds
    dur = (600.0 / rate) * (math.log1p(dist_px / 600.0) / math.log(2.0))
    return min(1.2, max(0.015, dur))

ULONG_PTR = ctypes.c_size_t

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

WHEEL_DELTA = 120

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wt.DWORD),
        ("wParamL", wt.WORD),
        ("wParamH", wt.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wt.DWORD),
        ("union", _INPUT_UNION),
    ]


# Virtual key map (normalized lowercase names -> Win32 VK codes)
VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "bs": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "lshift": 0xA0,
    "rshift": 0xA1,
    "ctrl": 0x11,
    "control": 0x11,
    "lctrl": 0xA2,
    "rctrl": 0xA3,
    "alt": 0x12,
    "menu": 0x12,
    "option": 0x12,
    "lalt": 0xA4,
    "ralt": 0xA5,
    "altgr": 0xA5,
    "pause": 0x13,
    "capslock": 0x14,
    "caps": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "page_up": 0x21,
    "pgup": 0x21,
    "pagedown": 0x22,
    "page_down": 0x22,
    "pgdn": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "printscreen": 0x2C,
    "prtsc": 0x2C,
    "insert": 0x2D,
    "ins": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "super": 0x5B,
    "meta": 0x5B,
    "cmd": 0x5B,
    "command": 0x5B,
    "rwin": 0x5C,
    "apps": 0x5D,
    "context": 0x5D,
    "numlock": 0x90,
    "scrolllock": 0x91,
    "volume_mute": 0xAD,
    "volume_down": 0xAE,
    "volume_up": 0xAF,
    "media_next": 0xB0,
    "media_prev": 0xB1,
    "media_stop": 0xB2,
    "media_play_pause": 0xB3,
    "minus": 0xBD,
    "-": 0xBD,
    "equal": 0xBB,
    "equals": 0xBB,
    "=": 0xBB,
    "plus": 0xBB,
    "+": 0xBB,
    "comma": 0xBC,
    ",": 0xBC,
    "period": 0xBE,
    "dot": 0xBE,
    ".": 0xBE,
    "slash": 0xBF,
    "/": 0xBF,
    "semicolon": 0xBA,
    ";": 0xBA,
    "quote": 0xDE,
    "apostrophe": 0xDE,
    "'": 0xDE,
    "grave": 0xC0,
    "backtick": 0xC0,
    "`": 0xC0,
    "lbracket": 0xDB,
    "[": 0xDB,
    "rbracket": 0xDD,
    "]": 0xDD,
    "backslash": 0xDC,
    "\\": 0xDC,
}

for _i in range(1, 25):
    VK_MAP[f"f{_i}"] = 0x6F + _i
for _c in "abcdefghijklmnopqrstuvwxyz":
    VK_MAP[_c] = ord(_c.upper())
for _d in "0123456789":
    VK_MAP[_d] = ord(_d)

EXTENDED_VKS: set[int] = {
    0x21,  # PageUp
    0x22,  # PageDown
    0x23,  # End
    0x24,  # Home
    0x25,  # Left
    0x26,  # Up
    0x27,  # Right
    0x28,  # Down
    0x2C,  # PrintScreen
    0x2D,  # Insert
    0x2E,  # Delete
    0x5B,  # LWin
    0x5C,  # RWin
    0x5D,  # Apps
    0xA3,  # RCtrl
    0xA5,  # RAlt
}

BUTTON_FLAGS: dict[str, tuple[int, int]] = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}


def resolve_vk(key: str) -> int:
    """Resolve a human-readable key name to a Win32 virtual key code."""
    k = key.strip().lower()
    if k in VK_MAP:
        return VK_MAP[k]
    if len(key) == 1 and sys.platform == "win32":
        vk_scan = ctypes.windll.user32.VkKeyScanW(ord(key))
        vk = vk_scan & 0xFF
        if vk != 0xFF:
            return int(vk)
    raise ValueError(f"Unknown key name: {key!r}")


class InterruptedError_(RuntimeError):
    """Raised internally when the human interrupts an in-flight batch."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"Interrupted by {reason}")
        self.reason = reason


class Win32InputEngine:
    """Thread-safe Win32 SendInput executor with held-state tracking and fail-fast RELEASE_ALL."""

    def __init__(
        self,
        dry_run: bool = False,
        cursor_speed: CursorSpeedPreset = "balanced",
        exclude_apps_provider: Any | None = None,
    ) -> None:
        self.dry_run = dry_run
        self.cursor_speed: CursorSpeedPreset = cursor_speed
        self._exclude_apps_provider = exclude_apps_provider
        self._lock = threading.Lock()
        self._held_vks: list[int] = []
        self._held_buttons: list[str] = []
        if sys.platform == "win32":
            self._user32 = ctypes.WinDLL("user32", use_last_error=True)
            self._user32.SendInput.argtypes = [
                wt.UINT,
                ctypes.POINTER(_INPUT),
                ctypes.c_int,
            ]
            self._user32.SendInput.restype = wt.UINT
        else:
            self._user32 = None

    def set_cursor_speed(self, preset: CursorSpeedPreset) -> None:
        if preset not in ("fast", "balanced", "deliberate"):
            raise ValueError(f"Unsupported cursor speed preset: {preset!r}")
        self.cursor_speed = preset

    def _make_mouse_move_phys(self, cs: CoordSpace, px: int, py: int) -> _INPUT:
        dx, dy = physical_to_sendinput_abs(cs.virtual_desktop, px, py)
        inp = _INPUT()
        inp.type = INPUT_MOUSE
        inp.union.mi = _MOUSEINPUT(
            dx=dx,
            dy=dy,
            mouseData=0,
            dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            time=0,
            dwExtraInfo=INPUT_MAGIC_EXTRA_INFO,
        )
        return inp

    def _move_pointer_smooth(
        self,
        cs: CoordSpace,
        target_px: int,
        target_py: int,
        safety: SafetyController | None,
        speed_override: float | None = None,
        overlay: Any | None = None,
    ) -> None:
        hud_mode = "hands_free" if (safety is not None and safety.mode == "hands_free") else "acting"
        if self.dry_run or sys.platform != "win32":
            self._send_inputs([self._make_mouse_move_phys(cs, target_px, target_py)])
            return
        cur_x, cur_y = get_cursor_pos()
        dist = math.hypot(target_px - cur_x, target_py - cur_y)
        dur = compute_move_duration_s(
            dist, preset=self.cursor_speed, speed_override=speed_override
        )
        if dur <= 0.008:
            self._send_inputs([self._make_mouse_move_phys(cs, target_px, target_py)])
            if overlay is not None:
                # Stagger synthetic trail points so fast jumps sweep cleanly from tail to tip
                for frac, ts_off in ((0.0, -0.065), (0.33, -0.042), (0.66, -0.020), (1.0, 0.0)):
                    overlay.set_ai_cursor(
                        int(round(cur_x + (target_px - cur_x) * frac)),
                        int(round(cur_y + (target_py - cur_y) * frac)),
                        mode=hud_mode,
                        add_trail=True,
                        ts_offset_s=ts_off,
                    )
            return

        if overlay is not None:
            overlay.set_ai_cursor(cur_x, cur_y, mode=hud_mode, add_trail=True)

        steps = max(2, min(28, int(round(dur / 0.010))))
        step_dt = dur / float(steps)
        for i in range(1, steps + 1):
            if safety is not None:
                reason = safety.check_interrupted()
                if reason is not None:
                    raise InterruptedError_(reason)
            t = i / float(steps)
            # Smooth ease-out cubic feel
            eased = 1.0 - (1.0 - t) ** 3
            ix = int(round(cur_x + (target_px - cur_x) * eased))
            iy = int(round(cur_y + (target_py - cur_y) * eased))
            self._send_inputs([self._make_mouse_move_phys(cs, ix, iy)])
            if overlay is not None:
                overlay.set_ai_cursor(ix, iy, mode=hud_mode, add_trail=True)
            if i < steps:
                time.sleep(step_dt)

    def _send_inputs(self, inputs: list[_INPUT]) -> None:
        if not inputs or self.dry_run or sys.platform != "win32":
            return
        ensure_dpi_aware()
        arr = (_INPUT * len(inputs))(*inputs)
        sent = self._user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))
        if sent != len(inputs):
            err = ctypes.get_last_error()
            # UIPI (elevated window) can silently block SendInput; we avoid crashing on single drops
            # only if partial, otherwise raise when 0 sent.
            if sent == 0:
                raise RuntimeError(
                    f"Win32 SendInput failed (sent 0/{len(inputs)}, err={err}). "
                    "Target window may be elevated (Administrator/UAC)."
                )

    def _make_mouse_move(self, cs: CoordSpace, cx: int, cy: int) -> _INPUT:
        px, py = canonical_to_physical(cs, cx, cy)
        dx, dy = physical_to_sendinput_abs(cs.virtual_desktop, px, py)
        inp = _INPUT()
        inp.type = INPUT_MOUSE
        inp.union.mi = _MOUSEINPUT(
            dx=dx,
            dy=dy,
            mouseData=0,
            dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            time=0,
            dwExtraInfo=INPUT_MAGIC_EXTRA_INFO,
        )
        return inp

    def _make_mouse_button(self, button: str, down: bool) -> _INPUT:
        if button not in BUTTON_FLAGS:
            raise ValueError(f"Unsupported mouse button: {button!r}")
        flag = BUTTON_FLAGS[button][0] if down else BUTTON_FLAGS[button][1]
        inp = _INPUT()
        inp.type = INPUT_MOUSE
        inp.union.mi = _MOUSEINPUT(
            dx=0,
            dy=0,
            mouseData=0,
            dwFlags=flag,
            time=0,
            dwExtraInfo=INPUT_MAGIC_EXTRA_INFO,
        )
        return inp

    def _make_vk(self, vk: int, down: bool) -> _INPUT:
        flags = 0 if down else KEYEVENTF_KEYUP
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        inp = _INPUT()
        inp.type = INPUT_KEYBOARD
        inp.union.ki = _KEYBDINPUT(
            wVk=vk,
            wScan=0,
            dwFlags=flags,
            time=0,
            dwExtraInfo=INPUT_MAGIC_EXTRA_INFO,
        )
        return inp

    def _make_unicode_unit(self, code_unit: int, down: bool) -> _INPUT:
        flags = KEYEVENTF_UNICODE | (0 if down else KEYEVENTF_KEYUP)
        inp = _INPUT()
        inp.type = INPUT_KEYBOARD
        inp.union.ki = _KEYBDINPUT(
            wVk=0,
            wScan=code_unit,
            dwFlags=flags,
            time=0,
            dwExtraInfo=INPUT_MAGIC_EXTRA_INFO,
        )
        return inp

    def _press_vk(self, vk: int) -> None:
        self._send_inputs([self._make_vk(vk, True)])
        if vk not in self._held_vks:
            self._held_vks.append(vk)

    def _release_vk(self, vk: int) -> None:
        self._send_inputs([self._make_vk(vk, False)])
        if vk in self._held_vks:
            self._held_vks.remove(vk)

    def _press_button(self, button: str) -> None:
        self._send_inputs([self._make_mouse_button(button, True)])
        if button not in self._held_buttons:
            self._held_buttons.append(button)

    def _release_button(self, button: str) -> None:
        self._send_inputs([self._make_mouse_button(button, False)])
        if button in self._held_buttons:
            self._held_buttons.remove(button)

    def release_all(self) -> int:
        """Release every currently held mouse button and keyboard VK. Returns count released."""
        inputs: list[_INPUT] = []
        for btn in reversed(self._held_buttons):
            inputs.append(self._make_mouse_button(btn, False))
        for vk in reversed(self._held_vks):
            inputs.append(self._make_vk(vk, False))
        count = len(inputs)
        self._held_buttons.clear()
        self._held_vks.clear()
        if inputs:
            try:
                self._send_inputs(inputs)
            except Exception:
                pass
        return count

    def _sleep_interruptible(self, ms: int, safety: SafetyController | None) -> None:
        if ms <= 0:
            return
        end = time.perf_counter() + ms / 1000.0
        while True:
            if safety is not None:
                reason = safety.check_interrupted()
                if reason is not None:
                    raise InterruptedError_(reason)
            rem = end - time.perf_counter()
            if rem <= 0:
                return
            time.sleep(min(0.02, rem))

    def _type_unicode(self, text: str, safety: SafetyController | None) -> None:
        if not text:
            return
        # Encode to UTF-16LE code units so emoji / astral characters work cleanly.
        raw = text.encode("utf-16-le")
        units = [int.from_bytes(raw[i : i + 2], "little") for i in range(0, len(raw), 2)]
        # Send one character pair at a time with a tiny pace so WinUI 3 / RDP input queues never drop or repeat chars.
        for idx, u in enumerate(units):
            if safety is not None and (idx % 8 == 0):
                reason = safety.check_interrupted()
                if reason is not None:
                    raise InterruptedError_(reason)
            if u == 0x000A:  # '\n' -> Enter key
                self._send_inputs([self._make_vk(0x0D, True), self._make_vk(0x0D, False)])
            elif u == 0x000D:  # skip '\r'
                continue
            elif u == 0x0009:  # '\t' -> Tab key
                self._send_inputs([self._make_vk(0x09, True), self._make_vk(0x09, False)])
            else:
                self._send_inputs(
                    [self._make_unicode_unit(u, True), self._make_unicode_unit(u, False)]
                )
            if not self.dry_run and idx + 1 < len(units):
                time.sleep(0.003)

    def _type_via_clipboard(
        self,
        text: str,
        paste_combo: list[str] | None,
        safety: SafetyController | None,
    ) -> None:
        prev_clip: str | None = None
        if not self.dry_run and sys.platform == "win32":
            try:
                # Never re-write private clipboard content (e.g. a password copied from a password
                # manager): restoring it would drop its privacy markers, putting it into Clipboard
                # History and defeating the manager's auto-clear.
                excl = (
                    self._exclude_apps_provider()
                    if callable(self._exclude_apps_provider)
                    else None
                )
                saved = clipboard_get_guarded(excl)
                prev_clip = None if saved["withheld"] else saved["text"]
            except Exception:
                prev_clip = None
            clipboard_set(text)
        try:
            combo = paste_combo or ["ctrl", "v"]
            vks = [resolve_vk(k) for k in combo]
            for vk in vks:
                self._press_vk(vk)
            self._sleep_interruptible(25, safety)
            for vk in reversed(vks):
                self._release_vk(vk)
            self._sleep_interruptible(60, safety)
        finally:
            if prev_clip is not None and not self.dry_run and sys.platform == "win32":
                try:
                    clipboard_set(prev_clip)
                except Exception:
                    pass

    def _execute_single(
        self,
        action: dict[str, Any],
        cs: CoordSpace,
        safety: SafetyController | None,
        overlay: Any | None,
        capture: Any | None = None,
        monitors: list | None = None,
    ) -> None:
        atype = action["type"]

        if atype == "move":
            speed_ov = action.get("speed")
            if action.get("relative"):
                cur_x, cur_y = get_cursor_pos()
                dx_phys = int(round(int(action["x"]) * cs.scale_x))
                dy_phys = int(round(int(action["y"]) * cs.scale_y))
                tx = max(cs.virtual_desktop.left, min(cs.virtual_desktop.right - 1, cur_x + dx_phys))
                ty = max(cs.virtual_desktop.top, min(cs.virtual_desktop.bottom - 1, cur_y + dy_phys))
            else:
                tx, ty = canonical_to_physical(cs, int(action["x"]), int(action["y"]))
            self._move_pointer_smooth(
                cs, tx, ty, safety=safety, speed_override=speed_ov, overlay=overlay
            )
            return

        if atype in ("click", "double_click", "triple_click"):
            x, y = int(action["x"]), int(action["y"])
            button = action.get("button", "left")
            count = (
                2
                if atype == "double_click"
                else 3
                if atype == "triple_click"
                else int(action.get("count", 1))
            )
            modifiers = action.get("modifiers") or []
            mod_vks = [resolve_vk(m) for m in modifiers]

            px, py = canonical_to_physical(cs, x, y)
            self._move_pointer_smooth(cs, px, py, safety=safety, overlay=overlay)
            if overlay is not None:
                overlay.show_click_ripple(px, py, button=button)
            for vk in mod_vks:
                self._press_vk(vk)
            try:
                for i in range(count):
                    if safety is not None:
                        reason = safety.check_interrupted()
                        if reason is not None:
                            raise InterruptedError_(reason)
                    self._press_button(button)
                    time.sleep(0.015)
                    self._release_button(button)
                    if i + 1 < count:
                        time.sleep(0.045)
            finally:
                for vk in reversed(mod_vks):
                    self._release_vk(vk)
            return

        if atype == "mouse_down":
            if action.get("x") is not None and action.get("y") is not None:
                self._send_inputs(
                    [self._make_mouse_move(cs, int(action["x"]), int(action["y"]))]
                )
            self._press_button(action.get("button", "left"))
            return

        if atype == "mouse_up":
            if action.get("x") is not None and action.get("y") is not None:
                self._send_inputs(
                    [self._make_mouse_move(cs, int(action["x"]), int(action["y"]))]
                )
            self._release_button(action.get("button", "left"))
            return

        if atype == "drag":
            x1, y1 = int(action["start_x"]), int(action["start_y"])
            x2, y2 = int(action["end_x"]), int(action["end_y"])
            button = action.get("button", "left")
            steps = max(2, int(action.get("steps", 12)))
            duration_ms = max(0, int(action.get("duration_ms", 180)))
            step_sleep = duration_ms / float(steps)

            hud_mode = "hands_free" if (safety is not None and safety.mode == "hands_free") else "acting"
            px1, py1 = canonical_to_physical(cs, x1, y1)
            self._move_pointer_smooth(cs, px1, py1, safety=safety, overlay=overlay)
            self._sleep_interruptible(20, safety)
            self._press_button(button)
            self._sleep_interruptible(25, safety)
            for s in range(1, steps + 1):
                if safety is not None:
                    reason = safety.check_interrupted()
                    if reason is not None:
                        raise InterruptedError_(reason)
                t = s / float(steps)
                ix = int(round(x1 + (x2 - x1) * t))
                iy = int(round(y1 + (y2 - y1) * t))
                self._send_inputs([self._make_mouse_move(cs, ix, iy)])
                if overlay is not None:
                    pix, piy = canonical_to_physical(cs, ix, iy)
                    overlay.set_ai_cursor(pix, piy, mode=hud_mode, add_trail=True)
                if step_sleep > 0:
                    self._sleep_interruptible(int(round(step_sleep)), safety)
            self._release_button(button)
            return

        if atype == "path":
            raw_pts = action.get("points") or []
            pts = [(int(p[0]), int(p[1])) for p in raw_pts if isinstance(p, (list, tuple)) and len(p) == 2]
            if len(pts) < 2:
                raise ValueError("path action requires at least 2 [x, y] waypoints.")
            if bool(action.get("closed", False)) and pts[-1] != pts[0]:
                pts.append(pts[0])
            button = action.get("button", "left")
            mode = str(action.get("mode", "stroke")).strip().lower()
            duration_ms = max(0, int(action.get("duration_ms", 180)))
            steps_per_seg = max(1, min(30, int(action.get("steps_per_segment", 3))))
            hud_mode = "hands_free" if (safety is not None and safety.mode == "hands_free") else "acting"

            if mode == "click":
                # Polygon-tool mode: drag p0 -> p1, then click each subsequent vertex
                x0, y0 = pts[0]
                x1, y1 = pts[1]
                px0, py0 = canonical_to_physical(cs, x0, y0)
                self._move_pointer_smooth(cs, px0, py0, safety=safety, overlay=overlay)
                self._sleep_interruptible(12, safety)
                self._press_button(button)
                try:
                    seg_steps = max(2, steps_per_seg)
                    for s in range(1, seg_steps + 1):
                        if safety is not None:
                            reason = safety.check_interrupted()
                            if reason is not None:
                                raise InterruptedError_(reason)
                        t = s / float(seg_steps)
                        ix = int(round(x0 + (x1 - x0) * t))
                        iy = int(round(y0 + (y1 - y0) * t))
                        self._send_inputs([self._make_mouse_move(cs, ix, iy)])
                        if overlay is not None:
                            pix, piy = canonical_to_physical(cs, ix, iy)
                            overlay.set_ai_cursor(pix, piy, mode=hud_mode, add_trail=True)
                finally:
                    self._release_button(button)
                if len(pts) > 2:
                    per_v_ms = (duration_ms / float(len(pts) - 1)) if duration_ms > 0 else 0.0
                    for vx, vy in pts[2:]:
                        if safety is not None:
                            reason = safety.check_interrupted()
                            if reason is not None:
                                raise InterruptedError_(reason)
                        self._send_inputs([self._make_mouse_move(cs, vx, vy)])
                        if overlay is not None:
                            pvx, pvy = canonical_to_physical(cs, vx, vy)
                            overlay.set_ai_cursor(pvx, pvy, mode=hud_mode, add_trail=True)
                            overlay.show_click_ripple(pvx, pvy, button=button)
                        self._press_button(button)
                        self._sleep_interruptible(10, safety)
                        self._release_button(button)
                        if per_v_ms > 10:
                            self._sleep_interruptible(int(round(per_v_ms - 10)), safety)
                return

            # Continuous 'stroke' mode: hold button down once and interpolate smoothly through all waypoints
            x0, y0 = pts[0]
            px0, py0 = canonical_to_physical(cs, x0, y0)
            self._move_pointer_smooth(cs, px0, py0, safety=safety, overlay=overlay)
            self._sleep_interruptible(12, safety)
            total_steps = max(1, (len(pts) - 1) * steps_per_seg)
            step_sleep = (duration_ms / float(total_steps)) if duration_ms > 0 else 0.0
            self._press_button(button)
            try:
                self._sleep_interruptible(10, safety)
                for seg_i in range(len(pts) - 1):
                    sx, sy = pts[seg_i]
                    ex, ey = pts[seg_i + 1]
                    for s in range(1, steps_per_seg + 1):
                        if safety is not None:
                            reason = safety.check_interrupted()
                            if reason is not None:
                                raise InterruptedError_(reason)
                        t = s / float(steps_per_seg)
                        ix = int(round(sx + (ex - sx) * t))
                        iy = int(round(sy + (ey - sy) * t))
                        self._send_inputs([self._make_mouse_move(cs, ix, iy)])
                        if overlay is not None:
                            pix, piy = canonical_to_physical(cs, ix, iy)
                            overlay.set_ai_cursor(pix, piy, mode=hud_mode, add_trail=True)
                        if step_sleep >= 1.0:
                            self._sleep_interruptible(int(round(step_sleep)), safety)
            finally:
                self._release_button(button)
            return

        if atype == "scroll":
            if action.get("x") is not None and action.get("y") is not None:
                self._send_inputs(
                    [self._make_mouse_move(cs, int(action["x"]), int(action["y"]))]
                )
            direction = action.get("direction", "down")
            amount = max(1, int(action.get("amount", 3)))
            if direction in ("up", "down"):
                delta = WHEEL_DELTA * amount * (1 if direction == "up" else -1)
                flag = MOUSEEVENTF_WHEEL
            else:
                delta = WHEEL_DELTA * amount * (1 if direction == "right" else -1)
                flag = MOUSEEVENTF_HWHEEL
            inp = _INPUT()
            inp.type = INPUT_MOUSE
            inp.union.mi = _MOUSEINPUT(
                dx=0,
                dy=0,
                mouseData=ctypes.c_uint32(delta).value,
                dwFlags=flag,
                time=0,
                dwExtraInfo=INPUT_MAGIC_EXTRA_INFO,
            )
            self._send_inputs([inp])
            return

        if atype == "type":
            text = str(action["text"])
            method = action.get("method", "auto")
            paste_combo = action.get("paste_combo")
            use_clip = method == "clipboard" or (
                method == "auto" and (len(text) > 120 or "\n" in text)
            )
            if use_clip:
                self._type_via_clipboard(text, paste_combo, safety)
            else:
                self._type_unicode(text, safety)
            return

        if atype == "keypress":
            keys = action["keys"]
            vks = [resolve_vk(k) for k in keys]
            for vk in vks:
                self._press_vk(vk)
            self._sleep_interruptible(20, safety)
            for vk in reversed(vks):
                self._release_vk(vk)
            return

        if atype == "key_down":
            self._press_vk(resolve_vk(action["key"]))
            return

        if atype == "key_up":
            self._release_vk(resolve_vk(action["key"]))
            return

        if atype == "hold_key":
            vk = resolve_vk(action["key"])
            duration_ms = max(10, int(action.get("duration_ms", 250)))
            self._press_vk(vk)
            try:
                self._sleep_interruptible(duration_ms, safety)
            finally:
                self._release_vk(vk)
            return

        if atype == "wait":
            self._sleep_interruptible(max(0, int(action.get("ms", 250))), safety)
            return

        if atype == "wait_for_change":
            if self.dry_run or capture is None:
                return
            roi_raw = action.get("region")
            roi = (
                (int(roi_raw[0]), int(roi_raw[1]), int(roi_raw[2]), int(roi_raw[3]))
                if (isinstance(roi_raw, (list, tuple)) and len(roi_raw) == 4)
                else None
            )
            tc = action.get("target_color")
            rgb = None
            if isinstance(tc, str) and tc.strip():
                s = tc.strip().lstrip("#")
                if len(s) == 6:
                    rgb = (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
            wres = capture.watch_screen_change(
                cs=cs,
                timeout_ms=int(action.get("timeout_ms", 3000)),
                poll_ms=16,
                min_change_pct=float(action.get("min_change_pct", 0.25)),
                settle_after_change_ms=int(action.get("settle_ms", 40)),
                monitors=monitors,
                stop_check=(safety.check_interrupted if safety is not None else None),
                region=roi,
                target_rgb=rgb,
                color_tolerance=int(action.get("color_tolerance", 24)),
            )
            if wres.get("interrupted_by"):
                raise InterruptedError_(str(wres["interrupted_by"]))
            return

        if atype == "click_element":
            if self.dry_run:
                return
            from .uia import find_ui_elements

            wait_ms = max(0, int(action.get("wait_ms", 0)))
            optional = bool(action.get("optional", False))
            deadline = time.perf_counter() + wait_ms / 1000.0
            matches: list[dict[str, Any]] = []
            while True:
                if safety is not None:
                    reason = safety.check_interrupted()
                    if reason is not None:
                        raise InterruptedError_(reason)
                matches = find_ui_elements(
                    cs=cs,
                    name=action.get("name"),
                    name_regex=action.get("name_regex"),
                    control_type=action.get("control_type"),
                    automation_id=action.get("automation_id"),
                    hwnd=action.get("hwnd"),
                )
                if matches or time.perf_counter() >= deadline:
                    break
                self._sleep_interruptible(60, safety)
            if not matches:
                if optional:
                    return
                raise LookupError(
                    f"UI element not found in act(): name={action.get('name')!r}, control_type={action.get('control_type')!r}"
                )
            center = matches[0]["rect"]["center"]
            self._execute_single(
                {
                    "type": "click",
                    "x": int(center["x"]),
                    "y": int(center["y"]),
                    "button": action.get("button", "left"),
                    "count": int(action.get("count", 1)),
                },
                cs,
                safety,
                overlay,
                capture=capture,
                monitors=monitors,
            )
            return

        if atype == "type_element":
            if self.dry_run:
                return
            from .uia import find_ui_elements

            wait_ms = max(0, int(action.get("wait_ms", 0)))
            optional = bool(action.get("optional", False))
            deadline = time.perf_counter() + wait_ms / 1000.0
            matches: list[dict[str, Any]] = []
            while True:
                if safety is not None:
                    reason = safety.check_interrupted()
                    if reason is not None:
                        raise InterruptedError_(reason)
                matches = find_ui_elements(
                    cs=cs,
                    name=action.get("name"),
                    name_regex=action.get("name_regex"),
                    control_type=action.get("control_type"),
                    automation_id=action.get("automation_id"),
                    hwnd=action.get("hwnd"),
                )
                if matches or time.perf_counter() >= deadline:
                    break
                self._sleep_interruptible(60, safety)
            if not matches:
                if optional:
                    return
                raise LookupError(
                    f"UI element not found in type_element: name={action.get('name')!r}, control_type={action.get('control_type')!r}"
                )
            center = matches[0]["rect"]["center"]
            self._execute_single(
                {"type": "click", "x": int(center["x"]), "y": int(center["y"]), "button": "left", "count": 1},
                cs,
                safety,
                overlay,
                capture=capture,
                monitors=monitors,
            )
            self._sleep_interruptible(30, safety)
            if bool(action.get("clear", False)):
                self._execute_single({"type": "keypress", "keys": ["ctrl", "a"]}, cs, safety, overlay)
                self._sleep_interruptible(15, safety)
                self._execute_single({"type": "keypress", "keys": ["backspace"]}, cs, safety, overlay)
                self._sleep_interruptible(15, safety)
            self._execute_single(
                {"type": "type", "text": str(action.get("text", "")), "method": action.get("method", "auto")},
                cs,
                safety,
                overlay,
            )
            if bool(action.get("press_enter", False)):
                self._sleep_interruptible(15, safety)
                self._execute_single({"type": "keypress", "keys": ["enter"]}, cs, safety, overlay)
            return

        if atype == "focus_window":
            if self.dry_run:
                return
            from .windows_wm import focus_window as wm_focus_window

            optional = bool(action.get("optional", False))
            res = wm_focus_window(
                cs,
                hwnd=action.get("hwnd"),
                title_regex=action.get("title_regex"),
                process_name=action.get("process_name"),
                pid=action.get("pid"),
            )
            if not res.get("ok"):
                if optional:
                    return
                raise LookupError(
                    f"Window not found in focus_window: title_regex={action.get('title_regex')!r}, process_name={action.get('process_name')!r}"
                )
            self._sleep_interruptible(40, safety)
            return

        if atype == "wait_for_window":
            if self.dry_run:
                return
            import re
            from .windows_wm import focus_window as wm_focus_window, list_windows as wm_list_windows

            timeout_ms = max(50, int(action.get("timeout_ms", 5000)))
            optional = bool(action.get("optional", False))
            do_focus = bool(action.get("focus", True))
            title_rx = re.compile(str(action["title_regex"]), re.IGNORECASE) if action.get("title_regex") else None
            proc_want = str(action["process_name"]).strip().lower() if action.get("process_name") else None
            deadline = time.perf_counter() + timeout_ms / 1000.0
            matched_hwnd: int | None = None
            while True:
                if safety is not None:
                    reason = safety.check_interrupted()
                    if reason is not None:
                        raise InterruptedError_(reason)
                for w in wm_list_windows(cs, include_minimized=True):
                    if title_rx is not None and not title_rx.search(str(w.get("title") or "")):
                        continue
                    if proc_want is not None:
                        wp = str(w.get("process") or "").strip().lower()
                        if wp != proc_want and wp.removesuffix(".exe") != proc_want.removesuffix(".exe"):
                            continue
                    matched_hwnd = int(w["hwnd"])
                    break
                if matched_hwnd is not None or time.perf_counter() >= deadline:
                    break
                self._sleep_interruptible(80, safety)
            if matched_hwnd is None:
                if optional:
                    return
                raise TimeoutError(
                    f"Timed out waiting for window: title_regex={action.get('title_regex')!r}, process_name={action.get('process_name')!r}"
                )
            if do_focus:
                wm_focus_window(cs, hwnd=matched_hwnd)
                self._sleep_interruptible(40, safety)
            return

        raise ValueError(f"Unsupported action type: {atype!r}")

    def execute_batch(
        self,
        actions: list[dict[str, Any]],
        cs: CoordSpace,
        safety: SafetyController | None = None,
        overlay: Any | None = None,
        step_delay_ms: int = 12,
        capture: Any | None = None,
        monitors: list | None = None,
    ) -> dict[str, Any]:
        """Execute a sequence of actions atomically with human-takeover checks and RELEASE_ALL."""
        t0 = time.perf_counter()
        with self._lock:
            if safety is not None:
                allowed, block_reason = safety.begin_batch()
                if not allowed:
                    return {
                        "ok": False,
                        "paused": True,
                        "interrupted_by": block_reason,
                        "completed_steps": 0,
                        "total_steps": len(actions),
                        "elapsed_ms": 0.0,
                        "message": (
                            f"Control is currently paused ({block_reason}). "
                            "Wait for the user or ask before calling resume_control."
                        ),
                    }

            completed = 0
            released = 0
            interrupted_by: str | None = None
            error_msg: str | None = None

            try:
                hud_mode = (
                    "hands_free"
                    if (safety is not None and safety.mode == "hands_free")
                    else "acting"
                )
                if overlay is not None:
                    overlay.set_hud_status(hud_mode, _summarize_batch(actions))
                for idx, action in enumerate(actions):
                    if safety is not None:
                        reason = safety.check_interrupted()
                        if reason is not None:
                            raise InterruptedError_(reason)

                    if overlay is not None and len(actions) > 1:
                        overlay.set_hud_status(
                            hud_mode,
                            f"[{idx + 1}/{len(actions)}] {_summarize_action(action)}",
                        )

                    self._execute_single(
                        action, cs, safety, overlay, capture=capture, monitors=monitors
                    )
                    completed += 1

                    if idx + 1 < len(actions) and step_delay_ms > 0:
                        self._sleep_interruptible(step_delay_ms, safety)

            except InterruptedError_ as exc:
                interrupted_by = exc.reason
                released = self.release_all()
            except Exception as exc:
                error_msg = str(exc)
                released = self.release_all()
            finally:
                # Always release any dangling held keys/buttons when leaving a batch on error/interrupt
                if interrupted_by or error_msg:
                    released += self.release_all()
                if safety is not None:
                    safety.end_batch()
                if overlay is not None:
                    overlay.end_ai_cursor(immediate=bool(interrupted_by))
                    if interrupted_by:
                        overlay.set_hud_status(
                            "paused", f"Paused ({interrupted_by}) — Ctrl+Alt+Shift+R to resume"
                        )
                    else:
                        overlay.set_hud_status("idle", "")

            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            result: dict[str, Any] = {
                "ok": interrupted_by is None and error_msg is None,
                "completed_steps": completed,
                "total_steps": len(actions),
                "elapsed_ms": elapsed_ms,
            }
            if interrupted_by is not None:
                result["interrupted_by"] = interrupted_by
                result["paused"] = True
                result["released_inputs"] = released
                result["message"] = (
                    f"User interrupted execution ({interrupted_by}) after {completed}/{len(actions)} steps. "
                    "All held keys/buttons were released and control is now paused."
                )
            if error_msg is not None:
                result["error"] = error_msg
                result["released_inputs"] = released
            return result


def _summarize_action(action: dict[str, Any]) -> str:
    t = action.get("type", "action")
    if t in ("click", "double_click", "triple_click", "move"):
        return f"{t} ({action.get('x')}, {action.get('y')})"
    if t == "type":
        txt = str(action.get("text", ""))
        return f"type ({len(txt)} chars)"
    if t == "keypress":
        return "key " + "+".join(action.get("keys", []))
    if t == "drag":
        return f"drag ({action.get('start_x')},{action.get('start_y')})->({action.get('end_x')},{action.get('end_y')})"
    if t == "scroll":
        return f"scroll {action.get('direction', 'down')} x{action.get('amount', 3)}"
    if t == "wait":
        return f"wait {action.get('ms', 0)}ms"
    if t == "wait_for_change":
        return f"wait_change ({action.get('timeout_ms', 3000)}ms)"
    if t == "click_element":
        return f"click_el {action.get('name') or action.get('automation_id') or action.get('control_type') or ''}"
    return str(t)


def _summarize_batch(actions: list[dict[str, Any]]) -> str:
    if not actions:
        return "AI Active"
    if len(actions) == 1:
        return _summarize_action(actions[0])
    return f"{len(actions)} actions: {_summarize_action(actions[0])}"


_SAFE_URI_SCHEMES = ("http://", "https://", "ms-settings:", "mailto:")
# Windows Script Host / HTML Application types run code directly when opened.
_BLOCKED_SCRIPT_EXTS = (".hta", ".js", ".jse", ".vbs", ".vbe", ".wsf", ".wsh", ".scr", ".pif")

# Programs that run arbitrary commands/code, change system configuration, install software,
# or download files ("living off the land" binaries). Supervised mode asks before launching them.
_SENSITIVE_PROGRAMS = {
    # Shells, terminals and script hosts
    "cmd", "powershell", "pwsh", "powershell_ise", "wt", "conhost",
    "wscript", "cscript", "mshta",
    "bash", "sh", "wsl", "wslhost",
    # Script / code interpreters
    "python", "pythonw", "py", "pyw", "node", "deno", "bun", "perl", "ruby", "php", "java", "javaw",
    # Code execution via signed Windows binaries
    "rundll32", "regsvr32", "msiexec", "installutil", "msbuild", "regasm", "regsvcs",
    "cmstp", "odbcconf", "forfiles", "pcalua", "msxsl", "runas", "psexec", "psexec64",
    # Registry, services, scheduled tasks and system configuration
    "reg", "regedit", "regedt32", "sc", "schtasks", "at", "wmic", "net", "net1", "netsh",
    "bcdedit", "vssadmin", "wevtutil", "takeown", "icacls", "cacls", "fsutil", "diskpart",
    "mmc", "gpedit",
    # Downloaders
    "certutil", "bitsadmin", "curl", "wget",
}
_SENSITIVE_EXTS = (
    ".bat", ".cmd", ".ps1", ".psm1", ".psd1",  # scripts
    ".msi", ".msp", ".appx", ".msix", ".appinstaller",  # installers
    ".reg",  # registry imports
    ".lnk", ".url", ".appref-ms",  # shortcuts can point at anything, including the programs above
    ".msc", ".cpl",  # management consoles / Control Panel items
    ".jar", ".py", ".pyw",
)


_PROXY_LAUNCH_PROGRAMS = {
    "cmd", "powershell", "pwsh", "powershell_ise", "wt", "conhost",
    "wscript", "cscript", "mshta", "bash", "sh", "wsl", "wslhost",
    "runas", "psexec", "psexec64", "forfiles", "pcalua", "start",
}


def _normalize_launch_basename(token: str) -> tuple[str, str]:
    """Return ``(basename_lower, stem_without_exe)`` stripped of quotes and Windows trailing dots/spaces."""
    cleaned = str(token or "").strip().strip('"').strip("'").rstrip(". ")
    if not cleaned:
        return ("", "")
    base = ntpath.basename(cleaned).rstrip(". ").lower()
    stem = base[:-4] if base.endswith(".exe") else base
    return (base, stem)


def _launch_token_is_sensitive(token: str, *, allow_bare_program: bool = True) -> bool:
    base, stem = _normalize_launch_basename(token)
    if not base:
        return False
    if base.endswith(_SENSITIVE_EXTS):
        return True
    if stem in _SENSITIVE_PROGRAMS:
        if allow_bare_program or base.endswith((".exe", ".com")):
            return True
    return False


def is_sensitive_launch_target(target: str, args: list[str] | None = None) -> bool:
    """Return True if launching ``target`` (with ``args``) can run commands, change system
    configuration, install software, or download files.

    Arguments are checked too: script/installer extensions and explicit sensitive ``.exe`` binaries
    always trigger confirmation, and proxy launchers (like ``conhost.exe cmd``) also check bare
    program names without causing false positives on ordinary words (like ``notepad.exe at`` or
    ``explorer.exe C:\\projects\\net``).
    """
    if _launch_token_is_sensitive(target, allow_bare_program=True):
        return True
    _, target_stem = _normalize_launch_basename(target)
    is_proxy = target_stem in _PROXY_LAUNCH_PROGRAMS
    return any(_launch_token_is_sensitive(a, allow_bare_program=is_proxy) for a in (args or []))


def launch_application(target: str, args: list[str] | None = None) -> dict[str, Any]:
    """Launch an application, file, or safe URL on Windows with scheme/path safety checks."""
    cleaned = target.strip()
    if not cleaned:
        raise ValueError("launch target cannot be empty.")

    # Validate before the platform check so the security rules are testable on any OS.
    lower = cleaned.lower()
    lower_nodot = lower.rstrip(". ")
    if cleaned.startswith("\\\\") or cleaned.startswith("//"):
        raise ValueError("Launching UNC network paths is blocked for security.")
    if any(lower_nodot.endswith(ext) for ext in _BLOCKED_SCRIPT_EXTS):
        raise ValueError(f"Launching script/executable extension in {cleaned!r} is blocked for security.")

    is_uri = "://" in cleaned or lower.startswith(("ms-", "mailto:", "javascript:", "vbscript:", "file:"))
    if is_uri:
        if args:
            raise ValueError("URI targets cannot accept command-line args.")
        if not lower.startswith(_SAFE_URI_SCHEMES):
            raise ValueError(
                f"Blocked URI scheme in {cleaned!r}. Allowed schemes: http://, https://, ms-settings:, mailto:"
            )

    if sys.platform != "win32":
        raise RuntimeError("launch_application is only supported on Windows.")

    if is_uri:
        os.startfile(cleaned)  # type: ignore[attr-defined]
        return {"ok": True, "target": cleaned, "method": "shell_uri"}

    cmd = [cleaned] + (args or [])
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        return {"ok": True, "target": cleaned, "pid": proc.pid, "method": "spawn"}
    except FileNotFoundError:
        if not args and os.path.isfile(cleaned):
            os.startfile(cleaned)  # type: ignore[attr-defined]
            return {"ok": True, "target": cleaned, "method": "startfile"}
        raise

