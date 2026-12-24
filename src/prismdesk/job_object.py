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
import subprocess
import sys
import threading

log = logging.getLogger("prismdesk.job_object")

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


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
