"""Fast Windows screen capture (DXGI Desktop Duplication + MSS/GDI fallback) and Pillow encoding."""

from __future__ import annotations

import contextlib
import io
import math
import ntpath
import os
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
from PIL import Image, ImageDraw

from . import ensure_dpi_aware
from .coords import CoordSpace, MonitorInfo, canonical_to_physical

ImageFormat = Literal["jpeg", "webp", "png"]

MIME_TYPES: dict[str, str] = {
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "png": "image/png",
}


def get_default_image_format() -> ImageFormat:
    """Read default screenshot format from PRISMDESK_DEFAULT_FORMAT (default 'jpeg')."""
    raw = os.environ.get("PRISMDESK_DEFAULT_FORMAT", "jpeg").strip().lower()
    if raw in ("jpeg", "webp", "png"):
        return raw  # type: ignore[return-value]
    return "jpeg"


DEFAULT_IMAGE_FORMAT: ImageFormat = get_default_image_format()

DEFAULT_SENSITIVE_APPS: tuple[str, ...] = (
    "1password.exe",
    "bitwarden.exe",
    "keepass.exe",
    "keepassxc.exe",
    "dashlane.exe",
    "enpass.exe",
    "nordpass.exe",
    "protonpass.exe",
    "lastpass.exe",
)


def parse_exclude_apps(
    spec: str | list[str] | set[str] | None = None,
    *,
    include_defaults: bool = True,
) -> set[str]:
    """Parse a comma-separated string or list of process names to mask from screenshots.

    Pass ``"none"`` to disable all automatic sensitive-app masking.
    """
    out: set[str] = set(DEFAULT_SENSITIVE_APPS) if include_defaults else set()
    if spec is None:
        return out
    if isinstance(spec, str):
        raw_items = [spec]
    else:
        raw_items = [str(item) for item in spec]
    tokens: list[str] = []
    for item in raw_items:
        for part in item.split(","):
            t = part.strip().lower()
            if t:
                tokens.append(t)
    for tok in tokens:
        if tok in ("none", "off", "disable"):
            out.clear()
        elif tok in ("defaults", "default"):
            out.update(DEFAULT_SENSITIVE_APPS)
        else:
            name = ntpath.basename(tok)  # Windows paths; also splits '/'
            if not name.endswith(".exe"):
                name = f"{name}.exe"
            out.add(name)
    return out


def matches_excluded_app(process_name: str, excluded: set[str]) -> bool:
    """Return True if ``process_name`` matches any entry in ``excluded``."""
    if not excluded or not process_name:
        return False
    norm = ntpath.basename(str(process_name).strip().lower())  # Windows paths; also splits '/'
    if not norm:
        return False
    if norm in excluded:
        return True
    if not norm.endswith(".exe") and f"{norm}.exe" in excluded:
        return True
    return False


def mask_excluded_regions(
    img: Image.Image, rects: list[tuple[int, int, int, int, str]] | None
) -> int:
    """Paint opaque dark privacy masks over sensitive-app window rectangles in-place.

    Each rect is ``(x, y, width, height, label)`` in ``img`` pixel coordinates.
    Returns the number of regions masked.
    """
    if not rects:
        return 0
    draw = ImageDraw.Draw(img)
    iw, ih = img.size
    masked = 0
    for rx, ry, rw, rh, label in rects:
        x1 = max(0, int(rx))
        y1 = max(0, int(ry))
        x2 = min(iw, int(rx + rw))
        y2 = min(ih, int(ry + rh))
        if x2 - x1 < 4 or y2 - y1 < 4:
            continue
        draw.rectangle((x1, y1, x2, y2), fill=(11, 17, 32), outline=(245, 158, 11), width=2)
        if (x2 - x1) >= 90 and (y2 - y1) >= 28:
            tag = f"REDACTED  |  {label[:28]}" if label else "REDACTED"
            cx = (x1 + x2) // 2
            cy = (y1 + y2) // 2
            font = None
            try:
                from PIL import ImageFont

                for fname in ("segoeuib.ttf", "segoeui.ttf", "arialbd.ttf"):
                    try:
                        font = ImageFont.truetype(fname, 13)
                        break
                    except Exception:
                        continue
            except Exception:
                font = None
            try:
                tb = draw.textbbox((0, 0), tag, font=font)
                tw, th = tb[2] - tb[0], tb[3] - tb[1]
            except Exception:
                tw, th = len(tag) * 7, 14
            draw.rounded_rectangle(
                (cx - tw // 2 - 14, cy - th // 2 - 7, cx + tw // 2 + 14, cy + th // 2 + 7),
                radius=6,
                fill=(20, 30, 48),
                outline=(245, 158, 11),
                width=1,
            )
            draw.text((cx - tw // 2, cy - th // 2 - 2), tag, fill=(251, 191, 36), font=font)
        masked += 1
    return masked


def _point_in_any_rect(
    x: int, y: int, rects: list[tuple[int, int, int, int, str]] | None
) -> bool:
    if not rects:
        return False
    for rx, ry, rw, rh, _ in rects:
        if rx <= x <= rx + rw and ry <= y <= ry + rh:
            return True
    return False


def draw_som_marks(
    img: Image.Image,
    elements: list[dict[str, Any]],
    *,
    max_marks: int = 60,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
    offset_x: int = 0,
    offset_y: int = 0,
    redact_rects: list[tuple[int, int, int, int, str]] | None = None,
) -> list[dict[str, Any]]:
    """Overlay crisp numbered Set-of-Mark ([1], [2], ...) badges onto ``img`` in-place.

    Returns the compact JSON-ready list of mark entries with exact coordinates in the
    caller's native coordinate space (canonical desktop, window-relative, or CDP viewport).
    Never marks elements inside ``redact_rects`` so excluded sensitive apps stay 100% private.
    """
    if not elements or max_marks <= 0:
        return []
    iw, ih = img.size
    draw = ImageDraw.Draw(img)
    font = None
    try:
        from PIL import ImageFont

        for fname in ("segoeuib.ttf", "arialbd.ttf"):
            try:
                font = ImageFont.truetype(fname, 11)
                break
            except Exception:
                continue
    except Exception:
        font = None

    palette = (
        (103, 232, 249),  # ice-cyan
        (192, 132, 252),  # prism-violet
        (94, 234, 212),   # aurora-mint
        (252, 211, 77),   # crystal-gold
        (244, 114, 182),  # solar-rose
        (96, 165, 250),   # electric-sky
    )

    placed_centers: list[tuple[int, int]] = []
    placed_tags: list[tuple[int, int, int, int]] = []
    marks: list[dict[str, Any]] = []

    for el in elements:
        if len(marks) >= max_marks:
            break
        rect = el.get("rect")
        if isinstance(rect, dict):
            ex = int(rect.get("x", 0))
            ey = int(rect.get("y", 0))
            ew = int(rect.get("width", 0))
            eh = int(rect.get("height", 0))
            ctr = rect.get("center") or {}
            cx = int(ctr.get("x", ex + ew // 2))
            cy = int(ctr.get("y", ey + eh // 2))
        else:
            ew = int(el.get("width", 0))
            eh = int(el.get("height", 0))
            if "center_x" in el and "center_y" in el:
                ex = int(el.get("x", 0))
                ey = int(el.get("y", 0))
                cx = int(el["center_x"])
                cy = int(el["center_y"])
            else:
                cx = int(el.get("x", 0))
                cy = int(el.get("y", 0))
                ex = cx - ew // 2
                ey = cy - eh // 2

        if ew < 8 or eh < 8:
            continue
        if _point_in_any_rect(cx, cy, redact_rects):
            continue

        ix1 = int(round((ex - offset_x) * scale_x))
        iy1 = int(round((ey - offset_y) * scale_y))
        ix2 = int(round((ex + ew - offset_x) * scale_x))
        iy2 = int(round((ey + eh - offset_y) * scale_y))
        icx = int(round((cx - offset_x) * scale_x))
        icy = int(round((cy - offset_y) * scale_y))
        if icx < 0 or icy < 0 or icx >= iw or icy >= ih:
            continue
        if ix2 <= 2 or iy2 <= 2 or ix1 >= iw - 2 or iy1 >= ih - 2:
            continue

        if any(abs(icx - pcx) < 14 and abs(icy - pcy) < 12 for pcx, pcy in placed_centers):
            continue

        mark_id = len(marks) + 1
        accent = palette[(mark_id - 1) % len(palette)]
        tag_txt = str(mark_id)
        try:
            tb = draw.textbbox((0, 0), tag_txt, font=font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
        except Exception:
            tw, th = len(tag_txt) * 7, 11

        bw = max(16, tw + 8)
        bh = max(15, th + 5)
        bx1 = max(1, min(iw - bw - 1, ix1))
        by1 = max(1, min(ih - bh - 1, iy1 - bh + 4 if iy1 >= bh else iy1))
        for ox1, oy1, ox2, oy2 in placed_tags:
            if not (bx1 + bw <= ox1 or bx1 >= ox2 or by1 + bh <= oy1 or by1 >= oy2):
                cand_x = ox2 + 2
                if cand_x + bw < iw - 1:
                    bx1 = cand_x

        cx1, cy1 = max(0, ix1), max(0, iy1)
        cx2, cy2 = min(iw - 1, ix2), min(ih - 1, iy2)
        if cx2 - cx1 >= 6 and cy2 - cy1 >= 6:
            draw.rectangle((cx1, cy1, cx2, cy2), outline=accent, width=1)
        draw.rounded_rectangle(
            (bx1, by1, bx1 + bw, by1 + bh),
            radius=4,
            fill=(14, 18, 34),
            outline=accent,
            width=1,
        )
        draw.text(
            (bx1 + (bw - tw) // 2, by1 + (bh - th) // 2 - 1),
            tag_txt,
            fill=(248, 250, 252),
            font=font,
        )

        placed_centers.append((icx, icy))
        placed_tags.append((bx1, by1, bx1 + bw, by1 + bh))

        entry: dict[str, Any] = {
            "id": mark_id,
            "x": cx,
            "y": cy,
            "width": ew,
            "height": eh,
        }
        name = str(el.get("name") or el.get("text") or "").strip()
        if name:
            entry["name"] = name[:80]
        role = str(el.get("control_type") or el.get("role") or el.get("tag") or "").strip()
        if role:
            entry["role"] = role
        if el.get("selector"):
            entry["selector"] = str(el["selector"])[:120]
        if el.get("automation_id"):
            entry["automation_id"] = str(el["automation_id"])[:64]
        marks.append(entry)

    return marks


@dataclass(frozen=True)
class CapturedFrame:
    """Encoded screenshot ready to be returned via MCP ImageContent + metadata."""

    data: bytes
    mime_type: str
    format: str
    width: int
    height: int
    backend: str
    capture_ms: float
    encode_ms: float


class CaptureEngine:
    """Thread-safe Windows capture engine preferring warm DXGI with seamless MSS/GDI fallback."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._dxcam_cameras: dict[tuple[int, int], object] = {}
        self._dxcam_last_frames: dict[tuple[int, int], np.ndarray] = {}
        self._dxcam_device_map: dict[str, tuple[int, int]] | None = None
        self._dxcam_failed_until: float = 0.0
        self._dxcam_mod = None
        self._mss_tls = threading.local()
        self._mss_instances: list[object] = []
        self._diff_thumbs: dict[str, np.ndarray] = {}
        self._diff_contexts: dict[str, str] = {}

    def _get_mss(self):
        sct = getattr(self._mss_tls, "sct", None)
        if sct is None:
            import mss

            factory = getattr(mss, "MSS", mss.mss)
            sct = factory()
            self._mss_tls.sct = sct
            with self._lock:
                self._mss_instances.append(sct)
        return sct

    def _resolve_dxcam_target(self, mon: MonitorInfo) -> tuple[int, int] | None:
        if sys.platform != "win32" or time.monotonic() < self._dxcam_failed_until:
            return None
        try:
            if self._dxcam_mod is None:
                # Prevent dxcam's Cython/OpenMP kernels (VCOMP140.DLL) from spawning N-1
                # busy-spinning worker threads that burn ~90%+ CPU on multi-core Windows CPUs.
                os.environ.setdefault("OMP_WAIT_POLICY", "PASSIVE")
                os.environ.setdefault("OMP_NUM_THREADS", "1")
                os.environ.setdefault("DXCAM_NUMPY_PARALLEL_THRESHOLD", "1000000000")
                import dxcam

                try:
                    from dxcam.processor import _numpy_kernels  # type: ignore[attr-defined]

                    if hasattr(_numpy_kernels, "set_parallel_pixels_threshold"):
                        _numpy_kernels.set_parallel_pixels_threshold(10**9)
                except Exception:
                    pass

                self._dxcam_mod = dxcam
            if self._dxcam_device_map is None:
                mapping: dict[str, tuple[int, int]] = {}
                factory = getattr(self._dxcam_mod, "__factory", None)
                outputs = getattr(factory, "outputs", None) if factory is not None else None
                if outputs:
                    for di, dev_outputs in enumerate(outputs):
                        for oi, out in enumerate(dev_outputs):
                            name = str(getattr(out, "devicename", "")).rstrip("\x00").upper()
                            if name:
                                mapping[name] = (di, oi)
                self._dxcam_device_map = mapping
            key = mon.name.rstrip("\x00").upper()
            if key in self._dxcam_device_map:
                return self._dxcam_device_map[key]
            return (0, mon.index)
        except Exception:
            self._dxcam_failed_until = time.monotonic() + 5.0
            return None

    def _get_dxcam_camera(self, mon: MonitorInfo):
        target = self._resolve_dxcam_target(mon)
        if target is None:
            return None
        if target in self._dxcam_cameras:
            return self._dxcam_cameras[target]
        device_idx, output_idx = target
        try:
            try:
                cam = self._dxcam_mod.create(
                    device_idx=device_idx,
                    output_idx=output_idx,
                    output_color="BGRA",
                    processor_backend="numpy",
                )
            except TypeError:
                cam = self._dxcam_mod.create(
                    device_idx=device_idx,
                    output_idx=output_idx,
                    output_color="BGRA",
                )
            if cam is None:
                return None
            # Keep DXGI OutputDuplication warm for on-demand cam.grab() (~2 ms new frame,
            # ~0.1 ms unchanged) without spawning a permanent 60 FPS background capture thread
            # that would otherwise burn continuous CPU and GPU while idle.
            self._dxcam_cameras[target] = cam
            return cam
        except Exception:
            self._dxcam_failed_until = time.monotonic() + 5.0
            return None

    def close(self) -> None:
        with self._lock:
            for cam in self._dxcam_cameras.values():
                try:
                    with contextlib.redirect_stdout(sys.stderr):
                        if getattr(cam, "is_capturing", False):
                            cam.stop()
                        release = getattr(cam, "release", None)
                        if callable(release):
                            release()
                except Exception:
                    pass
                try:
                    del cam
                except Exception:
                    pass
            self._dxcam_cameras.clear()
            self._dxcam_last_frames.clear()
            for sct in self._mss_instances:
                try:
                    sct.close()  # type: ignore[attr-defined]
                except Exception:
                    pass
            self._mss_instances.clear()
            self._diff_thumbs.clear()

    def _grab_region_bgra(
        self,
        left: int,
        top: int,
        width: int,
        height: int,
        monitors: list[MonitorInfo] | None = None,
        monitor_index: int | None = None,
    ) -> tuple[np.ndarray, str]:
        """Zero-PIL fast path: return (H, W, 4) uint8 BGRA NumPy array + backend name."""
        ensure_dpi_aware()
        width = max(1, int(width))
        height = max(1, int(height))

        mon: MonitorInfo | None = None
        if monitors:
            if monitor_index is not None and 0 <= monitor_index < len(monitors):
                mon = monitors[monitor_index]
            elif len(monitors) == 1:
                mon = monitors[0]

        if (
            mon is not None
            and left >= mon.left
            and top >= mon.top
            and left + width <= mon.right
            and top + height <= mon.bottom
        ):
            frame = None
            with self._lock:
                target = self._resolve_dxcam_target(mon)
                cam = self._get_dxcam_camera(mon) if target is not None else None
                if cam is not None and target is not None:
                    try:
                        with contextlib.redirect_stdout(sys.stderr):
                            grabbed = cam.grab()  # type: ignore[attr-defined]
                        if grabbed is not None:
                            if grabbed.shape[1] == mon.width and grabbed.shape[0] == mon.height:
                                cached = grabbed.copy()
                                self._dxcam_last_frames[target] = cached
                                frame = cached
                            else:
                                self._dxcam_last_frames.pop(target, None)
                        else:
                            # Screen unchanged since last DXGI grab: reuse cached frame at ~0 ms cost.
                            prev = self._dxcam_last_frames.get(target)
                            if prev is not None and prev.shape[1] == mon.width and prev.shape[0] == mon.height:
                                frame = prev
                    except Exception:
                        # OutputDuplication lost (sleep, UAC, resolution change): reset and fall back to GDI.
                        old = self._dxcam_cameras.pop(target, None)
                        self._dxcam_last_frames.pop(target, None)
                        if old is not None:
                            try:
                                rel = getattr(old, "release", None)
                                if callable(rel):
                                    rel()
                            except Exception:
                                pass
                        self._dxcam_failed_until = time.monotonic() + 2.0
            if frame is not None:
                rx1 = left - mon.left
                ry1 = top - mon.top
                rx2 = rx1 + width
                ry2 = ry1 + height
                sub = (
                    frame
                    if (rx1 == 0 and ry1 == 0 and width == mon.width and height == mon.height)
                    else frame[ry1:ry2, rx1:rx2]
                )
                return sub, "dxgi"

        sct = self._get_mss()
        raw = sct.grab({"left": left, "top": top, "width": width, "height": height})
        arr = np.frombuffer(raw.bgra, dtype=np.uint8).reshape((raw.height, raw.width, 4))
        return arr, "gdi"

    def _grab_region_pil(
        self,
        left: int,
        top: int,
        width: int,
        height: int,
        monitors: list[MonitorInfo] | None = None,
        monitor_index: int | None = None,
        copy_buffer: bool = True,
    ) -> tuple[Image.Image, str]:
        """Grab a physical desktop region as an RGB PIL Image, returning (image, backend)."""
        sub, backend = self._grab_region_bgra(
            left, top, width, height, monitors=monitors, monitor_index=monitor_index
        )
        if not sub.flags["C_CONTIGUOUS"]:
            sub = np.ascontiguousarray(sub)
        h, w = sub.shape[0], sub.shape[1]
        if sub.ndim == 3 and sub.shape[2] == 4:
            img = Image.frombuffer("RGB", (w, h), sub, "raw", "BGRX", 0, 1)
            if copy_buffer:
                img = img.copy()
        else:
            img = Image.fromarray(sub, mode="RGB")
        return img, backend

    def _thumbnail_array(
        self,
        cs: CoordSpace,
        monitors: list[MonitorInfo] | None = None,
        size: tuple[int, int] = (96, 54),
        region: tuple[int, int, int, int] | None = None,
    ) -> np.ndarray:
        """Ultra-fast (<0.2 ms on DXGI) NumPy-strided luminance thumbnail without PIL."""
        if region is not None:
            rx, ry, rw, rh = region
            px1, py1 = canonical_to_physical(cs, rx, ry)
            px2, py2 = canonical_to_physical(cs, rx + rw - 1, ry + rh - 1)
            left = max(cs.origin_x, min(px1, px2))
            top = max(cs.origin_y, min(py1, py2))
            width = max(1, min(cs.origin_x + cs.physical_width - left, abs(px2 - px1) + int(round(cs.scale_x))))
            height = max(1, min(cs.origin_y + cs.physical_height - top, abs(py2 - py1) + int(round(cs.scale_y))))
        else:
            left, top, width, height = cs.origin_x, cs.origin_y, cs.physical_width, cs.physical_height

        arr, _ = self._grab_region_bgra(
            left, top, width, height, monitors=monitors, monitor_index=cs.monitor_index
        )
        sy = max(1, arr.shape[0] // max(1, size[1]))
        sx = max(1, arr.shape[1] // max(1, size[0]))
        # Green channel (index 1 in BGRA) is the highest-SNR fast luminance proxy
        return arr[::sy, ::sx, 1].astype(np.int16)

    def wait_for_settle(
        self,
        cs: CoordSpace,
        settle_ms: int = 150,
        wait_for_change: bool = False,
        timeout_ms: int = 1500,
        monitors: list[MonitorInfo] | None = None,
        before_thumb: np.ndarray | None = None,
    ) -> dict[str, object]:
        """Wait for the screen to settle (or poll at 60 Hz until pixels change then stabilize)."""
        t0 = time.perf_counter()
        if not wait_for_change:
            if settle_ms > 0:
                time.sleep(settle_ms / 1000.0)
            return {
                "waited_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "changed": None,
            }

        baseline = before_thumb
        if baseline is None:
            baseline = self._thumbnail_array(cs, monitors=monitors)

        deadline = t0 + max(timeout_ms, settle_ms, 50) / 1000.0
        changed = False
        prev = baseline
        while time.perf_counter() < deadline:
            time.sleep(0.016)
            cur = self._thumbnail_array(cs, monitors=monitors)
            if cur.shape == baseline.shape and float(np.mean(np.abs(cur - baseline))) >= 1.5:
                changed = True
                prev = cur
                break

        # Adaptive fast settle: wait up to settle_ms or return early once 1 consecutive frame is stable
        if changed and settle_ms > 0:
            settle_end = min(deadline, time.perf_counter() + min(settle_ms, 250) / 1000.0)
            while time.perf_counter() < settle_end:
                time.sleep(0.018)
                cur = self._thumbnail_array(cs, monitors=monitors)
                if cur.shape == prev.shape and float(np.mean(np.abs(cur - prev))) < 0.6:
                    break
                prev = cur
        elif settle_ms > 0:
            time.sleep(min(settle_ms, 120) / 1000.0)

        return {
            "waited_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "changed": changed,
        }

    def grab_thumbnail(
        self,
        cs: CoordSpace,
        monitors: list[MonitorInfo] | None = None,
        size: tuple[int, int] = (96, 54),
        region: tuple[int, int, int, int] | None = None,
    ) -> np.ndarray:
        """Capture a fast NumPy-strided grayscale thumbnail for pre/post action change detection."""
        return self._thumbnail_array(cs, monitors=monitors, size=size, region=region)

    def watch_screen_change(
        self,
        cs: CoordSpace,
        timeout_ms: int = 5000,
        poll_ms: int = 20,
        min_change_pct: float = 0.25,
        settle_after_change_ms: int = 80,
        monitors: list[MonitorInfo] | None = None,
        stop_check=None,
        region: tuple[int, int, int, int] | None = None,
        target_rgb: tuple[int, int, int] | None = None,
        color_tolerance: int = 24,
    ) -> dict[str, object]:
        """60 Hz zero-PIL DXGI watcher: triggers on pixel diff OR target RGB color match in optional ROI."""
        t0 = time.perf_counter()
        deadline = t0 + max(30, timeout_ms) / 1000.0
        poll_s = max(0.010, poll_ms / 1000.0)

        if region is not None:
            rx, ry, rw, rh = (
                max(0, int(region[0])),
                max(0, int(region[1])),
                max(1, int(region[2])),
                max(1, int(region[3])),
            )
            rw = min(rw, max(1, cs.canonical_width - rx))
            rh = min(rh, max(1, cs.canonical_height - ry))
            roi_canon = (rx, ry, rw, rh)
            px1, py1 = canonical_to_physical(cs, rx, ry)
            px2, py2 = canonical_to_physical(cs, rx + rw - 1, ry + rh - 1)
            left = max(cs.origin_x, min(px1, px2))
            top = max(cs.origin_y, min(py1, py2))
            phys_w = max(1, min(cs.origin_x + cs.physical_width - left, abs(px2 - px1) + int(round(cs.scale_x))))
            phys_h = max(1, min(cs.origin_y + cs.physical_height - top, abs(py2 - py1) + int(round(cs.scale_y))))
        else:
            roi_canon = (0, 0, cs.canonical_width, cs.canonical_height)
            left, top, phys_w, phys_h = cs.origin_x, cs.origin_y, cs.physical_width, cs.physical_height

        # Target stride grid (~160x90 max) for sub-millisecond NumPy evaluation
        sy = max(1, phys_h // 90)
        sx = max(1, phys_w // 160)

        def _sample_bgra() -> np.ndarray:
            arr, _ = self._grab_region_bgra(
                left, top, phys_w, phys_h, monitors=monitors, monitor_index=cs.monitor_index
            )
            return arr[::sy, ::sx]

        baseline_g: np.ndarray | None = None
        if target_rgb is None:
            baseline_g = _sample_bgra()[:, :, 1].astype(np.int16)

        changed = False
        change_pct = 0.0
        changed_rect: dict[str, int] | None = None
        match_center: dict[str, int] | None = None
        interrupted_by: str | None = None

        while True:
            if stop_check is not None:
                reason = stop_check()
                if reason is not None:
                    interrupted_by = str(reason)
                    break

            sample = _sample_bgra()
            sh, sw = sample.shape[0], sample.shape[1]

            if target_rgb is not None:
                tr, tg, tb = target_rgb
                tol = max(1, int(color_tolerance))
                # BGRA channel order: B=0, G=1, R=2
                mask = (
                    (np.abs(sample[:, :, 2].astype(np.int16) - tr) <= tol)
                    & (np.abs(sample[:, :, 1].astype(np.int16) - tg) <= tol)
                    & (np.abs(sample[:, :, 0].astype(np.int16) - tb) <= tol)
                )
            else:
                cur_g = sample[:, :, 1].astype(np.int16)
                if baseline_g is None or cur_g.shape != baseline_g.shape:
                    baseline_g = cur_g
                    mask = np.zeros_like(cur_g, dtype=bool)
                else:
                    mask = np.abs(cur_g - baseline_g) >= 12

            pct = float(np.mean(mask) * 100.0)
            if pct >= min_change_pct:
                changed = True
                change_pct = round(pct, 3)
                ys, xs = np.where(mask)
                if len(xs) > 0 and len(ys) > 0:
                    ox, oy, ow, oh = roi_canon
                    x1 = ox + int(math.floor(int(xs.min()) * ow / float(max(1, sw))))
                    y1 = oy + int(math.floor(int(ys.min()) * oh / float(max(1, sh))))
                    x2 = ox + int(math.ceil((int(xs.max()) + 1) * ow / float(max(1, sw))))
                    y2 = oy + int(math.ceil((int(ys.max()) + 1) * oh / float(max(1, sh))))
                    cx = ox + int(round(float(np.mean(xs)) * ow / float(max(1, sw))))
                    cy = oy + int(round(float(np.mean(ys)) * oh / float(max(1, sh))))
                    changed_rect = {
                        "x": max(0, x1),
                        "y": max(0, y1),
                        "width": max(1, min(cs.canonical_width, x2) - max(0, x1)),
                        "height": max(1, min(cs.canonical_height, y2) - max(0, y1)),
                    }
                    match_center = {
                        "x": max(0, min(cs.canonical_width - 1, cx)),
                        "y": max(0, min(cs.canonical_height - 1, cy)),
                    }
                if settle_after_change_ms > 0:
                    time.sleep(min(settle_after_change_ms, 1000) / 1000.0)
                break

            if time.perf_counter() >= deadline:
                break
            time.sleep(poll_s)

        out: dict[str, object] = {
            "changed": changed,
            "change_pct": change_pct,
            "changed_rect": changed_rect,
            "match_center": match_center,
            "waited_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "interrupted_by": interrupted_by,
        }
        return out

    def capture_screenshot(
        self,
        cs: CoordSpace,
        monitors: list[MonitorInfo] | None = None,
        fmt: ImageFormat = DEFAULT_IMAGE_FORMAT,
        quality: int = 82,
        include_cursor: bool = True,
        cursor_canonical: tuple[int, int] | None = None,
        grid: int = 0,
        mark_x: int | None = None,
        mark_y: int | None = None,
        diff_only: bool = False,
        diff_key: str | None = None,
        diff_context: str | None = None,
        redact_rects: list[tuple[int, int, int, int, str]] | None = None,
        som_elements: list[dict[str, Any]] | None = None,
        som_max: int = 60,
    ) -> tuple[CapturedFrame, dict[str, object]] | CapturedFrame:
        """Capture the target CoordSpace, resize quickly to canonical dimensions, redact, annotate, and encode."""
        t0 = time.perf_counter()
        needs_resize = (cs.physical_width, cs.physical_height) != (cs.canonical_width, cs.canonical_height)
        needs_draw = bool(
            redact_rects
            or som_elements
            or (grid and grid >= 20)
            or (include_cursor and cursor_canonical is not None)
            or (mark_x is not None and mark_y is not None)
        )
        img, backend = self._grab_region_pil(
            cs.origin_x,
            cs.origin_y,
            cs.physical_width,
            cs.physical_height,
            monitors=monitors,
            monitor_index=cs.monitor_index,
            copy_buffer=(not needs_resize and needs_draw),
        )
        if img.size != (cs.canonical_width, cs.canonical_height):
            img = img.resize(
                (cs.canonical_width, cs.canonical_height), Image.Resampling.BILINEAR
            )
        t_cap = time.perf_counter()

        # Redact sensitive apps BEFORE diffing, annotating, or encoding
        if redact_rects:
            mask_excluded_regions(img, redact_rects)

        som_marks: list[dict[str, Any]] | None = None
        if som_elements:
            som_marks = draw_som_marks(
                img,
                som_elements,
                max_marks=som_max,
                redact_rects=redact_rects,
            )

        if grid and grid >= 20:
            _draw_grid(img, spacing=grid)
        if include_cursor and cursor_canonical is not None:
            _draw_cursor_marker(img, cursor_canonical[0], cursor_canonical[1])
        if mark_x is not None and mark_y is not None:
            _draw_target_mark(img, mark_x, mark_y)

        diff_meta: dict[str, object] | None = None
        if (diff_key is not None or diff_only) and not som_elements:
            key = diff_key or f"desktop:{cs.monitor_index}:{cs.canonical_width}x{cs.canonical_height}"
            img, diff_meta = self.apply_diff_crop(
                key, img, diff_only=diff_only, context_id=diff_context
            )

        data, mime = encode_image(img, fmt=fmt, quality=quality)
        t_enc = time.perf_counter()

        frame = CapturedFrame(
            data=data,
            mime_type=mime,
            format=fmt,
            width=img.width,
            height=img.height,
            backend=backend,
            capture_ms=round((t_cap - t0) * 1000.0, 2),
            encode_ms=round((t_enc - t_cap) * 1000.0, 2),
        )
        if som_marks is not None:
            out_meta: dict[str, object] = dict(diff_meta or {})
            out_meta["som_marks"] = som_marks
            return frame, out_meta
        if diff_meta is not None:
            return frame, diff_meta
        return frame

    def capture_zoom(
        self,
        cs: CoordSpace,
        x: int,
        y: int,
        width: int,
        height: int,
        monitors: list[MonitorInfo] | None = None,
        fmt: ImageFormat = DEFAULT_IMAGE_FORMAT,
        quality: int = 88,
        max_dim: int = 1280,
        redact_rects: list[tuple[int, int, int, int, str]] | None = None,
    ) -> tuple[CapturedFrame, dict[str, int]]:
        """Capture a native-resolution physical crop corresponding to a canonical rectangle."""
        t0 = time.perf_counter()
        px1, py1 = canonical_to_physical(cs, x, y)
        px2, py2 = canonical_to_physical(cs, x + width - 1, y + height - 1)
        phys_left = min(px1, px2)
        phys_top = min(py1, py2)
        phys_w = max(1, abs(px2 - px1) + int(round(cs.scale_x)))
        phys_h = max(1, abs(py2 - py1) + int(round(cs.scale_y)))

        # Clamp within CoordSpace physical bounds
        max_right = cs.origin_x + cs.physical_width
        max_bottom = cs.origin_y + cs.physical_height
        phys_w = min(phys_w, max_right - phys_left)
        phys_h = min(phys_h, max_bottom - phys_top)

        img, backend = self._grab_region_pil(
            phys_left,
            phys_top,
            phys_w,
            phys_h,
            monitors=monitors,
            monitor_index=cs.monitor_index,
        )
        if max_dim > 0 and max(img.width, img.height) > max_dim:
            scale = max_dim / float(max(img.width, img.height))
            img = img.resize(
                (max(1, int(round(img.width * scale))), max(1, int(round(img.height * scale)))),
                Image.Resampling.LANCZOS,
            )
        if redact_rects:
            # Map canonical redaction rects into cropped image pixel coordinates
            sx = img.width / float(max(1, width))
            sy = img.height / float(max(1, height))
            mapped: list[tuple[int, int, int, int, str]] = []
            for rx, ry, rw, rh, lbl in redact_rects:
                mx1 = int(round((rx - x) * sx))
                my1 = int(round((ry - y) * sy))
                mw = int(round(rw * sx))
                mh = int(round(rh * sy))
                mapped.append((mx1, my1, mw, mh, lbl))
            mask_excluded_regions(img, mapped)
        t_cap = time.perf_counter()
        data, mime = encode_image(img, fmt=fmt, quality=quality)
        t_enc = time.perf_counter()

        frame = CapturedFrame(
            data=data,
            mime_type=mime,
            format=fmt,
            width=img.width,
            height=img.height,
            backend=backend,
            capture_ms=round((t_cap - t0) * 1000.0, 2),
            encode_ms=round((t_enc - t_cap) * 1000.0, 2),
        )
        crop_meta = {
            "canonical_x": x,
            "canonical_y": y,
            "canonical_width": width,
            "canonical_height": height,
            "physical_x": phys_left,
            "physical_y": phys_top,
            "physical_width": phys_w,
            "physical_height": phys_h,
            "image_width": img.width,
            "image_height": img.height,
        }
        return frame, crop_meta

    def apply_diff_crop(
        self,
        cache_key: str,
        img: Image.Image,
        diff_only: bool = False,
        pad: int = 28,
        threshold: int = 12,
        max_area_ratio: float = 0.68,
        context_id: str | None = None,
    ) -> tuple[Image.Image, dict[str, object]]:
        """Update the cached thumbnail for cache_key and optionally crop img to only the changed region.

        When ``context_id`` (e.g. foreground HWND or browser URL) changes from the previous
        frame, automatically falls back to returning the full frame so diff cropping never
        clips across unrelated windows or page navigations.
        """
        thumb_w, thumb_h = 160, 90
        cur_thumb = np.asarray(
            img.resize((thumb_w, thumb_h), Image.Resampling.BILINEAR).convert("L"),
            dtype=np.int16,
        )
        with self._lock:
            prev_thumb = self._diff_thumbs.get(cache_key)
            prev_ctx = self._diff_contexts.get(cache_key)
            self._diff_thumbs[cache_key] = cur_thumb
            if context_id is not None:
                self._diff_contexts[cache_key] = context_id
            else:
                self._diff_contexts.pop(cache_key, None)
            if len(self._diff_thumbs) > 64:
                oldest = next(iter(self._diff_thumbs))
                if oldest != cache_key:
                    self._diff_thumbs.pop(oldest, None)
                    self._diff_contexts.pop(oldest, None)

        full_w, full_h = img.size
        if (
            diff_only
            and context_id is not None
            and prev_ctx is not None
            and prev_ctx != context_id
        ):
            return img, {
                "diff_applied": False,
                "reason": "context_changed",
                "previous_context": prev_ctx,
                "context": context_id,
                "full_width": full_w,
                "full_height": full_h,
            }
        if not diff_only or prev_thumb is None or prev_thumb.shape != cur_thumb.shape:
            return img, {
                "diff_applied": False,
                "reason": "baseline" if diff_only else "disabled",
                "full_width": full_w,
                "full_height": full_h,
            }

        mask = np.abs(cur_thumb - prev_thumb) >= threshold
        changed_pct = float(np.mean(mask) * 100.0)
        if changed_pct < 0.02:
            return img, {
                "diff_applied": False,
                "unchanged": True,
                "changed_pct": round(changed_pct, 3),
                "full_width": full_w,
                "full_height": full_h,
            }

        ys, xs = np.where(mask)
        x1 = max(0, int(math.floor(int(xs.min()) * full_w / float(thumb_w))) - pad)
        y1 = max(0, int(math.floor(int(ys.min()) * full_h / float(thumb_h))) - pad)
        x2 = min(full_w, int(math.ceil((int(xs.max()) + 1) * full_w / float(thumb_w))) + pad)
        y2 = min(full_h, int(math.ceil((int(ys.max()) + 1) * full_h / float(thumb_h))) + pad)

        # Ensure a readable minimum window around tiny edits (e.g. a single digit or caret)
        min_side = 96
        if x2 - x1 < min_side:
            cx = (x1 + x2) // 2
            x1 = max(0, cx - min_side // 2)
            x2 = min(full_w, x1 + min_side)
        if y2 - y1 < min_side:
            cy = (y1 + y2) // 2
            y1 = max(0, cy - min_side // 2)
            y2 = min(full_h, y1 + min_side)

        cw, ch = max(1, x2 - x1), max(1, y2 - y1)
        area_ratio = (cw * ch) / float(max(1, full_w * full_h))
        if area_ratio > max_area_ratio:
            return img, {
                "diff_applied": False,
                "unchanged": False,
                "reason": "large_change",
                "changed_pct": round(changed_pct, 2),
                "area_ratio": round(area_ratio, 3),
                "full_width": full_w,
                "full_height": full_h,
            }

        cropped = img.crop((x1, y1, x2, y2))
        return cropped, {
            "diff_applied": True,
            "unchanged": False,
            "changed_pct": round(changed_pct, 2),
            "area_ratio": round(area_ratio, 3),
            "crop_rect": {"x": x1, "y": y1, "width": cw, "height": ch},
            "full_width": full_w,
            "full_height": full_h,
        }


def encode_image(
    img: Image.Image, fmt: ImageFormat = DEFAULT_IMAGE_FORMAT, quality: int = 82
) -> tuple[bytes, str]:
    """Encode a PIL Image to JPEG, WebP, or PNG bytes."""
    buf = io.BytesIO()
    q = max(1, min(100, int(quality)))
    if fmt == "png":
        img.save(buf, format="PNG", optimize=False, compress_level=3)
    elif fmt == "webp":
        img.save(buf, format="WEBP", quality=q, method=1)
    else:
        fmt = "jpeg"
        if img.mode != "RGB":
            img = img.convert("RGB")
        img.save(buf, format="JPEG", quality=q, optimize=False)
    return buf.getvalue(), MIME_TYPES[fmt]


def _draw_cursor_marker(img: Image.Image, cx: int, cy: int) -> None:
    if cx < 0 or cy < 0 or cx >= img.width or cy >= img.height:
        return
    draw = ImageDraw.Draw(img)
    r = 7
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(0, 0, 0), width=3)
    draw.ellipse((cx - r + 1, cy - r + 1, cx + r - 1, cy + r - 1), outline=(255, 64, 64), width=2)
    draw.ellipse((cx - 2, cy - 2, cx + 2, cy + 2), fill=(255, 64, 64))


def _draw_target_mark(img: Image.Image, mx: int, my: int) -> None:
    if mx < 0 or my < 0 or mx >= img.width or my >= img.height:
        return
    draw = ImageDraw.Draw(img)
    arm = 14
    draw.line((mx - arm, my, mx + arm, my), fill=(0, 255, 160), width=2)
    draw.line((mx, my - arm, mx, my + arm), fill=(0, 255, 160), width=2)
    draw.ellipse((mx - 5, my - 5, mx + 5, my + 5), outline=(0, 0, 0), width=2)


def _draw_grid(img: Image.Image, spacing: int = 100) -> None:
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    line_color = (0, 220, 255, 70)
    text_bg = (0, 0, 0, 140)
    text_fg = (0, 240, 255, 220)

    for x in range(spacing, img.width, spacing):
        draw.line((x, 0, x, img.height), fill=line_color, width=1)
        draw.rectangle((x + 2, 2, x + 36, 15), fill=text_bg)
        draw.text((x + 4, 3), str(x), fill=text_fg)

    for y in range(spacing, img.height, spacing):
        draw.line((0, y, img.width, y), fill=line_color, width=1)
        draw.rectangle((2, y + 2, 36, y + 15), fill=text_bg)
        draw.text((4, y + 3), str(y), fill=text_fg)

    composited = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
    img.paste(composited)
