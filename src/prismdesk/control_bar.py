"""Floating PrismDesk Command Bar, offline Windows voice steering, Live PiP, and Allow/Cancel popups."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import gc
import io
import os
import queue
import re
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from PIL import Image, ImageDraw

from .coords import list_monitors
from .input_engine import CursorSpeedPreset
from .job_object import assign_child_to_job
from .safety import ControlMode, SafetySnapshot

WDA_EXCLUDEFROMCAPTURE = 0x00000011
_MAX_MJPEG_BUF_BYTES = 8 * 1024 * 1024

_LOCAL_VOICE_COMMANDS: dict[str, tuple[str, Any]] = {
    # Emergency stop / pause / resume
    "stop": ("stop_ai", None),
    "stop ai": ("stop_ai", None),
    "stop now": ("stop_ai", None),
    "emergency stop": ("stop_ai", None),
    "freeze": ("stop_ai", None),
    "halt": ("stop_ai", None),
    "pause": ("pause", None),
    "pause ai": ("pause", None),
    "pause control": ("pause", None),
    "resume": ("resume", None),
    "resume ai": ("resume", None),
    "resume control": ("resume", None),
    "continue": ("resume", None),
    # Overlay & companion UI
    "clear screen": ("clear_overlays", None),
    "clear overlay": ("clear_overlays", None),
    "clear overlays": ("clear_overlays", None),
    "clear drawings": ("clear_overlays", None),
    "clear annotations": ("clear_overlays", None),
    "hide bar": ("set_bar_visible", False),
    "close bar": ("set_bar_visible", False),
    "hide command bar": ("set_bar_visible", False),
    "show pip": ("set_pip_visible", True),
    "open pip": ("set_pip_visible", True),
    "show preview": ("set_pip_visible", True),
    "hide pip": ("set_pip_visible", False),
    "close pip": ("set_pip_visible", False),
    "hide preview": ("set_pip_visible", False),
    # Control modes
    "guide mode": ("set_mode", "guide"),
    "switch to guide": ("set_mode", "guide"),
    "switch to guide mode": ("set_mode", "guide"),
    "read only mode": ("set_mode", "guide"),
    "supervised mode": ("set_mode", "supervised"),
    "switch to supervised": ("set_mode", "supervised"),
    "switch to supervised mode": ("set_mode", "supervised"),
    "hands free": ("set_mode", "hands_free"),
    "hands free mode": ("set_mode", "hands_free"),
    "switch to hands free": ("set_mode", "hands_free"),
    "switch to hands free mode": ("set_mode", "hands_free"),
    # Cursor speed presets
    "speed fast": ("set_speed", "fast"),
    "fast speed": ("set_speed", "fast"),
    "cursor fast": ("set_speed", "fast"),
    "speed balanced": ("set_speed", "balanced"),
    "balanced speed": ("set_speed", "balanced"),
    "normal speed": ("set_speed", "balanced"),
    "speed slow": ("set_speed", "deliberate"),
    "slow speed": ("set_speed", "deliberate"),
    "speed deliberate": ("set_speed", "deliberate"),
    "deliberate speed": ("set_speed", "deliberate"),
}


def parse_local_voice_command(text: str) -> tuple[str, Any] | None:
    """Match short, unambiguous local control commands (~0.05 ms, zero LLM round-trip).

    Returns ``(command_name, arg)`` or ``None`` if the text should be forwarded
    as a normal steering message to the connected AI.
    """
    cleaned = re.sub(r"[^a-z0-9\s]+", " ", str(text or "").lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return None
    # Strip optional leading wake word "prism" or "prismdesk"
    for prefix in ("prismdesk ", "prism "):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix) :].strip()
            break
    return _LOCAL_VOICE_COMMANDS.get(cleaned)


def _set_tk_capture_excluded(win, exclude: bool = True) -> int:
    """Apply or clear WDA_EXCLUDEFROMCAPTURE on a Tkinter Toplevel/Tk window and return its HWND."""
    if sys.platform != "win32":
        return 0
    try:
        win.update_idletasks()
        user32 = ctypes.WinDLL("user32")
        user32.GetParent.argtypes = [wt.HWND]
        user32.GetParent.restype = wt.HWND
        user32.SetWindowDisplayAffinity.argtypes = [wt.HWND, wt.DWORD]
        user32.SetWindowDisplayAffinity.restype = wt.BOOL
        hwnd = int(user32.GetParent(wt.HWND(win.winfo_id())) or win.winfo_id())
        if hwnd:
            user32.SetWindowDisplayAffinity(
                wt.HWND(hwnd), WDA_EXCLUDEFROMCAPTURE if exclude else 0
            )
        return hwnd
    except Exception:
        return 0


def _exclude_tk_window_from_capture(win) -> int:
    """Apply WDA_EXCLUDEFROMCAPTURE to a Tkinter Toplevel/Tk window and return its HWND."""
    return _set_tk_capture_excluded(win, exclude=True)


def listen_windows_speech(timeout_s: float = 6.0) -> str:
    """One-shot offline Windows System.Speech dictation helper (zero extra downloads)."""
    if sys.platform != "win32":
        return ""
    ps_exe = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
    )
    if not os.path.isfile(ps_exe):
        ps_exe = "powershell.exe"
    ps_script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Add-Type -AssemblyName System.Speech; "
        "$recs = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers(); "
        "if ($recs.Count -eq 0) { exit 0 }; "
        "$eng = New-Object System.Speech.Recognition.SpeechRecognitionEngine($recs[0].Culture); "
        "$eng.InitialSilenceTimeout = [TimeSpan]::FromSeconds(3.5); "
        "$eng.EndSilenceTimeout = [TimeSpan]::FromSeconds(0.55); "
        "$eng.EndSilenceTimeoutAmbiguous = [TimeSpan]::FromSeconds(0.75); "
        "$eng.BabbleTimeout = [TimeSpan]::FromSeconds(3.0); "
        "$eng.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar)); "
        "$eng.SetInputToDefaultAudioDevice(); "
        f"$res = $eng.Recognize([TimeSpan]::FromSeconds({max(2.0, min(15.0, timeout_s)):.1f})); "
        "if ($res -ne $null -and $res.Text) { [Console]::Out.Write($res.Text) }; "
        "$eng.Dispose()"
    )
    try:
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s + 4.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return (proc.stdout or "").strip()
    except Exception:
        return ""


_CONTINUOUS_SPEECH_PS = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$cs = @'
using System;
using System.Speech.Recognition;
using System.Threading;

public static class PrismVoiceSession {
    public static int Run() {
        var recs = SpeechRecognitionEngine.InstalledRecognizers();
        if (recs.Count == 0) {
            Console.Out.WriteLine("ERROR:No Windows Speech recognizer installed.");
            Console.Out.Flush();
            return 2;
        }
        using (var eng = new SpeechRecognitionEngine(recs[0].Culture)) {
            var completed = new ManualResetEventSlim(false);
            eng.InitialSilenceTimeout = TimeSpan.FromSeconds(0);
            eng.BabbleTimeout = TimeSpan.FromSeconds(0);
            eng.EndSilenceTimeout = TimeSpan.FromSeconds(0.65);
            eng.EndSilenceTimeoutAmbiguous = TimeSpan.FromSeconds(0.85);
            eng.LoadGrammar(new DictationGrammar());
            try {
                eng.SetInputToDefaultAudioDevice();
            } catch (Exception ex) {
                Console.Out.WriteLine("ERROR:Microphone unavailable (" + ex.Message + ")");
                Console.Out.Flush();
                return 3;
            }
            eng.SpeechHypothesized += (s, e) => {
                if (e.Result != null && !string.IsNullOrWhiteSpace(e.Result.Text)) {
                    Console.Out.WriteLine("PARTIAL:" + e.Result.Text.Trim());
                    Console.Out.Flush();
                }
            };
            eng.SpeechRecognized += (s, e) => {
                if (e.Result != null && !string.IsNullOrWhiteSpace(e.Result.Text)) {
                    Console.Out.WriteLine("FINAL:" + e.Result.Text.Trim());
                    Console.Out.Flush();
                }
            };
            eng.RecognizeCompleted += (s, e) => { completed.Set(); };
            eng.RecognizeAsync(RecognizeMode.Multiple);
            Console.Out.WriteLine("READY");
            Console.Out.Flush();
            string line;
            while ((line = Console.In.ReadLine()) != null) {
                if (line.Trim().Equals("STOP", StringComparison.OrdinalIgnoreCase)) break;
            }
            eng.RecognizeAsyncStop();
            if (!completed.Wait(1400)) {
                eng.RecognizeAsyncCancel();
            }
            Console.Out.WriteLine("STOPPED");
            Console.Out.Flush();
        }
        return 0;
    }
}
'@
Add-Type -TypeDefinition $cs -ReferencedAssemblies System.Speech
exit ([PrismVoiceSession]::Run())
"""


class ContinuousVoiceDictation:
    """Toggleable continuous offline Windows Speech dictation session.

    Stays actively listening until ``stop()`` is called (or the parent process exits),
    streaming live partial hypotheses and finalized utterances immediately so the user
    can steer the AI hands-free without stealing window focus.
    """

    def __init__(
        self,
        on_ready: Callable[[], None] | None = None,
        on_partial: Callable[[str], None] | None = None,
        on_final: Callable[[str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        on_stopped: Callable[[], None] | None = None,
    ) -> None:
        self._on_ready = on_ready
        self._on_partial = on_partial
        self._on_final = on_final
        self._on_error = on_error
        self._on_stopped = on_stopped
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._active = False
        self._stop_requested = False

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def start(self) -> bool:
        if sys.platform != "win32":
            if self._on_error:
                self._on_error("Windows Speech is only available on Windows.")
            return False
        with self._lock:
            if self._active:
                return True
            self._active = True
            self._stop_requested = False

        ps_exe = os.path.join(
            os.environ.get("SystemRoot", r"C:\Windows"),
            "System32",
            "WindowsPowerShell",
            "v1.0",
            "powershell.exe",
        )
        if not os.path.isfile(ps_exe):
            ps_exe = "powershell.exe"

        try:
            proc = subprocess.Popen(
                [ps_exe, "-NoProfile", "-NonInteractive", "-Command", _CONTINUOUS_SPEECH_PS],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assign_child_to_job(proc)
        except Exception as exc:
            with self._lock:
                self._active = False
            if self._on_error:
                self._on_error(f"Could not start Windows Speech: {exc}")
            if self._on_stopped:
                self._on_stopped()
            return False

        with self._lock:
            self._proc = proc
        threading.Thread(
            target=self._reader_loop, args=(proc,), name="prismdesk-voice", daemon=True
        ).start()
        return True

    def stop(self) -> None:
        with self._lock:
            proc = self._proc
            self._stop_requested = True
        if proc is None:
            return

        def _graceful_stop() -> None:
            try:
                if proc.stdin is not None:
                    proc.stdin.write("STOP\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=2.2)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass

        threading.Thread(target=_graceful_stop, name="prismdesk-voice-stop", daemon=True).start()

    def _reader_loop(self, proc: subprocess.Popen[str]) -> None:
        got_error = False
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.strip()
                if not line:
                    continue
                if line == "READY":
                    if self._on_ready:
                        self._on_ready()
                elif line.startswith("PARTIAL:"):
                    txt = line[8:].strip()
                    if txt and self._on_partial:
                        self._on_partial(txt)
                elif line.startswith("FINAL:"):
                    txt = line[6:].strip()
                    if txt and self._on_final:
                        self._on_final(txt)
                elif line.startswith("ERROR:"):
                    got_error = True
                    msg = line[6:].strip() or "Windows Speech error"
                    if self._on_error:
                        self._on_error(msg)
                elif line == "STOPPED":
                    break
        except Exception as exc:
            if not self._stop_requested and not got_error and self._on_error:
                self._on_error(f"Voice session ended: {exc}")
        finally:
            try:
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            with self._lock:
                if self._proc is proc:
                    self._proc = None
                self._active = False
            if self._on_stopped:
                self._on_stopped()


class FloatingCommandBar:
    """Thread-safe desktop companion UI (PySide6 Liquid Glass preferred, Tkinter fallback):

    1. Floating PrismDesk Command Bar (bottom-center by default, freely movable, Ctrl+Alt+Space):
       - Mode toggle (Supervised <-> Hands-Free)
       - Cursor speed selector (1x Deliberate / 2x Balanced / 3x Fast)
       - Stop/Resume, PiP preview toggle, text & offline voice steering into MCP user_messages
    2. Live Picture-in-Picture (PiP) viewport for background browser & Child Session actions.
    3. Interactive On-Screen Allow/Cancel confirmation popups near target (x, y).
    """

    def __init__(
        self,
        enabled: bool = True,
        exclude_from_capture: bool = True,
        exclude_bar_from_capture: bool | None = None,
        exclude_pip_from_capture: bool = False,
        initial_visible: bool = False,
        on_toggle_mode: Callable[[ControlMode], None] | None = None,
        on_set_speed: Callable[[CursorSpeedPreset], None] | None = None,
        on_toggle_pause: Callable[[], None] | None = None,
        on_clear_overlays: Callable[[], None] | None = None,
        on_user_message: Callable[[str, str], None] | None = None,
        on_stop_ai: Callable[[], None] | None = None,
        on_tray_command: Callable[[str], None] | None = None,
    ) -> None:
        self.enabled = enabled and (sys.platform == "win32")
        self.exclude_bar_from_capture = (
            bool(exclude_from_capture)
            if exclude_bar_from_capture is None
            else bool(exclude_bar_from_capture)
        )
        self.exclude_pip_from_capture = bool(exclude_pip_from_capture)
        self.exclude_from_capture = self.exclude_bar_from_capture
        self._initial_visible = initial_visible

        self._on_toggle_mode = on_toggle_mode
        self._on_set_speed = on_set_speed
        self._on_toggle_pause = on_toggle_pause
        self._on_clear_overlays = on_clear_overlays
        self._on_user_message = on_user_message
        self._on_stop_ai = on_stop_ai
        self._on_tray_command = on_tray_command

        self._queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._running = False
        self._qt_backend = False
        self._hwnds_lock = threading.Lock()
        self._hwnds: set[int] = set()
        self._mode: ControlMode = "supervised"
        self._speed: CursorSpeedPreset = "balanced"
        self._paused: bool = False
        self._pause_reason: str | None = None
        self._pip_visible: bool = False
        self._pip_auto_show: bool = True
        self._mjpeg_stop = threading.Event()
        self._mjpeg_thread: threading.Thread | None = None
        self._mjpeg_url: str | None = None
        self._pip_frame_lock = threading.Lock()
        self._pip_latest_frame: dict[str, Any] | None = None

    @property
    def pip_visible(self) -> bool:
        return self._pip_visible

    @property
    def is_qt_backend(self) -> bool:
        return self._running and self._qt_backend

    def send_tray_status(self, status: dict[str, Any]) -> bool:
        """Push a system tray status snapshot into the shared Qt Glass UI process (0 MB extra RAM)."""
        if not (self._running and self._qt_backend):
            return False
        self._queue.put(("tray_status", status))
        return True

    def stop_pip_stream(self) -> None:
        self._mjpeg_stop.set()
        t = self._mjpeg_thread
        if t is not None and t.is_alive():
            t.join(timeout=1.5)
        self._mjpeg_thread = None
        self._mjpeg_url = None

    def start_pip_stream(
        self,
        mjpeg_url: str,
        source_label: str = "CHILD SESSION (LIVE)",
        headers: dict[str, str] | None = None,
    ) -> None:
        """Start streaming live MJPEG frames (~10 fps) into the PiP viewport whenever PiP is visible."""
        if not self._running:
            return
        if self._mjpeg_url == mjpeg_url and self._mjpeg_thread is not None and self._mjpeg_thread.is_alive():
            return
        self.stop_pip_stream()
        self._mjpeg_url = mjpeg_url
        self._mjpeg_stop.clear()
        req_headers = dict(headers or {})

        def _reader():
            import httpx

            while not self._mjpeg_stop.is_set():
                if not self._pip_visible:
                    self._mjpeg_stop.wait(0.25)
                    continue
                try:
                    with httpx.stream(
                        "GET",
                        mjpeg_url,
                        headers=req_headers,
                        timeout=httpx.Timeout(10.0, read=10.0),
                    ) as resp:
                        if resp.status_code != 200:
                            self._mjpeg_stop.wait(1.0)
                            continue
                        buf = bytearray()
                        for chunk in resp.iter_bytes(chunk_size=16384):
                            if self._mjpeg_stop.is_set() or not self._pip_visible:
                                break
                            buf.extend(chunk)
                            if len(buf) > _MAX_MJPEG_BUF_BYTES:
                                # Bound memory against malformed/stalled streams missing JPEG EOI
                                del buf[:-65536]
                            # Extract complete JPEG frames (SOI 0xFFD8 .. EOI 0xFFD9)
                            while True:
                                soi = buf.find(b"\xff\xd8")
                                if soi < 0:
                                    if len(buf) > 4:
                                        del buf[:-2]
                                    break
                                eoi = buf.find(b"\xff\xd9", soi + 2)
                                if eoi < 0:
                                    if soi > 0:
                                        del buf[:soi]
                                    break
                                jpg = bytes(buf[soi : eoi + 2])
                                del buf[: eoi + 2]
                                # Coalesce into 1-slot latest-frame mailbox (zero backpressure / zero lag)
                                self.push_pip_stream_frame(
                                    image_bytes=jpg,
                                    source_label=source_label,
                                )
                except Exception:
                    self._mjpeg_stop.wait(0.6)

        t = threading.Thread(target=_reader, name="prismdesk-pip-mjpeg", daemon=True)
        self._mjpeg_thread = t
        t.start()

    def push_pip_stream_frame(
        self,
        image_bytes: bytes,
        source_label: str | None = None,
        cursor_xy: tuple[int, int] | None = None,
        source_size: tuple[int, int] | None = None,
        clicked: bool = False,
        auto_show: bool = False,
    ) -> None:
        """Non-blocking latest-frame-only push for 30-60 fps screencast/MJPEG PiP streaming."""
        if not self._running or not image_bytes:
            return
        with self._pip_frame_lock:
            self._pip_latest_frame = {
                "image_bytes": image_bytes,
                "source_label": source_label,
                "cursor_xy": cursor_xy,
                "source_size": source_size,
                "clicked": clicked,
                "auto_show": auto_show and self._pip_auto_show,
            }

    def toggle_pip(self) -> None:
        if not self._pip_visible:
            self._pip_auto_show = True
        if self._running:
            self._queue.put(("toggle_pip", None))

    def set_pip_visible(self, visible: bool) -> None:
        self._pip_auto_show = bool(visible)
        if self._running:
            self._queue.put(("set_pip_visible", bool(visible)))

    def update_pip(
        self,
        image_bytes: bytes | None,
        source_label: str,
        action_text: str,
        cursor_xy: tuple[int, int] | None = None,
        source_size: tuple[int, int] | None = None,
        clicked: bool = False,
        auto_show: bool = True,
        auto_hide_ms: int = 45000,
    ) -> None:
        """Push a live out-of-view frame + virtual cursor + action log line to the PiP viewport."""
        if not self._running:
            return
        self._queue.put(
            (
                "pip_update",
                {
                    "image_bytes": image_bytes,
                    "source_label": source_label,
                    "action_text": action_text,
                    "cursor_xy": cursor_xy,
                    "source_size": source_size,
                    "clicked": clicked,
                    "auto_show": auto_show and self._pip_auto_show,
                    "auto_hide_ms": int(auto_hide_ms),
                },
            )
        )

    @property
    def hwnds(self) -> set[int]:
        with self._hwnds_lock:
            return set(self._hwnds)

    def start(self) -> bool:
        if not self.enabled or sys.platform != "win32":
            return False
        if self._thread is not None and self._thread.is_alive():
            return self._running
        self._ready.clear()
        self._thread = threading.Thread(
            target=self._ui_loop, name="prismdesk-control-bar", daemon=True
        )
        self._thread.start()
        self._ready.wait(timeout=6.0)
        return self._running

    def stop(self) -> None:
        self.stop_pip_stream()
        if not self._running:
            return
        self._queue.put(("quit", None))
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=1.5)
        self._running = False
        with self._hwnds_lock:
            self._hwnds.clear()

    def toggle_bar(self) -> None:
        if self._running:
            self._queue.put(("toggle_bar", None))

    def set_bar_visible(self, visible: bool) -> None:
        if self._running:
            self._queue.put(("set_visible", bool(visible)))

    def set_capture_visibility(
        self,
        *,
        bar_visible: bool | None = None,
        pip_visible: bool | None = None,
    ) -> None:
        """Update WDA_EXCLUDEFROMCAPTURE dynamically for the Command Bar (+ Confirm Dialogs) and PiP."""
        if bar_visible is not None:
            self.exclude_bar_from_capture = not bool(bar_visible)
            self.exclude_from_capture = self.exclude_bar_from_capture
        if pip_visible is not None:
            self.exclude_pip_from_capture = not bool(pip_visible)
        if self._running:
            self._queue.put(
                (
                    "set_capture_visibility",
                    {
                        "exclude_bar": self.exclude_bar_from_capture,
                        "exclude_pip": self.exclude_pip_from_capture,
                    },
                )
            )

    def set_ai_status(self, state: str, text: str) -> None:
        """Update the live AI status/response line and Stop button on the Floating Bar."""
        if self._running:
            self._queue.put(("ai_status", (state, text)))

    def sync_state(
        self,
        snap: SafetySnapshot,
        cursor_speed: CursorSpeedPreset | None = None,
    ) -> None:
        self._mode = snap.mode
        self._paused = snap.paused
        self._pause_reason = snap.pause_reason
        if cursor_speed is not None:
            self._speed = cursor_speed
        if self._running:
            self._queue.put(("sync", (snap, self._speed)))

    def request_confirmation(
        self,
        title: str,
        description: str,
        physical_x: int | None = None,
        physical_y: int | None = None,
        timeout_ms: int = 15000,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        """Display an interactive Allow/Cancel popup (or batched approval tray) and block until resolved."""
        t0 = time.perf_counter()
        if not self._running:
            if not self.start():
                return {
                    "approved": False,
                    "reason": "ui_unavailable",
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                }

        done = threading.Event()
        holder_lock = threading.Lock()
        holder: dict[str, Any] = {"approved": False, "reason": "timeout"}
        self._queue.put(
            (
                "confirm",
                {
                    "title": title,
                    "description": description,
                    "agent_id": (agent_id or "").strip() or None,
                    "px": physical_x,
                    "py": physical_y,
                    "timeout_ms": max(1000, int(timeout_ms)),
                    "done": done,
                    "lock": holder_lock,
                    "holder": holder,
                },
            )
        )
        done.wait(timeout=max(1.5, timeout_ms / 1000.0 + 1.0))
        with holder_lock:
            res = dict(holder)
        res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
        return res

    # ---- UI Main Thread (PySide6 Liquid Glass preferred, Tkinter fallback) ----

    def _ui_loop(self) -> None:
        pref = os.environ.get("PRISMDESK_UI_BACKEND", "auto").strip().lower()
        used_qt = False
        try:
            if pref != "tk":
                try:
                    import PySide6  # noqa: F401
                    from .glass_ui import run_glass_subprocess_bridge

                    used_qt = True
                    self._qt_backend = True
                    run_glass_subprocess_bridge(self)
                except Exception:
                    used_qt = False
                    self._qt_backend = False
            if not used_qt:
                self._qt_backend = False
                self._run_tk_session()
        finally:
            # Ensure all UI widget closures are freed on the owning UI thread.
            gc.collect()
            self._running = False
            self._qt_backend = False
            with self._hwnds_lock:
                self._hwnds.clear()

    def _run_tk_session(self) -> None:
        try:
            import tkinter as tk

            root = tk.Tk()
        except Exception:
            self._running = False
            self._ready.set()
            return

        root.withdraw()

        # Build the Floating PrismDesk Command Bar window (Tkinter fallback)
        bar = tk.Toplevel(root)
        bar.overrideredirect(True)
        bar.attributes("-topmost", True)
        try:
            bar.attributes("-alpha", 0.94)
        except Exception:
            pass
        bar.configure(bg="#00d4ff")  # thin glowing outer border

        inner = tk.Frame(bar, bg="#0b1120", padx=12, pady=8)
        inner.pack(fill="both", expand=True, padx=1, pady=1)

        # Drag handle support (drag anywhere on the bar, persist across restarts)
        from .glass_ui import clamp_window_pos, load_ui_state, save_ui_state

        drag_state = {"x": 0, "y": 0, "moved": False}

        def _start_drag(ev):
            drag_state["x"] = ev.x_root - bar.winfo_x()
            drag_state["y"] = ev.y_root - bar.winfo_y()
            drag_state["moved"] = False

        def _on_drag(ev):
            drag_state["moved"] = True
            bar.geometry(f"+{ev.x_root - drag_state['x']}+{ev.y_root - drag_state['y']}")

        def _end_drag(_ev):
            if drag_state["moved"]:
                drag_state["moved"] = False
                save_ui_state({"bar_pos": [int(bar.winfo_x()), int(bar.winfo_y())]})

        def _bind_drag(widget):
            widget.bind("<ButtonPress-1>", _start_drag)
            widget.bind("<B1-Motion>", _on_drag)
            widget.bind("<ButtonRelease-1>", _end_drag)

        _bind_drag(inner)

        # Top row: Brand + Status + Mode + Speed + Pause + Clear + Hide
        top = tk.Frame(inner, bg="#0b1120")
        top.pack(fill="x")
        _bind_drag(top)

        status_lbl = tk.Label(
            top,
            text="● SUPERVISED",
            bg="#0b1120",
            fg="#00d4ff",
            font=("Segoe UI", 9, "bold"),
        )
        status_lbl.pack(side="left", padx=(0, 10))
        _bind_drag(status_lbl)

        def _click_mode():
            order: tuple[ControlMode, ...] = ("supervised", "guide", "hands_free")
            try:
                next_mode = order[(order.index(self._mode) + 1) % len(order)]
            except ValueError:
                next_mode = "supervised"
            if self._on_toggle_mode:
                self._on_toggle_mode(next_mode)

        mode_btn = tk.Button(
            top,
            text="Switch to Hands-Free",
            command=_click_mode,
            bg="#1e293b",
            fg="#e2e8f0",
            activebackground="#334155",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=2,
            cursor="hand2",
        )
        mode_btn.pack(side="left", padx=3)

        speed_order: list[CursorSpeedPreset] = ["fast", "balanced", "deliberate"]

        def _cycle_speed():
            idx = (speed_order.index(self._speed) + 1) % len(speed_order)
            nxt = speed_order[idx]
            self._speed = nxt
            speed_btn.configure(text=f"Speed: {nxt.title()}")
            if self._on_set_speed:
                self._on_set_speed(nxt)

        speed_btn = tk.Button(
            top,
            text=f"Speed: {self._speed.title()}",
            command=_cycle_speed,
            bg="#1e293b",
            fg="#cbd5e1",
            activebackground="#334155",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 8),
            padx=8,
            pady=2,
            cursor="hand2",
        )
        speed_btn.pack(side="left", padx=3)

        def _click_pause():
            if self._on_toggle_pause:
                self._on_toggle_pause()

        pause_btn = tk.Button(
            top,
            text="Pause",
            command=_click_pause,
            bg="#7c2d12",
            fg="#fed7aa",
            activebackground="#9a3412",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            width=7,
            padx=6,
            pady=2,
            cursor="hand2",
        )
        pause_btn.pack(side="left", padx=3)

        def _click_clear():
            if self._on_clear_overlays:
                self._on_clear_overlays()

        clear_btn = tk.Button(
            top,
            text="Clear",
            command=_click_clear,
            bg="#1e293b",
            fg="#94a3b8",
            activebackground="#334155",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 8),
            padx=7,
            pady=2,
            cursor="hand2",
        )
        clear_btn.pack(side="left", padx=3)

        pip_btn = tk.Button(
            top,
            text="PiP",
            command=lambda: self._queue.put(("toggle_pip", None)),
            bg="#1e293b",
            fg="#38bdf8",
            activebackground="#0369a1",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=7,
            pady=2,
            cursor="hand2",
        )
        pip_btn.pack(side="left", padx=3)

        hide_btn = tk.Button(
            top,
            text="✕",
            command=lambda: bar.withdraw(),
            bg="#0b1120",
            fg="#64748b",
            activebackground="#1e293b",
            activeforeground="#f8fafc",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=5,
            pady=0,
            cursor="hand2",
        )
        hide_btn.pack(side="right")

        # Bottom row: Live steering input + Voice mic button + Send
        bottom = tk.Frame(inner, bg="#0b1120")
        bottom.pack(fill="x", pady=(8, 0))

        entry_var = tk.StringVar()
        entry = tk.Entry(
            bottom,
            textvariable=entry_var,
            bg="#111c33",
            fg="#f8fafc",
            insertbackground="#00d4ff",
            relief="flat",
            font=("Segoe UI", 10),
            width=44,
        )
        entry.pack(side="left", fill="x", expand=True, ipady=4, padx=(0, 6))

        feedback_lbl = tk.Label(
            inner,
            text="Ctrl+Alt+Space: toggle bar  •  Double-Esc: emergency stop",
            bg="#0b1120",
            fg="#64748b",
            font=("Segoe UI", 7),
            anchor="w",
            justify="left",
            wraplength=520,
        )
        feedback_lbl.pack(fill="x", pady=(4, 0))

        def _send_text(_ev=None):
            txt = entry_var.get().strip()
            if not txt:
                return
            entry_var.set("")
            feedback_lbl.configure(text=f'Sending: "{txt[:72]}"', fg="#38bdf8")
            if self._on_user_message:
                self._on_user_message(txt, "typed")

        entry.bind("<Return>", _send_text)

        def _click_stop():
            if self._on_stop_ai:
                self._on_stop_ai()

        voice_session = ContinuousVoiceDictation(
            on_ready=lambda: self._queue.put(("mic_ready", None)),
            on_partial=lambda t: self._queue.put(("mic_partial", t)),
            on_final=lambda t: self._queue.put(("mic_final", t)),
            on_error=lambda e: self._queue.put(("mic_error", e)),
            on_stopped=lambda: self._queue.put(("mic_stopped", None)),
        )

        def _click_mic():
            if voice_session.is_active:
                feedback_lbl.configure(text="Stopping microphone...", fg="#94a3b8")
                voice_session.stop()
                return
            mic_btn.configure(text="Stop Mic", bg="#be123c", fg="#ffffff")
            feedback_lbl.configure(text="Starting microphone...", fg="#38bdf8")
            voice_session.start()

        mic_btn = tk.Button(
            bottom,
            text="Mic",
            command=_click_mic,
            bg="#1e293b",
            fg="#38bdf8",
            activebackground="#0369a1",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            width=8,
            padx=6,
            pady=3,
            cursor="hand2",
        )
        mic_btn.pack(side="left", padx=(0, 4))

        send_btn = tk.Button(
            bottom,
            text="Send",
            command=_send_text,
            bg="#0284c7",
            fg="#ffffff",
            activebackground="#0369a1",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=3,
            cursor="hand2",
        )
        send_btn.pack(side="left")

        stop_btn = tk.Button(
            bottom,
            text="Stop",
            command=_click_stop,
            bg="#b91c1c",
            fg="#ffffff",
            activebackground="#991b1b",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=9,
            pady=3,
            cursor="hand2",
        )
        # Packed dynamically only while an AI action batch is running

        # Position floating bar bottom-center of primary monitor (or restore saved user position)
        mons = list_monitors()
        pm = mons[0]
        bar.update_idletasks()
        bw = max(540, bar.winfo_reqwidth())
        bh = max(84, bar.winfo_reqheight())
        saved_bar = load_ui_state().get("bar_pos")
        if isinstance(saved_bar, (list, tuple)) and len(saved_bar) == 2:
            bounds = [(m.left, m.top, m.right, m.bottom) for m in mons]
            bx, by = clamp_window_pos(int(saved_bar[0]), int(saved_bar[1]), bw, bh, bounds)
        else:
            bx = pm.left + (pm.width - bw) // 2
            by = pm.bottom - bh - 56
        bar.geometry(f"{bw}x{bh}+{bx}+{by}")

        h = _set_tk_capture_excluded(bar, exclude=self.exclude_bar_from_capture)
        if h:
            with self._hwnds_lock:
                self._hwnds.add(h)

        if not self._initial_visible:
            bar.withdraw()

        # ---- Live Picture-in-Picture (PiP) Viewport for Out-of-View Actions ----
        from PIL import ImageTk

        pip_sizes = [(480, 300), (720, 450)]
        pip_state: dict[str, Any] = {
            "size_idx": 0,
            "pinned": False,
            "hovered": False,
            "hide_after_id": None,
            "last_hide_ms": 45000,
            "photo": None,
            "last_bytes": None,
            "last_cursor": None,
            "last_src_size": None,
            "last_clicked": False,
            "log": [],
        }

        pip = tk.Toplevel(root)
        pip.overrideredirect(True)
        pip.attributes("-topmost", True)
        try:
            pip.attributes("-alpha", 0.96)
        except Exception:
            pass
        pip.configure(bg="#00d4ff")

        pip_inner = tk.Frame(pip, bg="#0b1120", padx=6, pady=6)
        pip_inner.pack(fill="both", expand=True, padx=1, pady=1)

        pip_drag = {"x": 0, "y": 0}

        def _pip_start_drag(ev):
            pip_drag["x"] = ev.x_root - pip.winfo_x()
            pip_drag["y"] = ev.y_root - pip.winfo_y()

        def _pip_on_drag(ev):
            pip.geometry(f"+{ev.x_root - pip_drag['x']}+{ev.y_root - pip_drag['y']}")

        pip_hdr = tk.Frame(pip_inner, bg="#0b1120")
        pip_hdr.pack(fill="x", pady=(0, 4))
        pip_hdr.bind("<ButtonPress-1>", _pip_start_drag)
        pip_hdr.bind("<B1-Motion>", _pip_on_drag)

        pip_title = tk.Label(
            pip_hdr,
            text="● LIVE BACKGROUND VIEW",
            bg="#0b1120",
            fg="#38bdf8",
            font=("Segoe UI", 8, "bold"),
            anchor="w",
        )
        pip_title.pack(side="left", padx=(2, 8))
        pip_title.bind("<ButtonPress-1>", _pip_start_drag)
        pip_title.bind("<B1-Motion>", _pip_on_drag)

        def _render_pip_image():
            raw = pip_state["last_bytes"]
            if not raw:
                return
            tw, th = pip_sizes[pip_state["size_idx"]]
            img = Image.open(io.BytesIO(raw)).convert("RGB")
            orig_w, orig_h = pip_state["last_src_size"] or img.size
            # Letterbox-fit into target PiP viewport preserving aspect ratio
            scale = min(tw / float(max(img.width, 1)), th / float(max(img.height, 1)))
            nw = max(1, int(round(img.width * scale)))
            nh = max(1, int(round(img.height * scale)))
            resized = img.resize((nw, nh), Image.Resampling.BILINEAR)

            canvas_img = Image.new("RGB", (tw, th), (7, 11, 20))
            ox = (tw - nw) // 2
            oy = (th - nh) // 2
            canvas_img.paste(resized, (ox, oy))

            cxy = pip_state["last_cursor"]
            if cxy is not None and orig_w > 0 and orig_h > 0:
                cx = ox + int(round(cxy[0] * nw / float(orig_w)))
                cy = oy + int(round(cxy[1] * nh / float(orig_h)))
                draw = ImageDraw.Draw(canvas_img)
                if pip_state["last_clicked"]:
                    draw.ellipse((cx - 14, cy - 14, cx + 14, cy + 14), outline=(0, 212, 255), width=2)
                draw.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), outline=(15, 23, 42), width=3)
                draw.ellipse((cx - 6, cy - 6, cx + 6, cy + 6), outline=(0, 212, 255), width=2)
                draw.ellipse((cx - 3, cy - 3, cx + 3, cy + 3), fill=(34, 197, 94))

            photo = ImageTk.PhotoImage(canvas_img)
            pip_state["photo"] = photo  # keep strong reference on Tk thread
            pip_img_lbl.configure(image=photo, text="", width=tw, height=th)

        def _toggle_pip_size():
            pip_state["size_idx"] = (pip_state["size_idx"] + 1) % len(pip_sizes)
            tw, th = pip_sizes[pip_state["size_idx"]]
            pip_size_btn.configure(text="Compact" if pip_state["size_idx"] == 1 else "Large")
            pip_log_lbl.configure(wraplength=max(320, tw - 16))
            if pip_state["last_bytes"]:
                _render_pip_image()
            else:
                pip_img_lbl.configure(width=tw // 8, height=th // 16)
            pip.geometry("")

        def _cancel_pip_hide():
            aid = pip_state.get("hide_after_id")
            if aid is not None:
                try:
                    root.after_cancel(aid)
                except Exception:
                    pass
                pip_state["hide_after_id"] = None

        def _hide_pip():
            _cancel_pip_hide()
            pip.withdraw()
            self._pip_visible = False

        def _schedule_pip_hide(delay_ms: int):
            _cancel_pip_hide()
            pip_state["last_hide_ms"] = delay_ms
            if pip_state["pinned"] or pip_state["hovered"] or delay_ms <= 0:
                return
            pip_state["hide_after_id"] = root.after(delay_ms, _hide_pip)

        def _pip_on_enter(_ev=None):
            pip_state["hovered"] = True
            _cancel_pip_hide()

        def _pip_on_leave(_ev=None):
            pip_state["hovered"] = False
            if self._pip_visible and not pip_state["pinned"]:
                _schedule_pip_hide(pip_state.get("last_hide_ms", 45000))

        pip.bind("<Enter>", _pip_on_enter)
        pip.bind("<Leave>", _pip_on_leave)

        def _toggle_pip_pin():
            pip_state["pinned"] = not pip_state["pinned"]
            if pip_state["pinned"]:
                _cancel_pip_hide()
                pip_pin_btn.configure(text="Pinned", bg="#0284c7", fg="#ffffff")
            else:
                pip_pin_btn.configure(text="Pin", bg="#1e293b", fg="#94a3b8")

        pip_close_btn = tk.Button(
            pip_hdr,
            text="✕",
            command=_hide_pip,
            bg="#0b1120",
            fg="#64748b",
            activebackground="#1e293b",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 8, "bold"),
            padx=5,
            pady=0,
            cursor="hand2",
        )
        pip_close_btn.pack(side="right")

        pip_size_btn = tk.Button(
            pip_hdr,
            text="Large",
            command=_toggle_pip_size,
            bg="#1e293b",
            fg="#cbd5e1",
            activebackground="#334155",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 7, "bold"),
            padx=6,
            pady=1,
            cursor="hand2",
        )
        pip_size_btn.pack(side="right", padx=(0, 4))

        pip_pin_btn = tk.Button(
            pip_hdr,
            text="Pin",
            command=_toggle_pip_pin,
            bg="#1e293b",
            fg="#94a3b8",
            activebackground="#0284c7",
            activeforeground="#ffffff",
            relief="flat",
            font=("Segoe UI", 7, "bold"),
            padx=6,
            pady=1,
            cursor="hand2",
        )
        pip_pin_btn.pack(side="right", padx=(0, 4))

        pip_img_lbl = tk.Label(
            pip_inner,
            text="Waiting for background browser / window / sandbox action...",
            bg="#070b14",
            fg="#64748b",
            font=("Segoe UI", 9),
            width=60,
            height=15,
        )
        pip_img_lbl.pack(fill="both", expand=True)

        pip_log_lbl = tk.Label(
            pip_inner,
            text="No background actions yet",
            bg="#0f172a",
            fg="#cbd5e1",
            font=("Consolas", 8),
            anchor="w",
            justify="left",
            wraplength=464,
            padx=6,
            pady=4,
        )
        pip_log_lbl.pack(fill="x", pady=(5, 0))

        # Dock bottom-right of primary monitor by default (user can drag to any monitor)
        pip.update_idletasks()
        pw, ph = 496, 376
        px_dock = pm.right - pw - 20
        py_dock = pm.bottom - ph - 58
        pip.geometry(f"+{px_dock}+{py_dock}")

        phwnd = _set_tk_capture_excluded(pip, exclude=self.exclude_pip_from_capture)
        if phwnd:
            with self._hwnds_lock:
                self._hwnds.add(phwnd)
        pip.withdraw()
        self._pip_visible = False

        def _apply_sync(snap: SafetySnapshot, spd: CursorSpeedPreset):
            if snap.paused:
                bar.configure(bg="#f59e0b")
                reason = (snap.pause_reason or "stopped")[:18]
                status_lbl.configure(text=f"● PAUSED ({reason})", fg="#f59e0b")
                pause_btn.configure(text="Resume", bg="#15803d", fg="#dcfce7")
            elif snap.mode == "hands_free":
                bar.configure(bg="#22c55e")
                status_lbl.configure(text="● HANDS-FREE", fg="#22c55e")
                pause_btn.configure(text="Pause", bg="#7c2d12", fg="#fed7aa")
            elif snap.mode == "guide":
                bar.configure(bg="#818cf8")
                status_lbl.configure(text="● GUIDE (NO INPUT)", fg="#818cf8")
                pause_btn.configure(text="Pause", bg="#7c2d12", fg="#fed7aa")
            else:
                bar.configure(bg="#00d4ff")
                status_lbl.configure(text="● SUPERVISED", fg="#00d4ff")
                pause_btn.configure(text="Pause", bg="#7c2d12", fg="#fed7aa")

            next_label = {
                "supervised": "Switch to Guide",
                "guide": "Switch to Hands-Free",
                "hands_free": "Switch to Supervised",
            }.get(snap.mode, "Switch Mode")
            mode_btn.configure(text=next_label)
            speed_btn.configure(text=f"Speed: {spd.title()}")

        def _show_confirm(req: dict[str, Any]):
            dlg = tk.Toplevel(root)
            dlg.overrideredirect(True)
            dlg.attributes("-topmost", True)
            try:
                dlg.attributes("-alpha", 0.96)
            except Exception:
                pass
            dlg.configure(bg="#f59e0b")

            frame = tk.Frame(dlg, bg="#0f172a", padx=14, pady=12)
            frame.pack(fill="both", expand=True, padx=2, pady=2)

            agent_tag = f"[{req['agent_id']}] " if req.get("agent_id") else ""
            tk.Label(
                frame,
                text=f"CONFIRM ACTION — {agent_tag}{req['title']}",
                bg="#0f172a",
                fg="#fbbf24",
                font=("Segoe UI", 10, "bold"),
                wraplength=340,
                justify="left",
                anchor="w",
            ).pack(fill="x")

            tk.Label(
                frame,
                text=req["description"],
                bg="#0f172a",
                fg="#e2e8f0",
                font=("Segoe UI", 9),
                wraplength=340,
                justify="left",
                anchor="w",
            ).pack(fill="x", pady=(6, 10))

            countdown_lbl = tk.Label(
                frame,
                text="",
                bg="#0f172a",
                fg="#94a3b8",
                font=("Segoe UI", 8),
                anchor="w",
            )
            countdown_lbl.pack(fill="x", pady=(0, 8))

            btn_row = tk.Frame(frame, bg="#0f172a")
            btn_row.pack(fill="x")

            resolved = {"done": False}
            dlg_hwnd = 0
            created_at = time.monotonic()

            def _finish(approved: bool, reason: str):
                if resolved["done"]:
                    return
                resolved["done"] = True
                with req["lock"]:
                    req["holder"]["approved"] = approved
                    req["holder"]["reason"] = reason
                if dlg_hwnd:
                    with self._hwnds_lock:
                        self._hwnds.discard(dlg_hwnd)
                try:
                    dlg.destroy()
                except Exception:
                    pass
                req["done"].set()

            tk.Button(
                btn_row,
                text="Allow (Enter)",
                command=lambda: _finish(True, "user_clicked_allow"),
                bg="#16a34a",
                fg="#ffffff",
                activebackground="#15803d",
                relief="flat",
                font=("Segoe UI", 9, "bold"),
                padx=12,
                pady=4,
                cursor="hand2",
            ).pack(side="left", padx=(0, 8))

            tk.Button(
                btn_row,
                text="Cancel (Esc)",
                command=lambda: _finish(False, "user_clicked_cancel"),
                bg="#dc2626",
                fg="#ffffff",
                activebackground="#b91c1c",
                relief="flat",
                font=("Segoe UI", 9, "bold"),
                padx=12,
                pady=4,
                cursor="hand2",
            ).pack(side="left")

            def _on_enter(_e):
                if (time.monotonic() - created_at) >= 0.5:
                    _finish(True, "user_pressed_enter")

            dlg.bind("<Return>", _on_enter)
            dlg.bind("<Escape>", lambda _e: _finish(False, "user_pressed_escape"))

            # Position near target (px, py) clamped onto primary monitor
            dlg.update_idletasks()
            dw = max(360, dlg.winfo_reqwidth())
            dh = max(130, dlg.winfo_reqheight())
            mons_now = list_monitors()
            pm_now = mons_now[0]
            px = req.get("px")
            py = req.get("py")
            if px is None or py is None:
                dx = pm_now.left + (pm_now.width - dw) // 2
                dy = pm_now.top + (pm_now.height - dh) // 2
            else:
                dx = max(pm_now.left + 16, min(pm_now.right - dw - 16, int(px) + 18))
                dy = max(pm_now.top + 16, min(pm_now.bottom - dh - 16, int(py) + 18))
            dlg.geometry(f"{dw}x{dh}+{dx}+{dy}")

            dlg_hwnd = _set_tk_capture_excluded(dlg, exclude=self.exclude_bar_from_capture)
            if dlg_hwnd:
                with self._hwnds_lock:
                    self._hwnds.add(dlg_hwnd)

            dlg.lift()
            dlg.focus_force()

            deadline = time.monotonic() + req["timeout_ms"] / 1000.0

            def _tick_timeout():
                if resolved["done"]:
                    return
                rem = deadline - time.monotonic()
                if rem <= 0:
                    _finish(False, "timeout")
                    return
                countdown_lbl.configure(text=f"Auto-cancels in {rem:.1f}s")
                dlg.after(150, _tick_timeout)

            _tick_timeout()

        def _poll_queue():
            try:
                while True:
                    cmd, payload = self._queue.get_nowait()
                    if cmd == "quit":
                        voice_session.stop()
                        root.quit()
                        return
                    if cmd == "toggle_bar":
                        if bar.state() == "withdrawn":
                            bar.deiconify()
                            bar.lift()
                            entry.focus_force()
                        else:
                            bar.withdraw()
                    elif cmd == "set_visible":
                        if payload:
                            bar.deiconify()
                            bar.lift()
                        else:
                            bar.withdraw()
                    elif cmd == "toggle_pip":
                        if pip.state() == "withdrawn":
                            _cancel_pip_hide()
                            pip.deiconify()
                            pip.lift()
                            self._pip_visible = True
                        else:
                            _hide_pip()
                    elif cmd == "set_pip_visible":
                        if payload:
                            _cancel_pip_hide()
                            pip.deiconify()
                            pip.lift()
                            self._pip_visible = True
                        else:
                            _hide_pip()
                    elif cmd == "set_capture_visibility":
                        ex_bar = bool(payload.get("exclude_bar", self.exclude_bar_from_capture))
                        ex_pip = bool(payload.get("exclude_pip", self.exclude_pip_from_capture))
                        self.exclude_bar_from_capture = ex_bar
                        self.exclude_from_capture = ex_bar
                        self.exclude_pip_from_capture = ex_pip
                        _set_tk_capture_excluded(bar, exclude=ex_bar)
                        _set_tk_capture_excluded(pip, exclude=ex_pip)
                    elif cmd == "pip_update":
                        src_lbl = str(payload.get("source_label") or "BACKGROUND")[:34]
                        act_txt = str(payload.get("action_text") or "").strip()
                        pip_title.configure(text=f"● LIVE — {src_lbl}")
                        if act_txt:
                            ts_str = time.strftime("%H:%M:%S")
                            pip_state["log"].append(f"[{ts_str}] {act_txt[:74]}")
                            pip_state["log"] = pip_state["log"][-3:]
                            pip_log_lbl.configure(text="\n".join(pip_state["log"]))
                        if payload.get("image_bytes"):
                            pip_state["last_bytes"] = payload["image_bytes"]
                            pip_state["last_cursor"] = payload.get("cursor_xy")
                            pip_state["last_src_size"] = payload.get("source_size")
                            pip_state["last_clicked"] = bool(payload.get("clicked"))
                            _render_pip_image()
                        elif payload.get("cursor_xy") is not None and pip_state["last_bytes"]:
                            pip_state["last_cursor"] = payload.get("cursor_xy")
                            if payload.get("source_size"):
                                pip_state["last_src_size"] = payload.get("source_size")
                            pip_state["last_clicked"] = bool(payload.get("clicked"))
                            _render_pip_image()
                        if payload.get("auto_show") and pip.state() == "withdrawn":
                            pip.deiconify()
                            pip.lift()
                            self._pip_visible = True
                        hide_ms = int(payload.get("auto_hide_ms", 45000))
                        if self._pip_visible and hide_ms > 0:
                            _schedule_pip_hide(hide_ms)
                    elif cmd == "sync":
                        _apply_sync(*payload)
                    elif cmd == "ai_status":
                        ai_state, ai_text = payload
                        if ai_state == "running":
                            feedback_lbl.configure(text=ai_text, fg="#38bdf8")
                            if not stop_btn.winfo_ismapped():
                                stop_btn.pack(side="left", padx=(4, 0))
                        elif ai_state == "done":
                            feedback_lbl.configure(text=ai_text, fg="#4ade80")
                            if stop_btn.winfo_ismapped():
                                stop_btn.pack_forget()
                        elif ai_state == "error":
                            feedback_lbl.configure(text=ai_text, fg="#f87171")
                            if stop_btn.winfo_ismapped():
                                stop_btn.pack_forget()
                        else:
                            feedback_lbl.configure(text=ai_text, fg="#94a3b8")
                            if stop_btn.winfo_ismapped():
                                stop_btn.pack_forget()
                    elif cmd == "confirm":
                        _show_confirm(payload)
                    elif cmd == "mic_ready":
                        feedback_lbl.configure(
                            text="Mic ON — speak anytime to steer (click Stop Mic when done)",
                            fg="#38bdf8",
                        )
                    elif cmd == "mic_partial":
                        txt = str(payload or "").strip()
                        if txt:
                            feedback_lbl.configure(text=f'Hearing: "{txt[:72]}"', fg="#7dd3fc")
                    elif cmd == "mic_final":
                        heard = str(payload or "").strip()
                        if heard:
                            feedback_lbl.configure(
                                text=f'Voice sent: "{heard[:56]}"  •  Mic ON', fg="#4ade80"
                            )
                            if self._on_user_message:
                                self._on_user_message(heard, "voice")
                    elif cmd == "mic_error":
                        msg = str(payload or "Microphone error").strip()
                        feedback_lbl.configure(text=msg[:84], fg="#f87171")
                    elif cmd == "mic_stopped":
                        mic_btn.configure(text="Mic", bg="#1e293b", fg="#38bdf8")
                        if not feedback_lbl.cget("text").startswith(("Voice sent:", "Microphone", "No Windows")):
                            feedback_lbl.configure(text="Mic off.", fg="#94a3b8")
            except queue.Empty:
                pass
            # Drain 1-slot coalesced live video frame (always renders only the freshest frame)
            latest_frame = None
            with self._pip_frame_lock:
                if self._pip_latest_frame is not None:
                    latest_frame = self._pip_latest_frame
                    self._pip_latest_frame = None
            if latest_frame is not None:
                if latest_frame.get("auto_show") and pip.state() == "withdrawn":
                    pip.deiconify()
                    pip.lift()
                    self._pip_visible = True
                if pip.state() != "withdrawn" and latest_frame.get("image_bytes"):
                    pip_state["last_bytes"] = latest_frame["image_bytes"]
                    if latest_frame.get("cursor_xy") is not None:
                        pip_state["last_cursor"] = latest_frame["cursor_xy"]
                    if latest_frame.get("source_size") is not None:
                        pip_state["last_src_size"] = latest_frame["source_size"]
                    pip_state["last_clicked"] = bool(latest_frame.get("clicked"))
                    if latest_frame.get("source_label"):
                        pip_title.configure(text=f"● {str(latest_frame['source_label'])[:36]}")
                    _render_pip_image()
            root.after(16, _poll_queue)

        self._running = True
        self._ready.set()
        root.after(16, _poll_queue)
        try:
            root.mainloop()
        finally:
            voice_session.stop()
            pip_state["photo"] = None
            try:
                pip.destroy()
            except Exception:
                pass
            try:
                bar.destroy()
            except Exception:
                pass
            try:
                root.destroy()
            except Exception:
                pass
