"""Build a self-contained, 100% relocatable Windows x64 PrismDesk portable bundle.

Uses Astral's standalone relocatable Python 3.12 (via ``uv``) so ``sys.executable`` is a real
signed ``python.exe`` / ``pythonw.exe`` with zero PyInstaller unpacking overhead, zero ``_MEIPASS``
sub-process issues (``glass_ui``, ``tray_ui``, ``child_session_worker`` all work natively), and
zero hardcoded build-machine paths.

Outputs:
  - ``<out_dir>/PrismDesk-Windows-x64/``  (staged folder for Inno Setup)
  - ``<out_dir>/PrismDesk-Windows-x64.zip`` (portable zip archive)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def read_project_version() -> str:
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not m:
        raise RuntimeError("Could not find version in pyproject.toml")
    return m.group(1).strip()


def find_uv() -> str:
    candidates: list[str] = []
    for cand in (
        Path.home() / ".local" / "bin" / "uv.exe",
        Path.home() / ".cargo" / "bin" / "uv.exe",
        Path(sys.executable).parent / "uv.exe",
    ):
        if cand.is_file():
            candidates.append(str(cand))
    found = shutil.which("uv")
    if found and found not in candidates:
        candidates.append(found)
    for exe in candidates:
        try:
            r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                return exe
        except Exception:
            pass
    raise RuntimeError("`uv` is required to build the standalone Windows runtime. Install from https://astral.sh/uv.")


def _run(cmd: list[str], *, env: dict[str, str] | None = None, cwd: Path | None = None) -> None:
    print(f"[build_release] > {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, check=True, env=env, cwd=str(cwd) if cwd else None)


def _prune_runtime(runtime_dir: Path) -> None:
    """Remove bulky non-runtime dev files and build-machine-specific Scripts shims."""
    # Remove dev headers, static libs, Tcl/Tk docs, and test suites not needed at runtime
    for rel in (
        "include",
        "libs",
        "Doc",
        "tcl/tcl8.6/tzdata",
        "Lib/test",
        "Lib/idlelib",
        "Lib/turtledemo",
        "Lib/ensurepip",
    ):
        p = runtime_dir / rel
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)

    # Remove pip/wheel/setuptools/console_script .exe wrappers that embed build-machine paths
    scripts_dir = runtime_dir / "Scripts"
    if scripts_dir.is_dir():
        for item in list(scripts_dir.iterdir()):
            if item.suffix.lower() in (".exe", ".py") or item.name.lower().startswith("pip"):
                try:
                    item.unlink()
                except OSError:
                    pass

    # Trim unused heavy PySide6 dev extras while preserving Qt6Core/Gui/Widgets/Network/Svg + plugins
    site_pkgs = runtime_dir / "Lib" / "site-packages"
    pyside = site_pkgs / "PySide6"
    if pyside.is_dir():
        for extra in ("examples", "translations", "include", "typesystems", "qml"):
            ep = pyside / extra
            if ep.exists():
                shutil.rmtree(ep, ignore_errors=True)
        for tool_exe in ("assistant.exe", "designer.exe", "linguist.exe", "lrelease.exe", "lupdate.exe", "qmllint.exe", "rcc.exe", "uic.exe"):
            tp = pyside / tool_exe
            if tp.is_file():
                try:
                    tp.unlink()
                except OSError:
                    pass

    # Remove __pycache__ and .pdb debug symbols to keep zip crisp
    for root, dirs, files in os.walk(runtime_dir):
        for d in list(dirs):
            if d == "__pycache__":
                shutil.rmtree(os.path.join(root, d), ignore_errors=True)
                dirs.remove(d)
        for fn in files:
            if fn.lower().endswith((".pdb", ".pyc", ".pyo")):
                try:
                    os.remove(os.path.join(root, fn))
                except OSError:
                    pass


def _write_launchers(bundle_dir: Path, version: str) -> None:
    (bundle_dir / "prismdesk.cmd").write_text(
        '@echo off\r\n'
        '"%~dp0runtime\\python.exe" -m prismdesk.cli %*\r\n',
        encoding="ascii",
    )
    (bundle_dir / "prismdesk-doctor.cmd").write_text(
        '@echo off\r\n'
        'title PrismDesk Doctor\r\n'
        '"%~dp0runtime\\python.exe" -m prismdesk.cli doctor --no-speech\r\n'
        'echo.\r\n'
        'echo Press any key to close...\r\n'
        'pause >nul\r\n',
        encoding="ascii",
    )
    (bundle_dir / "README-PORTABLE.txt").write_text(
        f"PrismDesk v{version} (Portable Windows x64)\r\n"
        "==========================================\r\n\r\n"
        "1. Double-click `prismdesk-doctor.cmd` (or run `prismdesk.cmd doctor`) to check your\r\n"
        "   environment and print a ready-to-paste MCP client configuration snippet.\r\n\r\n"
        "2. Connect any MCP client (Claude Desktop, Claude Code, Cursor, Antigravity, VS Code):\r\n"
        "   Set `command` to `<this-folder>\\runtime\\python.exe` and `args` to `[\"-m\", \"prismdesk.cli\"]`.\r\n\r\n"
        "3. Optional CLI commands:\r\n"
        "   prismdesk.cmd --http --host 127.0.0.1 --port 8765 --show-bar\r\n"
        "   prismdesk.cmd setup-msrdpex\r\n"
        "   prismdesk.cmd install-browser\r\n\r\n"
        "Project page: https://github.com/DFrostIce/PrismDesk\r\n",
        encoding="utf-8",
    )
    lic = REPO_ROOT / "LICENSE"
    if lic.is_file():
        shutil.copy2(lic, bundle_dir / "LICENSE")


def _smoke_test_relocatable(bundle_dir: Path, expected_version: str) -> None:
    """Copy bundle to a separate temp directory containing spaces and verify it runs cleanly."""
    with tempfile.TemporaryDirectory(prefix="prismdesk smoke ") as tmp:
        relocated = Path(tmp) / "PrismDesk App"
        shutil.copytree(bundle_dir, relocated)
        py_exe = relocated / "runtime" / "python.exe"
        cmd_exe = relocated / "prismdesk.cmd"

        out = subprocess.check_output(
            [
                str(py_exe),
                "-c",
                (
                    "import prismdesk, PySide6, mcp, PIL, httpx, numpy, "
                    "comtypes, dxcam, win32api, pywintypes, pythoncom; "
                    "print(prismdesk.__version__)"
                ),
            ],
            text=True,
            timeout=30,
        ).strip()
        if out != expected_version:
            raise RuntimeError(f"Smoke test version mismatch: got {out!r}, expected {expected_version!r}")

        doc_out = subprocess.check_output(
            ["cmd.exe", "/c", str(cmd_exe), "doctor", "--json", "--no-speech"],
            text=True,
            timeout=30,
        )
        doc = json.loads(doc_out)
        if not doc.get("checks"):
            raise RuntimeError("Smoke test `prismdesk.cmd doctor --json` returned no checks.")
        print(f"[build_release] Relocatable smoke test PASSED (v{out}, {len(doc['checks'])} doctor checks).", flush=True)


def _zip_directory(src_dir: Path, zip_path: Path) -> None:
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for root, _dirs, files in os.walk(src_dir):
            for fn in files:
                full = Path(root) / fn
                arc = Path(src_dir.name) / full.relative_to(src_dir)
                zf.write(full, arc.as_posix())


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def build_bundle(out_dir: Path, *, python_version: str = "3.12", skip_smoke: bool = False) -> dict[str, str]:
    version = read_project_version()
    uv = find_uv()

    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    bundle_dir = out_dir / "PrismDesk-Windows-x64"
    if bundle_dir.exists():
        shutil.rmtree(bundle_dir)
    bundle_dir.mkdir(parents=True)

    with tempfile.TemporaryDirectory(prefix="prismdesk-py-") as py_stage:
        stage_path = Path(py_stage)
        env = dict(os.environ, UV_PYTHON_INSTALL_DIR=str(stage_path))
        _run([uv, "python", "install", f"cpython-{python_version}-windows-x86_64-none"], env=env)

        py_dirs = [p for p in stage_path.iterdir() if p.is_dir() and (p / "python.exe").is_file()]
        if not py_dirs:
            raise RuntimeError(f"Standalone Python executable not found under {stage_path}")
        src_py = py_dirs[0]

        runtime_dir = bundle_dir / "runtime"
        shutil.copytree(src_py, runtime_dir, symlinks=False)

    py_exe = runtime_dir / "python.exe"
    ext_managed = runtime_dir / "EXTERNALLY-MANAGED"
    if ext_managed.is_file():
        ext_managed.unlink()
    _run(
        [
            uv,
            "pip",
            "install",
            "--python",
            str(py_exe),
            "--break-system-packages",
            "--no-cache",
            str(REPO_ROOT),
        ]
    )

    _prune_runtime(runtime_dir)
    _write_launchers(bundle_dir, version)

    if not skip_smoke and sys.platform == "win32":
        _smoke_test_relocatable(bundle_dir, version)

    zip_path = out_dir / f"PrismDesk-v{version}-Windows-x64-portable.zip"
    _zip_directory(bundle_dir, zip_path)
    zip_mb = zip_path.stat().st_size / (1024 * 1024)
    print(f"[build_release] Built {zip_path.name} ({zip_mb:.1f} MB)", flush=True)

    return {
        "version": version,
        "bundle_dir": str(bundle_dir),
        "zip_path": str(zip_path),
        "zip_sha256": sha256_file(zip_path),
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Build standalone relocatable PrismDesk Windows x64 bundle.")
    p.add_argument("--out-dir", default=str(REPO_ROOT / "dist"), help="Output directory (default: dist/).")
    p.add_argument("--python-version", default="3.12", help="Standalone CPython minor version (default: 3.12).")
    p.add_argument("--skip-smoke", action="store_true", help="Skip relocatable smoke test.")
    ns = p.parse_args(argv)
    res = build_bundle(Path(ns.out_dir), python_version=ns.python_version, skip_smoke=ns.skip_smoke)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
