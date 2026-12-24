"""System tray icon controller (parent side).

The icon itself runs in a separate PySide6 process (``python -m prismdesk.tray_ui``), like the
Liquid Glass bar, so Qt never shares a thread or GIL with capture/input work. This side sends
status snapshots as JSON lines on the child's stdin and reads menu commands from its stdout.
When PrismDesk exits, the pipe closes and the icon disappears.

Commands the tray may send are deliberately limited to de-escalation and UI toggles:
``pause``, ``guide``, ``toggle_bar``. The tray can never resume control or switch to
Hands-Free, so an agent clicking the tray cannot escalate its own permissions.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections import deque
from typing import Any, Callable

from .job_object import assign_child_to_job

log = logging.getLogger("prismdesk.tray")

ALLOWED_COMMANDS = frozenset({"pause", "guide", "toggle_bar"})
_MAX_RECENT = 8


def data_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "PrismDesk")


def logs_dir() -> str:
    return os.path.join(data_dir(), "logs")


class ActivityLog:
    """Thread-safe ring buffer of recent tool calls (names and outcome only, never arguments)."""

    def __init__(self, maxlen: int = _MAX_RECENT) -> None:
        self._lock = threading.Lock()
        self._items: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self.total = 0
        self.last_at: float | None = None

    def record(self, label: str, ok: bool, duration_ms: float) -> None:
        now = time.time()
        with self._lock:
            self._items.appendleft(
                {"label": label, "ok": bool(ok), "ms": round(float(duration_ms)), "at": now}
            )
            self.total += 1
            self.last_at = now

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"recent": list(self._items), "total": self.total, "last_at": self.last_at}


def describe_tool_call(name: str, arguments: Any) -> str:
    """Short, privacy-safe label: tool name plus its ``action`` field when it is a short word."""
    label = str(name)
    if isinstance(arguments, dict):
        action = arguments.get("action")
        if isinstance(action, str) and action.replace("_", "").isalnum() and len(action) <= 32:
            label = f"{label}.{action}"
    return label


def install_activity_logging(mcp: Any, activity: ActivityLog, logger: logging.Logger | None = None) -> bool:
    """Wrap FastMCP's tool dispatch to log each tool call (name, outcome, duration) and feed ``activity``.

    Returns False (and changes nothing) if this FastMCP version does not expose the hook.
    """
    lg = logger or logging.getLogger("prismdesk.activity")
    manager = getattr(mcp, "_tool_manager", None)
    original = getattr(manager, "call_tool", None)
    if manager is None or original is None or getattr(original, "_prismdesk_wrapped", False):
        return False

    async def call_tool(name, arguments, *args, **kwargs):
        label = describe_tool_call(name, arguments)
        t0 = time.perf_counter()
        ok = True
        try:
            result = await original(name, arguments, *args, **kwargs)
            ok = _result_ok(result)
            return result
        except BaseException:
            ok = False
            raise
        finally:
            ms = (time.perf_counter() - t0) * 1000.0
            activity.record(label, ok, ms)
            lg.info("tool %s %s in %.0f ms", label, "ok" if ok else "FAILED", ms)

    call_tool._prismdesk_wrapped = True  # type: ignore[attr-defined]
    manager.call_tool = call_tool
    return True


def _result_ok(result: Any) -> bool:
    """Best-effort: PrismDesk tools return JSON text with an ``ok`` field as the last item."""
    try:
        items = list(result) if isinstance(result, (list, tuple)) else [result]
        flat: list[Any] = []
        for item in items:  # FastMCP may return (content_blocks, structured_result)
            flat.extend(item if isinstance(item, (list, tuple)) else [item])
        for item in reversed(flat):
            text = getattr(item, "text", None)
            if isinstance(text, str) and text.startswith("{"):
                return bool(json.loads(text).get("ok", True))
    except Exception:
        pass
    return True


def setup_file_logging(level: int = logging.INFO, keep_days: int = 7) -> str | None:
    """Add a rotating per-process log file under %LOCALAPPDATA%\\PrismDesk\\logs. Returns its path."""
    from logging.handlers import RotatingFileHandler

    folder = logs_dir()
    try:
        os.makedirs(folder, exist_ok=True)
        cutoff = time.time() - keep_days * 86400
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            if name.startswith("prismdesk-") and os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                try:
                    os.remove(path)
                except OSError:
                    pass
        path = os.path.join(folder, f"prismdesk-{os.getpid()}.log")
        handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    except OSError:
        return None
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    # Let INFO records reach the file without making stderr chattier.
    for h in root.handlers:
        if h is not handler and h.level == logging.NOTSET:
            h.setLevel(root.level)
    if root.level > level:
        root.setLevel(level)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # per-request INFO lines are noise here
    return path


class TrayController:
    """Manages the PrismDesk system tray icon (embedded inside glass_ui when available, else standalone).

    When ``embedded_sink`` is supplied and returns ``True``, status snapshots are pushed directly
    into the already-running ``glass_ui`` PySide6 process (0 MB extra RAM). Otherwise (e.g.
    ``--no-bar`` or Tkinter fallback), it spawns ``python -m prismdesk.tray_ui`` standalone.
    """

    def __init__(
        self,
        status_provider: Callable[[], dict[str, Any]],
        on_command: Callable[[str], None],
        interval_s: float = 1.0,
        embedded_sink: Callable[[dict[str, Any]], bool] | None = None,
    ) -> None:
        self._status_provider = status_provider
        self._on_command = on_command
        self._interval_s = max(0.25, float(interval_s))
        self._embedded_sink = embedded_sink
        self._embedded_active = False
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._pusher_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        if self._embedded_active and not self._stop.is_set():
            return True
        proc = self._proc
        return proc is not None and proc.poll() is None

    @property
    def embedded(self) -> bool:
        return self._embedded_active

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        with self._lock:
            if self.running:
                return True
            self._stop.clear()
            if self._embedded_sink is not None:
                try:
                    initial = self._status_provider()
                except Exception as exc:
                    initial = {"error": f"status unavailable: {exc}"}
                try:
                    if self._embedded_sink(initial):
                        self._embedded_active = True
                        self._pusher_thread = threading.Thread(
                            target=self._pusher_embedded,
                            args=(json.dumps(initial, default=str, sort_keys=True),),
                            name="prismdesk-tray-embedded-status",
                            daemon=True,
                        )
                        self._pusher_thread.start()
                        return True
                except Exception as exc:
                    log.warning("Embedded tray sink failed, falling back to standalone tray: %s", exc)
            try:
                self._proc = subprocess.Popen(
                    [sys.executable, "-u", "-m", "prismdesk.tray_ui"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    bufsize=1,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                assign_child_to_job(self._proc)
            except Exception as exc:
                log.warning("Could not start tray icon: %s", exc)
                self._proc = None
                return False
            proc = self._proc
            self._reader_thread = threading.Thread(
                target=self._reader, args=(proc,), name="prismdesk-tray-cmd", daemon=True
            )
            self._pusher_thread = threading.Thread(
                target=self._pusher, args=(proc,), name="prismdesk-tray-status", daemon=True
            )
            self._reader_thread.start()
            self._pusher_thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._embedded_active = False
            proc, self._proc = self._proc, None
            reader, self._reader_thread = self._reader_thread, None
            pusher, self._pusher_thread = self._pusher_thread, None
        if proc is None:
            if pusher is not None and pusher.is_alive():
                pusher.join(timeout=1.0)
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if reader is not None and reader.is_alive():
            reader.join(timeout=1.0)
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass

    def _pusher_embedded(self, initial_json: str) -> None:
        last = initial_json
        last_sent = time.monotonic()
        while not self._stop.is_set() and self._embedded_active:
            self._stop.wait(self._interval_s)
            if self._stop.is_set() or not self._embedded_active:
                return
            try:
                status = self._status_provider()
                line = json.dumps(status, default=str, sort_keys=True)
            except Exception as exc:
                status = {"error": f"status unavailable: {exc}"}
                line = json.dumps(status, sort_keys=True)
            now = time.monotonic()
            if line != last or now - last_sent > 10.0:
                sink = self._embedded_sink
                if sink is None:
                    self._embedded_active = False
                    return
                try:
                    if not sink(status):
                        self._embedded_active = False
                        return
                except Exception:
                    self._embedded_active = False
                    return
                last, last_sent = line, now

    def _pusher(self, proc: subprocess.Popen[str]) -> None:
        last = ""
        last_sent = 0.0
        while not self._stop.is_set() and proc.poll() is None:
            try:
                line = json.dumps(self._status_provider(), default=str, sort_keys=True)
            except Exception as exc:
                line = json.dumps({"error": f"status unavailable: {exc}"})
            now = time.monotonic()
            if line != last or now - last_sent > 10.0:
                try:
                    assert proc.stdin is not None
                    proc.stdin.write(line + "\n")
                    proc.stdin.flush()
                except Exception:
                    return
                last, last_sent = line, now
            self._stop.wait(self._interval_s)

    def _reader(self, proc: subprocess.Popen[str]) -> None:
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                cmd = raw.strip()
                if cmd in ALLOWED_COMMANDS:
                    try:
                        self._on_command(cmd)
                    except Exception as exc:
                        log.warning("Tray command %s failed: %s", cmd, exc)
                elif cmd:
                    log.warning("Ignoring unknown tray command %r", cmd[:40])
        except Exception:
            pass
