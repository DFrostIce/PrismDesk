"""Tests for Windows Job Object child-process supervision (zero orphan children on exit/crash)."""

from __future__ import annotations

import subprocess
import sys
import time

import pytest

from prismdesk import job_object


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 Job Objects are Windows-only")
def test_job_object_terminates_assigned_child_on_close():
    guard = job_object.ProcessJobGuard()
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert proc.poll() is None
        assert guard.assign(proc) is True
        # Closing the Job Object handle must immediately reap the sleeping child via the kernel
        guard.close()
        rc = proc.wait(timeout=5.0)
        assert rc is not None
    finally:
        guard.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3.0)


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 Job Objects are Windows-only")
def test_job_object_rejects_invalid_pid():
    guard = job_object.ProcessJobGuard()
    try:
        assert guard.assign(0) is False
        assert guard.assign(-1) is False
    finally:
        guard.close()


def test_job_object_off_windows_noop(monkeypatch):
    monkeypatch.setattr(job_object.sys, "platform", "linux")
    guard = job_object.ProcessJobGuard()
    assert guard.assign(12345) is False
    guard.close()
