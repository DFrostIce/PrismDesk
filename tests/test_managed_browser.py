"""Offline unit tests for PrismDesk's optional lightweight chrome-headless-shell fallback."""

from __future__ import annotations

import io
import json
import sys
import zipfile
from unittest.mock import MagicMock

import pytest

from prismdesk import browser_cdp, browser_installer
from prismdesk.cli import main as cli_main

GOOD_GOOGLE_SUBJECT = "CN=Google LLC, O=Google LLC, L=Mountain View, S=California, C=US"


def _fake_cft_zip(
    plat: str = "win64",
    variant: browser_installer.BrowserVariant = "chrome-headless-shell",
    extra_entries: dict[str, bytes] | None = None,
) -> bytes:
    rel = browser_installer._expected_rel_executable(plat, variant=variant).replace("\\", "/")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(rel, b"MZ fake chrome-headless-shell")
        for name, content in (extra_entries or {}).items():
            zf.writestr(name, content)
    return buf.getvalue()


def _mock_cft_network(
    monkeypatch,
    raw_zip: bytes,
    plat: str = "win64",
    variant: browser_installer.BrowserVariant = "chrome-headless-shell",
    version: str = "159.0.8154.112",
):
    dl_url = f"https://storage.googleapis.com/chrome-for-testing-public/{version}/{plat}/{variant}-{plat}.zip"
    meta_payload = {
        "channels": {
            "Stable": {
                "version": version,
                "downloads": {
                    variant: [{"platform": plat, "url": dl_url}],
                },
            }
        }
    }

    def fake_get(url, **kwargs):
        resp = MagicMock()
        resp.raise_for_status = lambda: None
        resp.json = lambda: meta_payload
        return resp

    class FakeStream:
        def __init__(self, url):
            self.url = url

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        def iter_bytes(self, chunk_size=65536):
            yield raw_zip

    monkeypatch.setattr(browser_installer.httpx, "get", fake_get)
    monkeypatch.setattr(browser_installer.httpx, "stream", lambda method, url, **kw: FakeStream(url))


def test_browser_signature_rules():
    assert browser_installer.evaluate_browser_signature("Valid", GOOD_GOOGLE_SUBJECT) is None
    assert "NotSigned" in browser_installer.evaluate_browser_signature("NotSigned", "")
    assert "Evil" in browser_installer.evaluate_browser_signature("Valid", "CN=Google LLC, O=Evil Corp")


def test_download_url_allowlist():
    assert browser_installer._validate_download_url(
        "https://storage.googleapis.com/chrome-for-testing-public/1.0/win64/chrome-headless-shell-win64.zip"
    ).startswith("https://")
    with pytest.raises(ValueError):
        browser_installer._validate_download_url("http://storage.googleapis.com/x.zip")
    with pytest.raises(ValueError):
        browser_installer._validate_download_url("https://evil.example.com/chrome.zip")


def test_headless_shell_detection_across_platforms():
    assert browser_installer.is_headless_shell_executable(r"C:\x\chrome-headless-shell.exe") is True
    assert browser_installer.is_headless_shell_executable("/opt/chrome-headless-shell") is True
    assert browser_installer.is_headless_shell_executable(r"C:\x\chrome.exe") is False


def test_install_defaults_to_headless_shell_and_persists_manifest(tmp_path, monkeypatch):
    plat = browser_installer.detect_cft_platform(variant="chrome-headless-shell")
    _mock_cft_network(monkeypatch, _fake_cft_zip(plat, "chrome-headless-shell"), plat=plat)
    monkeypatch.setattr(
        browser_installer,
        "verify_authenticode",
        lambda paths: [{"path": p, "status": "Valid", "subject": GOOD_GOOGLE_SUBJECT} for p in paths],
    )

    res = browser_installer.install_managed_browser(root=str(tmp_path), plat=plat)
    assert res["ok"] is True
    assert res["already_installed"] is False
    assert res["variant"] == "chrome-headless-shell"
    assert res["version"] == "159.0.8154.112"
    assert browser_installer.is_headless_shell_executable(res["executable"]) is True
    if sys.platform == "win32" and plat in ("win64", "win32"):
        assert res["signature_verified"] is True
        assert res["signer"] == "Google LLC"

    found = browser_installer.find_managed_browser_executable(str(tmp_path))
    assert found == res["executable"]

    # Second call without force returns already_installed without hitting network
    monkeypatch.setattr(
        browser_installer.httpx,
        "get",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("should not fetch")),
    )
    res2 = browser_installer.install_managed_browser(root=str(tmp_path), plat=plat)
    assert res2["already_installed"] is True
    assert res2["executable"] == found

    un = browser_installer.uninstall_managed_browser(str(tmp_path))
    assert un["ok"] is True and un["removed"] is True
    assert browser_installer.find_managed_browser_executable(str(tmp_path)) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Authenticode check is Windows-only")
def test_install_rejects_bad_signature_and_leaves_nothing(tmp_path, monkeypatch):
    _mock_cft_network(monkeypatch, _fake_cft_zip("win64"), plat="win64")
    monkeypatch.setattr(
        browser_installer,
        "verify_authenticode",
        lambda paths: [{"path": p, "status": "Valid", "subject": "CN=Mallory, O=Mallory Inc"} for p in paths],
    )
    with pytest.raises(RuntimeError, match="Mallory"):
        browser_installer.install_managed_browser(root=str(tmp_path), plat="win64")
    assert browser_installer.find_managed_browser_executable(str(tmp_path)) is None
    assert not any(p.name.startswith(".staging") for p in tmp_path.iterdir())


def test_install_blocks_zip_slip(tmp_path, monkeypatch):
    plat = browser_installer.detect_cft_platform()
    evil_zip = _fake_cft_zip(plat, extra_entries={"../../escaped.txt": b"pwned"})
    _mock_cft_network(monkeypatch, evil_zip, plat=plat)
    with pytest.raises(RuntimeError, match="zip-slip"):
        browser_installer.install_managed_browser(root=str(tmp_path), plat=plat)
    assert not (tmp_path.parent / "escaped.txt").exists()
    assert browser_installer.find_managed_browser_executable(str(tmp_path)) is None


def test_find_browser_uses_system_first_and_managed_only_as_fallback(tmp_path, monkeypatch):
    fake_system = tmp_path / "sys_chrome.exe"
    fake_system.write_bytes(b"MZ")
    fake_managed = tmp_path / "chrome-headless-shell.exe"
    fake_managed.write_bytes(b"MZ")

    monkeypatch.delenv("PRISMDESK_BROWSER_PATH", raising=False)
    monkeypatch.setattr(browser_cdp, "find_managed_browser_executable", lambda: str(fake_managed))
    monkeypatch.setattr(browser_cdp, "BROWSER_CANDIDATES", [str(fake_system)])
    monkeypatch.setattr(browser_cdp.shutil, "which", lambda _name: None)

    if sys.platform == "win32":
        # System browser wins when present
        assert browser_cdp.find_browser_executable() == str(fake_system)

    # When no system browser exists, optional managed fallback is used
    monkeypatch.setattr(browser_cdp, "BROWSER_CANDIDATES", [])
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty_local"))
    assert browser_cdp.find_browser_executable() == str(fake_managed)


def test_ensure_browser_auto_installs_only_when_missing(tmp_path, monkeypatch):
    installed_exe = tmp_path / "chrome-headless-shell.exe"
    installed_exe.write_bytes(b"MZ")
    calls = []

    def fake_install():
        calls.append(True)
        return {"ok": True, "executable": str(installed_exe)}

    monkeypatch.setattr(browser_cdp, "find_browser_executable", lambda: None)
    monkeypatch.setattr(browser_cdp, "install_managed_browser", fake_install)
    monkeypatch.setenv("PRISMDESK_AUTO_INSTALL_BROWSER", "1")
    assert browser_cdp.ensure_browser_executable() == str(installed_exe)
    assert len(calls) == 1

    monkeypatch.setenv("PRISMDESK_AUTO_INSTALL_BROWSER", "0")
    with pytest.raises(RuntimeError, match="prismdesk install-browser"):
        browser_cdp.ensure_browser_executable()


def test_cli_install_and_uninstall_browser(monkeypatch, capsys):
    seen = {}

    def fake_install(variant, channel, force):
        seen.update({"variant": variant, "channel": channel, "force": force})
        return {"ok": True, **seen, "executable": "C:/chrome-headless-shell.exe"}

    monkeypatch.setattr("prismdesk.cli.install_managed_browser", fake_install)
    rc = cli_main(["install-browser"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["variant"] == "chrome-headless-shell" and out["channel"] == "Stable"

    rc_full = cli_main(["install-browser", "--full", "--channel", "Beta", "--force"])
    out_full = json.loads(capsys.readouterr().out)
    assert rc_full == 0 and out_full["variant"] == "chrome" and out_full["channel"] == "Beta" and out_full["force"] is True

    monkeypatch.setattr(
        "prismdesk.cli.uninstall_managed_browser",
        lambda: {"ok": True, "removed": True},
    )
    rc2 = cli_main(["uninstall-browser"])
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0 and out2["removed"] is True
