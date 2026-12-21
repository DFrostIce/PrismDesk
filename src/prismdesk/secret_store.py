"""Per-user secret protection for tokens PrismDesk stores on disk.

On Windows, secrets are encrypted with DPAPI (CryptProtectData, CurrentUser scope), so only the
same Windows account can decrypt them, including inside its own Windows Child Session. Elsewhere
(tests, non-Windows dev) values are kept as-is, because there is no equivalent OS facility.

Standard library only: imported by the Child Session worker at sign-in.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import json
import os
import secrets
import sys
from typing import Any

_ENTROPY = b"PrismDesk.child_session.v1"


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def dpapi_available() -> bool:
    return sys.platform == "win32"


def _blob(data: bytes) -> tuple[_DataBlob, Any]:
    buf = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _crypt(data: bytes, protect: bool) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    fn.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_DataBlob),
    ]
    fn.restype = wt.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    in_blob, _in_buf = _blob(data)
    ent_blob, _ent_buf = _blob(_ENTROPY)
    out_blob = _DataBlob()
    CRYPTPROTECT_UI_FORBIDDEN = 0x1
    if not fn(ctypes.byref(in_blob), None, ctypes.byref(ent_blob), None, None,
              CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out_blob)):
        raise OSError(ctypes.get_last_error(), "DPAPI " + ("protect" if protect else "unprotect") + " failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def protect_text(value: str) -> str:
    """Encrypt ``value`` for the current Windows user; returns base64 text."""
    return base64.b64encode(_crypt(value.encode("utf-8"), protect=True)).decode("ascii")


def unprotect_text(value: str) -> str:
    """Decrypt base64 text produced by :func:`protect_text`."""
    return _crypt(base64.b64decode(value), protect=False).decode("utf-8")


def read_child_session_config(path: str) -> dict[str, Any]:
    """Read child_session.json -> {"port": int|None, "auth_token": str|None, "needs_upgrade": bool}.

    Accepts the encrypted ``auth_token_dpapi`` field and the older plain ``auth_token`` field.
    """
    out: dict[str, Any] = {"port": None, "auth_token": None, "needs_upgrade": False}
    if not os.path.isfile(path):
        return out
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        return out
    try:
        out["port"] = int(data["port"]) if data.get("port") is not None else None
    except (TypeError, ValueError):
        out["port"] = None
    enc = str(data.get("auth_token_dpapi") or "").strip()
    plain = str(data.get("auth_token") or "").strip()
    if enc and dpapi_available():
        try:
            out["auth_token"] = unprotect_text(enc) or None
        except OSError:
            out["auth_token"] = None  # written by another Windows account or machine
    elif plain:
        out["auth_token"] = plain
        out["needs_upgrade"] = dpapi_available()
    return out


def write_child_session_config(path: str, port: int, auth_token: str) -> dict[str, Any]:
    """Write child_session.json, encrypting the token with DPAPI when available."""
    payload: dict[str, Any] = {"port": int(port)}
    if dpapi_available():
        payload["auth_token_dpapi"] = protect_text(auth_token)
    else:
        payload["auth_token"] = auth_token
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise
    return {"port": int(port), "auth_token": auth_token, "encrypted": "auth_token_dpapi" in payload}
