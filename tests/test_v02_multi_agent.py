"""Unit and integration tests for PrismDesk v0.2 multi-agent capabilities."""

from __future__ import annotations

import json
import sys
import threading
import time

import pytest

from prismdesk import __version__
from prismdesk.browser_cdp import _session_profile_dir
from prismdesk.coords import VirtualDesktop
from prismdesk.coordination import (
    ResourceLockManager,
    TaskLedger,
    normalize_resource_name,
)
from prismdesk.overlay import (
    AGENT_PALETTE,
    AgentCursorState,
    ClickRipple,
    CursorTrailPoint,
    compute_canvas_bounds,
    pick_agent_color,
    render_canvas_image,
)
from prismdesk.server import PrismDeskRuntime, create_server


def test_version_is_at_least_0_2_0():
    parts = tuple(int(p) for p in __version__.split(".")[:3])
    assert parts >= (0, 2, 0)


def test_multi_agent_overlay_renders_simultaneous_cursors():
    vd = VirtualDesktop(0, 0, 1280, 720)
    now = 10.0

    # Deterministic color assignment from palette
    c1 = pick_agent_color("agent-alpha")
    assert c1 == pick_agent_color("agent-alpha")
    assert c1 in AGENT_PALETTE

    agents = [
        AgentCursorState(
            agent_id="researcher",
            px=240,
            py=180,
            color=pick_agent_color("researcher"),
            label="researcher",
            active=True,
            updated_at=now,
        ),
        AgentCursorState(
            agent_id="coder",
            px=780,
            py=260,
            color=pick_agent_color("coder"),
            label="coder",
            active=True,
            updated_at=now,
        ),
        AgentCursorState(
            agent_id="qa-bot",
            px=980,
            py=520,
            color=pick_agent_color("qa-bot"),
            label="qa-bot",
            active=True,
            updated_at=now,
        ),
    ]
    agent_trails = {
        "researcher": [
            CursorTrailPoint(px=160, py=130, ts=now - 0.14),
            CursorTrailPoint(px=200, py=155, ts=now - 0.07),
            CursorTrailPoint(px=240, py=180, ts=now),
        ],
        "coder": [
            CursorTrailPoint(px=700, py=220, ts=now - 0.10),
            CursorTrailPoint(px=780, py=260, ts=now),
        ],
    }
    ripples = [
        ClickRipple(px=240, py=180, button="left", started_at=now - 0.05, duration_s=0.4, color=agents[0].color),
        ClickRipple(px=780, py=260, button="right", started_at=now - 0.10, duration_s=0.4, color=agents[1].color),
    ]

    bounds = compute_canvas_bounds(
        vd, [], ripples, cursor_trail=[], cursor_state=None, agent_cursors=agents, agent_trails=agent_trails
    )
    assert bounds is not None
    assert bounds.left <= 160 and bounds.right >= 980
    assert bounds.top <= 130 and bounds.bottom >= 520

    img = render_canvas_image(vd, [], ripples, now=now, agent_cursors=agents, agent_trails=agent_trails)
    assert img.mode == "RGBA"
    assert img.size == (1280, 720)
    # Verify non-transparent pixels exist around all 3 agent cursor positions
    for ag in agents:
        patch = img.crop((ag.px - 20, ag.py - 20, ag.px + 60, ag.py + 40))
        alpha_extrema = patch.getchannel("A").getextrema()
        assert alpha_extrema[1] > 180, f"Expected opaque pixels near agent {ag.agent_id}"


def test_resource_lock_manager_conflicts_expiry_and_cross_instance(tmp_path):
    db_file = tmp_path / "coord.db"
    mgr_a = ResourceLockManager(db_path=db_file)
    mgr_b = ResourceLockManager(db_path=db_file)

    # Acquire by agent-1
    r1 = mgr_a.acquire("hwnd:4242", owner="agent-1", ttl_s=10.0, metadata={"task": "edit"})
    assert r1["ok"] is True
    assert r1["renewed"] is False

    # Same owner re-acquires cleanly (re-entrant renew)
    r1b = mgr_a.acquire("hwnd:4242", owner="agent-1", ttl_s=15.0)
    assert r1b["ok"] is True
    assert r1b["renewed"] is True

    # Different owner via second SQLite connection gets structured conflict
    r2 = mgr_b.acquire("hwnd:4242", owner="agent-2", ttl_s=10.0, wait_ms=0)
    assert r2["ok"] is False
    assert r2["reason"] == "resource_locked"
    assert r2["held_by"] == "agent-1"

    # Non-owner cannot release without force=True
    rel_bad = mgr_b.release("hwnd:4242", owner="agent-2", force=False)
    assert rel_bad["ok"] is False
    assert rel_bad["reason"] == "held_by_other"

    # Bounded wait_ms succeeds once owner releases concurrently
    def _release_soon():
        time.sleep(0.12)
        mgr_a.release("hwnd:4242", owner="agent-1")

    t = threading.Thread(target=_release_soon)
    t.start()
    r2_wait = mgr_b.acquire("hwnd:4242", owner="agent-2", ttl_s=10.0, wait_ms=1200)
    t.join()
    assert r2_wait["ok"] is True
    assert r2_wait["owner"] == "agent-2"

    # File resource normalization matches equivalent paths
    n1 = normalize_resource_name(f"file:{tmp_path / 'a' / '..' / 'demo.txt'}")
    n2 = normalize_resource_name(f"file:{tmp_path / 'demo.txt'}")
    assert n1 == n2

    # TTL expiration automatically frees stale leases
    mgr_a.acquire("foreground", owner="agent-short", ttl_s=1.0)
    # Manually backdate expires_at in sqlite to avoid sleeping 1s in unit test
    conn = mgr_a._connect()
    try:
        conn.execute("UPDATE leases SET expires_at = ? WHERE resource = 'foreground'", (time.time() - 5.0,))
    finally:
        conn.close()
    r_after = mgr_b.acquire("foreground", owner="agent-next", ttl_s=10.0)
    assert r_after["ok"] is True
    assert r_after["owner"] == "agent-next"

    # release_owner clears all locks for that owner
    assert mgr_b.release_owner("agent-2") == 1
    assert mgr_b.release_owner("agent-next") == 1
    assert mgr_a.list_leases() == []


def test_task_ledger_full_lifecycle_and_html_report(tmp_path):
    ledger = TaskLedger(runs_dir=tmp_path / "runs")
    started = ledger.start_task(
        goal="Fix login button & verify with <pytest>",
        agent_id="agent-ui",
    )
    assert started["ok"] is True
    tid = started["task_id"]
    assert ledger.active_task_id("agent-ui") == tid

    # Auto-log via log_for_agent
    s1 = ledger.log_for_agent(
        "agent-ui",
        tool="browser_open",
        summary="Opened staging login page",
        ok=True,
        elapsed_ms=215.4,
        target="cdp:agent-ui",
        resources=["cdp:agent-ui"],
    )
    assert s1 is not None and s1["step_index"] == 1

    s2 = ledger.log_step(
        task_id=tid,
        tool="edit_file",
        summary="Updated auth form validation",
        files_touched=["src/auth.py", "tests/test_auth.py"],
        verification="pytest tests/test_auth.py passed (12/12)",
    )
    assert s2["step_index"] == 2

    fin = ledger.finish_task(
        task_id=tid,
        status="completed",
        summary="Login button fixed and verified.",
        verification=["Visual check passed", "No console errors"],
        cost_usd=0.0142,
        tokens={"input": 4200, "output": 910},
        export_html=True,
    )
    assert fin["ok"] is True
    assert fin["total_steps"] == 2
    assert fin["verification_count"] == 3
    assert fin["files_touched"] == ["src/auth.py", "tests/test_auth.py"]
    assert ledger.active_task_id("agent-ui") is None

    # HTML report exists and safely escapes HTML characters
    html_file = tmp_path / "runs" / f"{tid}.html"
    assert html_file.is_file()
    html_text = html_file.read_text(encoding="utf-8")
    assert "&lt;pytest&gt;" in html_text
    assert "src/auth.py" in html_text
    assert "$0.0142" in html_text

    # Listing returns newest first
    rows = ledger.list_tasks(limit=10, agent_id="agent-ui")
    assert len(rows) == 1
    assert rows[0]["task_id"] == tid
    assert rows[0]["status"] == "completed"


def test_cdp_session_profile_dirs_are_isolated():
    p_def = _session_profile_dir("default")
    p_a = _session_profile_dir("agent-1")
    p_b = _session_profile_dir("agent-2")
    assert p_def != p_a
    assert p_a != p_b
    assert p_a.endswith("agent-1")
    assert p_b.endswith("agent-2")


@pytest.mark.asyncio
async def test_server_v02_coordination_and_pool_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("PRISMDESK_DATA_DIR", str(tmp_path / "pd_data"))
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
        mode="hands_free",
    )
    mcp, _ = create_server(runtime=rt)
    try:
        tools = await mcp.list_tools()
        names = {t.name for t in tools}
        assert "resource_lock" in names
        assert "task_record" in names

        # Multi-session browser pool creates independent BackgroundBrowserCDP instances
        b_def = rt.get_browser("default")
        b_a = rt.get_browser("agent-1")
        b_b = rt.get_browser("agent-2")
        assert b_def is not b_a and b_a is not b_b
        sess_res = json.loads(
            rt._browser_act_sync(
                action="list_sessions",
                x=None, y=None, selector=None, text=None, key=None, url=None,
                dx=0, dy=0, clear=False, press_enter=False, expression=None,
                screenshot=False, fmt="jpeg", quality=80,
            )[0].text
        )
        assert sess_res["ok"] is True
        sids = {s["session_id"] for s in sess_res["sessions"]}
        assert {"default", "agent-1", "agent-2"} <= sids

        # Close non-default session removes it from pool
        close_res = json.loads(
            rt._browser_act_sync(
                action="close",
                x=None, y=None, selector=None, text=None, key=None, url=None,
                dx=0, dy=0, clear=False, press_enter=False, expression=None,
                screenshot=False, fmt="jpeg", quality=80, session_id="agent-2",
            )[0].text
        )
        assert close_res["ok"] is True
        assert rt.get_browser("agent-2", create=False) is None

        # resource_lock via runtime sync handler
        lk1 = json.loads(
            rt._resource_lock_sync("acquire", "file:README.md", "agent-1", 30.0, 0, False, None)[0].text
        )
        assert lk1["ok"] is True
        lk2 = json.loads(
            rt._resource_lock_sync("acquire", "file:README.md", "agent-2", 30.0, 0, False, None)[0].text
        )
        assert lk2["ok"] is False and lk2["reason"] == "resource_locked"
        rel = json.loads(
            rt._resource_lock_sync("release", "file:README.md", "agent-1", 30.0, 0, False, None)[0].text
        )
        assert rel["ok"] is True and rel["released"] is True

        # task_record via runtime sync handler
        tr_start = json.loads(
            rt._task_record_sync(
                action="start", task_id=None, agent_id="agent-1",
                goal="Audit parallel run", tool_name=None, summary=None,
                ok=True, elapsed_ms=0.0, target=None, files_touched=None,
                verification=None, cost_usd=None, tokens=None,
                status="completed", export_html=True, limit=20,
            )[0].text
        )
        assert tr_start["ok"] is True
        tid = tr_start["task_id"]

        tr_log = json.loads(
            rt._task_record_sync(
                action="log", task_id=None, agent_id="agent-1",
                goal=None, tool_name="browser_act", summary="Clicked deploy button",
                ok=True, elapsed_ms=14.2, target="cdp:agent-1",
                files_touched=["deploy.yml"], verification="HTTP 200 OK",
                cost_usd=None, tokens=None, status="completed", export_html=True, limit=20,
            )[0].text
        )
        assert tr_log["ok"] is True and tr_log["step_index"] == 1

        tr_fin = json.loads(
            rt._task_record_sync(
                action="finish", task_id=tid, agent_id="agent-1",
                goal=None, tool_name=None, summary="Deployed cleanly",
                ok=True, elapsed_ms=0.0, target=None, files_touched=None,
                verification="Smoke test green", cost_usd=0.008, tokens=1500,
                status="completed", export_html=True, limit=20,
            )[0].text
        )
        assert tr_fin["ok"] is True and tr_fin["html_path"] is not None
    finally:
        rt.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Liquid Glass UI needs a Windows desktop")
def test_glass_ui_subprocess_starts_without_stdin_deadlock():
    """Regression test: PySide6 Liquid Glass subprocess must initialize promptly without falling back to Tkinter."""
    pytest.importorskip("PySide6")
    from prismdesk.control_bar import FloatingCommandBar

    t0 = time.perf_counter()
    bar = FloatingCommandBar(enabled=True, initial_visible=False)
    try:
        assert bar.start() is True
        elapsed = time.perf_counter() - t0
        assert elapsed < 4.5, f"Glass Qt6 subprocess took too long ({elapsed:.2f}s)"
        assert len(bar.hwnds) >= 2
    finally:
        bar.stop()


def test_lease_contention_and_wait_auto_logged_to_task_record(tmp_path, monkeypatch):
    """Lease bounces and waited acquisitions auto-log into the active task_record JSON + HTML receipt."""
    monkeypatch.setenv("PRISMDESK_DATA_DIR", str(tmp_path / "pd_contention"))
    rt = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=False,
        dry_run=True,
        mode="hands_free",
    )
    try:
        # Agent-2 starts an audited task
        st = json.loads(
            rt._task_record_sync(
                action="start", task_id=None, agent_id="agent-2",
                goal="Edit shared config safely", tool_name=None, summary=None,
                ok=True, elapsed_ms=0.0, target=None, files_touched=None,
                verification=None, cost_usd=None, tokens=None,
                status="completed", export_html=True, limit=20,
            )[0].text
        )
        tid = st["task_id"]

        # Agent-1 locks shared file first
        a1 = json.loads(rt._resource_lock_sync("acquire", "file:shared.json", "agent-1", 30.0, 0, False, None)[0].text)
        assert a1["ok"] is True

        # Agent-2 tries immediately -> bounced and auto-logged!
        a2_bounce = json.loads(rt._resource_lock_sync("acquire", "file:shared.json", "agent-2", 30.0, 0, False, None)[0].text)
        assert a2_bounce["ok"] is False and a2_bounce["reason"] == "resource_locked"

        # Agent-2 retries with wait_ms while Agent-1 releases shortly after -> waited and auto-logged!
        def _release():
            time.sleep(0.12)
            rt._resource_lock_sync("release", "file:shared.json", "agent-1", 30.0, 0, False, None)

        t = threading.Thread(target=_release)
        t.start()
        a2_wait = json.loads(rt._resource_lock_sync("acquire", "file:shared.json", "agent-2", 30.0, 1200, False, None)[0].text)
        t.join()
        assert a2_wait["ok"] is True
        assert a2_wait.get("contended_with") == "agent-1"
        assert float(a2_wait.get("waited_ms", 0.0)) >= 50.0

        # Finish task and inspect both JSON record and HTML receipt
        fin = json.loads(
            rt._task_record_sync(
                action="finish", task_id=tid, agent_id="agent-2",
                goal=None, tool_name=None, summary="Handled contention cleanly",
                ok=True, elapsed_ms=0.0, target=None, files_touched=["shared.json"],
                verification="Verified lock handoff", cost_usd=None, tokens=None,
                status="completed", export_html=True, limit=20,
            )[0].text
        )
        assert fin["ok"] is True
        rec = rt.ledger.get_task(tid)
        assert rec is not None
        lock_evs = rec.get("lock_events", [])
        assert len(lock_evs) == 2
        assert lock_evs[0]["outcome"] == "bounced" and lock_evs[0]["held_by"] == "agent-1"
        assert lock_evs[1]["outcome"] == "waited" and lock_evs[1]["held_by"] == "agent-1"

        with open(fin["html_path"], "r", encoding="utf-8") as fh:
            html_text = fh.read()
        assert "Lease Contention" in html_text
        assert "BOUNCED" in html_text
        assert "WAITED" in html_text
        # Cost/Tokens box is omitted automatically when neither cost_usd nor tokens is supplied
        assert "Cost / Tokens" not in html_text
    finally:
        rt.close()

