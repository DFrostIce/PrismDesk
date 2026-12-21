"""`prismdesk doctor` — one-command Windows environment diagnostics & fix guide."""

from __future__ import annotations

import json
import os
import platform
import sqlite3
import subprocess
import sys
from typing import Any

from . import __version__, ensure_dpi_aware
from .browser_cdp import find_browser_executable
from .browser_installer import find_managed_browser_executable, read_managed_browser_manifest
from .capture import DEFAULT_SENSITIVE_APPS, parse_exclude_apps
from .coordination import resolve_data_dir
from .coords import list_monitors
from .remote_target import find_mstscex_path, get_child_session_status


def _check_windows_speech() -> tuple[str, str, str | None]:
    if sys.platform != "win32":
        return ("warn", "Windows only (not on win32)", None)
    ps_exe = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
    )
    if not os.path.isfile(ps_exe):
        ps_exe = "powershell.exe"
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$r = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers(); "
        "if ($r.Count -gt 0) { Write-Output ((($r | ForEach-Object { $_.Culture.Name } | Select-Object -First 3) -join ', ')) }"
    )
    try:
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=4.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        cultures = [c.strip() for c in proc.stdout.splitlines() if c.strip()]
        if cultures:
            return ("ok", f"Windows System.Speech ready ({', '.join(cultures)})", None)
        return (
            "warn",
            "No offline Windows Speech recognizer installed",
            "Install a speech language pack in Windows Settings -> Time & language -> Speech (ms-settings:speech).",
        )
    except Exception as exc:
        return ("warn", f"Speech probe failed ({exc})", None)


def run_doctor(*, check_speech: bool = True) -> dict[str, Any]:
    """Run non-destructive environment checks and return structured diagnostic results."""
    ensure_dpi_aware()
    checks: list[dict[str, Any]] = []

    def _add(name: str, status: str, detail: str, fix: str | None = None) -> None:
        item: dict[str, Any] = {"name": name, "status": status, "detail": detail}
        if fix:
            item["fix"] = fix
        checks.append(item)

    # 1. Runtime & OS
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    os_desc = f"{platform.system()} {platform.release()} ({platform.machine()})"
    _add(
        "Runtime & OS",
        "ok" if sys.platform == "win32" else "warn",
        f"PrismDesk v{__version__} · Python {py_ver} · {os_desc}",
        None if sys.platform == "win32" else "PrismDesk targets Windows 10/11.",
    )

    # 2. Displays & DPI
    try:
        mons = list_monitors()
        mon_desc = ", ".join(
            f"#{m.index} {m.width}x{m.height}{'*' if m.is_primary else ''}" for m in mons
        )
        _add("Displays & DPI v2", "ok", f"{len(mons)} monitor(s): {mon_desc}")
    except Exception as exc:
        _add("Displays & DPI v2", "fail", f"Monitor enumeration failed: {exc}")

    # 3. Screen Capture (DXGI + MSS/GDI)
    has_dxcam = False
    has_mss = False
    try:
        import dxcam  # noqa: F401

        has_dxcam = True
    except Exception:
        pass
    try:
        import mss  # noqa: F401

        has_mss = True
    except Exception:
        pass
    if has_dxcam and has_mss:
        _add("Screen Capture", "ok", "60 Hz DXGI Desktop Duplication (dxcam) + MSS/GDI fallback ready")
    elif has_mss:
        _add(
            "Screen Capture",
            "warn",
            "MSS/GDI ready (dxcam DXGI not installed — capture falls back to GDI)",
            "Install dxcam for 60 Hz GPU capture: pip install dxcam",
        )
    else:
        _add("Screen Capture", "fail", "Neither dxcam nor mss installed", "Run: pip install -e .")

    # 4. Companion UI Backend (PySide6 Liquid Glass vs Tkinter)
    pref = os.environ.get("PRISMDESK_UI_BACKEND", "auto").strip().lower()
    has_qt = False
    try:
        import PySide6  # noqa: F401

        has_qt = True
    except Exception:
        pass
    has_tk = False
    try:
        import tkinter  # noqa: F401

        has_tk = True
    except Exception:
        pass
    if has_qt and pref != "tk":
        _add("Companion UI", "ok", "PySide6 Qt6 Liquid Frosted Glass ready (+ Tkinter fallback)")
    elif has_tk:
        _add(
            "Companion UI",
            "warn",
            "Tkinter fallback active (PySide6 not installed or PRISMDESK_UI_BACKEND=tk)",
            "Install PySide6 for Liquid Glass UI: pip install PySide6",
        )
    else:
        _add("Companion UI", "warn", "No GUI backend found (pure headless mode only)")

    # 5. Zero-Steal CDP Browser
    managed_exe = find_managed_browser_executable()
    browser_exe = find_browser_executable()
    if browser_exe and browser_exe != managed_exe:
        _add("CDP Browser Pool", "ok", f"System Chromium ready: {browser_exe}")
    elif managed_exe:
        manifest = read_managed_browser_manifest() or {}
        ver = manifest.get("version") or "managed"
        var = manifest.get("variant") or "chrome-headless-shell"
        _add("CDP Browser Pool", "ok", f"PrismDesk fallback browser ({var} {ver}): {managed_exe}")
    else:
        _add(
            "CDP Browser Pool",
            "warn",
            "No system Chromium found (will auto-install lightweight chrome-headless-shell on first browser_open)",
            "Optional: run `prismdesk install-browser` now (or install Chrome / Edge / Brave).",
        )

    # 6. Windows UI Automation
    try:
        import comtypes  # noqa: F401

        _add("Windows UIA", "ok", "comtypes / UIAutomationCore ready")
    except Exception as exc:
        _add("Windows UIA", "warn", f"comtypes unavailable ({exc})", "Run: pip install comtypes")

    # 7. Offline Voice Steering
    if check_speech:
        st, det, fix = _check_windows_speech()
        _add("Offline Voice Mic", st, det, fix)

    # 8. Native Windows Child Sessions (MsRdpEx)
    mstscex = find_mstscex_path()
    try:
        child_st = get_child_session_status()
        child_enabled = bool(child_st.get("child_sessions_enabled"))
    except Exception:
        child_enabled = False
    if mstscex and child_enabled:
        _add("Child Sessions", "ok", f"Enabled + MsRdpEx installed ({mstscex})")
    elif mstscex:
        _add(
            "Child Sessions",
            "warn",
            f"MsRdpEx installed ({mstscex}), but Windows Child Sessions API is not enabled yet",
            "Run WTSEnableChildSessions($true) once in Admin PowerShell, then sign out and back in.",
        )
    else:
        _add(
            "Child Sessions",
            "info",
            "Optional — MsRdpEx not downloaded yet (only needed for isolated Child Sessions)",
            "Run: prismdesk setup-msrdpex",
        )

    # 9. Coordination DB & Task Ledger Storage
    try:
        data_dir = resolve_data_dir()
        test_db = data_dir / "coordination.db"
        conn = sqlite3.connect(str(test_db), timeout=2.0)
        try:
            mode = conn.execute("PRAGMA journal_mode=WAL;").fetchone()
        finally:
            conn.close()
        _add("Locks & Task Ledger", "ok", f"SQLite WAL ready at {data_dir} (mode={mode[0] if mode else 'ok'})")
    except Exception as exc:
        _add("Locks & Task Ledger", "fail", f"Data dir check failed: {exc}")

    # 10. Sensitive-App Capture Masking
    env_excl = os.environ.get("PRISMDESK_EXCLUDE_APPS", "").strip() or None
    excl = parse_exclude_apps(env_excl, include_defaults=True)
    _add(
        "Capture Privacy Mask",
        "ok",
        f"{len(excl)} excluded process(es) active (defaults: {len(DEFAULT_SENSITIVE_APPS)} password managers)"
        if excl
        else "Disabled via PRISMDESK_EXCLUDE_APPS=none",
    )

    fail_count = sum(1 for c in checks if c["status"] == "fail")
    warn_count = sum(1 for c in checks if c["status"] == "warn")
    mcp_snippet = {
        "mcpServers": {
            "prismdesk": {
                "command": sys.executable,
                "args": ["-m", "prismdesk.cli"],
            }
        }
    }
    return {
        "ok": fail_count == 0,
        "version": __version__,
        "summary": {
            "passed": sum(1 for c in checks if c["status"] == "ok"),
            "warnings": warn_count,
            "failures": fail_count,
        },
        "checks": checks,
        "mcp_config_example": mcp_snippet,
    }


def format_doctor_report(report: dict[str, Any]) -> str:
    """Format a structured doctor report into clean, readable terminal text."""
    icons = {"ok": "[OK]  ", "warn": "[WARN]", "fail": "[FAIL]", "info": "[INFO]"}
    lines = [
        f"PrismDesk v{report['version']} — Environment Doctor",
        "=" * 54,
    ]
    for c in report["checks"]:
        tag = icons.get(c["status"], "[INFO]")
        lines.append(f"{tag} {c['name']:<21} {c['detail']}")
        if c.get("fix"):
            lines.append(f"       Fix: {c['fix']}")
    s = report["summary"]
    lines.append("-" * 54)
    lines.append(
        f"Summary: {s['passed']} ok, {s['warnings']} warning(s), {s['failures']} failure(s)"
    )
    lines.append("")
    lines.append("MCP Client Config Snippet:")
    lines.append(json.dumps(report["mcp_config_example"], indent=2))
    return "\n".join(lines)
