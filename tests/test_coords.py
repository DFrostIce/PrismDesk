"""Unit tests for DPI-aware multi-monitor coordinate mapping and SendInput normalization."""

from __future__ import annotations

import pytest

from prismdesk.coords import (
    MonitorInfo,
    VirtualDesktop,
    canonical_to_physical,
    compute_coord_space,
    physical_rect_to_canonical,
    physical_to_canonical,
    physical_to_sendinput_abs,
)


def test_single_4k_monitor_scaled_to_1920():
    vd = VirtualDesktop(0, 0, 3840, 2160)
    mons = [MonitorInfo(0, "DISPLAY1", True, 0, 0, 3840, 2160, 144, 144)]
    cs = compute_coord_space(mons, vd, max_dim=1920)

    assert cs.canonical_width == 1920
    assert cs.canonical_height == 1080
    assert cs.scale_x == pytest.approx(2.0)
    assert cs.scale_y == pytest.approx(2.0)

    px, py = canonical_to_physical(cs, 960, 540)
    assert (px, py) == (1921, 1081) or (px, py) == (1920, 1080)
    cx, cy = physical_to_canonical(cs, px, py)
    assert (cx, cy) == (960, 540)


def test_negative_origin_dual_monitor_virtual_desktop():
    # Secondary 1920x1080 monitor positioned to the LEFT of primary 2560x1440 monitor
    vd = VirtualDesktop(left=-1920, top=0, width=4480, height=1440)
    mons = [
        MonitorInfo(0, "DISPLAY1", True, 0, 0, 2560, 1440, 120, 120),
        MonitorInfo(1, "DISPLAY2", False, -1920, 0, 1920, 1080, 96, 96),
    ]
    cs = compute_coord_space(mons, vd, monitor_index=None, max_dim=1920)
    assert cs.origin_x == -1920
    assert cs.canonical_width == 1920

    # Top-left canonical corner maps to leftmost pixel of secondary monitor
    px0, py0 = canonical_to_physical(cs, 0, 0)
    assert px0 == -1920 or px0 == -1919
    assert py0 == 0 or py0 == 1

    # Selecting monitor 1 isolates negative-origin monitor cleanly
    cs_m1 = compute_coord_space(mons, vd, monitor_index=1, max_dim=1920)
    assert cs_m1.origin_x == -1920
    assert cs_m1.canonical_width == 1920
    assert cs_m1.canonical_height == 1080
    assert canonical_to_physical(cs_m1, 100, 200) == (-1820, 200)


def test_sendinput_virtualdesk_exact_inverse_across_resolutions():
    # Verify Windows inverse mapping: floor(dx * width / 65536) + left == px
    for vd in [
        VirtualDesktop(0, 0, 1920, 1080),
        VirtualDesktop(0, 0, 3840, 2160),
        VirtualDesktop(-1920, -300, 4480, 1740),
    ]:
        sample_xs = [vd.left, vd.left + 1, vd.left + vd.width // 2, vd.right - 2, vd.right - 1]
        sample_ys = [vd.top, vd.top + 1, vd.top + vd.height // 2, vd.bottom - 2, vd.bottom - 1]
        for px in sample_xs:
            for py in sample_ys:
                dx, dy = physical_to_sendinput_abs(vd, px, py)
                assert 0 <= dx <= 65535
                assert 0 <= dy <= 65535
                reconstructed_x = vd.left + (dx * vd.width) // 65536
                reconstructed_y = vd.top + (dy * vd.height) // 65536
                assert reconstructed_x == px
                assert reconstructed_y == py


def test_physical_rect_to_canonical():
    vd = VirtualDesktop(0, 0, 3840, 2160)
    mons = [MonitorInfo(0, "DISPLAY1", True, 0, 0, 3840, 2160, 144, 144)]
    cs = compute_coord_space(mons, vd, max_dim=1920)
    rect = physical_rect_to_canonical(cs, 200, 400, 1000, 800)
    assert rect == {
        "x": 100,
        "y": 200,
        "width": 400,
        "height": 200,
        "center": {"x": 300, "y": 300},
    }
