"""Tests for SafetyController human takeover, double-Esc kill switch, and RELEASE_ALL."""

from __future__ import annotations

from prismdesk.coords import MonitorInfo, VirtualDesktop, compute_coord_space
from prismdesk.input_engine import Win32InputEngine, compute_move_duration_s
from prismdesk.safety import (
    SafetyController,
    VK_CONTROL,
    VK_ESCAPE,
    VK_MENU,
    VK_R,
    VK_SHIFT,
    VK_SPACE,
)


def test_physical_mouse_deadzone_and_takeover():
    sc = SafetyController(mouse_deadzone_px=25)
    # Moving mouse while NOT in a batch does not pause
    assert sc.on_physical_mouse_move(100, 100, now=1.0) is False
    assert sc.on_physical_mouse_move(500, 500, now=1.1) is False
    assert sc.is_paused() == (False, None)

    allowed, _ = sc.begin_batch()
    assert allowed is True

    # Small jitter (< 25 px) does not trigger abort
    assert sc.on_physical_mouse_move(200, 200, now=2.0) is False
    assert sc.on_physical_mouse_move(210, 210, now=2.05) is False
    assert sc.check_interrupted() is None

    # Deliberate movement (>= 25 px) immediately aborts & pauses
    assert sc.on_physical_mouse_move(240, 200, now=2.1) is True
    assert sc.check_interrupted() == "user_mouse"
    assert sc.is_paused() == (True, "user_mouse")
    sc.end_batch()

    # Subsequent batch is blocked until resumed
    allowed2, reason2 = sc.begin_batch()
    assert allowed2 is False
    assert reason2 == "user_mouse"

    # Resume unlocks control
    sc.resume()
    assert sc.is_paused() == (False, None)
    assert sc.begin_batch() == (True, None)
    sc.end_batch()


def test_double_escape_kill_switch_and_hotkey_resume():
    sc = SafetyController(double_esc_ms=400)

    # Single Esc or slow Esc does NOT trigger
    assert sc.on_physical_key_down(VK_ESCAPE, now=1.0) is None
    sc.on_physical_key_up(VK_ESCAPE)
    assert sc.on_physical_key_down(VK_ESCAPE, now=2.0) is None
    sc.on_physical_key_up(VK_ESCAPE)
    assert sc.is_paused() == (False, None)

    # Auto-repeat while Esc is held down does NOT count as a second tap
    assert sc.on_physical_key_down(VK_ESCAPE, now=3.0) is None
    assert sc.on_physical_key_down(VK_ESCAPE, now=3.05) is None
    sc.on_physical_key_up(VK_ESCAPE)

    # Quick second tap within 400ms triggers kill switch
    assert sc.on_physical_key_down(VK_ESCAPE, now=3.25) == "double_escape"
    sc.on_physical_key_up(VK_ESCAPE)
    assert sc.is_paused() == (True, "double_escape")

    # Physical Ctrl+Alt+Shift+R resumes control
    sc.on_physical_key_down(VK_CONTROL, now=4.0)
    sc.on_physical_key_down(VK_MENU, now=4.01)
    sc.on_physical_key_down(VK_SHIFT, now=4.02)
    assert sc.on_physical_key_down(VK_R, now=4.03) == "resumed"
    assert sc.is_paused() == (False, None)


def test_batch_interruption_triggers_release_all():
    sc = SafetyController()
    eng = Win32InputEngine(dry_run=True)
    vd = VirtualDesktop(0, 0, 1920, 1080)
    cs = compute_coord_space(
        [MonitorInfo(0, "DISPLAY1", True, 0, 0, 1920, 1080)], vd, max_dim=1920
    )

    # Hold shift, then trigger interrupt during a wait -> RELEASE_ALL must release shift
    import threading

    def _interrupt_soon():
        import time

        time.sleep(0.06)
        sc.on_physical_mouse_button()

    t = threading.Thread(target=_interrupt_soon)
    t.start()
    res = eng.execute_batch(
        actions=[
            {"type": "key_down", "key": "shift"},
            {"type": "mouse_down", "button": "left", "x": 100, "y": 100},
            {"type": "wait", "ms": 500},
            {"type": "click", "x": 200, "y": 200},
        ],
        cs=cs,
        safety=sc,
        overlay=None,
    )
    t.join()

    assert res["ok"] is False
    assert res["interrupted_by"] == "user_mouse_click"
    assert res["completed_steps"] == 2
    assert res["released_inputs"] == 2
    assert eng._held_vks == []
    assert eng._held_buttons == []


def test_hands_free_mode_ignores_mouse_but_keeps_double_escape():
    summoned = []
    sc = SafetyController(mode="hands_free", on_summon_bar=lambda: summoned.append(True))
    assert sc.begin_batch() == (True, None)

    # Physical mouse moves and clicks are ignored in hands_free autonomous mode
    assert sc.on_physical_mouse_move(100, 100, now=1.0) is False
    assert sc.on_physical_mouse_move(500, 500, now=1.1) is False
    assert sc.on_physical_mouse_button(now=1.2) is False
    assert sc.check_interrupted() is None

    # Ctrl+Alt+Space summons the floating Command Bar
    sc.on_physical_key_down(VK_CONTROL, now=2.0)
    sc.on_physical_key_down(VK_MENU, now=2.01)
    assert sc.on_physical_key_down(VK_SPACE, now=2.02) == "summon_bar"
    sc.on_physical_key_up(VK_SPACE)
    sc.on_physical_key_up(VK_MENU)
    sc.on_physical_key_up(VK_CONTROL)
    assert summoned == [True]

    # Double-Esc ALWAYS stops even in hands_free mode
    sc.on_physical_key_down(VK_ESCAPE, now=3.0)
    sc.on_physical_key_up(VK_ESCAPE)
    assert sc.on_physical_key_down(VK_ESCAPE, now=3.2) == "double_escape"
    assert sc.is_paused() == (True, "double_escape")
    sc.end_batch()
    sc.stop()


def test_user_steering_queue_and_cursor_physics():
    sc = SafetyController()
    assert sc.begin_batch() == (True, None)
    sc.push_user_message("Switch to the blue tab", source="voice", interrupt_batch=True)
    assert sc.check_interrupted() == "user_steering"
    sc.end_batch()
    msgs = sc.drain_user_messages()
    assert len(msgs) == 1
    assert msgs[0]["text"] == "Switch to the blue tab"
    assert msgs[0]["source"] == "voice"
    assert sc.drain_user_messages() == []

    # Verify cursor physics calibration
    assert compute_move_duration_s(800, preset="fast") == 0.0
    assert abs(compute_move_duration_s(600, preset="balanced") - (600.0 / 5200.0)) < 1e-6
    assert abs(compute_move_duration_s(600, preset="deliberate") - (600.0 / 2600.0)) < 1e-6
    assert compute_move_duration_s(500, preset="deliberate", speed_override=6000.0) == 0.0
    assert abs(compute_move_duration_s(500, preset="fast", speed_override=1000.0) - 0.5) < 1e-6
