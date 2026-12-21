"""Isolated Desktop Target Router: Native Windows Child Sessions (on-demand verified Devolutions MsRdpEx),
Windows Sandbox (.wsb), and Remote/VM PrismDesk HTTP servers.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import io
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import xml.sax.saxutils as saxutils
import zipfile
from typing import Any

import httpx

from .secret_store import read_child_session_config, write_child_session_config

DEFAULT_CHILD_PORT = 8766
STARTUP_LNK_NAME = "PrismDesk-ChildSession.lnk"
RUN_REG_VALUE_NAME = "PrismDeskChildSession"

# Verified official Devolutions MsRdpEx release (MIT-licensed, EV-signed by Devolutions Inc.)
MSRDPEX_PINNED_VERSION = "v2026.11.12.0"
MSRDPEX_PINNED_SHA256: dict[str, str] = {
    "x64": "079D2FDA100053E8D202BBF0382F4772957EDC45844C9E9DDA481A655A4DF25D",
    "arm64": "D68C5AADEDE65079A0D9930D5DAD2B9CB7545271C521F2517E64FDD2FFFC258B",
    "x86": "E6571F2875AAE53E1093F0F2FCDDEA5CABF5FAC670D977F2EC51F07FB2500203",
}
# Organization in the EV code-signing certificate on official MsRdpEx binaries
# (GlobalSign GCC R45 EV CodeSigning CA 2020 -> "DEVOLUTIONS INC.").
MSRDPEX_SIGNER_ORG = "DEVOLUTIONS INC."
_MSRDPEX_SIGNED_FILES = ("mstscex.exe", "MsRdpEx.dll")

_MSRDPEX_MIT_LICENSE = """MIT License

Copyright (c) 2021-2026 Devolutions Inc.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""


def _startup_dir() -> str:
    appdata = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
    return os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup")


def _startup_lnk_path() -> str:
    return os.path.join(_startup_dir(), STARTUP_LNK_NAME)


def _child_data_dir() -> str:
    local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    folder = os.path.join(local, "PrismDesk")
    os.makedirs(folder, exist_ok=True)
    return folder


def _msrdpex_install_dir() -> str:
    folder = os.path.join(_child_data_dir(), "msrdpex")
    os.makedirs(folder, exist_ok=True)
    return folder


def _child_config_path() -> str:
    return os.path.join(_child_data_dir(), "child_session.json")


def _child_rdp_path() -> str:
    return os.path.join(_child_data_dir(), "child_session.rdp")


def _default_wsb_path() -> str:
    return os.path.join(_child_data_dir(), "prismdesk-sandbox.wsb")


def _read_child_token() -> str | None:
    """Return the Child Session token (DPAPI-encrypted on disk; older plaintext files are upgraded)."""
    cfg = _child_config_path()
    try:
        info = read_child_session_config(cfg)
    except Exception:
        return None
    tok = info["auth_token"]
    if tok and info["needs_upgrade"]:
        try:
            write_child_session_config(cfg, info["port"] or DEFAULT_CHILD_PORT, tok)
        except Exception:
            pass
    return tok


def _ensure_child_config(port: int = DEFAULT_CHILD_PORT) -> dict[str, Any]:
    cfg = _child_config_path()
    token = _read_child_token() or secrets.token_urlsafe(32)
    write_child_session_config(cfg, port, token)
    return {"port": int(port), "auth_token": token}


def _detect_windows_arch() -> str:
    mach = (platform.machine() or "").lower()
    if "arm" in mach or "aarch64" in mach:
        return "arm64"
    if "64" in mach:
        return "x64"
    return "x86"


def find_mstscex_path() -> str | None:
    """Locate Devolutions MsRdpEx (user cache, Program Files install, or PATH)."""
    candidates = [
        _msrdpex_install_dir(),
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Devolutions", "MsRdpEx"),
    ]
    for folder in candidates:
        exe = os.path.join(folder, "mstscex.exe")
        dll = os.path.join(folder, "MsRdpEx.dll")
        if os.path.isfile(exe) and os.path.isfile(dll):
            return exe
    found = shutil.which("mstscex.exe")
    if found and os.path.isfile(os.path.join(os.path.dirname(found), "MsRdpEx.dll")):
        return found
    return None


def _subject_org(subject: str) -> str:
    """Extract the O= (organization) value from an X.500 subject string as Windows formats it."""
    m = re.search(r'(?:^|,\s*)O=("([^"]*)"|[^,]*)', subject or "")
    if not m:
        return ""
    return (m.group(2) if m.group(2) is not None else m.group(1)).strip()


def evaluate_msrdpex_signature(status: str, subject: str) -> str | None:
    """Return an error message if a file's Authenticode result is unacceptable, else None."""
    if str(status) != "Valid":
        return f"Authenticode status is {status or 'unknown'!r} (expected 'Valid')"
    org = _subject_org(subject)
    if org.rstrip(".").casefold() != MSRDPEX_SIGNER_ORG.rstrip(".").casefold():
        return f"signed by {org or 'unknown'!r}, expected {MSRDPEX_SIGNER_ORG!r}"
    return None


_SIG_PS_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; "
    "$out = foreach ($p in ($env:PRISMDESK_SIG_PATHS -split '\\|')) { "
    "$s = Get-AuthenticodeSignature -LiteralPath $p; "
    "[pscustomobject]@{ path = $p; status = [string]$s.Status; "
    "subject = $(if ($s.SignerCertificate) { $s.SignerCertificate.Subject } else { '' }) } }; "
    "ConvertTo-Json -InputObject @($out) -Compress"
)


def verify_authenticode(paths: list[str]) -> list[dict[str, str]]:
    """Return [{'path', 'status', 'subject'}] from Windows' Authenticode verification (WinVerifyTrust).

    Raises RuntimeError if verification cannot run (not Windows, or PowerShell unavailable).
    """
    if sys.platform != "win32":
        raise RuntimeError("Authenticode verification is only available on Windows.")
    ps_exe = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )
    if not os.path.isfile(ps_exe):
        ps_exe = "powershell.exe"
    env = dict(os.environ)
    env["PRISMDESK_SIG_PATHS"] = "|".join(os.path.abspath(p) for p in paths)  # '|' is invalid in Windows paths
    proc = subprocess.run(
        [ps_exe, "-NoProfile", "-NonInteractive", "-Command", _SIG_PS_SCRIPT],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60.0,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Get-AuthenticodeSignature failed: {(proc.stderr or proc.stdout).strip()[:300]}")
    data = json.loads(proc.stdout or "[]")
    if isinstance(data, dict):
        data = [data]
    return [
        {"path": str(d.get("path", "")), "status": str(d.get("status", "")), "subject": str(d.get("subject") or "")}
        for d in data
    ]


def download_msrdpex(
    version: str = MSRDPEX_PINNED_VERSION,
    arch: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Download and SHA-256 verify official Devolutions MsRdpEx binaries into %LOCALAPPDATA%\\PrismDesk\\msrdpex."""
    existing = find_mstscex_path()
    if existing and not force:
        return {
            "ok": True,
            "already_installed": True,
            "mstscex_path": existing,
            "install_dir": os.path.dirname(existing),
        }

    target_arch = (arch or _detect_windows_arch()).lower()
    if target_arch not in ("x64", "arm64", "x86"):
        raise ValueError(f"Unsupported architecture: {target_arch!r} (expected x64, arm64, or x86).")

    headers = {"User-Agent": "PrismDesk/0.1"}
    tag = version.strip()
    expected_sha256: str | None = None

    if tag.lower() == "latest":
        rel = httpx.get(
            "https://api.github.com/repos/Devolutions/MsRdpEx/releases/latest",
            headers=headers,
            timeout=15.0,
            follow_redirects=True,
        )
        rel.raise_for_status()
        tag = str(rel.json()["tag_name"])

    ver_num = tag.lstrip("v")
    asset_name = f"MsRdpEx-{ver_num}-{target_arch}.zip"
    base_url = f"https://github.com/Devolutions/MsRdpEx/releases/download/{tag}"

    if tag == MSRDPEX_PINNED_VERSION and target_arch in MSRDPEX_PINNED_SHA256:
        expected_sha256 = MSRDPEX_PINNED_SHA256[target_arch]
    else:
        cs_resp = httpx.get(f"{base_url}/checksums", headers=headers, timeout=15.0, follow_redirects=True)
        cs_resp.raise_for_status()
        for line in cs_resp.text.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[1].strip() == asset_name:
                expected_sha256 = parts[0].strip().upper()
                break
        if not expected_sha256:
            raise RuntimeError(f"Could not find SHA-256 checksum for {asset_name} in release {tag}.")

    zip_url = f"{base_url}/{asset_name}"
    dl = httpx.get(zip_url, headers=headers, timeout=60.0, follow_redirects=True)
    dl.raise_for_status()
    raw = dl.content

    actual_sha256 = hashlib.sha256(raw).hexdigest().upper()
    if actual_sha256 != expected_sha256.upper():
        raise RuntimeError(
            f"SHA-256 verification failed for {asset_name}! Expected {expected_sha256}, got {actual_sha256}."
        )

    is_pinned = tag == MSRDPEX_PINNED_VERSION and target_arch in MSRDPEX_PINNED_SHA256
    dest = _msrdpex_install_dir()
    staging = os.path.join(dest, f".staging-{secrets.token_hex(4)}")
    os.makedirs(staging, exist_ok=True)
    try:
        staged: dict[str, str] = {}
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                fname = os.path.basename(info.filename.replace("\\", "/"))
                if not fname:
                    continue
                if fname.lower() in ("mstscex.exe", "msrdpex.dll", "license", "license.txt"):
                    out_path = os.path.join(staging, fname)
                    with zf.open(info) as src_f, open(out_path, "wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
                    staged[fname.lower()] = out_path

        if "mstscex.exe" not in staged or "msrdpex.dll" not in staged:
            raise RuntimeError(f"Archive {asset_name} did not contain mstscex.exe and MsRdpEx.dll.")

        # Verify the Devolutions code signature before anything is placed where it will be run.
        sig_paths = [staged["mstscex.exe"], staged["msrdpex.dll"]]
        signature_verified = False
        signature_note: str | None = None
        try:
            results = verify_authenticode(sig_paths)
        except Exception as exc:
            if not is_pinned:
                raise RuntimeError(
                    f"Could not verify the Devolutions code signature for {tag} ({exc}). Unpinned MsRdpEx "
                    f"versions require signature verification; use the pinned {MSRDPEX_PINNED_VERSION} instead."
                ) from exc
            signature_note = f"signature check unavailable ({exc}); accepted on pinned SHA-256 match"
        else:
            if len(results) != len(sig_paths):
                raise RuntimeError("Authenticode verification returned an unexpected result.")
            for res in results:
                err = evaluate_msrdpex_signature(res["status"], res["subject"])
                if err:
                    raise RuntimeError(f"Refusing {os.path.basename(res['path'])} from {asset_name}: {err}.")
            signature_verified = True

        extracted: list[str] = []
        for fname, src_path in staged.items():
            final = os.path.join(dest, os.path.basename(src_path))
            os.replace(src_path, final)
            extracted.append(final)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    lic_path = os.path.join(dest, "LICENSE-MsRdpEx.txt")
    with open(lic_path, "w", encoding="utf-8") as f:
        f.write(_MSRDPEX_MIT_LICENSE)

    exe_path = os.path.join(dest, "mstscex.exe")

    return {
        "ok": True,
        "already_installed": False,
        "version": tag,
        "arch": target_arch,
        "sha256": actual_sha256,
        "pinned": is_pinned,
        "signature_verified": signature_verified,
        "signer": MSRDPEX_SIGNER_ORG if signature_verified else None,
        **({"signature_note": signature_note} if signature_note else {}),
        "source_url": zip_url,
        "mstscex_path": exe_path,
        "install_dir": dest,
        "extracted_files": extracted,
    }


def write_child_rdp_file(width: int = 1920, height: int = 1080) -> str:
    """Write PrismDesk's Windows Child Session .rdp configuration."""
    rdp_path = _child_rdp_path()
    content = (
        "full address:s:localhost\r\n"
        "ConnectToChildSession:i:1\r\n"
        "screen mode id:i:1\r\n"
        "use multimon:i:0\r\n"
        f"desktopwidth:i:{max(800, int(width))}\r\n"
        f"desktopheight:i:{max(600, int(height))}\r\n"
        "session bpp:i:32\r\n"
        "smart sizing:i:1\r\n"
        "keyboardhook:i:1\r\n"
        "enablecredsspsupport:i:1\r\n"
        "authentication level:i:2\r\n"
        "redirectclipboard:i:1\r\n"
        "redirectprinters:i:0\r\n"
        "redirectcomports:i:0\r\n"
        "redirectsmartcards:i:0\r\n"
        "redirectposdevices:i:0\r\n"
        "drivestoredirect:s:\r\n"
        "audiocapturemode:i:1\r\n"
        "EnableRelativeMouse:i:1\r\n"
        "audiomode:i:0\r\n"
    )
    with open(rdp_path, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    return rdp_path


def _auth_headers_for_token(token: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def get_child_session_status(port: int = DEFAULT_CHILD_PORT) -> dict[str, Any]:
    """Query native Windows Child Sessions status via documented wtsapi32 APIs."""
    enabled = False
    current_sid: int | None = None
    child_sid: int | None = None

    if sys.platform == "win32":
        try:
            kernel32 = ctypes.WinDLL("kernel32")
            kernel32.GetCurrentProcessId.argtypes = []
            kernel32.GetCurrentProcessId.restype = wt.DWORD
            kernel32.ProcessIdToSessionId.argtypes = [wt.DWORD, ctypes.POINTER(wt.DWORD)]
            kernel32.ProcessIdToSessionId.restype = wt.BOOL

            wts = ctypes.WinDLL("wtsapi32")
            wts.WTSIsChildSessionsEnabled.argtypes = [ctypes.POINTER(wt.BOOL)]
            wts.WTSIsChildSessionsEnabled.restype = wt.BOOL
            wts.WTSGetChildSessionId.argtypes = [ctypes.POINTER(wt.DWORD)]
            wts.WTSGetChildSessionId.restype = wt.BOOL

            cur_pid = kernel32.GetCurrentProcessId()
            sid_out = wt.DWORD(0)
            if kernel32.ProcessIdToSessionId(cur_pid, ctypes.byref(sid_out)):
                current_sid = int(sid_out.value)

            en = wt.BOOL(0)
            if wts.WTSIsChildSessionsEnabled(ctypes.byref(en)):
                enabled = bool(en.value)

            cid = wt.DWORD(0xFFFFFFFF)
            if wts.WTSGetChildSessionId(ctypes.byref(cid)) and cid.value != 0xFFFFFFFF:
                child_sid = int(cid.value)
        except Exception:
            pass

    mstscex = find_mstscex_path()
    lnk_path = _startup_lnk_path()
    child_url = f"http://127.0.0.1:{int(port)}/mcp"
    token = _read_child_token()
    reachable = False
    display_name: str | None = None
    try:
        r = httpx.get(
            f"http://127.0.0.1:{int(port)}/api/state",
            headers=_auth_headers_for_token(token),
            timeout=0.5,
        )
        if r.status_code == 200:
            reachable = True
            mons = r.json().get("monitors") or []
            if mons:
                display_name = str(mons[0].get("name") or "")
    except Exception:
        reachable = False

    return {
        "child_sessions_enabled": enabled,
        "current_session_id": current_sid,
        "child_session_id": child_sid,
        "child_session_active": child_sid is not None,
        "msrdpex_installed": mstscex is not None,
        "mstscex_path": mstscex,
        "rdp_path": _child_rdp_path(),
        "autostart_installed": child_autostart_installed(),
        "autostart_shortcut_installed": os.path.exists(lnk_path),
        "autostart_registry_installed": _autostart_registry_installed(),
        "autostart_path": lnk_path,
        "child_server_url": child_url,
        "child_server_reachable": reachable,
        "child_display": display_name,
        "child_display_connected": bool(display_name and display_name != "WinDisc"),
    }


def set_child_window_headless(headless: bool = True) -> int:
    """Move the Child Session RDP window off all monitors (headless=True) or back on screen (headless=False).

    Never calls ShowWindow(SW_HIDE) or minimizes mstsc.exe, because hiding or minimizing
    causes Windows RDP to drop the display into 'WinDisc' (pausing rendering). Moving it
    off-screen to (10000, 10000) keeps the DirectX display surface live while invisible.
    """
    if sys.platform != "win32":
        return 0
    user32 = ctypes.WinDLL("user32")
    GWL_EXSTYLE = -20
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_NOACTIVATE = 0x08000000
    HWND_BOTTOM = wt.HWND(1)
    HWND_TOP = wt.HWND(0)
    SWP_NOSIZE = 0x0001
    SWP_NOACTIVATE = 0x0010
    SWP_FRAMECHANGED = 0x0020

    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsWindowVisible.restype = wt.BOOL
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wt.LONG
    user32.SetWindowLongW.argtypes = [wt.HWND, ctypes.c_int, wt.LONG]
    user32.SetWindowLongW.restype = wt.LONG
    user32.SetWindowPos.argtypes = [
        wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT
    ]
    user32.SetWindowPos.restype = wt.BOOL
    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
    user32.EnumWindows.restype = wt.BOOL

    affected = 0

    def _cb(hwnd, _lp):
        nonlocal affected
        if not user32.IsWindowVisible(hwnd):
            return True
        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls_buf, 128)
        if cls_buf.value == "TscShellContainerClass":
            ex = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE))
            if headless:
                new_ex = ex | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_ex)
                user32.SetWindowPos(
                    hwnd, HWND_BOTTOM, 10000, 10000, 0, 0,
                    SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
                )
            else:
                new_ex = ex & ~(WS_EX_TRANSPARENT | WS_EX_NOACTIVATE)
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, new_ex)
                user32.SetWindowPos(
                    hwnd, HWND_TOP, 80, 60, 0, 0,
                    SWP_NOSIZE | SWP_FRAMECHANGED,
                )
            affected += 1
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return affected


def _resolve_pythonw_executable() -> str:
    """Resolve pythonw.exe alongside the active sys.executable (works in venv, wheel, conda, uv)."""
    exe = os.path.abspath(sys.executable)
    sibling = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return sibling if os.path.isfile(sibling) else exe


def install_child_autostart(port: int = DEFAULT_CHILD_PORT) -> dict[str, Any]:
    """Install a portable Child-Session-Only Startup shortcut & HKCU Run entry."""
    if sys.platform != "win32":
        raise RuntimeError("Child Session autostart is only supported on Windows.")

    pythonw = _resolve_pythonw_executable()
    worker_args = "-m prismdesk.child_session_worker"
    work_dir = os.path.dirname(pythonw)

    cfg = _ensure_child_config(port=port)

    lnk_path = _startup_lnk_path()
    os.makedirs(os.path.dirname(lnk_path), exist_ok=True)

    shortcut_installed = False
    try:
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        try:
            shell = win32com.client.Dispatch("WScript.Shell")
            shortcut = shell.CreateShortcut(lnk_path)
            shortcut.TargetPath = pythonw
            shortcut.Arguments = worker_args
            shortcut.WorkingDirectory = work_dir
            shortcut.WindowStyle = 7
            shortcut.Description = "PrismDesk Child-Session-Only HTTP Worker"
            shortcut.Save()
            del shortcut
            del shell
            shortcut_installed = True
        finally:
            pythoncom.CoUninitialize()
    except Exception:
        shortcut_installed = False

    run_reg_installed = False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Run",
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.SetValueEx(
                key,
                RUN_REG_VALUE_NAME,
                0,
                winreg.REG_SZ,
                f'"{pythonw}" {worker_args}',
            )
            run_reg_installed = True
    except Exception:
        run_reg_installed = False

    if not shortcut_installed and not run_reg_installed:
        raise RuntimeError("Failed to install either Startup shortcut or HKCU Run autostart entry.")

    return {
        "ok": True,
        "autostart_path": lnk_path if shortcut_installed else None,
        "shortcut_installed": shortcut_installed,
        "run_registry_installed": run_reg_installed,
        "port": int(cfg["port"]),
        "command": f'"{pythonw}" {worker_args}',
        "uninstall_hint": "Run `prismdesk uninstall-child-autostart` or remote_target(action='uninstall_child_autostart') to remove.",
    }


_RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"


def _autostart_registry_installed() -> bool:
    """Return True if the HKCU Run value for the Child Session worker exists."""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, RUN_REG_VALUE_NAME)
        return True
    except (FileNotFoundError, OSError):
        return False


def child_autostart_installed() -> bool:
    """Return True if either the Startup shortcut or the HKCU Run entry is present."""
    return os.path.exists(_startup_lnk_path()) or _autostart_registry_installed()


def _delete_autostart_registry_value() -> bool:
    """Delete the HKCU Run value. Returns True if a value was removed, False if absent."""
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY_PATH, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, RUN_REG_VALUE_NAME)
        return True
    except FileNotFoundError:
        return False


def uninstall_child_autostart() -> dict[str, Any]:
    """Remove the Child Session Startup shortcut and HKCU Run entry (safe to call repeatedly).

    Leaves %LOCALAPPDATA%\\PrismDesk (child_session.json token, logs, MsRdpEx cache) untouched.
    """
    lnk_path = _startup_lnk_path()
    shortcut_removed = False
    errors: list[str] = []
    if os.path.exists(lnk_path):
        try:
            os.remove(lnk_path)
            shortcut_removed = True
        except OSError as exc:
            errors.append(f"shortcut: {exc}")

    run_reg_removed = False
    try:
        run_reg_removed = _delete_autostart_registry_value()
    except OSError as exc:
        errors.append(f"registry: {exc}")

    still_installed = child_autostart_installed()
    return {
        "ok": not still_installed,
        "shortcut_removed": shortcut_removed,
        "run_registry_removed": run_reg_removed,
        "autostart_installed": still_installed,
        "autostart_path": lnk_path,
        "run_registry_value": f"HKCU\\{_RUN_KEY_PATH}\\{RUN_REG_VALUE_NAME}",
        "data_dir_kept": _child_data_dir(),
        **({"errors": errors} if errors else {}),
    }


def windows_sandbox_executable() -> str | None:
    """Return path to WindowsSandbox.exe if Windows Sandbox feature is installed."""
    found = shutil.which("WindowsSandbox.exe")
    if found:
        return found
    default_path = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsSandbox.exe"
    )
    return default_path if os.path.exists(default_path) else None


def generate_sandbox_wsb(
    output_path: str | None = None,
    port: int = 8765,
    memory_mb: int = 4096,
    enable_vgpu: bool = True,
    host_folder: str | None = None,
    auth_token: str | None = None,
) -> dict[str, Any]:
    """Generate a read-only Microsoft Windows Sandbox (.wsb) config that auto-starts authenticated PrismDesk HTTP."""
    token = (auth_token or "").strip() or secrets.token_urlsafe(32)
    # Map the installed Python environment root read-only into Sandbox
    env_root = os.path.abspath(host_folder or os.path.dirname(os.path.dirname(sys.executable)))
    out = output_path or _default_wsb_path()
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)

    wsb_xml = (
        "<Configuration>\n"
        f"  <vGPU>{'Enable' if enable_vgpu else 'Disable'}</vGPU>\n"
        "  <Networking>Enable</Networking>\n"
        f"  <MemoryInMB>{max(2048, int(memory_mb))}</MemoryInMB>\n"
        "  <MappedFolders>\n"
        "    <MappedFolder>\n"
        f"      <HostFolder>{saxutils.escape(env_root)}</HostFolder>\n"
        "      <SandboxFolder>C:\\PrismDeskEnv</SandboxFolder>\n"
        "      <ReadOnly>true</ReadOnly>\n"
        "    </MappedFolder>\n"
        "  </MappedFolders>\n"
        "  <LogonCommand>\n"
        f"    <Command>cmd.exe /c start \"PrismDesk Sandbox\" C:\\PrismDeskEnv\\Scripts\\python.exe -m prismdesk.cli --http --host 0.0.0.0 --port {int(port)} --auth-token {saxutils.escape(token)} --hands-free --no-bar</Command>\n"
        "  </LogonCommand>\n"
        "</Configuration>\n"
    )
    with open(out, "w", encoding="utf-8") as f:
        f.write(wsb_xml)

    exe = windows_sandbox_executable()
    return {
        "ok": True,
        "wsb_path": out,
        "port": int(port),
        "auth_token": token,
        "read_only_host_mapping": True,
        "memory_mb": max(2048, int(memory_mb)),
        "sandbox_available": exe is not None,
        "sandbox_executable": exe,
        "enable_hint": (
            None
            if exe
            else 'Windows Sandbox is not enabled yet. On Windows 10/11 Pro/Enterprise run as Administrator: '
            'Enable-WindowsOptionalFeature -FeatureName "Containers-DisposableClientVM" -All -Online'
        ),
    }


def _validate_remote_url(remote_url: str) -> str:
    url = remote_url.strip()
    if not url:
        raise ValueError("remote_url cannot be empty.")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid remote_url {url!r}: must use http:// or https:// with a host.")
    if not url.endswith("/mcp"):
        url = url.rstrip("/") + "/mcp"
    return url


class RemoteTargetClient:
    """Routes PrismDesk tool calls to any isolated desktop running PrismDesk `--http`:
    - Native Windows Child Session (on-demand verified Devolutions MsRdpEx on 127.0.0.1:8766)
    - Windows Sandbox (.wsb, read-only host mapping + Bearer token auth)
    - Hyper-V / VMware / VirtualBox VM or secondary PC
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._url: str | None = None
        self._auth_token: str | None = None
        self._session_id: str | None = None
        self._req_id: int = 0
        self._http = httpx.Client(timeout=30.0)

    def close(self) -> None:
        try:
            self._http.close()
        except Exception:
            pass

    @property
    def url(self) -> str | None:
        with self._lock:
            return self._url

    @property
    def auth_headers(self) -> dict[str, str]:
        with self._lock:
            return _auth_headers_for_token(self._auth_token)

    def status(self, child_port: int = DEFAULT_CHILD_PORT) -> dict[str, Any]:
        exe = windows_sandbox_executable()
        wsb_default = _default_wsb_path()
        child = get_child_session_status(port=child_port)
        with self._lock:
            return {
                "connected": self._url is not None,
                "remote_url": self._url,
                "authenticated": bool(self._auth_token),
                "child_session": child,
                "sandbox_available": exe is not None,
                "sandbox_wsb_exists": os.path.exists(wsb_default),
                "sandbox_wsb_path": wsb_default,
            }

    def _rpc(
        self,
        url: str,
        method: str,
        params: dict[str, Any] | None = None,
        token: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._req_id += 1
            req_id = self._req_id
            sid = self._session_id
            eff_token = token if token is not None else self._auth_token

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if eff_token:
            headers["Authorization"] = f"Bearer {eff_token}"
        if sid:
            headers["mcp-session-id"] = sid
        body = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params or {},
        }
        resp = self._http.post(url, json=body, headers=headers)
        resp.raise_for_status()
        new_sid = resp.headers.get("mcp-session-id")
        if new_sid:
            with self._lock:
                self._session_id = new_sid

        ctype = resp.headers.get("content-type", "")
        if "text/event-stream" in ctype:
            last_obj: dict[str, Any] = {}
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    chunk = line[5:].strip()
                    if chunk:
                        try:
                            last_obj = json.loads(chunk)
                        except json.JSONDecodeError:
                            pass
            data = last_obj
        else:
            data = resp.json()

        if "error" in data:
            raise RuntimeError(f"Remote MCP error: {data['error']}")
        return data.get("result") or {}

    def connect(self, remote_url: str, auth_token: str | None = None) -> dict[str, Any]:
        url = _validate_remote_url(remote_url)
        tok = (auth_token or "").strip() or None
        if tok is None and ("127.0.0.1:" in url or "localhost:" in url):
            tok = _read_child_token()
        with self._lock:
            self._session_id = None
        init_res = self._rpc(
            url,
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "prismdesk-remote-router", "version": "0.1.0"},
            },
            token=tok,
        )
        try:
            headers = {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
            with self._lock:
                sid = self._session_id
            if sid:
                headers["mcp-session-id"] = sid
            self._http.post(
                url,
                json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=headers,
                timeout=5.0,
            )
        except Exception:
            pass
        with self._lock:
            self._url = url
            self._auth_token = tok
        return {
            "ok": True,
            "connected": True,
            "authenticated": bool(tok),
            "remote_url": url,
            "server_info": init_res.get("serverInfo"),
        }

    def disconnect(self) -> dict[str, Any]:
        with self._lock:
            old = self._url
            self._url = None
            self._auth_token = None
            self._session_id = None
        return {"ok": True, "connected": False, "previous_url": old}

    def launch_child_session(
        self,
        port: int = DEFAULT_CHILD_PORT,
        wait_seconds: float = 20.0,
        headless: bool = True,
    ) -> dict[str, Any]:
        """Launch a native Windows Child Session via verified Devolutions MsRdpEx and auto-connect."""
        st = get_child_session_status(port=port)
        if not st["child_sessions_enabled"]:
            return {
                "ok": False,
                "error": (
                    "Windows Child Sessions are disabled on this PC. Enable them once from an Administrator "
                    "PowerShell via WTSEnableChildSessions(true) and sign out/in once."
                ),
                "child_session": st,
            }

        token = _read_child_token()
        target_url = f"http://127.0.0.1:{int(port)}/mcp"

        if st["child_server_reachable"] and st.get("child_display_connected"):
            install_child_autostart(port=port)
            token = _read_child_token()
            if headless:
                set_child_window_headless(True)
            conn = self.connect(target_url, auth_token=token)
            return {
                "ok": True,
                "launched": False,
                "already_running": True,
                "headless_cloaked": headless,
                "display": st.get("child_display"),
                **conn,
                "child_session": get_child_session_status(port=port),
            }

        mstscex = find_mstscex_path()
        if not mstscex:
            return {
                "ok": False,
                "error": (
                    "Devolutions MsRdpEx (mstscex.exe / MsRdpEx.dll) is not installed yet. "
                    "Run `prismdesk setup-msrdpex` or call remote_target(action='setup_msrdpex') to download "
                    "and SHA-256 verify the official Devolutions release."
                ),
                "child_session": st,
            }

        install_child_autostart(port=port)
        token = _read_child_token()

        rdp_path = write_child_rdp_file(width=1920, height=1080)
        subprocess.Popen(
            [mstscex, rdp_path],
            cwd=os.path.dirname(mstscex),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        deadline = time.monotonic() + max(3.0, float(wait_seconds))
        while time.monotonic() < deadline:
            try:
                r = self._http.get(
                    f"http://127.0.0.1:{int(port)}/api/state",
                    headers=_auth_headers_for_token(token),
                    timeout=0.5,
                )
                if r.status_code == 200:
                    st_json = r.json()
                    mons = st_json.get("monitors") or []
                    mname = mons[0].get("name", "") if mons else ""
                    if mname and mname != "WinDisc":
                        if headless:
                            set_child_window_headless(True)
                        conn = self.connect(target_url, auth_token=token)
                        return {
                            "ok": True,
                            "launched": True,
                            "headless_cloaked": headless,
                            "display": mname,
                            **conn,
                            "child_session": get_child_session_status(port=port),
                            "tip": (
                                "Child Session is running headlessly while rendering at full speed. "
                                "Call remote_target(action='show_child_window') anytime to make it visible."
                            ),
                        }
            except Exception:
                pass
            time.sleep(0.4)

        return {
            "ok": False,
            "launched": True,
            "connected": False,
            "error": (
                f"Child Session opened, but PrismDesk HTTP on 127.0.0.1:{port} did not respond within {wait_seconds:.0f}s. "
                "If the Child Session was already logged in before installing autostart, sign out inside the Child Session once "
                f"or run `prismdesk --http --port {port} --hands-free --no-bar` inside it, then call remote_target(action='connect', remote_url='{target_url}')."
            ),
            "child_session": get_child_session_status(port=port),
        }

    def launch_sandbox(
        self, port: int = 8765, memory_mb: int = 4096, enable_vgpu: bool = True
    ) -> dict[str, Any]:
        info = generate_sandbox_wsb(port=port, memory_mb=memory_mb, enable_vgpu=enable_vgpu)
        exe = info["sandbox_executable"]
        if not exe:
            return {
                "ok": False,
                "launched": False,
                **info,
                "error": "WindowsSandbox.exe is not installed/enabled on this PC.",
            }
        subprocess.Popen([exe, info["wsb_path"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {
            "ok": True,
            "launched": True,
            **info,
            "next_step": (
                f"Wait ~8 seconds for Sandbox boot, then connect with "
                f"remote_target(action='connect', remote_url='http://<sandbox-ip>:{port}/mcp', auth_token='<returned auth_token>')."
            ),
        }

    def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            url = self._url
            token = self._auth_token
        if not url:
            raise RuntimeError(
                "No remote target connected. Call remote_target(action='launch_child_session') "
                "or remote_target(action='connect', remote_url='http://<ip>:8766/mcp') first."
            )
        return self._rpc(
            url,
            "tools/call",
            {"name": tool_name, "arguments": arguments or {}},
            token=token,
        )
