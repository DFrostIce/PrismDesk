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

import ctypes
import ctypes.wintypes as wt
import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from typing import Any, Callable

from .job_object import assign_child_to_job, direct_python_command, is_pid_alive

log = logging.getLogger("prismdesk.tray")

ALLOWED_COMMANDS = frozenset({"pause", "guide", "toggle_bar"})
BROADCAST_COMMANDS = frozenset({"pause", "guide"})
_MAX_RECENT = 8
_GENERIC_WRITE = 0x40000000
_OPEN_ALWAYS = 4
_FILE_ATTRIBUTE_NORMAL = 0x80
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


def data_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "PrismDesk")


def logs_dir() -> str:
    return os.path.join(data_dir(), "logs")


def instances_dir() -> str:
    return os.path.join(data_dir(), "instances")


class _SingleTrayLock:
    """Kernel-enforced exclusive lock file so only one PrismDesk instance hosts the tray icon.

    Uses ``CreateFileW(..., dwShareMode=0)`` on Windows (and ``fcntl.flock`` on POSIX). Unlike
    a named mutex, a file handle is not thread-affine or re-entrant, and the OS kernel releases
    it immediately if the owning process crashes or is force-killed.
    """

    def __init__(self, directory: str | None = None) -> None:
        self._dir = directory or instances_dir()
        self.path = os.path.join(self._dir, "tray_owner.lock")
        self._handle: int | None = None
        self._fd: int | None = None
        self._owned = False
        self._k32 = None

    @property
    def owned(self) -> bool:
        return self._owned

    def try_acquire(self) -> bool:
        if self._owned:
            return True
        try:
            os.makedirs(self._dir, exist_ok=True)
        except OSError:
            return False
        if sys.platform == "win32":
            try:
                k32 = self._k32 or ctypes.WinDLL("kernel32", use_last_error=True)
                k32.CreateFileW.argtypes = [
                    wt.LPCWSTR,
                    wt.DWORD,
                    wt.DWORD,
                    ctypes.c_void_p,
                    wt.DWORD,
                    wt.DWORD,
                    wt.HANDLE,
                ]
                k32.CreateFileW.restype = wt.HANDLE
                k32.CloseHandle.argtypes = [wt.HANDLE]
                k32.CloseHandle.restype = wt.BOOL
                self._k32 = k32
                h = k32.CreateFileW(
                    self.path,
                    _GENERIC_WRITE,
                    0,  # dwShareMode=0: strictly exclusive across processes and handles
                    None,
                    _OPEN_ALWAYS,
                    _FILE_ATTRIBUTE_NORMAL,
                    None,
                )
                if not h or int(h) == _INVALID_HANDLE_VALUE:
                    return False
                self._handle = int(h)
                self._owned = True
                return True
            except Exception as exc:
                log.debug("Single-tray lock acquire failed: %s", exc)
                return False
        try:
            import fcntl

            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                return False
            self._fd = fd
            self._owned = True
            return True
        except Exception:
            return False

    def release(self) -> None:
        h, self._handle = self._handle, None
        fd, self._fd = self._fd, None
        self._owned = False
        k32 = self._k32
        if h and k32 is not None:
            try:
                k32.CloseHandle(wt.HANDLE(h))
            except Exception:
                pass
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


class InstanceRegistry:
    """File-backed multi-instance registry and de-escalation broadcast bus.

    Each PrismDesk process writes a small atomic heartbeat file under
    ``%LOCALAPPDATA%\\PrismDesk\\instances\\pid-<pid>.json``. The single tray owner reads all live
    peers to render one unified tray icon, and clicking Pause/Guide writes a de-escalation-only
    broadcast file so every running PrismDesk instance responds immediately.
    """

    def __init__(self, directory: str | None = None, pid: int | None = None) -> None:
        self._dir = directory or instances_dir()
        self._pid = int(pid if pid is not None else os.getpid())

    @property
    def directory(self) -> str:
        return self._dir

    def _pid_path(self, pid: int | None = None) -> str:
        return os.path.join(self._dir, f"pid-{int(pid if pid is not None else self._pid)}.json")

    def _broadcast_path(self) -> str:
        return os.path.join(self._dir, "broadcast_cmd.json")

    def _atomic_write_json(self, path: str, payload: dict[str, Any]) -> bool:
        try:
            os.makedirs(self._dir, exist_ok=True)
            tmp = f"{path}.{self._pid}.{uuid.uuid4().hex[:6]}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, default=str)
            os.replace(tmp, path)
            return True
        except OSError:
            return False

    def register(self, status: dict[str, Any]) -> bool:
        record = {
            "pid": self._pid,
            "client": status.get("client") or "MCP Client",
            "version": status.get("version") or "",
            "mode": status.get("mode") or "supervised",
            "paused": bool(status.get("paused", False)),
            "pause_reason": status.get("pause_reason"),
            "active_batch": bool(status.get("active_batch", False)),
            "transport": status.get("transport") or "stdio",
            "http_url": status.get("http_url"),
            "remote_url": status.get("remote_url"),
            "bar_enabled": bool(status.get("bar_enabled", False)),
            "log_path": status.get("log_path"),
            "activity": status.get("activity") or {"recent": [], "total": 0, "last_at": None},
            "updated_at": time.time(),
        }
        return self._atomic_write_json(self._pid_path(), record)

    def unregister(self) -> None:
        try:
            os.remove(self._pid_path())
        except OSError:
            pass

    def list_active(
        self,
        *,
        stale_after_s: float = 15.0,
        now: float | None = None,
        check_alive: Callable[[int], bool] = is_pid_alive,
    ) -> list[dict[str, Any]]:
        ts_now = float(now if now is not None else time.time())
        active: list[dict[str, Any]] = []
        try:
            entries = os.listdir(self._dir)
        except OSError:
            return active
        for name in entries:
            if not (name.startswith("pid-") and name.endswith(".json")):
                continue
            path = os.path.join(self._dir, name)
            try:
                with open(path, encoding="utf-8") as fh:
                    rec = json.load(fh)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            try:
                rpid = int(rec.get("pid", 0))
                updated = float(rec.get("updated_at", 0.0))
            except (TypeError, ValueError):
                continue
            stale = (ts_now - updated) > stale_after_s
            alive = rpid == self._pid or check_alive(rpid)
            if stale or not alive:
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            active.append(rec)
        active.sort(key=lambda r: (str(r.get("client") or "").lower(), int(r.get("pid", 0))))
        return active

    def broadcast_command(self, cmd: str) -> bool:
        """Broadcast a strictly de-escalating tray command (``pause`` or ``guide``) to all peers."""
        if cmd not in BROADCAST_COMMANDS:
            return False
        payload = {
            "seq": uuid.uuid4().hex,
            "cmd": cmd,
            "ts": time.time(),
            "from_pid": self._pid,
        }
        return self._atomic_write_json(self._broadcast_path(), payload)

    def poll_broadcast(self, since_ts: float, seen_seqs: set[str]) -> str | None:
        path = self._broadcast_path()
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        seq = str(data.get("seq") or "")
        cmd = str(data.get("cmd") or "")
        try:
            ts = float(data.get("ts", 0.0))
            from_pid = int(data.get("from_pid", 0))
        except (TypeError, ValueError):
            return None
        if not seq or seq in seen_seqs or ts < since_ts or from_pid == self._pid:
            return None
        if cmd not in BROADCAST_COMMANDS:
            return None
        seen_seqs.add(seq)
        return cmd


def aggregate_tray_status(own_status: dict[str, Any], instances: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge peer instance heartbeats into one unified tray snapshot when multiple clients run."""
    own_pid = int(own_status.get("pid") or os.getpid())
    by_pid: dict[int, dict[str, Any]] = {}
    for inst in instances:
        try:
            by_pid[int(inst.get("pid", 0))] = dict(inst)
        except (TypeError, ValueError):
            continue
    by_pid[own_pid] = {
        "pid": own_pid,
        "client": own_status.get("client") or "MCP Client",
        "version": own_status.get("version") or "",
        "mode": own_status.get("mode") or "supervised",
        "paused": bool(own_status.get("paused", False)),
        "pause_reason": own_status.get("pause_reason"),
        "active_batch": bool(own_status.get("active_batch", False)),
        "transport": own_status.get("transport") or "stdio",
        "http_url": own_status.get("http_url"),
        "remote_url": own_status.get("remote_url"),
        "log_path": own_status.get("log_path"),
        "activity": own_status.get("activity") or {"recent": [], "total": 0, "last_at": None},
    }
    if len(by_pid) <= 1:
        return own_status

    ordered = sorted(
        by_pid.values(),
        key=lambda r: (str(r.get("client") or "").lower(), int(r.get("pid", 0))),
    )
    merged = dict(own_status)
    all_paused = all(bool(r.get("paused")) for r in ordered)
    all_guide = all(str(r.get("mode")) == "guide" for r in ordered)
    any_working = any(bool(r.get("active_batch")) for r in ordered)

    total_calls = 0
    recent_all: list[dict[str, Any]] = []
    last_at: float | None = None
    for r in ordered:
        act = r.get("activity") or {}
        total_calls += int(act.get("total", 0))
        la = act.get("last_at")
        if la is not None and (last_at is None or float(la) > float(last_at)):
            last_at = float(la)
        for item in act.get("recent") or []:
            if isinstance(item, dict):
                recent_all.append(dict(item))
    recent_all.sort(key=lambda x: float(x.get("at") or 0.0), reverse=True)

    merged["instance_count"] = len(ordered)
    merged["instances"] = ordered
    merged["all_paused"] = all_paused
    merged["all_guide"] = all_guide
    merged["paused"] = all_paused
    merged["active_batch"] = any_working
    merged["activity"] = {
        "recent": recent_all[:_MAX_RECENT],
        "total": total_calls,
        "last_at": last_at,
    }
    return merged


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
    """Manages the PrismDesk system tray icon (single-instance desktop-wide when enabled).

    When ``single_instance=True``, multiple running PrismDesk MCP servers coordinate via a Windows
    Named Mutex and ``InstanceRegistry`` so strictly ONE system tray icon appears for the whole
    desktop, showing all connected clients and broadcasting Pause/Guide de-escalation to all peers.

    When ``embedded_sink`` is supplied and returns ``True``, status snapshots are pushed directly
    into the already-running ``glass_ui`` PySide6 process (0 MB extra RAM). Otherwise (e.g. idle
    startup before ``glass_ui`` launches, or ``--no-bar``), only the single tray owner spawns one
    lightweight ``prismdesk.tray_ui`` process (and automatically upgrades to embedded once
    ``glass_ui`` starts).
    """

    def __init__(
        self,
        status_provider: Callable[[], dict[str, Any]],
        on_command: Callable[[str], None],
        interval_s: float = 1.0,
        embedded_sink: Callable[[dict[str, Any]], bool] | None = None,
        single_instance: bool = False,
        registry: InstanceRegistry | None = None,
    ) -> None:
        self._status_provider = status_provider
        self._on_command = on_command
        self._interval_s = max(0.25, float(interval_s))
        self._embedded_sink = embedded_sink
        self._single_instance = bool(single_instance)
        self._registry = registry or (InstanceRegistry() if self._single_instance else None)
        self._mutex = (
            _SingleTrayLock(self._registry.directory if self._registry is not None else None)
            if self._single_instance
            else None
        )
        self._owns_tray = False
        self._embedded_active = False
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._pusher_thread: threading.Thread | None = None
        self._coord_thread: threading.Thread | None = None
        self._started_ts = time.time()
        self._seen_broadcasts: set[str] = set()
        self._stop = threading.Event()
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        if self._stop.is_set():
            return False
        if self._embedded_active:
            return True
        proc = self._proc
        if proc is not None and proc.poll() is None:
            return True
        coord = self._coord_thread
        return bool(self._single_instance and coord is not None and coord.is_alive())

    @property
    def owns_tray(self) -> bool:
        return self._owns_tray and not self._stop.is_set()

    @property
    def embedded(self) -> bool:
        return self._embedded_active

    def _safe_status(self) -> dict[str, Any]:
        try:
            st = self._status_provider()
            return st if isinstance(st, dict) else {}
        except Exception as exc:
            return {"error": f"status unavailable: {exc}"}

    def _current_display_status(self) -> dict[str, Any]:
        own = self._safe_status()
        if self._registry is not None:
            self._registry.register(own)
            peers = self._registry.list_active()
            return aggregate_tray_status(own, peers)
        return own

    def _dispatch_tray_command(self, cmd: str, *, from_broadcast: bool = False) -> None:
        if cmd not in ALLOWED_COMMANDS:
            return
        if not from_broadcast and self._registry is not None and cmd in BROADCAST_COMMANDS:
            self._registry.broadcast_command(cmd)
        try:
            self._on_command(cmd)
        except Exception as exc:
            log.warning("Tray command %s failed: %s", cmd, exc)

    def _start_tray_ui_locked(self) -> bool:
        """Start either embedded or standalone tray UI. Caller holds ``self._lock``."""
        initial = self._current_display_status()
        if self._embedded_sink is not None:
            try:
                if self._embedded_sink(initial):
                    self._embedded_active = True
                    self._owns_tray = True
                    if not self._single_instance:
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
            cmd, env = direct_python_command(["-u", "-m", "prismdesk.tray_ui"])
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=env,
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
        self._owns_tray = True
        self._reader_thread = threading.Thread(
            target=self._reader, args=(proc,), name="prismdesk-tray-cmd", daemon=True
        )
        self._reader_thread.start()
        if not self._single_instance:
            self._pusher_thread = threading.Thread(
                target=self._pusher, args=(proc,), name="prismdesk-tray-status", daemon=True
            )
            self._pusher_thread.start()
        else:
            # Push initial snapshot immediately so the tooltip is populated right away
            try:
                assert proc.stdin is not None
                proc.stdin.write(json.dumps(initial, default=str, sort_keys=True) + "\n")
                proc.stdin.flush()
            except Exception:
                pass
        return True

    def _stop_standalone_proc(self, proc: subprocess.Popen[str] | None, reader: threading.Thread | None) -> None:
        if proc is None:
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

    def upgrade_to_embedded(self, embedded_sink: Callable[[dict[str, Any]], bool]) -> bool:
        """Move an active standalone tray icon inside ``glass_ui`` (0 MB extra process)."""
        with self._lock:
            self._embedded_sink = embedded_sink
            if self._stop.is_set() or not self._owns_tray or self._embedded_active:
                return self._embedded_active
            proc, self._proc = self._proc, None
            reader, self._reader_thread = self._reader_thread, None
        self._stop_standalone_proc(proc, reader)
        with self._lock:
            if self._stop.is_set() or not self._owns_tray:
                return False
            snap = self._current_display_status()
            try:
                if embedded_sink(snap):
                    self._embedded_active = True
                    return True
            except Exception as exc:
                log.warning("Could not upgrade tray to embedded glass_ui: %s", exc)
        return False

    def handle_embedded_command(self, cmd: str) -> None:
        """Handle a command originating from an embedded tray icon (with peer broadcast)."""
        self._dispatch_tray_command(cmd, from_broadcast=False)

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        with self._lock:
            if self.running:
                return True
            self._stop.clear()
            self._started_ts = time.time()
            if not self._single_instance:
                return self._start_tray_ui_locked()
            # Register our heartbeat immediately and compete for the single desktop tray mutex
            if self._registry is not None:
                self._registry.register(self._safe_status())
            if self._mutex is not None and self._mutex.try_acquire():
                self._start_tray_ui_locked()
            self._coord_thread = threading.Thread(
                target=self._coordinator_loop,
                name="prismdesk-tray-coord",
                daemon=True,
            )
            self._coord_thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            self._embedded_active = False
            self._owns_tray = False
            proc, self._proc = self._proc, None
            reader, self._reader_thread = self._reader_thread, None
            pusher, self._pusher_thread = self._pusher_thread, None
            coord, self._coord_thread = self._coord_thread, None
        self._stop_standalone_proc(proc, reader)
        for t in (pusher, coord):
            if t is not None and t.is_alive():
                t.join(timeout=1.5)
        if self._registry is not None:
            self._registry.unregister()
        if self._mutex is not None:
            self._mutex.release()

    def _coordinator_loop(self) -> None:
        last_sent_json = ""
        last_sent_mono = 0.0
        while not self._stop.is_set():
            self._stop.wait(self._interval_s)
            if self._stop.is_set():
                return
            own = self._safe_status()
            if self._registry is not None:
                self._registry.register(own)
                bcmd = self._registry.poll_broadcast(self._started_ts, self._seen_broadcasts)
                if bcmd is not None:
                    self._dispatch_tray_command(bcmd, from_broadcast=True)
            with self._lock:
                owns = self._owns_tray
                if not owns and self._mutex is not None and self._mutex.try_acquire():
                    self._start_tray_ui_locked()
                    owns = self._owns_tray
                    last_sent_json = ""
                embedded_active = self._embedded_active
                sink = self._embedded_sink
                proc = self._proc
            if not owns:
                continue
            status = (
                aggregate_tray_status(own, self._registry.list_active())
                if self._registry is not None
                else own
            )
            line = json.dumps(status, default=str, sort_keys=True)
            now = time.monotonic()
            has_recent = bool((status.get("activity") or {}).get("last_at"))
            periodic_due = has_recent and (now - last_sent_mono) > 30.0
            if line == last_sent_json and not periodic_due:
                continue
            if embedded_active and sink is not None:
                try:
                    if sink(status):
                        last_sent_json, last_sent_mono = line, now
                        continue
                except Exception:
                    pass
                with self._lock:
                    self._embedded_active = False
            elif proc is not None and proc.poll() is None and proc.stdin is not None:
                try:
                    proc.stdin.write(line + "\n")
                    proc.stdin.flush()
                    last_sent_json, last_sent_mono = line, now
                except Exception:
                    pass

    def _pusher_embedded(self, initial_json: str) -> None:
        last = initial_json
        last_sent = time.monotonic()
        while not self._stop.is_set() and self._embedded_active:
            self._stop.wait(self._interval_s)
            if self._stop.is_set() or not self._embedded_active:
                return
            status = self._safe_status()
            line = json.dumps(status, default=str, sort_keys=True)
            now = time.monotonic()
            has_recent = bool((status.get("activity") or {}).get("last_at"))
            if line != last or (has_recent and now - last_sent > 30.0):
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
            status = self._safe_status()
            line = json.dumps(status, default=str, sort_keys=True)
            now = time.monotonic()
            has_recent = bool((status.get("activity") or {}).get("last_at"))
            if line != last or (has_recent and now - last_sent > 30.0):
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
                    self._dispatch_tray_command(cmd, from_broadcast=False)
                elif cmd:
                    log.warning("Ignoring unknown tray command %r", cmd[:40])
        except Exception:
            pass
