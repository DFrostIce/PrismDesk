"""Tests for PrismDesk real-time speed upgrades: CDP batching, screencast, wait_for, reflexes, and 60 Hz DXGI watch."""

from __future__ import annotations

import json
import sys
import threading

import pytest

from prismdesk.browser_cdp import BackgroundBrowserCDP, find_browser_executable
from prismdesk.server import PrismDeskRuntime, _parse_hex_rgb


def test_parse_hex_rgb():
    assert _parse_hex_rgb("#00ff80") == (0, 255, 128)
    assert _parse_hex_rgb("ff1020") == (255, 16, 32)
    assert _parse_hex_rgb(None) is None
    with pytest.raises(ValueError):
        _parse_hex_rgb("#1234")


def test_watch_screen_roi_and_color_reflex_dry_run():
    if sys.platform != "win32":
        pytest.skip("Windows-only DXGI capture test")
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
    )
    try:
        # Verify 60 Hz ROI pixel watch returns cleanly without error
        res = rt._watch_screen_sync(
            timeout_ms=120,
            poll_ms=16,
            min_change_pct=0.5,
            settle_ms=0,
            return_screenshot=False,
            crop_to_change=False,
            monitor=0,
            fmt="jpeg",
            quality=75,
            max_dim=1280,
            region=[0, 0, 200, 200],
            target_color=None,
            color_tolerance=24,
            on_trigger=None,
            max_fires=1,
            cooldown_ms=50,
        )
        data = json.loads(res[0].text)
        assert data["ok"] is True
        assert "fires" in data
        assert "total_elapsed_ms" in data
    finally:
        rt.close()


requires_chromium = pytest.mark.skipif(
    find_browser_executable() is None, reason="needs Google Chrome or Microsoft Edge"
)


@requires_chromium
def test_cdp_screencast_batch_wait_for_and_reflex(tmp_path):
    """End-to-end live CDP benchmark & verification on an interactive data: URL."""
    frames_received: list[int] = []
    frame_evt = threading.Event()

    def _on_frame(jpg: bytes, _meta: dict):
        if len(jpg) > 100:
            frames_received.append(len(jpg))
            frame_evt.set()

    browser = BackgroundBrowserCDP(
        profile_dir=str(tmp_path / "cdp_test_1"), on_screencast_frame=_on_frame
    )
    try:
        html = """<!doctype html><html><body style="margin:0;background:#111;color:#fff;font-family:sans-serif">
        <button id="btn" style="position:fixed;left:40px;top:40px;width:140px;height:60px;font-size:20px"
          onclick="window.clicks=(window.clicks||0)+1; this.textContent='C:'+window.clicks;">C:0</button>
        <div id="box" style="position:fixed;left:220px;top:40px;width:140px;height:60px;background:#333">wait</div>
        <script>
          window.armDelayed = () => {
            setTimeout(() => {
              const b = document.createElement('button');
              b.id = 'pop';
              b.textContent = 'HIT ME';
              b.style.cssText = 'position:fixed;left:400px;top:40px;width:140px;height:60px;background:#0f0';
              b.onclick = (e) => { window.popHit = {trusted: e.isTrusted, t: performance.now()}; b.remove(); };
              document.body.appendChild(b);
            }, 60);
          };
        </script></body></html>"""
        import urllib.parse

        url = "data:text/html;charset=utf-8," + urllib.parse.quote(html)
        opened = browser.open_url(url, headless=True, width=800, height=400, wait_ms=1000)
        assert opened["ok"] is True
        assert opened["screencast"] is True

        # 1. Verify push-based Page.startScreencast delivers frames automatically
        assert frame_evt.wait(timeout=3.0), "Expected Page.startScreencast to push at least 1 frame"
        assert len(frames_received) >= 1

        # 2. Verify ultra-fast batched clicks (20 clicks in one call)
        batch_actions = [{"action": "click", "x": 110, "y": 70} for _ in range(20)]
        batch_res = browser.act_batch(batch_actions, pace_ms=0)
        assert batch_res["ok"] is True
        assert batch_res["completed_steps"] == 20
        clicks = browser.act("eval_js", expression="window.clicks")["result"]
        assert clicks == 20

        # 3. Verify frame-accurate wait_for + local trusted CDP reflex (<16 ms reaction)
        browser.act("eval_js", expression="window.armDelayed()")
        reflex_res = browser.reflex(selector="#pop", action="click", timeout_ms=2000, max_fires=1)
        assert reflex_res["ok"] is True
        assert reflex_res["fires"] == 1
        pop_hit = browser.act("eval_js", expression="window.popHit")["result"]
        assert pop_hit["trusted"] is True

        # 4. Verify {stop: true} exits immediately out of max_fires=2000
        stop_res = browser.reflex(
            js_condition="(() => { if ((window.clicks || 0) >= 23) return {stop: true, reason: 'goal_reached'}; return {x: 110, y: 70}; })()",
            action="click",
            timeout_ms=5000,
            max_fires=2000,
            cooldown_ms=0,
        )
        assert stop_res["ok"] is True
        assert stop_res["fires"] == 3
        assert stop_res["stopped_reason"] == "goal_reached"
    finally:
        browser.close()


def test_diff_crop_vision_engine():
    from PIL import Image, ImageDraw
    from prismdesk.capture import CaptureEngine

    cap = CaptureEngine()
    base = Image.new("RGB", (1280, 720), (20, 30, 40))

    # 1. Baseline shot (full frame)
    out1, meta1 = cap.apply_diff_crop("unit:test", base, diff_only=True)
    assert out1.size == (1280, 720)
    assert meta1["diff_applied"] is False

    # 2. Identical frame reports unchanged
    out2, meta2 = cap.apply_diff_crop("unit:test", base.copy(), diff_only=True)
    assert meta2["diff_applied"] is False
    assert meta2["unchanged"] is True

    # 3. Small localized change (a 120x80 dialog) returns compact diff crop with exact offset
    edited = base.copy()
    ImageDraw.Draw(edited).rectangle((500, 300, 620, 380), fill=(250, 250, 250))
    out3, meta3 = cap.apply_diff_crop("unit:test", edited, diff_only=True)
    assert meta3["diff_applied"] is True
    rect = meta3["crop_rect"]
    assert rect["x"] <= 500 and rect["x"] + rect["width"] >= 620
    assert rect["y"] <= 300 and rect["y"] + rect["height"] >= 380
    assert out3.width < 400 and out3.height < 300


@requires_chromium
def test_cdp_compound_flow_and_diff_only_screenshot(tmp_path):
    """Verify if_exists, fill_form, wait_and_click, and diff_only CDP screenshots in 1 flow."""
    import urllib.parse
    from prismdesk.capture import CaptureEngine

    cap = CaptureEngine()
    browser = BackgroundBrowserCDP(profile_dir=str(tmp_path / "cdp_test_2"))
    try:
        html = """<!doctype html><html><body style="margin:0;background:#101820;color:#fff;font-family:sans-serif">
        <button id="cookie" style="position:fixed;left:20px;top:20px;width:120px;height:40px"
          onclick="window.cookieDismissed=true; this.remove();">Accept</button>
        <input id="email" style="position:fixed;left:20px;top:80px;width:200px;height:30px">
        <input id="name" style="position:fixed;left:20px;top:125px;width:200px;height:30px">
        <button id="submit" style="position:fixed;left:20px;top:170px;width:120px;height:40px"
          onclick="window.submitted={email:document.getElementById('email').value, name:document.getElementById('name').value};
                   setTimeout(()=>{
                     const c=document.createElement('button');
                     c.id='confirm'; c.textContent='CONFIRMED';
                     c.style.cssText='position:fixed;left:420px;top:220px;width:140px;height:50px;background:#22c55e;color:#000';
                     c.onclick=()=>{ window.confirmed=true; c.style.background='#38bdf8'; c.textContent='DONE'; };
                     document.body.appendChild(c);
                   }, 50);">Submit</button>
        </body></html>"""
        url = "data:text/html;charset=utf-8," + urllib.parse.quote(html)
        browser.open_url(url, headless=True, width=960, height=540, wait_ms=1000)

        # Warm diff baseline
        full_frame, _ = browser.screenshot(fmt="webp", quality=75, capture_engine=cap)
        assert full_frame.width == 960 and full_frame.height == 540

        # Execute entire multi-step form + popup + delayed confirm flow in ONE batch!
        res = browser.act_batch(
            [
                {"action": "if_exists", "selector": "#nonexistent-banner"},
                {"action": "if_exists", "selector": "#cookie"},
                {
                    "action": "fill_form",
                    "fields": {"#email": "test@prismdesk.dev", "#name": "Alex"},
                    "submit_selector": "#submit",
                },
                {"action": "wait_and_click", "selector": "#confirm", "timeout_ms": 2000},
            ],
            pace_ms=0,
        )
        assert res["ok"] is True
        assert res["completed_steps"] == 4
        state = browser.act(
            "eval_js",
            expression="({cookie: !!window.cookieDismissed, sub: window.submitted, conf: !!window.confirmed})",
        )["result"]
        assert state["cookie"] is True
        assert state["sub"] == {"email": "test@prismdesk.dev", "name": "Alex"}
        assert state["conf"] is True

        # Now capture a diff_only screenshot after a small visual update on #confirm
        browser.act("eval_js", expression="document.getElementById('confirm').style.background='#ef4444'")
        _full2, _ = browser.screenshot(fmt="webp", quality=75, capture_engine=cap)
        browser.act("eval_js", expression="document.getElementById('confirm').style.background='#facc15'")
        diff_frame, diff_meta = browser.screenshot(
            fmt="webp", quality=75, diff_only=True, capture_engine=cap
        )
        assert diff_meta["diff"]["diff_applied"] is True
        assert diff_frame.width < 400 and diff_frame.height < 250
        assert len(diff_frame.data) < len(full_frame.data)
    finally:
        browser.close()
        cap.close()


def test_desktop_act_compound_steps_dry_run():
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
    )
    try:
        res = rt._run_actions_sync(
            action_dicts=[
                {"type": "keypress", "keys": ["ctrl", "s"]},
                {"type": "wait_for_change", "timeout_ms": 500},
                {"type": "click_element", "name": "Save", "optional": True},
                {"type": "type", "text": "report.txt"},
            ],
            monitor=0,
            screenshot=False,
            settle_ms=0,
            wait_for_change=False,
            fmt="webp",
            quality=75,
            max_dim=1280,
            include_cursor=True,
            diff_only=True,
        )
        data = json.loads(res[0].text)
        assert data["ok"] is True
        assert data["completed_steps"] == 4
    finally:
        rt.close()


def test_capture_engine_uses_on_demand_grab_without_background_threads(monkeypatch):
    """Ensure CaptureEngine never starts a permanent 60 Hz dxcam thread and reuses cached DXGI frames."""
    import numpy as np
    from prismdesk.capture import CaptureEngine
    from prismdesk.coords import MonitorInfo

    mon = MonitorInfo(index=0, name="DISPLAY1", is_primary=True, left=0, top=0, width=160, height=90)
    frame_a = np.full((90, 160, 4), 42, dtype=np.uint8)
    grab_returns = [frame_a, None]
    started = []

    class FakeCam:
        is_capturing = False

        def start(self, *a, **kw):
            started.append(True)
            raise AssertionError("CaptureEngine must not start permanent background dxcam capture threads")

        def grab(self):
            return grab_returns.pop(0) if grab_returns else None

        def release(self):
            pass

    class FakeDxcam:
        @staticmethod
        def create(**kw):
            return FakeCam()

    cap = CaptureEngine()
    monkeypatch.setattr(cap, "_resolve_dxcam_target", lambda m: (0, 0))
    cap._dxcam_mod = FakeDxcam()
    try:
        arr1, be1 = cap._grab_region_bgra(0, 0, 160, 90, monitors=[mon], monitor_index=0)
        assert be1 == "dxgi" and int(arr1[0, 0, 0]) == 42
        # Unchanged screen (grab() -> None) reuses cached frame at ~0 ms cost
        arr2, be2 = cap._grab_region_bgra(0, 0, 160, 90, monitors=[mon], monitor_index=0)
        assert be2 == "dxgi" and int(arr2[0, 0, 0]) == 42
        assert started == []
    finally:
        cap.close()
