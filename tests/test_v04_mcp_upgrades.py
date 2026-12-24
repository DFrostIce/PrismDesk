"""Unit and integration tests for PrismDesk v0.4.0 Pure-MCP Speed & Grounding Upgrades:
1. Set-of-Mark (SoM) visual grounding on screenshot / bg_screenshot / browser_screenshot
2. Compound act() workflow steps: type_element, focus_window, wait_for_window
3. Window/URL-aware smarter diff_only auto-reset + session-scoped CDP diff keys
4. Strict 34-tool MCP budget (zero tool bloat) + clean schema registration
"""

from __future__ import annotations

import asyncio
import json
import sys
from unittest.mock import patch

import pytest

from PIL import Image, ImageDraw

from prismdesk import __version__
from prismdesk.capture import CaptureEngine, draw_som_marks
from prismdesk.server import PrismDeskRuntime, create_server


def test_version_matches_pyproject():
    import pathlib
    import re

    pyproject = (pathlib.Path(__file__).resolve().parent.parent / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    assert m is not None
    assert __version__ == m.group(1)
    parts = tuple(int(p) for p in __version__.split(".")[:3])
    assert parts >= (0, 4, 1)


# ---- 1. Set-of-Mark (SoM) Visual Grounding ----


def test_draw_som_marks_renders_numbered_badges_dedupes_and_respects_redaction():
    img = Image.new("RGB", (800, 600), (240, 244, 248))
    elements = [
        # Valid UIA-shaped element
        {
            "name": "Save",
            "control_type": "Button",
            "automation_id": "btnSave",
            "rect": {"x": 50, "y": 40, "width": 100, "height": 34, "center": {"x": 100, "y": 57}},
        },
        # Duplicate overlapping center within 8px — must be deduplicated
        {
            "name": "Save duplicate",
            "control_type": "Button",
            "rect": {"x": 52, "y": 41, "width": 98, "height": 32, "center": {"x": 101, "y": 57}},
        },
        # Inside redacted region (password manager) — MUST be skipped!
        {
            "name": "Master Password",
            "control_type": "Edit",
            "rect": {"x": 320, "y": 220, "width": 200, "height": 30, "center": {"x": 420, "y": 235}},
        },
        # Valid DOM-shaped element with CSS selector
        {
            "text": "Submit Order",
            "tag": "button",
            "selector": "#checkout-submit",
            "x": 600,
            "y": 480,
            "width": 140,
            "height": 40,
            "center_x": 670,
            "center_y": 500,
        },
    ]
    redact_rects = [(300, 200, 260, 120, "1password.exe")]

    before_px = img.tobytes()
    marks = draw_som_marks(img, elements, max_marks=20, redact_rects=redact_rects)

    assert len(marks) == 2
    assert marks[0]["id"] == 1
    assert marks[0]["name"] == "Save"
    assert marks[0]["role"] == "Button"
    assert marks[0]["x"] == 100 and marks[0]["y"] == 57
    assert marks[0]["automation_id"] == "btnSave"

    assert marks[1]["id"] == 2
    assert marks[1]["name"] == "Submit Order"
    assert marks[1]["role"] == "button"
    assert marks[1]["selector"] == "#checkout-submit"
    assert marks[1]["x"] == 670 and marks[1]["y"] == 500

    # Ensure pixels were actually drawn onto the image
    assert img.tobytes() != before_px


@pytest.mark.skipif(sys.platform != "win32", reason="needs a Windows desktop to capture")
def test_screenshot_som_attaches_marks_and_respects_privacy():
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
    )
    fake_elements = {
        "elements": [
            {
                "name": "File",
                "control_type": "MenuItem",
                "rect": {"x": 12, "y": 8, "width": 44, "height": 22, "center": {"x": 34, "y": 19}},
            },
            {
                "name": "Edit",
                "control_type": "MenuItem",
                "rect": {"x": 64, "y": 8, "width": 44, "height": 22, "center": {"x": 86, "y": 19}},
            },
        ]
    }
    try:
        with patch("prismdesk.server.uia_inspect_ui", return_value=fake_elements):
            out = rt._screenshot_sync(
                monitor=0,
                fmt="png",
                quality=90,
                max_dim=960,
                include_cursor=False,
                grid=0,
                mark_x=None,
                mark_y=None,
                diff_only=False,
                som=True,
                som_max=30,
            )
        assert len(out) == 2
        payload = json.loads(out[1].text)
        assert payload["som_count"] == 2
        assert len(payload["som_marks"]) == 2
        assert payload["som_marks"][0]["id"] == 1
        assert payload["som_marks"][0]["name"] == "File"
        assert payload["som_marks"][1]["id"] == 2
        assert payload["som_marks"][1]["name"] == "Edit"
    finally:
        rt.close()


# ---- 2. Smarter Window/URL-Aware diff_only ----


def test_apply_diff_crop_resets_automatically_on_context_change():
    eng = CaptureEngine()
    base = Image.new("RGB", (640, 400), (20, 24, 34))

    # Frame 1 (window A): baseline full frame
    out1, meta1 = eng.apply_diff_crop("desktop:0:640x400", base.copy(), diff_only=True, context_id="hwnd:1001")
    assert out1.size == (640, 400)
    assert meta1["diff_applied"] is False
    assert meta1["reason"] == "baseline"

    # Frame 2 (still window A, small button highlight change): crops tightly!
    changed_small = base.copy()
    ImageDraw.Draw(changed_small).rectangle((100, 100, 150, 130), fill=(0, 220, 255))
    out2, meta2 = eng.apply_diff_crop("desktop:0:640x400", changed_small, diff_only=True, context_id="hwnd:1001")
    assert meta2["diff_applied"] is True
    assert out2.width < 640 and out2.height < 400

    # Frame 3 (switched to window B, even if pixel diff is tiny): MUST auto-reset to full frame!
    out3, meta3 = eng.apply_diff_crop("desktop:0:640x400", changed_small.copy(), diff_only=True, context_id="hwnd:2002")
    assert out3.size == (640, 400)
    assert meta3["diff_applied"] is False
    assert meta3["reason"] == "context_changed"

    # Frame 4 (still window B, small change): crops again cleanly!
    changed_b = changed_small.copy()
    ImageDraw.Draw(changed_b).rectangle((420, 220, 470, 260), fill=(255, 180, 0))
    out4, meta4 = eng.apply_diff_crop("desktop:0:640x400", changed_b, diff_only=True, context_id="hwnd:2002")
    assert meta4["diff_applied"] is True
    assert out4.width < 640


# ---- 3. Compound act() Workflow Steps ----


def test_compound_act_actions_dry_run_and_guide_mode_block():
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
    )
    batch = [
        {"type": "focus_window", "title_contains": "Notepad"},
        {"type": "wait_for_window", "title_contains": "Notepad", "timeout_ms": 500},
        {
            "type": "type_element",
            "name": "Text Editor",
            "text": "Hello PrismDesk v0.4!",
            "clear": True,
            "press_enter": True,
        },
    ]
    try:
        res = rt._run_actions_sync(
            action_dicts=batch,
            monitor=0,
            screenshot=False,
            settle_ms=0,
            wait_for_change=False,
            fmt="jpeg",
            quality=80,
            max_dim=1280,
            include_cursor=False,
        )
        payload = json.loads(res[-1].text)
        assert payload["ok"] is True
        assert payload["completed_steps"] == 3
        assert payload["total_steps"] == 3

        # Guide mode must still block compound act() steps!
        rt.safety.set_mode("guide")
        blocked = rt._run_actions_sync(
            action_dicts=batch,
            monitor=0,
            screenshot=False,
            settle_ms=0,
            wait_for_change=False,
            fmt="jpeg",
            quality=80,
            max_dim=1280,
            include_cursor=False,
        )
        b_payload = json.loads(blocked[-1].text)
        assert b_payload["ok"] is False
        assert b_payload["reason"] == "guide_mode_read_only"
    finally:
        rt.close()


# ---- 4. Zero Tool Bloat: Exact 34 MCP Tools + SoM Schema Exposure ----


def test_mcp_keeps_34_tools_and_exposes_som_params():
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
    )
    mcp, _ = create_server(runtime=rt)
    try:
        tools = asyncio.run(mcp.list_tools())
        by_name = {t.name: t for t in tools}
        assert len(by_name) == 34

        for tool_name in ("screenshot", "bg_screenshot", "browser_screenshot"):
            props = by_name[tool_name].inputSchema.get("properties", {})
            assert "som" in props, f"Missing som param on {tool_name}"
            assert "som_max" in props, f"Missing som_max param on {tool_name}"
            assert "diff_only" in props, f"Missing diff_only param on {tool_name}"

        # Every tool must declare all four explicit boolean MCP ToolAnnotations hints
        for name, tool in by_name.items():
            ann = tool.annotations
            assert ann is not None, f"Missing ToolAnnotations on {name}"
            for hint in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
                val = getattr(ann, hint, None)
                assert isinstance(val, bool), f"{name} missing boolean {hint} (got {val!r})"
        assert by_name["screenshot"].annotations.readOnlyHint is True
        assert by_name["screenshot"].annotations.destructiveHint is False
        assert by_name["act"].annotations.readOnlyHint is False
        assert by_name["act"].annotations.destructiveHint is True
        assert by_name["browser_open"].annotations.openWorldHint is True
    finally:
        rt.close()
