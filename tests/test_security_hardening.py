"""Tests for security hardening: private clipboard, sensitive launches, MsRdpEx signature
verification, and protected tokens. Nothing here touches the real clipboard, registry,
network, or launches programs.
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
import types
import zipfile
from unittest.mock import MagicMock, patch

import pytest

from prismdesk import cli, input_engine, remote_target, secret_store
from prismdesk.input_engine import Win32InputEngine, is_sensitive_launch_target, launch_application
from prismdesk.server import PrismDeskRuntime
from prismdesk.windows_wm import evaluate_clipboard_privacy


def _payload(res):
    return json.loads(res[-1].text)


@pytest.fixture
def rt():
    runtime = PrismDeskRuntime(
        enable_overlay=False, enable_hooks=False, enable_control_bar=False, dry_run=True, mode="supervised"
    )
    try:
        yield runtime
    finally:
        runtime.control_bar.enabled = False
        runtime.close()


# ---- 1. Private clipboard ----


def test_clipboard_privacy_rules():
    excl = {"1password.exe", "keepassxc.exe"}
    assert evaluate_clipboard_privacy("notepad.exe", excl, [], []) is None
    assert "ExcludeClipboardContentFromMonitorProcessing" in evaluate_clipboard_privacy(
        "notepad.exe", excl, ["ExcludeClipboardContentFromMonitorProcessing"], []
    )
    assert "CanIncludeInClipboardHistory=0" in evaluate_clipboard_privacy(
        "", None, [], ["CanIncludeInClipboardHistory"]
    )
    assert "1Password.exe" in evaluate_clipboard_privacy("1Password.exe", excl, [], [])
    assert evaluate_clipboard_privacy("1Password.exe", set(), [], []) is None


def test_clipboard_get_withholds_private_content(rt):
    private = {"text": "", "withheld": True, "reason": "copied from excluded app 1password.exe", "owner_process": "1password.exe"}
    with patch("prismdesk.server.clipboard_get_guarded", return_value=private) as guarded, patch(
        "prismdesk.server.clipboard_get"
    ) as raw:
        res = _payload(rt._clipboard_sync("get", ""))
    assert res["ok"] is False
    assert res["withheld"] is True
    assert res["reason"] == "clipboard_private"
    assert "text" not in res
    guarded.assert_called_once()
    assert "1password.exe" in guarded.call_args.args[0]
    raw.assert_not_called()


def test_clipboard_get_returns_normal_text(rt):
    ok = {"text": "hello", "withheld": False, "reason": None, "owner_process": "notepad.exe"}
    with patch("prismdesk.server.clipboard_get_guarded", return_value=ok):
        res = _payload(rt._clipboard_sync("get", ""))
    assert res["ok"] is True and res["text"] == "hello"


def test_allow_private_clipboard_override(rt):
    rt.allow_private_clipboard = True
    with patch("prismdesk.server.clipboard_get", return_value="s3cret") as raw, patch(
        "prismdesk.server.clipboard_get_guarded"
    ) as guarded:
        res = _payload(rt._clipboard_sync("get", ""))
    assert res["ok"] is True and res["text"] == "s3cret"
    raw.assert_called_once()
    guarded.assert_not_called()


def test_type_via_clipboard_never_rewrites_private_clipboard(monkeypatch):
    eng = Win32InputEngine(dry_run=False)
    monkeypatch.setattr(input_engine, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(eng, "_press_vk", lambda vk: None)
    monkeypatch.setattr(eng, "_release_vk", lambda vk: None)
    monkeypatch.setattr(eng, "_sleep_interruptible", lambda ms, safety: None)
    writes: list[str] = []
    monkeypatch.setattr(input_engine, "clipboard_set", lambda text: writes.append(text) or len(text))

    monkeypatch.setattr(
        input_engine, "clipboard_get_guarded", lambda apps: {"text": "", "withheld": True, "reason": "x"}
    )
    eng._type_via_clipboard("typed text", None, None)
    assert writes == ["typed text"]  # private content is not restored afterwards

    writes.clear()
    monkeypatch.setattr(
        input_engine, "clipboard_get_guarded", lambda apps: {"text": "old", "withheld": False, "reason": None}
    )
    eng._type_via_clipboard("typed text", None, None)
    assert writes == ["typed text", "old"]  # normal content is restored as before


def test_type_via_clipboard_passes_runtime_exclude_apps(rt, monkeypatch):
    seen_exclude = []
    rt.input_engine.dry_run = False
    monkeypatch.setattr(input_engine, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(rt.input_engine, "_press_vk", lambda vk: None)
    monkeypatch.setattr(rt.input_engine, "_release_vk", lambda vk: None)
    monkeypatch.setattr(rt.input_engine, "_sleep_interruptible", lambda ms, safety: None)
    monkeypatch.setattr(input_engine, "clipboard_set", lambda text: len(text))

    def fake_guarded(apps):
        seen_exclude.append(apps)
        return {"text": "", "withheld": True, "reason": "excluded"}

    monkeypatch.setattr(input_engine, "clipboard_get_guarded", fake_guarded)
    rt.input_engine._type_via_clipboard("hello", None, None)
    assert len(seen_exclude) == 1
    assert seen_exclude[0] is not None and "1password.exe" in seen_exclude[0]


def test_cli_allow_private_clipboard_flag():
    args = cli._build_parser().parse_args(["--allow-private-clipboard"])
    assert args.allow_private_clipboard is True
    assert cli._build_parser().parse_args([]).allow_private_clipboard is False


# ---- 2. Sensitive launches ----


@pytest.mark.parametrize(
    "target",
    [
        "rundll32.exe", "regsvr32", r"C:\Windows\System32\msiexec.exe", "certutil", "schtasks.exe",
        "wmic", "bitsadmin", "wsl.exe", "bash", "python.exe", "pythonw", "node", "conhost.exe",
        "setup.msi", "tweak.reg", r"C:\Users\me\Desktop\thing.lnk", "admin.msc", "run.ps1", "build.bat",
    ],
)
def test_more_targets_need_confirmation(target):
    assert is_sensitive_launch_target(target) is True


@pytest.mark.parametrize("target", ["notepad.exe", "calc", "mspaint.exe", r"C:\Program Files\App\app.exe", "report.pdf"])
def test_ordinary_targets_do_not_prompt(target):
    assert is_sensitive_launch_target(target) is False


def test_sensitive_arguments_are_checked():
    assert is_sensitive_launch_target("explorer.exe", [r"C:\temp\evil.bat"]) is True
    assert is_sensitive_launch_target("explorer.exe", ["cmd.exe"]) is True
    assert is_sensitive_launch_target("conhost.exe", ["cmd.exe", "/c", "dir"]) is True
    assert is_sensitive_launch_target("conhost.exe", ["cmd", "/c", "dir"]) is True
    assert is_sensitive_launch_target("notepad.exe", ["notes.txt"]) is False
    # Benign short args like "at" or folder paths ending in "net" must not false-positive
    assert is_sensitive_launch_target("notepad.exe", ["at"]) is False
    assert is_sensitive_launch_target("explorer.exe", [r"C:\projects\net"]) is False
    # Trailing-dot Windows bypasses must still be caught
    assert is_sensitive_launch_target("cmd.exe.") is True
    assert is_sensitive_launch_target("run.ps1. ") is True


def test_js_files_are_blocked_like_other_script_host_types():
    with pytest.raises(ValueError):
        launch_application("payload.js")
    with pytest.raises(ValueError):
        launch_application("payload.js.")


def test_sensitive_launch_refused_without_approval_ui(rt):
    assert rt.control_bar.enabled is False
    with patch("prismdesk.server.launch_application") as launch:
        res = _payload(rt._launch_app_sync("rundll32.exe", ["shell32.dll,Control_RunDLL"]))
    assert res["ok"] is False
    assert res["reason"] == "approval_ui_unavailable"
    launch.assert_not_called()


def test_sensitive_launch_prompts_with_bar(rt):
    rt.control_bar.enabled = True
    with patch("prismdesk.server.launch_application") as launch, patch.object(
        rt.control_bar, "request_confirmation", return_value={"approved": False, "reason": "user_cancelled"}
    ) as conf:
        res = _payload(rt._launch_app_sync("explorer.exe", [r"C:\temp\evil.bat"]))
    assert res["ok"] is False and res["reason"] == "user_cancelled"
    conf.assert_called_once()
    launch.assert_not_called()


# ---- 3. MsRdpEx signature verification ----

GOOD_SUBJECT = (
    "E=security@devolutions.net, CN=DEVOLUTIONS INC., O=DEVOLUTIONS INC., L=Lavaltrie, S=Quebec, C=CA, "
    "SERIALNUMBER=1162544689"
)


def test_signature_rules():
    assert remote_target.evaluate_msrdpex_signature("Valid", GOOD_SUBJECT) is None
    assert remote_target.evaluate_msrdpex_signature("Valid", GOOD_SUBJECT.replace("DEVOLUTIONS INC.", "Devolutions Inc")) is None
    assert "HashMismatch" in remote_target.evaluate_msrdpex_signature("HashMismatch", GOOD_SUBJECT)
    assert "NotSigned" in remote_target.evaluate_msrdpex_signature("NotSigned", "")
    assert "Evil" in remote_target.evaluate_msrdpex_signature("Valid", "CN=DEVOLUTIONS INC., O=Evil Corp")
    assert remote_target.evaluate_msrdpex_signature("Valid", 'CN=x, O="DEVOLUTIONS INC., fake"') is not None
    assert remote_target.evaluate_msrdpex_signature("Valid", "CN=x, OU=DEVOLUTIONS INC., O=Other") is not None


def _fake_release_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("MsRdpEx-9.9.9.9-x64/mstscex.exe", b"MZ fake exe")
        zf.writestr("MsRdpEx-9.9.9.9-x64/MsRdpEx.dll", b"MZ fake dll")
        zf.writestr("MsRdpEx-9.9.9.9-x64/vmconnectex.exe", b"MZ not extracted")
    return buf.getvalue()


@pytest.fixture
def fake_release(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(remote_target, "find_mstscex_path", lambda: None)
    raw = _fake_release_zip()
    sha = hashlib.sha256(raw).hexdigest().upper()

    def fake_get(url, **kwargs):
        resp = MagicMock()
        resp.raise_for_status = lambda: None
        if url.endswith("/checksums"):
            resp.text = f"{sha}  MsRdpEx-9.9.9.9-x64.zip\n"
        else:
            resp.content = raw
        return resp

    monkeypatch.setattr(remote_target.httpx, "get", fake_get)
    return tmp_path / "PrismDesk" / "msrdpex"


def test_download_installs_only_after_valid_signature(fake_release, monkeypatch):
    monkeypatch.setattr(
        remote_target, "verify_authenticode",
        lambda paths: [{"path": p, "status": "Valid", "subject": GOOD_SUBJECT} for p in paths],
    )
    res = remote_target.download_msrdpex(version="v9.9.9.9", arch="x64")
    assert res["signature_verified"] is True
    assert res["signer"] == "DEVOLUTIONS INC."
    assert (fake_release / "mstscex.exe").exists() and (fake_release / "MsRdpEx.dll").exists()
    assert not (fake_release / "vmconnectex.exe").exists()
    assert not any(p.name.startswith(".staging") for p in fake_release.iterdir())


def test_download_refuses_wrong_signer_and_installs_nothing(fake_release, monkeypatch):
    monkeypatch.setattr(
        remote_target, "verify_authenticode",
        lambda paths: [{"path": p, "status": "Valid", "subject": "CN=Mallory, O=Mallory Ltd"} for p in paths],
    )
    with pytest.raises(RuntimeError, match="Mallory"):
        remote_target.download_msrdpex(version="v9.9.9.9", arch="x64")
    assert not (fake_release / "mstscex.exe").exists()
    assert not (fake_release / "MsRdpEx.dll").exists()
    assert not any(p.name.startswith(".staging") for p in fake_release.iterdir())


def test_unpinned_download_requires_signature_check(fake_release, monkeypatch):
    def unavailable(paths):
        raise RuntimeError("PowerShell unavailable")

    monkeypatch.setattr(remote_target, "verify_authenticode", unavailable)
    with pytest.raises(RuntimeError, match="require signature verification"):
        remote_target.download_msrdpex(version="v9.9.9.9", arch="x64")
    assert not (fake_release / "mstscex.exe").exists()


def test_pinned_download_falls_back_to_hash_when_check_unavailable(fake_release, monkeypatch):
    raw = _fake_release_zip()
    monkeypatch.setattr(remote_target, "MSRDPEX_PINNED_VERSION", "v9.9.9.9")
    monkeypatch.setattr(remote_target, "MSRDPEX_PINNED_SHA256", {"x64": hashlib.sha256(raw).hexdigest().upper()})

    def unavailable(paths):
        raise RuntimeError("PowerShell unavailable")

    monkeypatch.setattr(remote_target, "verify_authenticode", unavailable)
    res = remote_target.download_msrdpex(version="v9.9.9.9", arch="x64")
    assert res["pinned"] is True
    assert res["signature_verified"] is False
    assert "pinned SHA-256" in res["signature_note"]
    assert (fake_release / "mstscex.exe").exists()


# ---- 4. Protected tokens ----


@pytest.fixture
def fake_dpapi(monkeypatch):
    monkeypatch.setattr(secret_store, "dpapi_available", lambda: True)
    monkeypatch.setattr(secret_store, "protect_text", lambda v: "ENC:" + v[::-1])
    monkeypatch.setattr(secret_store, "unprotect_text", lambda v: v[4:][::-1])


def test_child_token_is_encrypted_at_rest(tmp_path, fake_dpapi):
    cfg = tmp_path / "child_session.json"
    secret_store.write_child_session_config(str(cfg), 8766, "tok-123")
    data = json.loads(cfg.read_text())
    assert "auth_token" not in data
    assert data["auth_token_dpapi"].startswith("ENC:")
    info = secret_store.read_child_session_config(str(cfg))
    assert info == {"port": 8766, "auth_token": "tok-123", "needs_upgrade": False}


def test_legacy_plaintext_token_is_upgraded(tmp_path, monkeypatch, fake_dpapi):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    cfg = tmp_path / "PrismDesk" / "child_session.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"port": 8766, "auth_token": "legacy-tok"}))
    assert remote_target._read_child_token() == "legacy-tok"
    data = json.loads(cfg.read_text())
    assert "auth_token" not in data and "auth_token_dpapi" in data
    assert remote_target._read_child_token() == "legacy-tok"


def test_child_worker_reads_encrypted_config(tmp_path, monkeypatch, fake_dpapi):
    from prismdesk import child_session_worker

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    port, token = child_session_worker._read_child_config()
    data = json.loads((tmp_path / "PrismDesk" / "child_session.json").read_text())
    assert "auth_token_dpapi" in data and "auth_token" not in data
    assert child_session_worker._read_child_config() == (port, token)


def test_plaintext_kept_where_dpapi_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(secret_store, "dpapi_available", lambda: False)
    cfg = tmp_path / "child_session.json"
    secret_store.write_child_session_config(str(cfg), 9000, "tok")
    assert json.loads(cfg.read_text()) == {"port": 9000, "auth_token": "tok"}


@pytest.mark.skipif(sys.platform != "win32", reason="real DPAPI is Windows-only")
def test_real_dpapi_round_trip():
    enc = secret_store.protect_text("hunter2")
    assert "hunter2" not in enc
    assert secret_store.unprotect_text(enc) == "hunter2"


def test_generated_token_not_written_to_captured_logs(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True, raising=False)
    cli._announce_generated_token("abcdefghijklmnop", "127.0.0.1", 8765)
    err = capsys.readouterr().err
    assert "abcdefghijklmnop" not in err
    assert "abcd" not in err
    saved = tmp_path / "PrismDesk" / "http_token_8765.txt"
    assert str(saved) in err
    assert saved.read_text().strip() == "abcdefghijklmnop"


def test_auth_token_file_option(tmp_path):
    missing = tmp_path / "nope.txt"
    assert cli.main(["--http", "--auth-token-file", str(missing)]) == 2
    empty = tmp_path / "empty.txt"
    empty.write_text("  \n")
    assert cli.main(["--http", "--auth-token-file", str(empty)]) == 2
