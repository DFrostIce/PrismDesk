"""Child-Session-Only PrismDesk HTTP worker.

Safe to register in Windows Startup (`shell:startup` / HKCU Run):
- On your main physical Console session (or any normal incoming RDP session that is NOT
  the active Windows Child Session): exits immediately in <5 ms doing nothing.
- Inside an active Windows Child Session (where `current_session_id == WTSGetChildSessionId()`):
  automatically starts PrismDesk HTTP (`127.0.0.1:<port>`) in Hands-Free mode with Bearer
  token authentication so the host PrismDesk MCP can control the isolated Child Session
  with zero cursor or focus interference.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import secrets
import socket
import sys
import traceback

SM_REMOTESESSION = 0x1000
DEFAULT_CHILD_PORT = 8766
_MAX_LOG_BYTES = 1024 * 1024


def is_windows_child_session() -> bool:
    """Return True ONLY when running inside the active Windows Child Session."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.WinDLL("user32")
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        if not user32.GetSystemMetrics(SM_REMOTESESSION):
            return False

        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcessId.argtypes = []
        kernel32.GetCurrentProcessId.restype = wt.DWORD
        kernel32.ProcessIdToSessionId.argtypes = [wt.DWORD, ctypes.POINTER(wt.DWORD)]
        kernel32.ProcessIdToSessionId.restype = wt.BOOL

        wts = ctypes.WinDLL("wtsapi32")
        wts.WTSGetChildSessionId.argtypes = [ctypes.POINTER(wt.DWORD)]
        wts.WTSGetChildSessionId.restype = wt.BOOL

        cur_sid = wt.DWORD(0)
        if not kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(cur_sid)):
            return False

        child_sid = wt.DWORD(0xFFFFFFFF)
        if wts.WTSGetChildSessionId(ctypes.byref(child_sid)) and child_sid.value != 0xFFFFFFFF:
            return int(cur_sid.value) == int(child_sid.value)
        return False
    except Exception:
        return False


def _data_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    path = os.path.join(base, "PrismDesk")
    os.makedirs(path, exist_ok=True)
    return path


def _read_child_config() -> tuple[int, str]:
    cfg_path = os.path.join(_data_dir(), "child_session.json")
    port = DEFAULT_CHILD_PORT
    token = ""
    try:
        if os.path.exists(cfg_path):
            with open(cfg_path, encoding="utf-8") as f:
                data = json.load(f)
            p = int(data.get("port", DEFAULT_CHILD_PORT))
            if 1024 <= p <= 65535:
                port = p
            token = str(data.get("auth_token") or "").strip()
    except Exception:
        pass
    if not token:
        token = secrets.token_urlsafe(32)
        try:
            with open(cfg_path, "w", encoding="utf-8") as f:
                json.dump({"port": port, "auth_token": token}, f, indent=2)
        except Exception:
            pass
    return port, token


def _is_port_listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return True
    except OSError:
        return False


def main(force: bool = False) -> int:
    # Crucial safety guard: NEVER run on the main Console or arbitrary incoming RDP sessions
    if not force and not is_windows_child_session():
        return 0

    port, auth_token = _read_child_config()
    if _is_port_listening(port):
        return 0

    # Ensure src/ is importable if launched directly from a source checkout
    src_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if os.path.isdir(os.path.join(src_dir, "prismdesk")) and src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    log_path = os.path.join(_data_dir(), "child_worker.log")
    try:
        if os.path.exists(log_path) and os.path.getsize(log_path) > _MAX_LOG_BYTES:
            os.remove(log_path)
    except Exception:
        pass

    log_fh = None
    if sys.stdout is None or sys.stderr is None:
        log_fh = open(log_path, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_fh
        if sys.stderr is None:
            sys.stderr = log_fh

    try:
        from prismdesk.cli import main as cli_main

        return cli_main(
            [
                "--http",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--auth-token",
                auth_token,
                "--hands-free",
                "--no-bar",
                "--no-hooks",
                "--no-tray",
            ]
        )
    except Exception as exc:
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"Error: {exc}\n{traceback.format_exc()}\n")
        except Exception:
            pass
        return 1
    finally:
        if log_fh is not None:
            try:
                log_fh.close()
            except Exception:
                pass


if __name__ == "__main__":
    force_flag = "--force" in sys.argv[1:]
    raise SystemExit(main(force=force_flag))
