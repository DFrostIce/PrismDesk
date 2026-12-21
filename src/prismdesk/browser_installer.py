"""Optional PrismDesk-managed lightweight Chromium (``chrome-headless-shell``) provisioner.

Only used as an optional fallback when a user has no compatible system Chromium browser
(Chrome, Edge, Brave, Chromium) installed, or when explicitly installed via
``prismdesk install-browser``.

Defaults to Google's official ``chrome-headless-shell`` (~124 MB vs ~208 MB for full Chrome,
much lower RAM and faster startup, full CDP + screenshots + live PiP screencast) across
Windows (win64/win32), macOS (mac-arm64/mac-x64), and Linux (linux64/linux-arm64). Pass
``variant="chrome"`` (``prismdesk install-browser --full``) if a visible browser window is needed.

Security model:
- Downloads exclusively over HTTPS from Google's official Chrome for Testing hosts
  (``googlechromelabs.github.io`` metadata + ``storage.googleapis.com`` archives).
- Rejects zip-slip path traversal and archive symlinks during extraction.
- Extracts into a temporary staging folder and verifies the Windows Authenticode signature
  (``O=Google LLC``) before atomically publishing the binary into ``%LOCALAPPDATA%\\PrismDesk\\browser``.
"""

from __future__ import annotations

import json
import logging
import ntpath
import os
import platform
import re
import secrets
import shutil
import stat
import sys
import threading
import urllib.parse
import zipfile
from typing import Any, Literal

import httpx

from .remote_target import verify_authenticode

log = logging.getLogger("prismdesk.browser_installer")

CHROME_FOR_TESTING_METADATA_URL = (
    "https://googlechromelabs.github.io/chrome-for-testing/"
    "last-known-good-versions-with-downloads.json"
)
ALLOWED_DOWNLOAD_HOSTS = frozenset({"googlechromelabs.github.io", "storage.googleapis.com"})
GOOGLE_SIGNER_ORG = "GOOGLE LLC"

BrowserVariant = Literal["chrome-headless-shell", "chrome"]
DEFAULT_BROWSER_VARIANT: BrowserVariant = "chrome-headless-shell"

_INSTALL_LOCK = threading.Lock()


def managed_browser_dir() -> str:
    """Return root directory for PrismDesk's optional managed browser cache."""
    override = os.environ.get("PRISMDESK_BROWSER_DIR", "").strip()
    if override:
        return os.path.abspath(override)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "PrismDesk", "browser")
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return os.path.join(xdg, "prismdesk", "browser")
    return os.path.join(os.path.expanduser("~"), ".cache", "prismdesk", "browser")


def _manifest_path(root: str | None = None) -> str:
    return os.path.join(root or managed_browser_dir(), "manifest.json")


def detect_cft_platform(*, variant: BrowserVariant = DEFAULT_BROWSER_VARIANT) -> str:
    """Detect the Chrome for Testing platform token for the current OS/architecture."""
    mach = platform.machine().lower()
    if sys.platform == "win32":
        # Windows ARM64 runs win64 binaries via built-in x64 emulation.
        if mach in ("x86", "i386", "i686") and sys.maxsize <= 2**32:
            return "win32"
        return "win64"
    if sys.platform == "darwin":
        return "mac-arm64" if mach in ("arm64", "aarch64") else "mac-x64"
    if mach in ("arm64", "aarch64") and variant == "chrome-headless-shell":
        return "linux-arm64"
    return "linux64"


def _expected_rel_executable(plat: str, variant: BrowserVariant = DEFAULT_BROWSER_VARIANT) -> str:
    if variant == "chrome-headless-shell":
        exe = "chrome-headless-shell.exe" if plat in ("win64", "win32") else "chrome-headless-shell"
        return os.path.join(f"chrome-headless-shell-{plat}", exe)
    if plat in ("win64", "win32"):
        return os.path.join(f"chrome-{plat}", "chrome.exe")
    if plat in ("mac-arm64", "mac-x64"):
        return os.path.join(
            f"chrome-{plat}",
            "Google Chrome for Testing.app",
            "Contents",
            "MacOS",
            "Google Chrome for Testing",
        )
    return os.path.join(f"chrome-{plat}", "chrome")


def is_headless_shell_executable(path: str | None) -> bool:
    """Return True if ``path`` points to a ``chrome-headless-shell`` binary."""
    if not path:
        return False
    base = ntpath.basename(str(path)).lower()
    return base in ("chrome-headless-shell", "chrome-headless-shell.exe")


def _validate_download_url(url: str) -> str:
    cleaned = str(url or "").strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() not in ALLOWED_DOWNLOAD_HOSTS:
        raise ValueError(
            f"Blocked untrusted browser download URL {cleaned!r}; "
            f"only HTTPS URLs on {sorted(ALLOWED_DOWNLOAD_HOSTS)} are allowed."
        )
    return cleaned


def _extract_dn_org(subject: str) -> str:
    """Extract the Organization (O=) RDN from an X.509 Distinguished Name string."""
    m = re.search(r'(?:^|,\s*)O=(?:"([^"]+)"|([^,]+))', str(subject or ""))
    if not m:
        return ""
    return (m.group(1) if m.group(1) is not None else m.group(2)).strip()


def evaluate_browser_signature(status: str, subject: str) -> str | None:
    """Return an error reason if the Chrome for Testing Windows Authenticode check fails, else None."""
    if str(status or "").strip() != "Valid":
        return f"Authenticode status is {status!r} (expected 'Valid')."
    org = _extract_dn_org(subject)
    if org.upper().rstrip(".") != GOOGLE_SIGNER_ORG:
        return f"Unexpected Authenticode signer organization {org!r} (expected 'Google LLC')."
    return None


def _safe_extract_zip(zf: zipfile.ZipFile, dest_dir: str) -> None:
    """Extract zip safely into ``dest_dir``, blocking zip-slip traversal and symlinks."""
    dest_abs = os.path.abspath(dest_dir)
    for info in zf.infolist():
        name = info.filename
        if not name or name.startswith(("/", "\\")) or ":" in name.split("/")[0]:
            raise RuntimeError(f"Blocked unsafe archive path: {name!r}")
        mode = (info.external_attr >> 16) & 0o170000
        if mode == stat.S_IFLNK:
            raise RuntimeError(f"Blocked symlink entry in browser archive: {name!r}")
        target = os.path.abspath(os.path.join(dest_abs, name))
        if os.path.commonpath([dest_abs, target]) != dest_abs:
            raise RuntimeError(f"Blocked zip-slip traversal entry: {name!r}")
        if info.is_dir():
            os.makedirs(target, exist_ok=True)
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with zf.open(info, "r") as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)
        if sys.platform != "win32":
            unix_perm = (info.external_attr >> 16) & 0o777
            if unix_perm:
                try:
                    os.chmod(target, unix_perm)
                except OSError:
                    pass


def read_managed_browser_manifest(root: str | None = None) -> dict[str, Any] | None:
    """Read PrismDesk's managed browser manifest if present and valid."""
    path = _manifest_path(root)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return None


def find_managed_browser_executable(root: str | None = None) -> str | None:
    """Return path to PrismDesk's optional managed browser executable, or None (no network)."""
    base = root or managed_browser_dir()
    manifest = read_managed_browser_manifest(base)
    if manifest:
        exe = str(manifest.get("executable") or "").strip()
        if exe and os.path.isfile(exe):
            return exe

    # Fallback scan in case manifest.json was removed but the binary is still present
    for folder_name, variant in (
        ("chrome-headless-shell", "chrome-headless-shell"),
        ("chrome-for-testing", "chrome"),
    ):
        cft_root = os.path.join(base, folder_name)
        if not os.path.isdir(cft_root):
            continue
        plat = detect_cft_platform(variant=variant)  # type: ignore[arg-type]
        rel = _expected_rel_executable(plat, variant=variant)  # type: ignore[arg-type]
        try:
            versions = sorted(os.listdir(cft_root), reverse=True)
        except OSError:
            continue
        for ver in versions:
            cand = os.path.join(cft_root, ver, rel)
            if os.path.isfile(cand):
                return cand
    return None


def auto_install_enabled() -> bool:
    """Return True unless the user disabled automatic fallback browser downloads."""
    raw = os.environ.get("PRISMDESK_AUTO_INSTALL_BROWSER", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def install_managed_browser(
    *,
    variant: BrowserVariant = DEFAULT_BROWSER_VARIANT,
    channel: str = "Stable",
    plat: str | None = None,
    force: bool = False,
    root: str | None = None,
    timeout_s: float = 180.0,
) -> dict[str, Any]:
    """Download, verify, and install PrismDesk's optional managed browser (lightweight headless-shell by default)."""
    if variant not in ("chrome-headless-shell", "chrome"):
        raise ValueError(f"Unsupported browser variant {variant!r}; expected 'chrome-headless-shell' or 'chrome'.")

    with _INSTALL_LOCK:
        base = os.path.abspath(root or managed_browser_dir())
        if not force:
            existing = find_managed_browser_executable(base)
            if existing:
                manifest = read_managed_browser_manifest(base) or {}
                existing_variant = manifest.get("variant") or (
                    "chrome-headless-shell" if is_headless_shell_executable(existing) else "chrome"
                )
                if existing_variant == variant:
                    return {
                        "ok": True,
                        "already_installed": True,
                        "variant": existing_variant,
                        "executable": existing,
                        "version": manifest.get("version"),
                        "channel": manifest.get("channel") or channel,
                        "platform": manifest.get("platform") or (plat or detect_cft_platform(variant=variant)),
                        "install_dir": base,
                    }

        target_plat = plat or detect_cft_platform(variant=variant)
        meta_url = _validate_download_url(CHROME_FOR_TESTING_METADATA_URL)

        log.info("Fetching %s metadata (%s / %s)...", variant, channel, target_plat)
        meta_resp = httpx.get(meta_url, timeout=30.0, follow_redirects=True)
        meta_resp.raise_for_status()
        meta_data = meta_resp.json()

        channels = meta_data.get("channels") or {}
        chan_info = channels.get(channel)
        if not isinstance(chan_info, dict):
            raise RuntimeError(
                f"Chrome for Testing channel {channel!r} not found (available: {sorted(channels.keys())})."
            )
        version = str(chan_info.get("version") or "").strip()
        if not version or not re.fullmatch(r"[0-9A-Za-z._-]+", version):
            raise RuntimeError(f"Invalid Chrome for Testing version string: {version!r}")

        downloads = (chan_info.get("downloads") or {}).get(variant) or []
        dl_url = None
        for entry in downloads:
            if isinstance(entry, dict) and entry.get("platform") == target_plat:
                dl_url = str(entry.get("url") or "").strip()
                break
        if not dl_url:
            raise RuntimeError(f"No {variant} download available for platform {target_plat!r}.")
        dl_url = _validate_download_url(dl_url)

        os.makedirs(base, exist_ok=True)
        staging_dir = os.path.join(base, f".staging-{os.getpid()}-{secrets.token_hex(4)}")
        zip_path = os.path.join(staging_dir, "browser.zip")
        extract_dir = os.path.join(staging_dir, "extracted")
        os.makedirs(extract_dir, exist_ok=True)

        signature_verified = False
        signer_org: str | None = None
        try:
            log.info("Downloading %s %s (%s)...", variant, version, target_plat)
            with httpx.stream("GET", dl_url, timeout=timeout_s, follow_redirects=True) as resp:
                resp.raise_for_status()
                final_url = str(getattr(resp, "url", "") or dl_url)
                _validate_download_url(final_url)
                with open(zip_path, "wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                        if chunk:
                            fh.write(chunk)

            with zipfile.ZipFile(zip_path, "r") as zf:
                _safe_extract_zip(zf, extract_dir)

            rel_exe = _expected_rel_executable(target_plat, variant=variant)
            staged_exe = os.path.join(extract_dir, rel_exe)
            if not os.path.isfile(staged_exe):
                raise RuntimeError(
                    f"Downloaded {variant} archive did not contain expected binary {rel_exe!r}."
                )

            if sys.platform == "win32" and target_plat in ("win64", "win32"):
                sig_results = verify_authenticode([staged_exe])
                if not sig_results:
                    raise RuntimeError(f"Authenticode verification returned no result for {os.path.basename(staged_exe)}.")
                entry = sig_results[0]
                err = evaluate_browser_signature(entry.get("status", ""), entry.get("subject", ""))
                if err:
                    raise RuntimeError(f"Refusing to install {variant}: {err}")
                signature_verified = True
                signer_org = _extract_dn_org(entry.get("subject", "")) or "Google LLC"

            subdir = "chrome-headless-shell" if variant == "chrome-headless-shell" else "chrome-for-testing"
            cft_root = os.path.join(base, subdir)
            os.makedirs(cft_root, exist_ok=True)
            final_ver_dir = os.path.join(cft_root, version)
            if os.path.exists(final_ver_dir):
                shutil.rmtree(final_ver_dir)
            shutil.move(extract_dir, final_ver_dir)

            final_exe = os.path.join(final_ver_dir, rel_exe)
            if not os.path.isfile(final_exe):
                raise RuntimeError("Browser executable missing after staging move.")

            manifest = {
                "variant": variant,
                "version": version,
                "channel": channel,
                "platform": target_plat,
                "executable": final_exe,
                "download_url": dl_url,
                "signature_verified": signature_verified,
                "signer": signer_org,
            }
            mpath = _manifest_path(base)
            mtmp = f"{mpath}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
            with open(mtmp, "w", encoding="utf-8") as fh:
                json.dump(manifest, fh, indent=2)
            os.replace(mtmp, mpath)

            return {
                "ok": True,
                "already_installed": False,
                "variant": variant,
                "executable": final_exe,
                "version": version,
                "channel": channel,
                "platform": target_plat,
                "signature_verified": signature_verified,
                "signer": signer_org,
                "install_dir": base,
            }
        finally:
            try:
                if os.path.exists(staging_dir):
                    shutil.rmtree(staging_dir, ignore_errors=True)
            except Exception:
                pass


def uninstall_managed_browser(root: str | None = None) -> dict[str, Any]:
    """Remove PrismDesk's optional managed browser cache (safe if already absent)."""
    with _INSTALL_LOCK:
        base = os.path.abspath(root or managed_browser_dir())
        removed = False
        if os.path.isdir(base):
            shutil.rmtree(base)
            removed = True
        return {
            "ok": True,
            "removed": removed,
            "install_dir": base,
        }
