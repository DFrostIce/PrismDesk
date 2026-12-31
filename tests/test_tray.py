"""Tests for the system tray icon, activity log, and per-process log file."""

from __future__ import annotations

import io
import json
import logging
import subprocess
import sys
import time

import pytest
from mcp.server.fastmcp import FastMCP

from prismdesk import tray, tray_ui
from prismdesk.server import PrismDeskRuntime, create_server


@pytest.fixture
def rt():
    runtime = PrismDeskRuntime(
        enable_overlay=False, enable_hooks=False, enable_control_bar=False, dry_run=True, mode="supervised"
    )
    try:
        yield runtime
    finally:
        runtime.close()


# ---- Activity log ----


def test_tool_labels_never_include_argument_values():
    assert tray.describe_tool_call("act", {"actions": [{"type": "type", "text": "hunter2"}]}) == "act"
    assert tray.describe_tool_call("remote_target", {"action": "launch_child_session"}) == "remote_target.launch_child_session"
    assert tray.describe_tool_call("clipboard", {"action": "set", "text": "s3cret"}) == "clipboard.set"
    assert tray.describe_tool_call("x", {"action": "rm -rf / && echo pwned"}) == "x"
    assert tray.describe_tool_call("x", None) == "x"


def test_activity_log_keeps_recent_first_and_bounded():
    act = tray.ActivityLog(maxlen=3)
    for i in range(5):
        act.record(f"t{i}", ok=i != 2, duration_ms=i)
    snap = act.snapshot()
    assert [r["label"] for r in snap["recent"]] == ["t4", "t3", "t2"]
    assert snap["recent"][2]["ok"] is False
    assert snap["total"] == 5 and snap["last_at"]


async def test_activity_logging_wraps_tool_calls(caplog):
    mcp = FastMCP("t")

    @mcp.tool()
    def echo(action: str, secret: str = "") -> str:
        return json.dumps({"ok": action != "fail"})

    act = tray.ActivityLog()
    assert tray.install_activity_logging(mcp, act) is True
    assert tray.install_activity_logging(mcp, act) is False  # not wrapped twice
    with caplog.at_level(logging.INFO, logger="prismdesk.activity"):
        await mcp.call_tool("echo", {"action": "ping", "secret": "hunter2"})
        await mcp.call_tool("echo", {"action": "fail"})
    snap = act.snapshot()
    assert [r["label"] for r in snap["recent"]] == ["echo.fail", "echo.ping"]
    assert [r["ok"] for r in snap["recent"]] == [False, True]
    assert "hunter2" not in caplog.text
    assert "tool echo.ping ok" in caplog.text


def test_create_server_installs_activity_logging(rt):
    mcp, _ = create_server(runtime=rt)
    assert getattr(mcp._tool_manager.call_tool, "_prismdesk_wrapped", False) is True


def test_file_logging_writes_info_without_making_stderr_chatty(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    root = logging.getLogger()
    old_level, old_handlers = root.level, list(root.handlers)
    stderr_handler = logging.StreamHandler(io.StringIO())
    root.addHandler(stderr_handler)
    root.setLevel(logging.WARNING)
    try:
        path = tray.setup_file_logging()
        assert path and path.startswith(str(tmp_path))
        logging.getLogger("prismdesk.activity").info("tool demo ok in 3 ms")
        for h in root.handlers:
            h.flush()
        with open(path, encoding="utf-8") as fh:
            assert "tool demo ok" in fh.read()
        assert "tool demo ok" not in stderr_handler.stream.getvalue()
    finally:
        for h in list(root.handlers):
            if h not in old_handlers:
                root.removeHandler(h)
                h.close()
        root.setLevel(old_level)


# ---- Tooltip and menu ----


def _status(**over):
    st = {
        "version": "0.4.0", "pid": 1234, "mode": "supervised", "paused": False, "pause_reason": None,
        "active_batch": False, "transport": "stdio", "http_url": None, "remote_url": None,
        "bar_enabled": True, "autostart_installed": False, "log_path": "C:/x/prismdesk-1234.log",
        "logs_dir": "C:/x", "data_dir": "C:/x", "child_log_path": "C:/x/child_worker.log",
        "child_log_exists": False,
        "activity": {"recent": [{"label": "screenshot", "ok": True, "ms": 41, "at": 1000.0}], "total": 7, "last_at": 1000.0},
    }
    st.update(over)
    return st


def test_tooltip_fits_windows_limit_and_shows_state():
    tip = tray_ui.build_tooltip(_status(http_url="http://127.0.0.1:8765", remote_url="http://x/mcp"), now=1010.0)
    assert len(tip) <= 127
    assert "Supervised" in tip and "HTTP http://127.0.0.1:8765" in tip and "screenshot" in tip
    long = tray_ui.build_tooltip(_status(http_url="http://" + "h" * 200), now=1010.0)
    assert len(long) <= 127
    assert "Paused (user_tray_pause)" in tray_ui.build_tooltip(_status(paused=True, pause_reason="user_tray_pause"))


def _ids(model):
    out = []
    for item in model:
        if item.get("id"):
            out.append(item["id"])
        out.extend(_ids(item.get("items", [])))
    return out


def test_menu_offers_only_safe_controls():
    model = tray_ui.build_menu_model(_status(), now=1010.0)
    ids = _ids(model)
    assert {"open_log", "open_logs_folder", "toggle_bar", "pause", "guide"} <= set(ids)
    text = json.dumps(model).lower()
    assert "hands-free" not in text.replace("mode: hands-free", "")
    assert not any(i in ids for i in ("resume", "hands_free"))


def test_menu_reflects_state():
    paused = tray_ui.build_menu_model(_status(paused=True, mode="guide"), now=1010.0)
    by_id = {i["id"]: i for i in paused if i.get("id")}
    assert by_id["pause"]["enabled"] is False
    assert by_id["guide"]["enabled"] is False
    assert "open_child_log" not in by_id
    with_child = tray_ui.build_menu_model(_status(child_log_exists=True, bar_enabled=False))
    ids = _ids(with_child)
    assert "open_child_log" in ids and "toggle_bar" not in ids
    recent = next(i for i in with_child if i["kind"] == "submenu")
    assert "screenshot" in recent["items"][0]["text"]


def test_icon_color_by_state():
    assert tray_ui.icon_color(_status(paused=True)) == tray_ui.PAUSED_COLOR
    assert tray_ui.icon_color(_status(mode="hands_free")) == tray_ui.MODE_COLORS["hands_free"]


# ---- Runtime integration ----


def test_runtime_tray_status_is_json_safe(rt, tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    rt._tray_info = {"transport": "http", "http_url": "http://127.0.0.1:8765", "log_path": "x.log"}
    st = json.loads(json.dumps(rt.tray_status()))
    assert st["mode"] == "supervised" and st["transport"] == "http" and st["log_path"] == "x.log"
    assert st["child_log_exists"] is False


def test_tray_commands_only_deescalate(rt):
    rt._on_tray_command("pause")
    assert rt.safety.snapshot().paused is True
    rt.safety.resume()
    rt.safety.set_mode("hands_free")
    rt._on_tray_command("guide")
    assert rt.safety.mode == "guide"


def test_controller_ignores_unknown_commands():
    seen: list[str] = []
    ctl = tray.TrayController(lambda: {}, seen.append)

    class FakeProc:
        stdout = io.StringIO("pause\nresume\nhands_free\nguide\n\ntoggle_bar\n")

    ctl._reader(FakeProc())
    assert seen == ["pause", "guide", "toggle_bar"]


def test_child_worker_disables_tray():
    import inspect

    from prismdesk import child_session_worker

    assert '"--no-tray"' in inspect.getsource(child_session_worker.main)


@pytest.mark.skipif(sys.platform != "win32", reason="tray icon is Windows-only")
def test_tray_process_starts_and_exits_when_prismdesk_exits():
    proc = subprocess.Popen(
        [sys.executable, "-m", "prismdesk.tray_ui"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert proc.stdin is not None and proc.stderr is not None
        proc.stdin.write(json.dumps(_status()) + "\n")
        proc.stdin.flush()
        time.sleep(1.5)
        proc.stdin.close()  # PrismDesk exiting closes the pipe
        rc = proc.wait(timeout=20)
        err = proc.stderr.read()
        assert rc in (0, 2), err  # 2 = no notification area on this machine (e.g. some CI sessions)
    finally:
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass


@pytest.mark.skipif(sys.platform != "win32", reason="tray icon is Windows-only")
def test_tray_controller_embedded_sink_avoids_second_process():
    pushed: list[dict] = []
    ctl = tray.TrayController(
        lambda: _status(),
        lambda _cmd: None,
        interval_s=0.25,
        embedded_sink=lambda st: pushed.append(st) or True,
    )
    try:
        assert ctl.start() is True
        assert ctl.embedded is True
        assert ctl._proc is None  # zero extra subprocesses spawned
        assert len(pushed) >= 1
    finally:
        ctl.stop()
        assert ctl.running is False


# ---- Multi-instance single tray, broadcast de-escalation, and lazy Glass UI ----


def test_instance_registry_tracks_peers_prunes_dead_and_broadcasts_deescalation_only(tmp_path):
    reg_a = tray.InstanceRegistry(str(tmp_path), pid=1001)
    reg_b = tray.InstanceRegistry(str(tmp_path), pid=1002)
    reg_dead = tray.InstanceRegistry(str(tmp_path), pid=9999)

    reg_a.register(_status(pid=1001, client="Antigravity"))
    reg_b.register(_status(pid=1002, client="Codex", paused=True))
    reg_dead.register(_status(pid=9999, client="DeadClient"))

    live = reg_a.list_active(check_alive=lambda pid: pid in (1001, 1002))
    assert [i["pid"] for i in live] == [1001, 1002]
    assert not (tmp_path / "pid-9999.json").exists()  # pruned dead peer

    # Only pause/guide can be broadcast (never resume or hands_free)
    assert reg_a.broadcast_command("resume") is False
    assert reg_a.broadcast_command("hands_free") is False
    since = time.time() - 1.0
    seen_a: set[str] = set()
    seen_b: set[str] = set()
    assert reg_a.broadcast_command("pause") is True
    assert reg_a.poll_broadcast(since, seen_a) is None  # sender ignores own broadcast
    assert reg_b.poll_broadcast(since, seen_b) == "pause"
    assert reg_b.poll_broadcast(since, seen_b) is None  # deduped by seq

    reg_a.unregister()
    assert not (tmp_path / "pid-1001.json").exists()


def test_multi_instance_aggregation_tooltip_and_menu():
    own = _status(pid=1001, client="Antigravity", paused=False, mode="supervised")
    peer = _status(pid=1002, client="Codex", paused=True, mode="guide")
    agg = tray.aggregate_tray_status(own, [own, peer])
    assert agg["instance_count"] == 2
    assert agg["all_paused"] is False
    assert agg["all_guide"] is False

    tip = tray_ui.build_tooltip(agg, now=1010.0)
    assert len(tip) <= 127
    assert "2 clients" in tip
    assert "Antigravity" in tip and "Codex" in tip

    model = tray_ui.build_menu_model(agg, now=1010.0)
    by_id = {i["id"]: i for i in model if i.get("id")}
    assert "Pause all AI control (2)" == by_id["pause"]["text"]
    assert by_id["pause"]["enabled"] is True
    assert by_id["guide"]["enabled"] is True
    clients_sub = next(i for i in model if i["kind"] == "submenu" and "Connected clients" in i["text"])
    assert len(clients_sub["items"]) == 2


@pytest.mark.skipif(sys.platform != "win32", reason="tray icon is Windows-only")
def test_single_instance_tray_shares_one_host_broadcasts_and_fails_over(tmp_path):
    pushed_a: list[dict] = []
    pushed_b: list[dict] = []
    cmds_a: list[str] = []
    cmds_b: list[str] = []

    reg_a = tray.InstanceRegistry(str(tmp_path), pid=2001)
    reg_b = tray.InstanceRegistry(str(tmp_path), pid=2002)
    ctl_a = tray.TrayController(
        lambda: _status(pid=2001, client="Antigravity"),
        cmds_a.append,
        interval_s=0.25,
        embedded_sink=lambda st: pushed_a.append(st) or True,
        single_instance=True,
        registry=reg_a,
    )
    ctl_b = tray.TrayController(
        lambda: _status(pid=2002, client="Codex"),
        cmds_b.append,
        interval_s=0.25,
        embedded_sink=lambda st: pushed_b.append(st) or True,
        single_instance=True,
        registry=reg_b,
    )
    try:
        assert ctl_a.start() is True
        assert ctl_a.owns_tray is True
        assert ctl_b.start() is True
        assert ctl_b.owns_tray is False  # second client does NOT spawn a duplicate tray icon
        assert ctl_b._proc is None
        assert len(pushed_b) == 0

        # Triggering pause from tray owner A broadcasts to peer B
        ctl_a.handle_embedded_command("pause")
        assert cmds_a == ["pause"]
        deadline = time.time() + 3.0
        while not cmds_b and time.time() < deadline:
            time.sleep(0.1)
        assert cmds_b == ["pause"]

        # Stopping A releases the lock so B seamlessly takes over the single tray icon
        ctl_a.stop()
        deadline = time.time() + 3.0
        while not ctl_b.owns_tray and time.time() < deadline:
            time.sleep(0.1)
        assert ctl_b.owns_tray is True
        assert len(pushed_b) >= 1
    finally:
        ctl_a.stop()
        ctl_b.stop()


def test_start_tray_does_not_eagerly_spawn_glass_ui_when_bar_hidden(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    runtime = PrismDeskRuntime(
        enable_overlay=False,
        enable_hooks=False,
        enable_control_bar=True,
        show_bar_on_start=False,
        dry_run=True,
    )
    bar_starts: list[bool] = []
    monkeypatch.setattr(runtime.control_bar, "start", lambda: bar_starts.append(True) or True)
    monkeypatch.setattr(tray.TrayController, "start", lambda self: True)
    try:
        assert runtime.start_tray(transport="stdio") is True
        assert bar_starts == []  # idle stdio startup must NOT eagerly boot 130 MB glass_ui
        assert runtime._tray is not None and runtime._tray._single_instance is True
    finally:
        runtime.close()


def test_tray_status_is_stable_when_idle_no_per_second_churn(rt):
    s1 = json.dumps(rt.tray_status(), sort_keys=True)
    time.sleep(1.05)
    s2 = json.dumps(rt.tray_status(), sort_keys=True)
    assert s1 == s2  # must not embed volatile uptime_s that forces 1 Hz tray rebuilds


@pytest.mark.skipif(sys.platform != "win32", reason="tray icon is Windows-only")
def test_tray_ui_does_not_leak_memory_on_repeated_status_updates():
    """Regression test for the 10+ GiB QMenu.clear() leak under continuous status updates."""
    from prismdesk.job_object import direct_python_command

    cmd, env = direct_python_command(["-u", "-m", "prismdesk.tray_ui"])
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )
    try:
        assert proc.stdin is not None
        # Warm up Qt tray icon
        proc.stdin.write(json.dumps(_status()) + "\n")
        proc.stdin.flush()
        time.sleep(0.8)
        if proc.poll() is not None:
            pytest.skip("System tray unavailable in this session")

        # Hammer with 300 rapid status updates (previously ~34 MB leaked in 300 updates!)
        for i in range(300):
            proc.stdin.write(json.dumps(_status(pid=1000 + (i % 5))) + "\n")
        proc.stdin.flush()
        time.sleep(0.6)

        import ctypes
        import ctypes.wintypes as wt

        class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
            _fields_ = [
                ("cb", wt.DWORD),
                ("PageFaultCount", wt.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        pmc = PROCESS_MEMORY_COUNTERS_EX()
        pmc.cb = ctypes.sizeof(pmc)
        h = k32.OpenProcess(0x1000, False, proc.pid)
        assert h
        try:
            ok = psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb)
            assert ok
            priv_before = pmc.PrivateUsage
        finally:
            k32.CloseHandle(h)

        # Send 600 more updates; memory growth must stay well under 2 MB (was ~70 MB before fix!)
        for i in range(600):
            proc.stdin.write(json.dumps(_status(pid=2000 + (i % 5))) + "\n")
        proc.stdin.flush()
        time.sleep(0.8)

        h = k32.OpenProcess(0x1000, False, proc.pid)
        assert h
        try:
            ok = psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb)
            assert ok
            priv_after = pmc.PrivateUsage
        finally:
            k32.CloseHandle(h)

        delta_mb = (priv_after - priv_before) / (1024 * 1024)
        assert delta_mb < 2.0, f"tray_ui leaked {delta_mb:.2f} MB across 600 status updates"
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
