"""Hardware-aware human takeover detection, Hands-Free mode, global hotkeys, and user steering queue."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import math
import queue
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Literal

# Magic tag stamped into dwExtraInfo of all PrismDesk SendInput calls.
INPUT_MAGIC_EXTRA_INFO = 0x5052534D  # "PRSM"

ControlMode = Literal["supervised", "hands_free", "guide"]

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14

WM_QUIT = 0x0012
WM_SET_KEEP_AWAKE = 0x0407
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_RBUTTONDOWN = 0x0204
WM_MBUTTONDOWN = 0x0207
WM_XBUTTONDOWN = 0x020B

LLMHF_INJECTED = 0x00000001
LLMHF_LOWER_IL_INJECTED = 0x00000002
LLKHF_INJECTED = 0x00000010
LLKHF_LOWER_IL_INJECTED = 0x00000002

VK_ESCAPE = 0x1B
VK_SPACE = 0x20
VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_MENU = 0x12
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_SHIFT = 0x10
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_R = 0x52

# SetThreadExecutionState flags for Hands-Free display/system keep-awake
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

ULONG_PTR = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wt.POINT),
        ("mouseData", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


# ctypes.WINFUNCTYPE only exists on Windows builds of CPython. Fall back to CFUNCTYPE so this
# module (and everything importing it) loads on macOS/Linux for tests; hooks never start there.
_WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
HOOKPROC = _WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)


def set_system_keep_awake(enabled: bool) -> bool:
    """Prevent Windows from sleeping or turning off the display during Hands-Free automation."""
    if sys.platform != "win32":
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.SetThreadExecutionState.argtypes = [wt.DWORD]
        kernel32.SetThreadExecutionState.restype = wt.DWORD
        flags = (
            (ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
            if enabled
            else ES_CONTINUOUS
        )
        return bool(kernel32.SetThreadExecutionState(flags))
    except Exception:
        return False


@dataclass
class UserSteeringMessage:
    text: str
    source: str  # "typed" | "voice"
    timestamp: float

    def to_dict(self) -> dict[str, object]:
        return {
            "text": self.text,
            "source": self.source,
            "timestamp": round(self.timestamp, 3),
        }


@dataclass
class SafetySnapshot:
    mode: ControlMode
    paused: bool
    pause_reason: str | None
    active_batch: bool
    hooks_running: bool
    keep_awake: bool
    pending_user_messages: int
    last_interrupt_at: float | None

    def to_dict(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "paused": self.paused,
            "pause_reason": self.pause_reason,
            "active_batch": self.active_batch,
            "hooks_running": self.hooks_running,
            "keep_awake": self.keep_awake,
            "pending_user_messages": self.pending_user_messages,
            "last_interrupt_at": self.last_interrupt_at,
        }


class SafetyController:
    """Monitors physical mouse/keyboard input, manages Supervised vs. Hands-Free mode,
    global summon hotkey (Ctrl+Alt+Space), and user steering queue.

    - Supervised mode (default):
        * Physical mouse movement (> deadzone_px) or click during an active batch
          immediately aborts, releases all keys, and pauses control.
        * Double-Esc anytime immediately aborts and locks control in paused state.
    - Hands-Free mode (unattended autonomous execution):
        * Enables Windows keep-awake so screen/PC stay awake without human presence.
        * Ignores incidental mouse jitter so unattended runs aren't disrupted.
        * Double-Esc STILL immediately aborts and pauses as an unconditional emergency stop.
    - Global Hotkeys:
        * Double-Esc -> emergency stop + pause
        * Ctrl+Alt+Shift+R -> resume control
        * Ctrl+Alt+Space -> summon/toggle the Floating PrismDesk Command Bar
    """

    def __init__(
        self,
        mode: ControlMode = "supervised",
        mouse_deadzone_px: int = 28,
        double_esc_ms: int = 450,
        on_state_change: Callable[[SafetySnapshot], None] | None = None,
        on_summon_bar: Callable[[], None] | None = None,
    ) -> None:
        self.mouse_deadzone_px = max(5, int(mouse_deadzone_px))
        self.double_esc_ms = max(150, int(double_esc_ms))
        self._on_state_change = on_state_change
        self._on_summon_bar = on_summon_bar

        self._lock = threading.Lock()
        self._abort_event = threading.Event()
        self._mode: ControlMode = mode
        self._keep_awake: bool = mode == "hands_free"
        self._paused: bool = False
        self._pause_reason: str | None = None
        self._active_batch: bool = False
        self._last_interrupt_at: float | None = None

        self._user_messages: list[UserSteeringMessage] = []
        self._user_msg_event = threading.Event()
        self._listener_waiters: int = 0

        # Physical mouse anchor for deadzone measurement during an active batch
        self._mouse_anchor: tuple[int, int] | None = None
        self._mouse_anchor_ts: float = 0.0

        # Double-Esc tracking
        self._last_esc_ts: float = 0.0
        self._esc_is_down: bool = False
        self._esc_down_ts: float = 0.0

        # Physical modifier tracking for global hotkeys (distinguishes L/R keys)
        self._phys_mods: set[int] = set()

        # Win32 hook thread & non-blocking callback dispatcher state
        self._hook_thread: threading.Thread | None = None
        self._hook_tid: int = 0
        self._hook_py_ident: int = 0
        self._hooks_ready = threading.Event()
        self._hooks_running = False
        self._mouse_cb = None
        self._kbd_cb = None
        self._cb_queue: queue.Queue[Callable[[], None] | None] = queue.Queue()
        self._cb_thread: threading.Thread | None = None

        if self._keep_awake:
            set_system_keep_awake(True)

    def _dispatch_cb(self, fn: Callable[[], None]) -> None:
        """Run callbacks off the Win32 LL hook thread so LowLevelHooksTimeout is never exceeded."""
        if self._hook_py_ident and threading.get_ident() == self._hook_py_ident:
            self._cb_queue.put(fn)
        else:
            try:
                fn()
            except Exception:
                pass

    def _cb_loop(self) -> None:
        while True:
            fn = self._cb_queue.get()
            if fn is None:
                return
            try:
                fn()
            except Exception:
                pass

    def _apply_keep_awake(self, enabled: bool) -> None:
        """Apply SetThreadExecutionState on the owning hook thread when active (per-thread Win32 affinity)."""
        tid = self._hook_tid
        if sys.platform == "win32" and tid:
            try:
                user32 = ctypes.WinDLL("user32")
                user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
                user32.PostThreadMessageW.restype = wt.BOOL
                user32.PostThreadMessageW(tid, WM_SET_KEEP_AWAKE, 1 if enabled else 0, 0)
                return
            except Exception:
                pass
        set_system_keep_awake(enabled)

    def snapshot(self) -> SafetySnapshot:
        with self._lock:
            return SafetySnapshot(
                mode=self._mode,
                paused=self._paused,
                pause_reason=self._pause_reason,
                active_batch=self._active_batch,
                hooks_running=self._hooks_running,
                keep_awake=self._keep_awake,
                pending_user_messages=len(self._user_messages),
                last_interrupt_at=self._last_interrupt_at,
            )

    def _emit_state(self) -> None:
        cb = self._on_state_change
        if cb is not None:
            snap = self.snapshot()
            self._dispatch_cb(lambda: cb(snap))

    @property
    def mode(self) -> ControlMode:
        with self._lock:
            return self._mode

    def set_mode(self, mode: ControlMode, keep_awake: bool | None = None) -> SafetySnapshot:
        """Switch between 'supervised', 'hands_free', and 'guide' (draw/explain only, zero input) modes."""
        if mode not in ("supervised", "hands_free", "guide"):
            raise ValueError(f"Unsupported control mode: {mode!r}")
        apply_val: bool | None = None
        with self._lock:
            self._mode = mode
            new_awake = (mode == "hands_free") if keep_awake is None else bool(keep_awake)
            if new_awake != self._keep_awake:
                self._keep_awake = new_awake
                apply_val = new_awake
        if apply_val is not None:
            self._apply_keep_awake(apply_val)
        snap = self.snapshot()
        self._emit_state()
        return snap

    def has_active_listener(self) -> bool:
        with self._lock:
            return self._listener_waiters > 0

    def is_batch_active(self) -> bool:
        with self._lock:
            return self._active_batch

    def push_user_message(
        self, text: str, source: str = "typed", interrupt_batch: bool = True
    ) -> None:
        """Queue a live steering instruction from the user (Floating Bar text or mic)."""
        cleaned = text.strip()
        if not cleaned:
            return
        with self._lock:
            self._user_messages.append(
                UserSteeringMessage(text=cleaned, source=source, timestamp=time.time())
            )
            self._user_msg_event.set()
            if interrupt_batch and self._active_batch:
                self._abort_event.set()
                self._pause_reason = "user_steering"
                self._last_interrupt_at = time.time()
        self._emit_state()

    def drain_user_messages(self) -> list[dict[str, object]]:
        """Pop and return all pending user steering messages."""
        with self._lock:
            if not self._user_messages:
                return []
            msgs = [m.to_dict() for m in self._user_messages]
            self._user_messages.clear()
            self._user_msg_event.clear()
            return msgs

    def wait_for_user_message(self, timeout_ms: int = 30000) -> list[dict[str, object]]:
        """Block until one or more user messages arrive from the Floating Bar (or timeout)."""
        with self._lock:
            if self._user_messages:
                msgs = [m.to_dict() for m in self._user_messages]
                self._user_messages.clear()
                self._user_msg_event.clear()
                return msgs
            self._user_msg_event.clear()
            self._listener_waiters += 1
        try:
            self._user_msg_event.wait(timeout=max(0.1, timeout_ms / 1000.0))
            return self.drain_user_messages()
        finally:
            with self._lock:
                self._listener_waiters = max(0, self._listener_waiters - 1)

    def is_paused(self) -> tuple[bool, str | None]:
        with self._lock:
            return self._paused, self._pause_reason

    def is_aborted(self) -> bool:
        return self._abort_event.is_set()

    def begin_batch(self) -> tuple[bool, str | None]:
        """Mark start of an AI action batch. Returns (allowed, block_reason)."""
        with self._lock:
            if self._paused:
                return False, self._pause_reason or "paused"
            self._abort_event.clear()
            self._active_batch = True
            self._mouse_anchor = None
            self._mouse_anchor_ts = 0.0
        self._emit_state()
        return True, None

    def end_batch(self) -> None:
        with self._lock:
            self._active_batch = False
            self._mouse_anchor = None
            self._mouse_anchor_ts = 0.0
            # Soft steering interrupts do not lock subsequent calls once delivered
            if not self._paused and self._pause_reason == "user_steering":
                self._pause_reason = None
        self._emit_state()

    def check_interrupted(self) -> str | None:
        """Return interruption reason if the current batch must stop, else None."""
        if not self._abort_event.is_set():
            return None
        with self._lock:
            return self._pause_reason or "aborted"

    def trigger_interrupt(self, reason: str, pause: bool = True) -> None:
        """Trigger an immediate abort and optionally lock in paused state."""
        with self._lock:
            self._abort_event.set()
            if pause:
                self._paused = True
                self._pause_reason = reason
            self._last_interrupt_at = time.time()
        self._emit_state()

    def resume(self) -> SafetySnapshot:
        """Clear paused state so AI actions can execute again."""
        with self._lock:
            self._paused = False
            self._pause_reason = None
            self._abort_event.clear()
            self._mouse_anchor = None
        snap = self.snapshot()
        self._emit_state()
        return snap

    # ---- Pure state-machine handlers (called by hooks & unit tests) ----

    def on_physical_mouse_move(self, x: int, y: int, now: float | None = None) -> bool:
        """Process a physical (non-injected) mouse move. Returns True if it triggered abort."""
        ts = time.monotonic() if now is None else now
        triggered = False
        with self._lock:
            if not self._active_batch or self._mode == "hands_free":
                return False
            if self._mouse_anchor is None or (ts - self._mouse_anchor_ts) > 0.4:
                self._mouse_anchor = (x, y)
                self._mouse_anchor_ts = ts
                return False
            ax, ay = self._mouse_anchor
            dist = math.hypot(x - ax, y - ay)
            if dist >= self.mouse_deadzone_px:
                self._abort_event.set()
                self._paused = True
                self._pause_reason = "user_mouse"
                self._last_interrupt_at = time.time()
                triggered = True
        if triggered:
            self._emit_state()
        return triggered

    def on_physical_mouse_button(self, now: float | None = None) -> bool:
        """Process a physical (non-injected) mouse button down. Returns True if it triggered abort."""
        triggered = False
        with self._lock:
            if not self._active_batch or self._mode == "hands_free":
                return False
            self._abort_event.set()
            self._paused = True
            self._pause_reason = "user_mouse_click"
            self._last_interrupt_at = time.time()
            triggered = True
        if triggered:
            self._emit_state()
        return triggered

    def on_physical_key_down(self, vk: int, now: float | None = None) -> str | None:
        """Process a physical (non-injected) key down. Returns event name if triggered."""
        ts = time.monotonic() if now is None else now
        event: str | None = None
        summon = False
        with self._lock:
            if vk in (
                VK_CONTROL,
                VK_LCONTROL,
                VK_RCONTROL,
                VK_MENU,
                VK_LMENU,
                VK_RMENU,
                VK_SHIFT,
                VK_LSHIFT,
                VK_RSHIFT,
            ):
                self._phys_mods.add(vk)

            has_ctrl = bool(self._phys_mods & {VK_CONTROL, VK_LCONTROL, VK_RCONTROL})
            has_alt = bool(self._phys_mods & {VK_MENU, VK_LMENU, VK_RMENU})
            has_shift = bool(self._phys_mods & {VK_SHIFT, VK_LSHIFT, VK_RSHIFT})

            if vk == VK_ESCAPE:
                # Auto-recover if a prior WM_KEYUP was lost across UAC/Secure Desktop
                if self._esc_is_down and (ts - self._esc_down_ts) > 2.5:
                    self._esc_is_down = False
                # Double-Esc ALWAYS works, even in hands_free mode!
                if not self._esc_is_down:
                    self._esc_is_down = True
                    self._esc_down_ts = ts
                    if self._last_esc_ts > 0 and (ts - self._last_esc_ts) * 1000.0 <= self.double_esc_ms:
                        self._last_esc_ts = 0.0
                        self._abort_event.set()
                        self._paused = True
                        self._pause_reason = "double_escape"
                        self._last_interrupt_at = time.time()
                        event = "double_escape"
                    else:
                        self._last_esc_ts = ts
            elif vk == VK_R and self._paused and has_ctrl and has_alt and has_shift:
                self._paused = False
                self._pause_reason = None
                self._abort_event.clear()
                self._mouse_anchor = None
                event = "resumed"
            elif vk == VK_SPACE and has_ctrl and has_alt and not has_shift:
                summon = True
                event = "summon_bar"

        if summon and self._on_summon_bar is not None:
            cb_summon = self._on_summon_bar
            self._dispatch_cb(cb_summon)
        if event is not None and event != "summon_bar":
            self._emit_state()
        return event

    def on_physical_key_up(self, vk: int) -> None:
        """Process a physical (non-injected) key up."""
        with self._lock:
            if vk == VK_ESCAPE:
                self._esc_is_down = False
            elif vk in (
                VK_CONTROL,
                VK_LCONTROL,
                VK_RCONTROL,
                VK_MENU,
                VK_LMENU,
                VK_RMENU,
                VK_SHIFT,
                VK_LSHIFT,
                VK_RSHIFT,
            ):
                self._phys_mods.discard(vk)

    # ---- Win32 Low-Level Hook Thread ----

    def start(self) -> bool:
        """Start the background Win32 low-level hook thread. Safe to call multiple times."""
        if sys.platform != "win32":
            return False
        with self._lock:
            if self._hook_thread is not None and self._hook_thread.is_alive():
                return self._hooks_running
            self._hooks_ready.clear()
            if self._cb_thread is None or not self._cb_thread.is_alive():
                self._cb_thread = threading.Thread(
                    target=self._cb_loop,
                    name="prismdesk-safety-callbacks",
                    daemon=True,
                )
                self._cb_thread.start()
            t = threading.Thread(
                target=self._hook_loop,
                name="prismdesk-safety-hooks",
                daemon=True,
            )
            self._hook_thread = t
        t.start()
        self._hooks_ready.wait(timeout=2.0)
        return self._hooks_running

    def stop(self) -> None:
        """Cleanly unhook, release keep-awake, and stop the Win32 hook thread."""
        with self._lock:
            was_awake = self._keep_awake
            self._keep_awake = False
            tid = self._hook_tid
            t = self._hook_thread
            cbt = self._cb_thread
        if was_awake:
            self._apply_keep_awake(False)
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
        if cbt is not None and cbt.is_alive():
            self._cb_queue.put(None)
            cbt.join(timeout=1.0)
        with self._lock:
            self._hooks_running = False
            self._hook_tid = 0
            self._hook_py_ident = 0

    def _hook_loop(self) -> None:
        user32 = ctypes.WinDLL("user32")
        kernel32 = ctypes.WinDLL("kernel32")

        user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int,
            HOOKPROC,
            wt.HINSTANCE,
            wt.DWORD,
        ]
        user32.SetWindowsHookExW.restype = wt.HHOOK
        user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
        user32.CallNextHookEx.restype = LRESULT
        user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
        user32.UnhookWindowsHookEx.restype = wt.BOOL
        user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
        user32.GetMessageW.restype = wt.BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
        user32.TranslateMessage.restype = wt.BOOL
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
        user32.DispatchMessageW.restype = LRESULT
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wt.DWORD

        self._hook_tid = int(kernel32.GetCurrentThreadId())
        self._hook_py_ident = threading.get_ident()
        if self._keep_awake:
            set_system_keep_awake(True)

        def _mouse_proc(nCode, wParam, lParam):
            if nCode >= 0 and lParam:
                info = ctypes.cast(lParam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                injected = bool(
                    (info.flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED))
                    or info.dwExtraInfo == INPUT_MAGIC_EXTRA_INFO
                )
                if not injected:
                    if wParam == WM_MOUSEMOVE:
                        self.on_physical_mouse_move(int(info.pt.x), int(info.pt.y))
                    elif wParam in (
                        WM_LBUTTONDOWN,
                        WM_RBUTTONDOWN,
                        WM_MBUTTONDOWN,
                        WM_XBUTTONDOWN,
                    ):
                        self.on_physical_mouse_button()
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        def _kbd_proc(nCode, wParam, lParam):
            if nCode >= 0 and lParam:
                info = ctypes.cast(lParam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                injected = bool(
                    (info.flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED))
                    or info.dwExtraInfo == INPUT_MAGIC_EXTRA_INFO
                )
                if not injected:
                    vk = int(info.vkCode)
                    if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                        self.on_physical_key_down(vk)
                    elif wParam in (WM_KEYUP, WM_SYSKEYUP):
                        self.on_physical_key_up(vk)
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        self._mouse_cb = HOOKPROC(_mouse_proc)
        self._kbd_cb = HOOKPROC(_kbd_proc)

        h_mouse = user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_cb, None, 0)
        h_kbd = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kbd_cb, None, 0)

        self._hooks_running = bool(h_mouse and h_kbd)
        self._hooks_ready.set()

        if not self._hooks_running:
            if h_mouse:
                user32.UnhookWindowsHookEx(h_mouse)
            if h_kbd:
                user32.UnhookWindowsHookEx(h_kbd)
            set_system_keep_awake(False)
            return

        msg = wt.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_SET_KEEP_AWAKE:
                    set_system_keep_awake(bool(msg.wParam))
                    continue
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            set_system_keep_awake(False)
            if h_mouse:
                user32.UnhookWindowsHookEx(h_mouse)
            if h_kbd:
                user32.UnhookWindowsHookEx(h_kbd)
            self._hooks_running = False
            self._hook_tid = 0
            self._hook_py_ident = 0
