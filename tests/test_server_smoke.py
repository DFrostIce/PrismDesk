"""Smoke tests for PrismDesk MCP server, UIA, overlays, hands-free mode, and capture."""

from __future__ import annotations

import json
import sys

import pytest

from prismdesk.coords import VirtualDesktop
from prismdesk.overlay import (
    AICursorState,
    AnnotationItem,
    ClickRipple,
    CursorTrailPoint,
    compute_canvas_bounds,
    render_canvas_image,
    render_hud_image,
)
from prismdesk.server import PrismDeskRuntime, create_server


def test_overlay_renderers_produce_valid_rgba():
    for mode in ("acting", "hands_free", "paused", "stopped"):
        hud = render_hud_image(mode, "click (500, 300)")
        assert hud.mode == "RGBA"
        assert hud.size == (440, 46)

    vd = VirtualDesktop(0, 0, 640, 360)
    anns = [
        AnnotationItem(id="1", kind="box", coords={"x": 20, "y": 20, "width": 100, "height": 50}, label="Submit"),
        AnnotationItem(id="2", kind="platter", coords={"x": 220, "y": 20, "width": 180, "height": 60, "radius": 14}, label="Step 1"),
        AnnotationItem(id="3", kind="arrow", coords={"x1": 10, "y1": 10, "x2": 120, "y2": 80}, color="orange"),
        AnnotationItem(id="4", kind="circle", coords={"x": 300, "y": 180, "radius": 25}, color="#22c55e"),
        AnnotationItem(id="5", kind="arc", coords={"x": 360, "y": 180, "radius": 30, "start_degrees": 0, "end_degrees": 210}, color="purple"),
        AnnotationItem(id="6", kind="polyline", coords={"points": [[40, 200], [100, 240], [160, 210]]}, color="yellow"),
        AnnotationItem(id="7", kind="ink", coords={"points": [[200, 260], [240, 280], [290, 250]]}, color="pink", thickness=6),
        AnnotationItem(id="8", kind="label", coords={"x": 200, "y": 40}, label="Look here"),
    ]
    rips = [ClickRipple(px=150, py=150, button="left", started_at=0.0, duration_s=0.4)]
    trail = [
        CursorTrailPoint(px=120, py=120, ts=0.02),
        CursorTrailPoint(px=160, py=140, ts=0.06),
        CursorTrailPoint(px=210, py=180, ts=0.10),
    ]
    cstate = AICursorState(px=210, py=180, active=True, mode="acting")
    canvas = render_canvas_image(vd, anns, rips, now=0.1, cursor_trail=trail, cursor_state=cstate)
    assert canvas.mode == "RGBA"
    assert canvas.size == (640, 360)


def test_ui_state_persistence_and_screen_clamping(tmp_path, monkeypatch):
    from prismdesk.glass_ui import clamp_window_pos, load_ui_state, save_ui_state

    state_file = tmp_path / "ui_state.json"
    monkeypatch.setenv("PRISMDESK_UI_STATE_PATH", str(state_file))

    assert load_ui_state() == {}
    save_ui_state({"bar_pos": [420, 960]})
    assert load_ui_state() == {"bar_pos": [420, 960]}

    save_ui_state({"pip_pos": [1400, 500]})
    assert load_ui_state() == {"bar_pos": [420, 960], "pip_pos": [1400, 500]}

    # Resetting bar_pos with None removes only that key
    save_ui_state({"bar_pos": None})
    assert load_ui_state() == {"pip_pos": [1400, 500]}

    screens = [(0, 0, 1920, 1040), (1920, 0, 3840, 1040)]
    # Position on secondary monitor stays untouched
    assert clamp_window_pos(2200, 900, 800, 80, screens) == (2200, 900)
    # Off-screen position (e.g. unplugged monitor) clamps back onto primary screen
    cx, cy = clamp_window_pos(5000, 2000, 800, 80, screens)
    assert 0 <= cx <= 1120
    assert 0 <= cy <= 960


@pytest.mark.asyncio
async def test_mcp_tool_registration_and_core_flows():
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
    )
    mcp, _ = create_server(runtime=rt)
    try:
        tools = await mcp.list_tools()
        names = {t.name for t in tools}
        expected = {
            "screenshot",
            "zoom",
            "frame_stream",
            "watch_screen",
            "inspect_ui",
            "click_element",
            "act",
            "click",
            "drag",
            "scroll",
            "type_text",
            "keypress",
            "wait",
            "get_state",
            "list_windows",
            "focus_window",
            "launch_app",
            "switch_desktop",
            "clipboard",
            "overlay_draw",
            "overlay_clear",
            "confirm_action",
            "set_control_mode",
            "resume_control",
            "listen_for_user",
            "bg_screenshot",
            "bg_action",
            "browser_open",
            "browser_screenshot",
            "browser_dom",
            "browser_act",
            "resource_lock",
            "task_record",
            "remote_target",
        }
        assert names == expected

        # Switch to hands_free mode and verify confirm_action auto-approves without blocking
        mode_res = json.loads(
            rt._set_control_mode_sync("hands_free", "fast", True, None)[0].text
        )
        assert mode_res["mode"] == "hands_free"
        assert mode_res["cursor_speed"] == "fast"
        assert mode_res["keep_awake"] is True

        conf_res = json.loads(
            rt._confirm_action_sync(
                title="Delete Temp",
                description="Remove temp folder",
                x=100,
                y=100,
                timeout_ms=2000,
                require_human=False,
                monitor=0,
                max_dim=1920,
            )[0].text
        )
        assert conf_res["approved"] is True
        assert conf_res["reason"] == "hands_free_auto"

        # Queue a live user steering note and verify it arrives automatically on get_state
        rt.safety.push_user_message("Focus Chrome instead", source="voice", interrupt_batch=False)
        state = json.loads(rt._get_state_sync(monitor=None, max_dim=1920)[0].text)
        assert state["coord_space"]["canonical_width"] > 0
        assert state["user_messages"][0]["text"] == "Focus Chrome instead"

        # Execute batched relative + smooth move + type in dry-run mode
        act_res = rt._run_actions_sync(
            action_dicts=[
                {"type": "move", "x": 100, "y": 100, "speed": 10000.0},
                {"type": "move", "x": 20, "y": -10, "relative": True},
                {"type": "type", "text": "hello"},
            ],
            monitor=None,
            screenshot=False,
            settle_ms=0,
            wait_for_change=False,
            fmt="jpeg",
            quality=80,
            max_dim=1920,
            include_cursor=True,
        )
        act_data = json.loads(act_res[0].text)
        assert act_data["ok"] is True
        assert act_data["completed_steps"] == 3

        if sys.platform == "win32":
            # Live Windows UI Automation inspect_ui smoke test
            ui_res = json.loads(
                rt._inspect_ui_sync(
                    hwnd=None, x=None, y=None, max_depth=4, max_elements=60,
                    interactive_only=True, monitor=0, max_dim=1920,
                )[0].text
            )
            assert ui_res["ok"] is True
            assert "elements" in ui_res

            # Live Windows capture + watch_screen smoke test
            shot_res = rt._screenshot_sync(
                monitor=0, fmt="jpeg", quality=75, max_dim=1280,
                include_cursor=True, grid=0, mark_x=None, mark_y=None,
            )
            assert len(shot_res) == 2
            assert shot_res[0].mimeType == "image/jpeg"
            shot_meta = json.loads(shot_res[1].text)
            assert shot_meta["image"]["backend"] in ("dxgi", "gdi")

            watch_res = rt._watch_screen_sync(
                timeout_ms=150, poll_ms=40, min_change_pct=0.5, settle_ms=0,
                return_screenshot=False, crop_to_change=False,
                monitor=0, fmt="jpeg", quality=75, max_dim=1280,
            )
            watch_data = json.loads(watch_res[0].text)
            assert watch_data["ok"] is True
            assert "changed" in watch_data
    finally:
        rt.close()
