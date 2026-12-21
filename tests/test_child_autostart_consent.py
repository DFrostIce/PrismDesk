"""Tests for Child Session autostart consent and uninstall.

Every test patches the Startup-folder path and the HKCU Run helpers, so the real
Windows registry and Startup folder are never touched.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from prismdesk import remote_target
from prismdesk.cli import main as cli_main
from prismdesk.server import PrismDeskRuntime


def _payload(res):
    return json.loads(res[-1].text)


@pytest.fixture
def rt():
    runtime = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
        mode="supervised",
    )
    try:
        yield runtime
    finally:
        runtime.control_bar.enabled = False
        runtime.close()


# ---- Approval gate ----


def test_install_autostart_prompts_and_respects_cancel(rt):
    rt.control_bar.enabled = True
    with patch("prismdesk.server.child_autostart_installed", return_value=False), patch(
        "prismdesk.server.install_child_autostart"
    ) as mock_install, patch.object(
        rt.control_bar,
        "request_confirmation",
        return_value={"approved": False, "reason": "user_cancelled"},
    ) as mock_conf:
        res = _payload(rt._remote_target_sync("install_child_autostart", None, None, None, 8766, 4096))
    assert res["ok"] is False
    assert res["approved"] is False
    assert res["reason"] == "user_cancelled"
    mock_conf.assert_called_once()
    assert "Startup" in mock_conf.call_args.kwargs["title"]
    mock_install.assert_not_called()


def test_install_autostart_runs_after_approval(rt):
    rt.control_bar.enabled = True
    with patch("prismdesk.server.child_autostart_installed", return_value=False), patch(
        "prismdesk.server.install_child_autostart", return_value={"ok": True, "port": 8766}
    ) as mock_install, patch.object(
        rt.control_bar,
        "request_confirmation",
        return_value={"approved": True, "reason": "user_allowed"},
    ):
        res = _payload(rt._remote_target_sync("install_child_autostart", None, None, None, 8766, 4096))
    assert res["ok"] is True
    mock_install.assert_called_once_with(port=8766)


def test_install_autostart_refused_without_approval_ui(rt):
    # Supervised + --no-bar: no way to ask the user, so the AI must not persist anything.
    assert rt.control_bar.enabled is False
    with patch("prismdesk.server.child_autostart_installed", return_value=False), patch(
        "prismdesk.server.install_child_autostart"
    ) as mock_install:
        res = _payload(rt._remote_target_sync("install_child_autostart", None, None, None, 8766, 4096))
    assert res["ok"] is False
    assert res["reason"] == "approval_ui_unavailable"
    assert "prismdesk install-child-autostart" in res["message"]
    mock_install.assert_not_called()


def test_install_autostart_auto_approved_in_hands_free(rt):
    rt.safety.set_mode("hands_free")
    with patch("prismdesk.server.child_autostart_installed", return_value=False), patch(
        "prismdesk.server.install_child_autostart", return_value={"ok": True}
    ) as mock_install, patch.object(rt.control_bar, "request_confirmation") as mock_conf:
        res = _payload(rt._remote_target_sync("install_child_autostart", None, None, None, 8766, 4096))
    assert res["ok"] is True
    mock_conf.assert_not_called()
    mock_install.assert_called_once()


def test_no_prompt_when_autostart_already_installed(rt):
    rt.control_bar.enabled = True
    with patch("prismdesk.server.child_autostart_installed", return_value=True), patch(
        "prismdesk.server.install_child_autostart", return_value={"ok": True}
    ), patch.object(rt.control_bar, "request_confirmation") as mock_conf:
        res = _payload(rt._remote_target_sync("install_child_autostart", None, None, None, 8766, 4096))
    assert res["ok"] is True
    mock_conf.assert_not_called()


def test_launch_child_session_gated_by_approval(rt):
    rt.control_bar.enabled = True
    with patch("prismdesk.server.child_autostart_installed", return_value=False), patch(
        "prismdesk.server.get_child_session_status", return_value={"child_sessions_enabled": True}
    ), patch.object(rt.remote, "launch_child_session") as mock_launch, patch.object(
        rt.control_bar,
        "request_confirmation",
        return_value={"approved": False, "reason": "timeout"},
    ):
        res = _payload(rt._remote_target_sync("launch_child_session", None, None, None, 8766, 4096))
    assert res["ok"] is False
    assert res["approved"] is False
    mock_launch.assert_not_called()


def test_launch_child_session_skips_prompt_when_child_sessions_disabled(rt):
    rt.control_bar.enabled = True
    with patch("prismdesk.server.get_child_session_status", return_value={"child_sessions_enabled": False}), patch.object(
        rt.remote, "launch_child_session", return_value={"ok": False, "error": "disabled"}
    ) as mock_launch, patch.object(rt.control_bar, "request_confirmation") as mock_conf:
        res = _payload(rt._remote_target_sync("launch_child_session", None, None, None, 8766, 4096))
    assert res["ok"] is False
    mock_conf.assert_not_called()
    mock_launch.assert_called_once()


def test_launch_child_session_skips_prompt_when_msrdpex_missing(rt):
    rt.control_bar.enabled = True
    st = {
        "child_sessions_enabled": True,
        "msrdpex_installed": False,
        "child_server_reachable": False,
    }
    with patch("prismdesk.server.get_child_session_status", return_value=st), patch.object(
        rt.remote, "launch_child_session", return_value={"ok": False, "error": "msrdpex missing"}
    ) as mock_launch, patch.object(rt.control_bar, "request_confirmation") as mock_conf:
        res = _payload(rt._remote_target_sync("launch_child_session", None, None, None, 8766, 4096))
    assert res["ok"] is False
    mock_conf.assert_not_called()
    mock_launch.assert_called_once()


def test_guide_mode_still_blocks_install(rt):
    rt.safety.set_mode("guide")
    with patch("prismdesk.server.install_child_autostart") as mock_install:
        res = _payload(rt._remote_target_sync("install_child_autostart", None, None, None, 8766, 4096))
    assert res["reason"] == "guide_mode_read_only"
    mock_install.assert_not_called()


# ---- Uninstall ----


@pytest.fixture
def fake_startup(tmp_path, monkeypatch):
    lnk = tmp_path / "Startup" / remote_target.STARTUP_LNK_NAME
    lnk.parent.mkdir(parents=True)
    monkeypatch.setattr(remote_target, "_startup_lnk_path", lambda: str(lnk))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    return lnk


def test_uninstall_removes_shortcut_and_registry_value(fake_startup, monkeypatch):
    fake_startup.write_text("lnk")
    reg = {"present": True}

    def _delete():
        was = reg["present"]
        reg["present"] = False
        return was

    monkeypatch.setattr(remote_target, "_delete_autostart_registry_value", _delete)
    monkeypatch.setattr(remote_target, "_autostart_registry_installed", lambda: reg["present"])

    res = remote_target.uninstall_child_autostart()
    assert res["ok"] is True
    assert res["shortcut_removed"] is True
    assert res["run_registry_removed"] is True
    assert res["autostart_installed"] is False
    assert not fake_startup.exists()


def test_uninstall_is_idempotent(fake_startup, monkeypatch):
    monkeypatch.setattr(remote_target, "_delete_autostart_registry_value", lambda: False)
    monkeypatch.setattr(remote_target, "_autostart_registry_installed", lambda: False)
    res = remote_target.uninstall_child_autostart()
    assert res["ok"] is True
    assert res["shortcut_removed"] is False
    assert res["run_registry_removed"] is False


def test_uninstall_reports_registry_error(fake_startup, monkeypatch):
    def _boom():
        raise PermissionError("access denied")

    monkeypatch.setattr(remote_target, "_delete_autostart_registry_value", _boom)
    monkeypatch.setattr(remote_target, "_autostart_registry_installed", lambda: True)
    res = remote_target.uninstall_child_autostart()
    assert res["ok"] is False
    assert res["autostart_installed"] is True
    assert any("registry" in e for e in res["errors"])


def test_uninstall_allowed_from_runtime_even_in_guide_mode(rt):
    rt.safety.set_mode("guide")
    with patch(
        "prismdesk.server.uninstall_child_autostart", return_value={"ok": True, "autostart_installed": False}
    ) as mock_un:
        res = _payload(rt._remote_target_sync("uninstall_child_autostart", None, None, None, 8766, 4096))
    assert res["ok"] is True
    mock_un.assert_called_once()


def test_cli_uninstall_subcommand(fake_startup, monkeypatch, capsys):
    fake_startup.write_text("lnk")
    monkeypatch.setattr(remote_target, "_delete_autostart_registry_value", lambda: False)
    monkeypatch.setattr(remote_target, "_autostart_registry_installed", lambda: False)
    rc = cli_main(["uninstall-child-autostart"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["shortcut_removed"] is True
    assert not fake_startup.exists()


def test_cli_install_subcommand_passes_port(monkeypatch, capsys):
    calls = {}

    def _fake_install(port):
        calls["port"] = port
        return {"ok": True, "port": port}

    monkeypatch.setattr("prismdesk.cli.install_child_autostart", _fake_install)
    rc = cli_main(["install-child-autostart", "--port", "9123"])
    assert rc == 0
    assert calls["port"] == 9123
    assert json.loads(capsys.readouterr().out)["port"] == 9123
