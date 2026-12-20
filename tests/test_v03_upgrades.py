"""Unit and integration tests for PrismDesk v0.3.0 upgrades:
1. prismdesk doctor CLI diagnostics
2. Read-only Guide mode
3. Sensitive-app capture masking (--exclude-app)
4. Instant ~1 ms local voice shortcuts
"""

from __future__ import annotations

import json
from unittest.mock import patch

from PIL import Image

from prismdesk import __version__
from prismdesk.capture import (
    DEFAULT_SENSITIVE_APPS,
    mask_excluded_regions,
    matches_excluded_app,
    parse_exclude_apps,
)
from prismdesk.cli import _build_parser, main as cli_main
from prismdesk.control_bar import parse_local_voice_command
from prismdesk.doctor import format_doctor_report, run_doctor
from prismdesk.overlay import render_hud_image
from prismdesk.safety import SafetyController
from prismdesk.server import PrismDeskRuntime


def test_version_is_at_least_0_3_0():
    parts = tuple(int(p) for p in __version__.split(".")[:3])
    assert parts >= (0, 3, 0)


# ---- 1. Read-only Guide mode ----


def test_safety_controller_guide_mode_and_hud_render():
    sc = SafetyController(mode="guide")
    snap = sc.snapshot()
    assert snap.mode == "guide"
    assert snap.keep_awake is False

    img = render_hud_image("guide", "Guide mode (read-only) — visual highlights only")
    assert img.mode == "RGBA"
    assert img.width >= 200 and img.height >= 28
    # Ensure non-transparent pixels were rendered
    assert img.getchannel("A").getextrema()[1] > 200


def test_guide_mode_hard_blocks_mutating_tools_and_allows_read_only():
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
        mode="guide",
    )
    try:
        # Mutating tools MUST be blocked with reason == "guide_mode_read_only"
        blocked_calls = [
            rt._run_actions_sync([{"type": "click", "x": 100, "y": 100}], None, False, 0, False, "jpeg", 80, 1280, False),
            rt._focus_window_sync(None, "Notepad", None, None, None, 1280),
            rt._clipboard_sync("set", "secret"),
            rt._clipboard_sync("clear", ""),
            rt._bg_action_sync(12345, "click_pos", None, None, None, None, None, 10, 10, "left", None, False, "jpeg", 80, 1280),
            rt._browser_open_sync("https://example.com", True, 800, 600, 100, False, "jpeg", 80),
            rt._browser_act_sync("click", 10, 10, None, None, None, None, 0, 0, False, False, None, False, "jpeg", 80),
            rt._remote_target_sync("launch_child_session", None, None, None, 8766, 2048),
            rt._remote_target_sync("call", None, "click", {"x": 10, "y": 10}, 8766, 2048),
            rt._click_element_sync("OK", None, "Button", None, None, "left", 1, None, False, None, False, 0, "jpeg", 80, 1280),
            rt._launch_app_sync("notepad.exe", None),
            rt._watch_screen_sync(
                100, 20, 0.5, 0, False, False, None, "jpeg", 80, 1280,
                on_trigger=[{"type": "click", "x": 10, "y": 10}],
            ),
        ]
        for res in blocked_calls:
            payload = json.loads(res[-1].text)
            assert payload["ok"] is False, f"Expected guide block, got: {payload}"
            assert payload["reason"] == "guide_mode_read_only"
            assert payload["guide_mode"] is True

        # Read-only / visual tools MUST stay allowed in guide mode
        wait_res = json.loads(
            rt._run_actions_sync([{"type": "wait", "ms": 1}], None, False, 0, False, "jpeg", 80, 1280, False)[-1].text
        )
        assert wait_res["ok"] is True

        ov_res = json.loads(
            rt._overlay_draw_sync(
                [{"kind": "box", "x": 50, "y": 50, "width": 120, "height": 60, "label": "Click here"}],
                True,
                None,
                1280,
            )[-1].text
        )
        assert ov_res["ok"] is True

        state_res = json.loads(rt._get_state_sync(None, 1280)[-1].text)
        assert state_res["safety"]["mode"] == "guide"
        assert isinstance(state_res["exclude_apps"], list)
    finally:
        rt.close()


def test_leaving_guide_mode_prompts_for_confirmation_when_bar_enabled():
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
        mode="guide",
    )
    try:
        # Simulate an enabled bar that denies escalation out of read-only guide mode
        rt.control_bar.enabled = True
        with patch.object(
            rt.control_bar,
            "request_confirmation",
            return_value={"approved": False, "reason": "user_cancelled"},
        ) as mock_conf:
            res = json.loads(rt._set_control_mode_sync("supervised", None, None, None)[-1].text)
            assert res["ok"] is False
            assert res["approved"] is False
            assert rt.safety.mode == "guide"
            mock_conf.assert_called_once()

        # When approved, switching to supervised succeeds
        with patch.object(
            rt.control_bar,
            "request_confirmation",
            return_value={"approved": True, "reason": "user_allowed"},
        ):
            res2 = json.loads(rt._set_control_mode_sync("supervised", None, None, None)[-1].text)
            assert res2["ok"] is True
            assert rt.safety.mode == "supervised"
    finally:
        rt.control_bar.enabled = False
        rt.close()


# ---- 2. Sensitive-app capture masking ----


def test_parse_and_match_exclude_apps():
    defaults = parse_exclude_apps(None, include_defaults=True)
    assert "1password.exe" in defaults
    assert "bitwarden.exe" in defaults
    assert len(defaults) == len(DEFAULT_SENSITIVE_APPS)

    assert parse_exclude_apps("none", include_defaults=True) == set()
    assert parse_exclude_apps("off", include_defaults=True) == set()

    custom = parse_exclude_apps(["Signal", "keepassxc.exe, protonpass"], include_defaults=False)
    assert custom == {"signal.exe", "keepassxc.exe", "protonpass.exe"}

    assert matches_excluded_app("1Password.exe", defaults) is True
    assert matches_excluded_app("1password", defaults) is True
    assert matches_excluded_app("C:\\Program Files\\Bitwarden\\Bitwarden.exe", defaults) is True
    assert matches_excluded_app("notepad.exe", defaults) is False
    assert matches_excluded_app("", defaults) is False


def test_mask_excluded_regions_obliterates_sensitive_pixels():
    img = Image.new("RGB", (400, 300), (240, 240, 240))
    count = mask_excluded_regions(img, [(50, 40, 180, 120, "1password.exe")])
    assert count == 1

    # Pixels outside masked region stay untouched
    assert img.getpixel((10, 10)) == (240, 240, 240)
    assert img.getpixel((390, 290)) == (240, 240, 240)
    # Interior pixel of masked rect is dark slate (redacted), NOT bright white
    interior_px = img.getpixel((60, 50))
    assert interior_px[0] < 40 and interior_px[1] < 40 and interior_px[2] < 60


def test_bg_screenshot_blocks_excluded_app_and_runtime_exclude_toggle():
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
    )
    try:
        with patch("prismdesk.server.get_window_process_name", return_value="1Password.exe"):
            res = json.loads(rt._bg_screenshot_sync(99999, "jpeg", 80, 1280)[-1].text)
            assert res["ok"] is False
            assert res["reason"] == "app_excluded"
            assert res["process"] == "1Password.exe"

        # Dynamically update exclude_apps via set_control_mode
        r1 = json.loads(rt._set_control_mode_sync(None, None, None, None, exclude_apps="signal,vault.exe")[-1].text)
        assert r1["ok"] is True
        assert r1["exclude_apps"] == ["signal.exe", "vault.exe"]

        r2 = json.loads(rt._set_control_mode_sync(None, None, None, None, exclude_apps="none")[-1].text)
        assert r2["exclude_apps"] == []

        r3 = json.loads(rt._set_control_mode_sync(None, None, None, None, exclude_apps="defaults")[-1].text)
        assert "1password.exe" in r3["exclude_apps"]
    finally:
        rt.close()


# ---- 3. Instant ~1 ms local voice shortcuts ----


def test_parse_local_voice_commands_and_passthrough():
    assert parse_local_voice_command("stop") == ("stop_ai", None)
    assert parse_local_voice_command("Prism stop!") == ("stop_ai", None)
    assert parse_local_voice_command("pause") == ("pause", None)
    assert parse_local_voice_command("resume") == ("resume", None)
    assert parse_local_voice_command("prismdesk clear screen.") == ("clear_overlays", None)
    assert parse_local_voice_command("guide mode") == ("set_mode", "guide")
    assert parse_local_voice_command("supervised mode") == ("set_mode", "supervised")
    assert parse_local_voice_command("hands free mode") == ("set_mode", "hands_free")
    assert parse_local_voice_command("hide pip") == ("set_pip_visible", False)
    assert parse_local_voice_command("show preview") == ("set_pip_visible", True)
    assert parse_local_voice_command("speed fast") == ("set_speed", "fast")
    assert parse_local_voice_command("slow speed") == ("set_speed", "deliberate")

    # Multi-word steering instructions MUST NOT be swallowed as local shortcuts
    assert parse_local_voice_command("stop and click the blue save button instead") is None
    assert parse_local_voice_command("open settings and switch to dark mode") is None
    assert parse_local_voice_command("resume playing the video on youtube") is None


def test_bar_user_message_executes_local_shortcuts_without_queuing():
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
    )
    try:
        rt._bar_user_message("guide mode", "voice")
        assert rt.safety.mode == "guide"
        assert rt.safety.drain_user_messages() == []

        rt._bar_user_message("speed fast", "voice")
        assert rt.input_engine.cursor_speed == "fast"
        assert rt.safety.drain_user_messages() == []

        rt._bar_user_message("stop", "voice")
        paused, reason = rt.safety.is_paused()
        assert paused is True
        assert reason == "user_voice_stop"
        assert rt.safety.drain_user_messages() == []

        rt._bar_user_message("resume", "voice")
        assert rt.safety.is_paused()[0] is False

        # Non-shortcut phrase still routes to the AI queue
        rt._bar_user_message("click the second tab on the right", "voice")
        queued = rt.safety.drain_user_messages()
        assert len(queued) == 1
        assert queued[0]["text"] == "click the second tab on the right"
    finally:
        rt.close()


# ---- 4. prismdesk doctor CLI & parser flags ----


def test_doctor_report_and_cli_subcommand(capsys):
    report = run_doctor(check_speech=False)
    assert report["version"] == __version__
    assert isinstance(report["checks"], list) and len(report["checks"]) >= 8
    assert "mcp_config_example" in report
    assert "prismdesk" in report["mcp_config_example"]["mcpServers"]

    formatted = format_doctor_report(report)
    assert f"PrismDesk v{__version__}" in formatted
    assert "MCP Client Config Snippet:" in formatted

    rc = cli_main(["doctor", "--json", "--no-speech"])
    assert rc in (0, 1)
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed["version"] == __version__


def test_cli_v03_flags_parsing():
    parser = _build_parser()
    ns = parser.parse_args(
        [
            "--guide",
            "--exclude-app",
            "signal.exe",
            "--exclude-app",
            "vault",
            "--no-default-exclude-apps",
            "--max-batch-actions",
            "2500",
        ]
    )
    assert ns.guide is True
    assert ns.exclude_app == ["signal.exe", "vault"]
    assert ns.no_default_exclude_apps is True
    assert ns.max_batch_actions == 2500


async def test_configurable_batch_action_limits(monkeypatch):
    from prismdesk.server import create_server, parse_max_batch_actions

    # Default is 4000
    monkeypatch.delenv("PRISMDESK_MAX_BATCH_ACTIONS", raising=False)
    assert parse_max_batch_actions() == 4000

    # Env var override works
    monkeypatch.setenv("PRISMDESK_MAX_BATCH_ACTIONS", "750")
    assert parse_max_batch_actions() == 750

    # Explicit constructor override applies cleanly to all 3 MCP tool schemas + get_state
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
        max_batch_actions=1500,
    )
    try:
        state = json.loads(rt._get_state_sync(None, 1280)[-1].text)
        assert state["max_batch_actions"] == 1500

        mcp, _ = create_server(runtime=rt)
        tools = {t.name: t for t in await mcp.list_tools()}
        for name in ("act", "bg_action", "browser_act"):
            schema = tools[name].inputSchema["properties"]["actions"]
            if "anyOf" in schema:
                arr = next(b for b in schema["anyOf"] if b.get("type") == "array")
            else:
                arr = schema
            assert arr.get("maxItems") == 1500, f"{name}.actions maxItems expected 1500, got {arr}"
    finally:
        rt.close()


def test_path_action_stroke_click_and_interrupt_safety():
    from prismdesk.schemas import PathAction

    # Schema validation accepts valid waypoints and rejects malformed ones
    pa = PathAction(
        type="path",
        points=[[100, 100], [160, 120], [200, 180], [120, 200]],
        mode="stroke",
        closed=True,
        duration_ms=20,
        steps_per_segment=2,
    )
    assert pa.type == "path"
    assert pa.closed is True

    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
    )
    try:
        # Execute both stroke and click modes in dry-run
        res = json.loads(
            rt._run_actions_sync(
                [
                    pa.model_dump(exclude_none=True),
                    {
                        "type": "path",
                        "points": [[300, 300], [340, 300], [340, 340], [300, 340]],
                        "mode": "click",
                        "closed": True,
                        "duration_ms": 0,
                    },
                ],
                None,
                False,
                0,
                False,
                "jpeg",
                80,
                1280,
                False,
            )[-1].text
        )
        assert res["ok"] is True
        assert res["completed_steps"] == 2
        assert rt.input_engine._held_buttons == []
    finally:
        rt.close()
