"""Win32 Job Object child-process supervision (``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``).

Assigns PrismDesk's managed worker subprocesses (Liquid Glass Qt UI, standalone tray icon,
CDP Chromium browser pool, offline voice worker) to a Windows Job Object configured with
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``.

If the parent MCP host crashes or force-kills PrismDesk without calling ``close()``, the
Windows kernel automatically terminates every managed child process in the job so zero orphan
Chromium, Qt, or PowerShell processes are ever left running.

Pure ``ctypes`` (standard library only); clean no-op off Windows.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import os
import subprocess
import sys
import threading

log = logging.getLogger("prismdesk.job_object")

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_TH32CS_SNAPPROCESS = 0x00000002

_WRAPPER_EXES = frozenset({
    "python.exe",
    "pythonw.exe",
    "prismdesk.exe",
    "cmd.exe",
    "conhost.exe",
    "powershell.exe",
    "pwsh.exe",
    "uv.exe",
    "uvx.exe",
})

_KNOWN_CLIENT_NAMES = (
    ("language_server", "Antigravity"),
    ("antigravity", "Antigravity"),
    ("agy", "Antigravity"),
    ("codex", "Codex"),
    ("claude", "Claude"),
    ("cursor", "Cursor"),
    ("windsurf", "Windsurf"),
    ("lm studio", "LM Studio"),
    ("code", "VS Code"),
)


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wt.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _get_kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
    k32.CreateJobObjectW.restype = wt.HANDLE
    k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
    k32.SetInformationJobObject.restype = wt.BOOL
    k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    k32.AssignProcessToJobObject.restype = wt.BOOL
    k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k32.OpenProcess.restype = wt.HANDLE
    k32.CloseHandle.argtypes = [wt.HANDLE]
    k32.CloseHandle.restype = wt.BOOL
    return k32


class ProcessJobGuard:
    """Owns a Windows Job Object that terminates all assigned children when closed or on parent exit."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._handle: int | None = None
        self._k32 = None

    def _ensure_open_unlocked(self) -> int | None:
        if sys.platform != "win32":
            return None
        if self._handle is not None:
            return self._handle
        try:
            k32 = _get_kernel32()
            h = k32.CreateJobObjectW(None, None)
            if not h:
                return None
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = (
                _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | _JOB_OBJECT_LIMIT_BREAKAWAY_OK
            )
            ok = k32.SetInformationJobObject(
                h,
                _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                k32.CloseHandle(h)
                return None
            self._k32 = k32
            self._handle = int(h)
            return self._handle
        except Exception as exc:
            log.debug("Failed to initialize Windows Job Object: %s", exc)
            return None

    def assign(self, proc_or_pid: subprocess.Popen | int) -> bool:
        """Assign a ``Popen`` object or PID to this Job Object. Returns True on success."""
        if sys.platform != "win32":
            return False
        with self._lock:
            job_h = self._ensure_open_unlocked()
            if not job_h or self._k32 is None:
                return False
            k32 = self._k32
            raw_handle = getattr(proc_or_pid, "_handle", None)
            opened_handle = None
            try:
                if raw_handle:
                    proc_h = wt.HANDLE(int(raw_handle))
                else:
                    pid = int(getattr(proc_or_pid, "pid", proc_or_pid))
                    if pid <= 0:
                        return False
                    opened_handle = k32.OpenProcess(
                        _PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid
                    )
                    if not opened_handle:
                        return False
                    proc_h = opened_handle
                return bool(k32.AssignProcessToJobObject(wt.HANDLE(job_h), proc_h))
            except Exception as exc:
                log.debug("AssignProcessToJobObject failed: %s", exc)
                return False
            finally:
                if opened_handle:
                    try:
                        k32.CloseHandle(opened_handle)
                    except Exception:
                        pass

    def close(self) -> None:
        """Close the Job Object handle (immediately terminates all still-running assigned children)."""
        with self._lock:
            h, self._handle = self._handle, None
            k32 = self._k32
        if h and k32 is not None:
            try:
                k32.CloseHandle(wt.HANDLE(h))
            except Exception:
                pass


_GLOBAL_JOB = ProcessJobGuard()


def assign_child_to_job(proc_or_pid: subprocess.Popen | int) -> bool:
    """Assign a managed PrismDesk worker subprocess to the process-wide Windows Job Object."""
    return _GLOBAL_JOB.assign(proc_or_pid)


def direct_python_command(args: list[str]) -> tuple[list[str], dict[str, str] | None]:
    """Return ``(argv, env)`` to run a child Python module without a redundant Windows venv shim.

    On Windows inside a virtualenv, launching ``.venv\\Scripts\\python.exe`` keeps a ~5 MB launcher
    stub process resident for the entire lifetime of the child. Using ``sys._base_executable`` with
    the active ``sys.path`` exported via ``PYTHONPATH`` avoids that extra process while preserving
    the exact virtualenv imports. Falls back to ``sys.executable`` everywhere else.
    """
    if sys.platform == "win32" and sys.prefix != sys.base_prefix:
        base = getattr(sys, "_base_executable", "") or ""
        if (
            base
            and os.path.isfile(base)
            and os.path.normcase(base) != os.path.normcase(sys.executable)
        ):
            env = dict(os.environ)
            seen: set[str] = set()
            paths: list[str] = []
            for entry in sys.path:
                if not entry:
                    continue
                try:
                    full = os.path.abspath(entry)
                except OSError:
                    continue
                key = os.path.normcase(full)
                if key not in seen and os.path.exists(full):
                    seen.add(key)
                    paths.append(full)
            existing_pp = env.get("PYTHONPATH", "")
            for entry in existing_pp.split(os.pathsep):
                if not entry:
                    continue
                key = os.path.normcase(entry)
                if key not in seen:
                    seen.add(key)
                    paths.append(entry)
            if paths:
                env["PYTHONPATH"] = os.pathsep.join(paths)
            env["VIRTUAL_ENV"] = sys.prefix
            scripts_dir = os.path.join(sys.prefix, "Scripts")
            if os.path.isdir(scripts_dir):
                cur_path = env.get("PATH", "")
                if os.path.normcase(scripts_dir) not in os.path.normcase(cur_path).split(os.pathsep):
                    env["PATH"] = scripts_dir + (os.pathsep + cur_path if cur_path else "")
            return [base, *args], env
    return [sys.executable, *args], None


def is_pid_alive(pid: int) -> bool:
    """Return True if a process with ``pid`` currently exists."""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    if pid_int == os.getpid():
        return True
    if sys.platform == "win32":
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
            k32.OpenProcess.restype = wt.HANDLE
            k32.GetExitCodeProcess.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
            k32.GetExitCodeProcess.restype = wt.BOOL
            k32.CloseHandle.argtypes = [wt.HANDLE]
            k32.CloseHandle.restype = wt.BOOL
            h = k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
            if not h:
                return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
            try:
                code = wt.DWORD(0)
                if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return int(code.value) == _STILL_ACTIVE
                return True
            finally:
                k32.CloseHandle(h)
        except Exception:
            return True
    try:
        os.kill(pid_int, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _friendly_client_name(exe_name: str) -> str:
    stem = os.path.splitext(os.path.basename(exe_name))[0].strip()
    low = stem.lower()
    for prefix, label in _KNOWN_CLIENT_NAMES:
        if low == prefix or low.startswith(prefix):
            return label
    return stem or "MCP Client"


def detect_client_name(pid: int | None = None) -> str:
    """Identify the host MCP client (e.g., Antigravity, Codex, Claude, Cursor) by walking parent PIDs."""
    if sys.platform != "win32":
        return "MCP Client"
    try:
        class _PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wt.DWORD),
                ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wt.BOOL
        k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL

        snap = k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not snap or int(snap) == ctypes.c_void_p(-1).value:
            return "MCP Client"
        table: dict[int, tuple[int, str]] = {}
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                table[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), str(entry.szExeFile))
                ok = k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            k32.CloseHandle(snap)

        cur = int(pid if pid is not None else os.getpid())
        fallback: str | None = None
        visited: set[int] = set()
        for _ in range(10):
            if cur in visited or cur not in table:
                break
            visited.add(cur)
            ppid, _exe = table[cur]
            if ppid <= 0 or ppid not in table:
                break
            _gppid, pexe = table[ppid]
            low = pexe.lower()
            if low not in _WRAPPER_EXES:
                friendly = _friendly_client_name(pexe)
                if low != "node.exe":
                    return friendly
                if fallback is None:
                    fallback = friendly
            cur = ppid
        return fallback or "MCP Client"
    except Exception:
        return "MCP Client"
