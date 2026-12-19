"""Security boundaries, HTTP authentication/CSRF guards, and cross-mode parity tests for PrismDesk."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET

import httpx
import pytest

from prismdesk.browser_cdp import _validate_browser_url
from prismdesk.cli import main as cli_main
from prismdesk.coords import VirtualDesktop
from prismdesk.input_engine import is_sensitive_launch_target, launch_application
from prismdesk.overlay import AICursorState, CursorTrailPoint, compute_canvas_bounds
from prismdesk.remote_target import _validate_remote_url, generate_sandbox_wsb
from prismdesk.schemas import ClickElementAction
from prismdesk.server import PrismDeskRuntime, build_authenticated_http_app, create_server


def test_emergency_stop_blocks_all_four_backends():
    """Double-Esc pause must block mutating actions across Desktop, BG Window, CDP Browser, Remote Target, Clipboard, and Overlay."""
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
    )
    try:
        rt.safety.trigger_interrupt("double_escape", pause=True)

        # 1. Foreground Desktop act
        act_res = json.loads(
            rt._run_actions_sync(
                [{"type": "click", "x": 10, "y": 10}],
                monitor=0,
                screenshot=False,
                settle_ms=0,
                wait_for_change=False,
                fmt="jpeg",
                quality=75,
                max_dim=1280,
                include_cursor=False,
            )[0].text
        )
        assert act_res["ok"] is False and act_res["paused"] is True

        # 2. Background Window bg_action
        bg_res = json.loads(
            rt._bg_action_sync(
                hwnd=12345,
                action="click_pos",
                name=None,
                name_regex=None,
                control_type=None,
                automation_id=None,
                text=None,
                x=10,
                y=10,
                button="left",
                key=None,
                screenshot=False,
                fmt="jpeg",
                quality=75,
                max_dim=1280,
            )[0].text
        )
        assert bg_res["ok"] is False and bg_res["paused"] is True

        # 3. Background Browser browser_open & browser_act
        bo_res = json.loads(
            rt._browser_open_sync("https://example.com", True, 800, 600, 500, False, "jpeg", 75)[0].text
        )
        assert bo_res["ok"] is False and bo_res["paused"] is True

        ba_res = json.loads(
            rt._browser_act_sync(
                "click", 10, 10, None, None, None, None, 0, 0, False, False, None, False, "jpeg", 75
            )[0].text
        )
        assert ba_res["ok"] is False and ba_res["paused"] is True

        # 4. Remote Target mutating actions (call / launch_child_session)
        rem_res = json.loads(
            rt._remote_target_sync("call", None, "screenshot", {}, 8766, 4096)[0].text
        )
        assert rem_res["ok"] is False and rem_res["paused"] is True

        # 5. Clipboard & Overlay draw
        clip_res = json.loads(rt._clipboard_sync("get", "")[0].text)
        assert clip_res["ok"] is False and clip_res["paused"] is True

        ov_res = json.loads(
            rt._overlay_draw_sync(
                [{"kind": "box", "x": 10, "y": 10, "width": 50, "height": 50}],
                replace=False,
                monitor=0,
                max_dim=1280,
            )[0].text
        )
        assert ov_res["ok"] is False and ov_res["paused"] is True
    finally:
        rt.close()


@pytest.mark.asyncio
async def test_http_auth_csrf_host_and_non_draining_state():
    """Verify Bearer auth, DNS-rebinding Host check, Origin CSRF rejection, and non-draining /api/state."""
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
    )
    token = "test-secret-token-12345"
    mcp, _ = create_server(runtime=rt, host="127.0.0.1", port=8765)
    app = build_authenticated_http_app(mcp=mcp, auth_token=token, host="127.0.0.1", port=8765)

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
            # 1. Missing Bearer token -> 401
            r = await client.get("/api/state")
            assert r.status_code == 401

            # 2. Wrong Bearer token -> 401
            r = await client.get("/api/state", headers={"Authorization": "Bearer wrong"})
            assert r.status_code == 401

            # 3. Malicious Host header (DNS rebinding) -> 403
            r = await client.get(
                "/api/state",
                headers={"Authorization": f"Bearer {token}", "Host": "evil.example.com"},
            )
            assert r.status_code == 403

            # 4. Cross-origin Origin header (CSRF) -> 403
            r = await client.post(
                "/api/steer",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Origin": "https://evil.example.com",
                    "Content-Type": "application/json",
                },
                json={"text": "hijack"},
            )
            assert r.status_code == 403

            # 5. Non-JSON Content-Type on /api/steer -> 415
            r = await client.post(
                "/api/steer",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "text/plain",
                },
                content='{"text": "sneaky"}',
            )
            assert r.status_code == 415

            # 6. Valid /api/steer queues message AND /api/state does NOT drain it!
            r = await client.post(
                "/api/steer",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json={"text": "Click the green button", "source": "typed"},
            )
            assert r.status_code == 200
            assert r.headers.get("cross-origin-resource-policy") == "same-origin"

            st_resp = await client.get(
                "/api/state",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert st_resp.status_code == 200
            st_data = st_resp.json()
            assert "user_messages" not in st_data
            assert st_data["safety"]["pending_user_messages"] == 1

            # Confirm the queued message is still intact for the actual MCP client
            msgs = rt.safety.drain_user_messages()
            assert len(msgs) == 1 and msgs[0]["text"] == "Click the green button"

            # 7. Malformed /stream/mjpeg query returns 400 (not 500)
            r = await client.get(
                "/stream/mjpeg?fps=notanumber",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 400
    finally:
        rt.close()


def test_cli_refuses_unauthenticated_non_loopback_http():
    rc = cli_main(["--http", "--host", "0.0.0.0", "--port", "8765"])
    assert rc == 2


def test_launch_app_and_url_validation_hardening():
    # Blocked UNC, unsafe URI schemes, and dangerous script extensions
    with pytest.raises(ValueError):
        launch_application(r"\\evil-server\share\payload.exe")
    with pytest.raises(ValueError):
        launch_application("javascript:alert(1)")
    with pytest.raises(ValueError):
        launch_application("file:///C:/Windows/win.ini")
    with pytest.raises(ValueError):
        launch_application("exploit.hta")

    assert is_sensitive_launch_target("powershell.exe") is True
    assert is_sensitive_launch_target("cmd") is True
    assert is_sensitive_launch_target("notepad.exe") is False

    # CDP URL allowlist
    assert _validate_browser_url("https://example.com") == "https://example.com"
    assert _validate_browser_url("about:blank") == "about:blank"
    assert _validate_browser_url("data:text/html,<h1>ok</h1>").startswith("data:text/html")
    with pytest.raises(ValueError):
        _validate_browser_url("file:///C:/Windows/System32/drivers/etc/hosts")
    with pytest.raises(ValueError):
        _validate_browser_url("chrome://settings")

    # Remote target URL validation
    assert _validate_remote_url("http://127.0.0.1:8766") == "http://127.0.0.1:8766/mcp"
    with pytest.raises(ValueError):
        _validate_remote_url("file:///etc/passwd")


def test_sandbox_wsb_is_readonly_and_authenticated(tmp_path):
    wsb_file = tmp_path / "test.wsb"
    info = generate_sandbox_wsb(output_path=str(wsb_file), port=8769, memory_mb=4096)
    assert info["ok"] is True
    assert info["read_only_host_mapping"] is True
    assert len(info["auth_token"]) >= 32

    root = ET.parse(wsb_file).getroot()
    ro = root.find(".//MappedFolder/ReadOnly")
    cmd = root.find(".//LogonCommand/Command")
    assert ro is not None and ro.text == "true"
    assert cmd is not None and "--auth-token" in (cmd.text or "")
    assert "prismdesk.cli" in (cmd.text or "")


def test_overlay_tight_bounds_and_click_element_hwnd_parity():
    vd = VirtualDesktop(0, 0, 2560, 1440)
    trail = [CursorTrailPoint(px=800, py=500, ts=1.0), CursorTrailPoint(px=920, py=560, ts=1.05)]
    cstate = AICursorState(px=920, py=560, active=True)
    b = compute_canvas_bounds(vd, [], [], trail, cstate)
    assert b is not None
    assert b.width < 300 and b.height < 200

    # Verify ClickElementAction accepts optional hwnd inside act() batches
    act = ClickElementAction(type="click_element", name="Save", hwnd=12345)
    assert act.hwnd == 12345


def test_per_surface_capture_visibility_cli_and_runtime():
    from prismdesk.cli import main as cli_main
    from prismdesk.overlay import parse_capture_visible

    # Default: PiP visible, canvas/hud/bar hidden from captures
    assert parse_capture_visible(None) == {"canvas": False, "hud": False, "bar": False, "pip": True}
    assert parse_capture_visible(None, include_overlay_in_capture=True) == {
        "canvas": True,
        "hud": True,
        "bar": True,
        "pip": True,
    }
    assert parse_capture_visible("all") == {"canvas": True, "hud": True, "bar": True, "pip": True}
    assert parse_capture_visible("none") == {"canvas": False, "hud": False, "bar": False, "pip": False}
    assert parse_capture_visible("overlay") == {"canvas": True, "hud": True, "bar": False, "pip": False}
    assert parse_capture_visible("canvas,pip") == {"canvas": True, "hud": False, "bar": False, "pip": True}
    assert parse_capture_visible("bar,hud") == {"canvas": False, "hud": True, "bar": True, "pip": False}

    with pytest.raises(ValueError):
        parse_capture_visible("invalid_surface")

    # CLI rejects invalid --capture-visible cleanly with exit code 2
    assert cli_main(["--capture-visible", "bogus"]) == 2

    # Runtime maps per-surface flags accurately and supports live updates
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        capture_visible="canvas,pip",
        dry_run=True,
    )
    try:
        assert rt.overlay.exclude_canvas_from_capture is False
        assert rt.overlay.exclude_hud_from_capture is True
        assert rt.control_bar.exclude_bar_from_capture is True
        assert rt.control_bar.exclude_pip_from_capture is False

        res = json.loads(
            rt._set_control_mode_sync(
                mode=None,
                cursor_speed=None,
                keep_awake=None,
                show_bar=None,
                show_pip=None,
                capture_visible="bar,hud",
            )[0].text
        )
        assert res["ok"] is True
        assert res["capture_visible"] == {"canvas": False, "hud": True, "bar": True, "pip": False}
        assert rt.overlay.exclude_canvas_from_capture is True
        assert rt.overlay.exclude_hud_from_capture is False
        assert rt.control_bar.exclude_bar_from_capture is False
        assert rt.control_bar.exclude_pip_from_capture is True
    finally:
        rt.close()
