"""Zero-cursor-steal high-speed background browser engine via Chrome DevTools Protocol (CDP).

Drives the user's installed Google Chrome or Microsoft Edge in an isolated persistent profile
(headless by default, or optional visible background window) with:
- Dedicated background WebSocket reader thread + command pipelining (~2-5 ms per click)
- Push-based ``Page.startScreencast`` live video stream for zero-overhead PiP preview
- Batched ``act_batch()`` execution (up to 200 actions in one MCP round-trip)
- Frame-accurate ``wait_for`` via in-page MutationObserver / requestAnimationFrame (<16 ms)
- Local trusted-input ``reflex()`` loop for sub-15 ms real-time reactions without LLM round-trips
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any, Literal

import httpx
from PIL import Image

from .browser_installer import (
    auto_install_enabled,
    find_managed_browser_executable,
    install_managed_browser,
    is_headless_shell_executable,
)
from .capture import CapturedFrame, ImageFormat, MIME_TYPES, draw_som_marks, encode_image
from .job_object import assign_child_to_job

BrowserActionKind = Literal[
    "click",
    "double_click",
    "move",
    "drag",
    "scroll",
    "type",
    "keypress",
    "wait",
    "wait_for",
    "if_exists",
    "wait_and_click",
    "fill_form",
    "navigate",
    "back",
    "forward",
    "reload",
    "eval_js",
]

BROWSER_CANDIDATES: list[str] = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
    r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
]

_VK_MAP: dict[str, int] = {
    "Enter": 13,
    "Escape": 27,
    "Tab": 9,
    "Backspace": 8,
    "Delete": 46,
    "ArrowDown": 40,
    "ArrowUp": 38,
    "ArrowLeft": 37,
    "ArrowRight": 39,
    "Home": 36,
    "End": 35,
    "PageUp": 33,
    "PageDown": 34,
    " ": 32,
    "Space": 32,
}

_MOD_BIT_MAP: dict[str, int] = {
    "alt": 1,
    "ctrl": 2,
    "control": 2,
    "meta": 4,
    "cmd": 4,
    "shift": 8,
}

_DOM_EXTRACT_JS = r"""
((maxEl) => {
  const vw = window.innerWidth, vh = window.innerHeight;
  const sel = 'a[href],button,input,textarea,select,[role="button"],[role="link"],[role="textbox"],[role="tab"],[role="menuitem"],[contenteditable="true"]';
  const nodes = Array.from(document.querySelectorAll(sel));
  const out = [];
  const cssPath = (el) => {
    if (el.id) return '#' + CSS.escape(el.id);
    const parts = [];
    let cur = el;
    while (cur && cur.nodeType === 1 && parts.length < 4) {
      let part = cur.tagName.toLowerCase();
      const name = cur.getAttribute('name');
      const aria = cur.getAttribute('aria-label');
      if (name) { part += `[name="${name.replace(/"/g, '\\"')}"]`; parts.unshift(part); break; }
      if (aria && aria.length < 40) { part += `[aria-label="${aria.replace(/"/g, '\\"')}"]`; parts.unshift(part); break; }
      const sibs = cur.parentElement ? Array.from(cur.parentElement.children).filter(c => c.tagName === cur.tagName) : [];
      if (sibs.length > 1) part += `:nth-of-type(${sibs.indexOf(cur) + 1})`;
      parts.unshift(part);
      cur = cur.parentElement;
    }
    return parts.join(' > ');
  };
  for (const el of nodes) {
    if (out.length >= maxEl) break;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    if (r.bottom < 0 || r.top > vh || r.right < 0 || r.left > vw) continue;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || parseFloat(style.opacity) === 0) continue;
    const text = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.value || '').trim().replace(/\s+/g, ' ').slice(0, 100);
    const item = {
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type') || el.getAttribute('role') || '',
      text,
      selector: cssPath(el),
      rect: {
        x: Math.round(r.left),
        y: Math.round(r.top),
        width: Math.round(r.width),
        height: Math.round(r.height),
        center: { x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) }
      }
    };
    if (el.href) item.href = String(el.href).slice(0, 140);
    out.push(item);
  }
  return {
    url: location.href,
    title: document.title,
    viewport: { width: vw, height: vh },
    scroll: { x: Math.round(window.scrollX), y: Math.round(window.scrollY) },
    count: out.length,
    elements: out
  };
})
"""

_WAIT_FOR_JS = r"""
((opts) => new Promise((resolve) => {
  const timeoutMs = Math.max(50, Math.min(30000, opts.timeout_ms || 5000));
  const t0 = performance.now();
  let done = false;
  let observer = null;
  let rafId = null;
  let timerId = null;

  const finish = (matched, detail) => {
    if (done) return;
    done = true;
    if (observer) { try { observer.disconnect(); } catch (e) {} }
    if (rafId !== null) { try { cancelAnimationFrame(rafId); } catch (e) {} }
    if (timerId !== null) { clearTimeout(timerId); }
    resolve({
      matched: !!matched,
      elapsed_ms: Math.round(performance.now() - t0),
      url: location.href,
      title: document.title,
      detail: detail ?? null
    });
  };

  const check = () => {
    try {
      if (opts.url_contains && !location.href.includes(opts.url_contains)) {
        return false;
      }
      if (opts.selector) {
        const el = document.querySelector(opts.selector);
        if (!el) return false;
        const r = el.getBoundingClientRect();
        const st = window.getComputedStyle(el);
        if (r.width < 1 || r.height < 1 || st.display === 'none' || st.visibility === 'hidden') return false;
        if (!opts.text && !opts.js) {
          finish(true, {
            x: Math.round(r.left + r.width / 2),
            y: Math.round(r.top + r.height / 2),
            width: Math.round(r.width),
            height: Math.round(r.height),
            text: (el.innerText || '').trim().slice(0, 80)
          });
          return true;
        }
      }
      if (opts.text) {
        const hay = (document.body ? document.body.innerText : '') || '';
        if (!hay.includes(opts.text)) return false;
        if (!opts.js) {
          finish(true, { text: opts.text });
          return true;
        }
      }
      if (opts.js) {
        const val = (new Function('return (' + opts.js + ')'))();
        if (!val) return false;
        finish(true, typeof val === 'object' ? val : { value: val });
        return true;
      }
      if (opts.url_contains) {
        finish(true, { url: location.href });
        return true;
      }
      return false;
    } catch (e) {
      return false;
    }
  };

  if (check()) return;

  try {
    observer = new MutationObserver(() => { check(); });
    observer.observe(document.documentElement || document, {
      childList: true, subtree: true, attributes: true, characterData: true
    });
  } catch (e) {}

  const tick = () => {
    if (done) return;
    if (!check()) {
      rafId = requestAnimationFrame(tick);
    }
  };
  rafId = requestAnimationFrame(tick);
  timerId = setTimeout(() => finish(false, null), timeoutMs);
}))
"""


_SAFE_REFLEX_ACTIONS = frozenset(
    {"click", "double_click", "move", "drag", "scroll", "type", "keypress", "wait"}
)


def _validate_browser_url(url: str) -> str:
    """Validate browser navigation URLs (allow http/https, about:blank, and data:text/html; block file/chrome/js)."""
    cleaned = str(url or "").strip()
    if not cleaned:
        raise ValueError("URL cannot be empty.")
    lower = cleaned.lower()
    if lower == "about:blank" or lower.startswith(("http://", "https://", "data:text/html")):
        return cleaned
    raise ValueError(
        f"Blocked browser URL scheme in {cleaned!r}. Allowed: http://, https://, about:blank, data:text/html."
    )


def find_browser_executable() -> str | None:
    """Locate a compatible Chromium browser across Windows, macOS, and Linux.

    Discovery order:
      1. ``PRISMDESK_BROWSER_PATH`` explicit override
      2. Installed system browser (Chrome, Edge, Brave, Chromium) — 0 MB download
      3. Optional PrismDesk managed browser (``chrome-headless-shell`` or Chrome for Testing)
    """
    override = os.environ.get("PRISMDESK_BROWSER_PATH", "").strip()
    if override and os.path.isfile(override):
        return override

    candidates: list[str] = []
    if sys.platform == "win32":
        candidates.extend(BROWSER_CANDIDATES)
        local_app = os.environ.get("LOCALAPPDATA") or ""
        if local_app:
            candidates.append(os.path.join(local_app, "Google", "Chrome", "Application", "chrome.exe"))
            candidates.append(os.path.join(local_app, "Microsoft", "Edge", "Application", "msedge.exe"))
            candidates.append(os.path.join(local_app, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"))
    elif sys.platform == "darwin":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ])

    for path in candidates:
        if os.path.exists(path):
            return path
    for name in (
        "chrome",
        "google-chrome",
        "google-chrome-stable",
        "msedge",
        "microsoft-edge",
        "chromium",
        "chromium-browser",
        "brave",
        "brave-browser",
    ):
        found = shutil.which(name)
        if found:
            return found

    managed = find_managed_browser_executable()
    if managed:
        return managed
    return None


def ensure_browser_executable(*, auto_install: bool | None = None) -> str:
    """Return a Chromium executable path, optionally installing lightweight ``chrome-headless-shell`` only if none exists."""
    exe = find_browser_executable()
    if exe:
        return exe
    allow = auto_install_enabled() if auto_install is None else bool(auto_install)
    if allow:
        res = install_managed_browser()
        installed = str(res.get("executable") or "").strip()
        if installed and os.path.isfile(installed):
            return installed
    raise RuntimeError(
        "No compatible Chromium browser found. Run `prismdesk install-browser` to install the lightweight "
        "chrome-headless-shell fallback (or install Google Chrome / Microsoft Edge / Brave)."
    )


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _default_profile_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    path = os.path.join(base, "PrismDesk", "cdp_profile")
    os.makedirs(path, exist_ok=True)
    return path


def _session_profile_dir(session_id: str) -> str:
    """Return an isolated persistent Chromium user-data-dir for ``session_id``."""
    sid = (session_id or "default").strip() or "default"
    if sid == "default":
        return _default_profile_dir()
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", sid).strip("._-") or "session"
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    path = os.path.join(base, "PrismDesk", "cdp_profiles", safe[:64])
    os.makedirs(path, exist_ok=True)
    return path


def _modifier_mask(modifiers: list[str] | None) -> int:
    mask = 0
    for m in modifiers or []:
        mask |= _MOD_BIT_MAP.get(str(m).strip().lower(), 0)
    return mask


class _PendingCall:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: dict[str, Any] | None = None
        self.error: Any = None


class BackgroundBrowserCDP:
    """Thread-safe zero-interference Chromium/Edge CDP controller with live screencast & batching."""

    def __init__(
        self,
        profile_dir: str | None = None,
        on_screencast_frame: Callable[[bytes, dict[str, Any]], None] | None = None,
        session_id: str = "default",
        on_virtual_cursor: Callable[[str, int, int, bool, str], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, _PendingCall] = {}

        self._session_id: str = (session_id or "default").strip() or "default"
        self._profile_dir = profile_dir or _session_profile_dir(self._session_id)
        self._ephemeral_profile_dir: str | None = None
        self._on_screencast_frame = on_screencast_frame
        self._on_virtual_cursor = on_virtual_cursor
        self._proc: subprocess.Popen[bytes] | None = None
        self._port: int = 0
        self._headless: bool = True
        self._window_rect: tuple[int, int, int, int] | None = None
        self._viewport_transform: tuple[float, float, float] | None = None
        self._viewport_transform_ts: float = 0.0
        self._ws = None
        self._ws_ctx = None
        self._ws_url: str | None = None
        self._reader_thread: threading.Thread | None = None
        self._reader_stop = threading.Event()
        self._msg_id: int = 0
        self._viewport: tuple[int, int] = (1280, 800)
        self._ready: bool = False
        self._screencast_active: bool = False
        self._cached_url: str = ""
        self._cached_title: str = ""
        self._last_cursor_xy: tuple[int, int] | None = None
        self._last_click_ts: float = 0.0

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def headless(self) -> bool:
        return self._headless

    @property
    def window_rect(self) -> tuple[int, int, int, int] | None:
        return self._window_rect

    def set_virtual_cursor_callback(
        self, cb: Callable[[str, int, int, bool, str], None] | None
    ) -> None:
        """Attach a callback notified with (session_id, screen_x, screen_y, clicked, button) for visible sessions."""
        self._on_virtual_cursor = cb

    def session_info(self) -> dict[str, Any]:
        return {
            "session_id": self._session_id,
            "running": self.is_running,
            "headless": self._headless,
            "url": self._cached_url,
            "title": self._cached_title,
            "viewport": {"width": self._viewport[0], "height": self._viewport[1]},
            "window_rect": list(self._window_rect) if self._window_rect else None,
            "screencast": self._screencast_active,
        }

    def set_screencast_callback(
        self, cb: Callable[[bytes, dict[str, Any]], None] | None
    ) -> None:
        """Attach or replace the push-based live screencast frame callback (e.g. PiP viewport)."""
        self._on_screencast_frame = cb
        if cb is not None and self.is_running and not self._screencast_active:
            try:
                with self._lock:
                    self._start_screencast_unlocked()
            except Exception:
                pass

    @property
    def is_running(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        if self._ready and self._port > 0:
            try:
                r = httpx.get(f"http://127.0.0.1:{self._port}/json/version", timeout=0.35)
                if r.status_code == 200:
                    return True
            except Exception:
                pass
            self._ready = False
        return False

    @property
    def screencast_active(self) -> bool:
        return self._screencast_active

    @property
    def cached_meta(self) -> dict[str, Any]:
        return {
            "url": self._cached_url,
            "title": self._cached_title,
            "viewport": {"width": self._viewport[0], "height": self._viewport[1]},
        }

    def _fail_all_pending(self, exc: Exception) -> None:
        with self._pending_lock:
            items = list(self._pending.values())
            self._pending.clear()
        for pc in items:
            pc.error = str(exc)
            pc.event.set()

    def _close_ws(self) -> None:
        self._screencast_active = False
        self._reader_stop.set()
        ws = self._ws
        ctx = self._ws_ctx
        self._ws = None
        self._ws_ctx = None
        self._ws_url = None
        if ctx is not None:
            try:
                ctx.__exit__(None, None, None)
            except Exception:
                pass
        elif ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        rt = self._reader_thread
        self._reader_thread = None
        if rt is not None and rt.is_alive() and rt is not threading.current_thread():
            rt.join(timeout=1.0)
        self._fail_all_pending(RuntimeError("CDP websocket closed."))

    def _ws_send_fire_and_forget(self, method: str, params: dict[str, Any] | None = None) -> int:
        """Send a CDP command without waiting for its reply (for pipelining & screencast acks)."""
        ws = self._ws
        if ws is None:
            raise RuntimeError("CDP websocket is not connected.")
        with self._send_lock:
            self._msg_id += 1
            mid = self._msg_id
            payload = json.dumps({"id": mid, "method": method, "params": params or {}})
            ws.send(payload)
            return mid

    def _reader_loop(self, ws: Any) -> None:
        """Background WebSocket reader routing command replies and live Page.screencastFrame events."""
        try:
            while not self._reader_stop.is_set() and self._ws is ws:
                try:
                    raw = ws.recv(timeout=0.5)
                except TimeoutError:
                    continue
                except Exception as exc:
                    if not self._reader_stop.is_set() and self._ws is ws:
                        self._fail_all_pending(exc)
                    break
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue

                mid = msg.get("id")
                if mid is not None:
                    with self._pending_lock:
                        pc = self._pending.pop(int(mid), None)
                    if pc is not None:
                        if "error" in msg:
                            pc.error = msg["error"]
                        else:
                            pc.result = msg.get("result") or {}
                        pc.event.set()
                    continue

                method = msg.get("method")
                params = msg.get("params") or {}
                if method == "Page.screencastFrame":
                    sid = params.get("sessionId")
                    if sid is not None:
                        try:
                            self._ws_send_fire_and_forget(
                                "Page.screencastFrameAck", {"sessionId": sid}
                            )
                        except Exception:
                            pass
                    cb = self._on_screencast_frame
                    b64 = params.get("data")
                    if cb is not None and b64:
                        try:
                            jpeg_bytes = base64.b64decode(b64)
                            md = params.get("metadata") or {}
                            w = int(md.get("deviceWidth") or self._viewport[0])
                            h = int(md.get("deviceHeight") or self._viewport[1])
                            clicked = (time.monotonic() - self._last_click_ts) < 0.28
                            cb(
                                jpeg_bytes,
                                {
                                    "url": self._cached_url,
                                    "title": self._cached_title,
                                    "source_size": (w, h),
                                    "cursor_xy": self._last_cursor_xy,
                                    "clicked": clicked,
                                },
                            )
                        except Exception:
                            pass
                elif method == "Page.frameNavigated":
                    fr = params.get("frame") or {}
                    if not fr.get("parentId") and fr.get("url"):
                        self._cached_url = str(fr["url"])
                elif method == "Page.navigatedWithinDocument":
                    if params.get("url"):
                        self._cached_url = str(params["url"])
        finally:
            if self._ws is ws:
                self._ws = None
                self._ws_ctx = None
                self._ws_url = None
                self._screencast_active = False

    def _ensure_started(
        self,
        headless: bool = True,
        width: int = 1280,
        height: int = 800,
        window_rect: tuple[int, int, int, int] | None = None,
    ) -> None:
        if self.is_running:
            if window_rect is not None and not self._headless:
                self._window_rect = (
                    int(window_rect[0]),
                    int(window_rect[1]),
                    max(320, int(window_rect[2])),
                    max(240, int(window_rect[3])),
                )
                self._viewport_transform = None
                self._apply_window_bounds_unlocked(self._window_rect)
            return
        exe = ensure_browser_executable()
        is_headless_shell = is_headless_shell_executable(exe)
        effective_headless = True if is_headless_shell else headless

        norm_rect: tuple[int, int, int, int] | None = None
        if window_rect is not None:
            norm_rect = (
                int(window_rect[0]),
                int(window_rect[1]),
                max(320, int(window_rect[2])),
                max(240, int(window_rect[3])),
            )
            width, height = norm_rect[2], norm_rect[3]

        for attempt in range(2):
            self._port = _find_free_port()
            self._headless = effective_headless
            self._window_rect = norm_rect if not effective_headless else None
            self._viewport_transform = None
            self._viewport = (max(320, int(width)), max(240, int(height)))

            args = [
                exe,
                f"--remote-debugging-port={self._port}",
                f"--user-data-dir={self._profile_dir}",
                f"--window-size={self._viewport[0]},{self._viewport[1]}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-sync",
                "--disable-default-apps",
                "--disable-component-update",
                "--metrics-recording-only",
                "--no-pings",
                "--disable-background-networking",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
                "--mute-audio",
            ]
            if norm_rect is not None and not effective_headless:
                args.append(f"--window-position={norm_rect[0]},{norm_rect[1]}")
            if sys.platform.startswith("linux"):
                args.append("--disable-dev-shm-usage")
                if os.environ.get("PRISMDESK_CDP_NO_SANDBOX", "").strip() == "1":
                    args.append("--no-sandbox")
            if effective_headless and (sys.platform.startswith("linux") or os.environ.get("CI")):
                args.append("--disable-gpu")
            if os.environ.get("PRISMDESK_CDP_ALLOW_ELEVATED", "").strip() == "1":
                args.append("--do-not-de-elevate")
            if effective_headless and not is_headless_shell:
                args.append("--headless=new")
            args.append("about:blank")

            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._proc = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            assign_child_to_job(self._proc)

            # Wait for DevTools HTTP endpoint (tolerate exit code 0 when Chromium de-elevates)
            deadline = time.monotonic() + 25.0
            ready = False
            profile_busy = False
            while time.monotonic() < deadline:
                rc = self._proc.poll()
                if rc is not None and rc != 0:
                    if rc == 21 and attempt == 0:
                        # Chrome RESULT_CODE_PROFILE_IN_USE (e.g. another AI client holds cdp_profile)
                        profile_busy = True
                        break
                    raise RuntimeError(f"Background browser exited on startup (code {rc}).")
                try:
                    r = httpx.get(f"http://127.0.0.1:{self._port}/json/version", timeout=0.5)
                    if r.status_code == 200:
                        ready = True
                        break
                except Exception:
                    time.sleep(0.08)
            if ready:
                break
            if profile_busy:
                alt = f"{self._profile_dir}_{os.getpid()}"
                os.makedirs(alt, exist_ok=True)
                self._profile_dir = alt
                self._ephemeral_profile_dir = alt
                continue
            self._cleanup_after_failed_start()
            raise RuntimeError("Timed out waiting for background browser DevTools endpoint.")

        try:
            self._attach_active_page()
            self._ready = True
        except Exception:
            self._cleanup_after_failed_start()
            raise

    def _cleanup_after_failed_start(self) -> None:
        self._close_ws()
        proc = self._proc
        self._proc = None
        self._port = 0
        self._ready = False
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _list_pages_http(self) -> list[dict[str, Any]]:
        r = httpx.get(f"http://127.0.0.1:{self._port}/json/list", timeout=2.0)
        r.raise_for_status()
        return [t for t in r.json() if t.get("type") == "page"]

    def _start_screencast_unlocked(self, quality: int = 68, max_width: int = 960, max_height: int = 640) -> None:
        if self._on_screencast_frame is None or self._ws is None:
            return
        try:
            self._cdp_unlocked(
                "Page.startScreencast",
                {
                    "format": "jpeg",
                    "quality": max(20, min(95, int(quality))),
                    "maxWidth": max(320, int(max_width)),
                    "maxHeight": max(240, int(max_height)),
                    "everyNthFrame": 1,
                },
            )
            self._screencast_active = True
        except Exception:
            self._screencast_active = False

    def _attach_active_page(self, target_ws_url: str | None = None) -> None:
        from websockets.sync.client import connect

        if target_ws_url is None:
            pages = self._list_pages_http()
            if not pages:
                r = httpx.put(f"http://127.0.0.1:{self._port}/json/new?about:blank", timeout=2.0)
                page = r.json()
            else:
                page = pages[0]
            target_ws_url = page["webSocketDebuggerUrl"]

        if self._ws is not None and self._ws_url == target_ws_url:
            return
        self._close_ws()
        ctx = connect(target_ws_url, max_size=32 * 1024 * 1024, open_timeout=5.0)
        ws = ctx.__enter__()
        self._ws_ctx = ctx
        self._ws = ws
        self._ws_url = target_ws_url
        self._reader_stop.clear()
        self._reader_thread = threading.Thread(
            target=self._reader_loop, args=(ws,), name="PrismDesk-CDPReader", daemon=True
        )
        self._reader_thread.start()

        self._cdp_unlocked("Page.enable", {})
        self._cdp_unlocked("Runtime.enable", {})
        if self._headless:
            self._cdp_unlocked(
                "Emulation.setDeviceMetricsOverride",
                {
                    "width": self._viewport[0],
                    "height": self._viewport[1],
                    "deviceScaleFactor": 1,
                    "mobile": False,
                },
            )
        elif self._window_rect is not None:
            self._apply_window_bounds_unlocked(self._window_rect)
        self._start_screencast_unlocked()

    def _apply_window_bounds_unlocked(self, rect: tuple[int, int, int, int]) -> None:
        """Position a visible Chromium window cleanly via CDP Browser.setWindowBounds."""
        try:
            win = self._cdp_unlocked("Browser.getWindowForTarget", {})
            wid = win.get("windowId")
            if wid is not None:
                self._cdp_unlocked(
                    "Browser.setWindowBounds",
                    {
                        "windowId": wid,
                        "bounds": {
                            "left": int(rect[0]),
                            "top": int(rect[1]),
                            "width": int(rect[2]),
                            "height": int(rect[3]),
                            "windowState": "normal",
                        },
                    },
                )
        except Exception:
            pass

    def _get_viewport_screen_transform_unlocked(self) -> tuple[float, float, float] | None:
        """Return (origin_x_px, origin_y_px, dpr) mapping viewport CSS coords to physical desktop pixels."""
        if self._headless or self._ws is None:
            return None
        now = time.monotonic()
        if self._viewport_transform is not None and (now - self._viewport_transform_ts) < 0.45:
            return self._viewport_transform
        try:
            g = self._eval_unlocked(
                "({sx: window.screenX, sy: window.screenY, ow: window.outerWidth, oh: window.outerHeight, "
                "iw: window.innerWidth, ih: window.innerHeight, dpr: window.devicePixelRatio || 1})",
                await_promise=False,
                timeout_s=1.0,
            )
            if isinstance(g, dict) and g.get("iw") and g.get("ih"):
                dpr = float(g.get("dpr") or 1.0)
                ow = float(g.get("ow") or g["iw"])
                oh = float(g.get("oh") or g["ih"])
                iw = float(g["iw"])
                ih = float(g["ih"])
                frame_x = max(0.0, (ow - iw) / 2.0)
                top_chrome = max(0.0, (oh - ih) - frame_x)
                ox = (float(g.get("sx", 0)) + frame_x) * dpr
                oy = (float(g.get("sy", 0)) + top_chrome) * dpr
                self._viewport = (max(1, int(round(iw))), max(1, int(round(ih))))
                self._viewport_transform = (ox, oy, dpr)
                self._viewport_transform_ts = now
                return self._viewport_transform
        except Exception:
            pass
        return self._viewport_transform

    def _emit_virtual_cursor_unlocked(
        self,
        vx: float,
        vy: float,
        *,
        clicked: bool = False,
        button: str = "left",
    ) -> None:
        """Project a visible-session CDP pointer action onto the desktop multi-cursor overlay."""
        cb = self._on_virtual_cursor
        if cb is None or self._headless:
            return
        tr = self._get_viewport_screen_transform_unlocked()
        if tr is None:
            return
        ox, oy, dpr = tr
        sx = int(round(ox + float(vx) * dpr))
        sy = int(round(oy + float(vy) * dpr))
        try:
            cb(self._session_id, sx, sy, clicked, button)
        except Exception:
            pass

    def _cdp_unlocked(
        self, method: str, params: dict[str, Any] | None = None, timeout_s: float = 20.0
    ) -> dict[str, Any]:
        if self._ws is None:
            self._attach_active_page()
        assert self._ws is not None
        pc = _PendingCall()
        with self._send_lock:
            self._msg_id += 1
            mid = self._msg_id
            with self._pending_lock:
                self._pending[mid] = pc
            try:
                self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            except Exception:
                with self._pending_lock:
                    self._pending.pop(mid, None)
                raise
        if not pc.event.wait(timeout=timeout_s):
            with self._pending_lock:
                self._pending.pop(mid, None)
            raise TimeoutError(f"CDP {method} timed out.")
        if pc.error is not None:
            raise RuntimeError(f"CDP {method} error: {pc.error}")
        return pc.result or {}

    def _eval_unlocked(
        self, expression: str, await_promise: bool = True, timeout_s: float = 20.0
    ) -> Any:
        res = self._cdp_unlocked(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout_s=timeout_s,
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS error: {res['exceptionDetails'].get('text', 'exception')}")
        return (res.get("result") or {}).get("value")

    def open_url(
        self,
        url: str,
        headless: bool = True,
        width: int = 1280,
        height: int = 800,
        wait_ms: int = 800,
        window_rect: tuple[int, int, int, int] | None = None,
    ) -> dict[str, Any]:
        safe_url = _validate_browser_url(url)
        with self._lock:
            self._ensure_started(
                headless=headless,
                width=width,
                height=height,
                window_rect=window_rect,
            )
            self._cdp_unlocked("Page.navigate", {"url": safe_url})
            deadline = time.monotonic() + max(0.15, wait_ms / 1000.0)
            while time.monotonic() < deadline:
                try:
                    rs = self._eval_unlocked("document.readyState", await_promise=False)
                    if rs in ("interactive", "complete"):
                        time.sleep(0.08)
                        break
                except Exception:
                    pass
                time.sleep(0.05)
            info = self._eval_unlocked(
                "({url: location.href, title: document.title, iw: window.innerWidth, ih: window.innerHeight})",
                await_promise=False,
            ) or {}
            self._cached_url = str(info.get("url", url))
            self._cached_title = str(info.get("title", ""))
            if not self._headless and info.get("iw") and info.get("ih"):
                self._viewport = (max(1, int(info["iw"])), max(1, int(info["ih"])))
                self._viewport_transform = None
            return {
                "ok": True,
                "session_id": self._session_id,
                "url": self._cached_url,
                "title": self._cached_title,
                "headless": self._headless,
                "screencast": self._screencast_active,
                "viewport": {"width": self._viewport[0], "height": self._viewport[1]},
                "window_rect": list(self._window_rect) if self._window_rect else None,
                "moved_cursor": False,
                "stole_focus": False,
            }

    def screenshot(
        self,
        fmt: ImageFormat = "jpeg",
        quality: int = 82,
        full_page: bool = False,
        diff_only: bool = False,
        max_dim: int = 0,
        capture_engine: Any | None = None,
        som: bool = False,
        som_max: int = 60,
    ) -> tuple[CapturedFrame, dict[str, Any]]:
        with self._lock:
            if not self.is_running:
                raise RuntimeError("Background browser is not running. Call browser_open(url) first.")
            t0 = time.perf_counter()
            cdp_fmt = "png" if fmt == "png" else "webp" if fmt == "webp" else "jpeg"
            params: dict[str, Any] = {"format": cdp_fmt, "captureBeyondViewport": bool(full_page)}
            if cdp_fmt != "png":
                params["quality"] = max(10, min(100, int(quality)))
            res = self._cdp_unlocked("Page.captureScreenshot", params)
            data = base64.b64decode(res["data"])
            t1 = time.perf_counter()
            info = self._eval_unlocked(
                "({url: location.href, title: document.title})", await_promise=False
            ) or {}
            if info.get("url"):
                self._cached_url = str(info["url"])
            if info.get("title"):
                self._cached_title = str(info["title"])

            out_w, out_h = self._viewport[0], self._viewport[1]
            diff_meta: dict[str, Any] | None = None
            som_marks: list[dict[str, Any]] | None = None
            encode_ms = 0.0
            diff_key_base = f"cdp:{self._session_id}"
            diff_ctx = f"url:{self._cached_url}"
            need_transform = bool(som or diff_only or (max_dim > 0 and max(out_w, out_h) > max_dim))
            if need_transform:
                te0 = time.perf_counter()
                img = Image.open(io.BytesIO(data)).convert("RGB")
                raw_w, raw_h = img.size
                if max_dim > 0 and max(raw_w, raw_h) > max_dim:
                    scale = max_dim / float(max(raw_w, raw_h))
                    img = img.resize(
                        (max(1, int(round(raw_w * scale))), max(1, int(round(raw_h * scale)))),
                        Image.Resampling.BILINEAR,
                    )
                if som:
                    try:
                        dom_res = self._eval_unlocked(
                            f"({_DOM_EXTRACT_JS})({max(60, int(som_max) * 2)})",
                            await_promise=False,
                        ) or {}
                        els = dom_res.get("elements") or []
                        som_marks = draw_som_marks(
                            img,
                            els,
                            max_marks=som_max,
                            scale_x=img.width / float(max(1, self._viewport[0])),
                            scale_y=img.height / float(max(1, self._viewport[1])),
                        )
                    except Exception:
                        som_marks = []
                if capture_engine is not None and not som:
                    img, diff_meta = capture_engine.apply_diff_crop(
                        f"{diff_key_base}:{img.width}x{img.height}",
                        img,
                        diff_only=diff_only,
                        context_id=diff_ctx,
                    )
                data, _ = encode_image(img, fmt=cdp_fmt, quality=quality)
                out_w, out_h = img.width, img.height
                encode_ms = round((time.perf_counter() - te0) * 1000.0, 2)
            elif capture_engine is not None and not full_page:
                # Keep baseline thumbnail warm so a subsequent diff_only=True works on the very next turn
                try:
                    img = Image.open(io.BytesIO(data)).convert("RGB")
                    capture_engine.apply_diff_crop(
                        f"{diff_key_base}:{img.width}x{img.height}",
                        img,
                        diff_only=False,
                        context_id=diff_ctx,
                    )
                except Exception:
                    pass

            frame = CapturedFrame(
                data=data,
                mime_type=MIME_TYPES[cdp_fmt],
                format=cdp_fmt,
                width=out_w,
                height=out_h,
                backend="cdp",
                capture_ms=round((t1 - t0) * 1000.0, 2),
                encode_ms=encode_ms,
            )
            meta: dict[str, Any] = {
                "url": self._cached_url,
                "title": self._cached_title,
                "viewport": {"width": self._viewport[0], "height": self._viewport[1]},
                "headless": self._headless,
                "moved_cursor": False,
                "stole_focus": False,
            }
            if som_marks is not None:
                meta["som_marks"] = som_marks
            if diff_meta is not None:
                meta["diff"] = diff_meta
            return frame, meta

    def get_dom(self, max_elements: int = 100) -> dict[str, Any]:
        with self._lock:
            if not self.is_running:
                raise RuntimeError("Background browser is not running. Call browser_open(url) first.")
            res = self._eval_unlocked(f"({_DOM_EXTRACT_JS})({int(max_elements)})", await_promise=False) or {}
            if res.get("url"):
                self._cached_url = str(res["url"])
            if res.get("title"):
                self._cached_title = str(res["title"])
            return {
                "ok": True,
                **res,
                "moved_cursor": False,
                "stole_focus": False,
            }

    def _resolve_selector_center_unlocked(self, selector: str) -> tuple[float, float]:
        js = (
            f"(() => {{ const el = document.querySelector({json.dumps(selector)}); "
            "if (!el) return null; el.scrollIntoView({block:'center', inline:'center'}); "
            "const r = el.getBoundingClientRect(); return {x: r.left + r.width/2, y: r.top + r.height/2}; })()"
        )
        pos = self._eval_unlocked(js, await_promise=False)
        if not pos:
            raise LookupError(f"CSS selector not found: {selector!r}")
        return float(pos["x"]), float(pos["y"])

    def _dispatch_click_pipelined_unlocked(
        self, tx: float, ty: float, button: str = "left", clicks: int = 1, modifiers: int = 0
    ) -> None:
        """Send mouseMoved + mousePressed + mouseReleased pipelined, awaiting only the final ack."""
        self._last_cursor_xy = (round(tx), round(ty))
        self._last_click_ts = time.monotonic()
        self._emit_virtual_cursor_unlocked(tx, ty, clicked=True, button=button)
        self._ws_send_fire_and_forget(
            "Input.dispatchMouseEvent",
            {"type": "mouseMoved", "x": tx, "y": ty, "modifiers": modifiers},
        )
        for c in range(1, clicks + 1):
            self._ws_send_fire_and_forget(
                "Input.dispatchMouseEvent",
                {
                    "type": "mousePressed",
                    "x": tx,
                    "y": ty,
                    "button": button,
                    "clickCount": c,
                    "modifiers": modifiers,
                },
            )
            if c < clicks:
                self._ws_send_fire_and_forget(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseReleased",
                        "x": tx,
                        "y": ty,
                        "button": button,
                        "clickCount": c,
                        "modifiers": modifiers,
                    },
                )
            else:
                self._cdp_unlocked(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseReleased",
                        "x": tx,
                        "y": ty,
                        "button": button,
                        "clickCount": c,
                        "modifiers": modifiers,
                    },
                )

    def _exec_single_unlocked(self, step: dict[str, Any]) -> dict[str, Any]:
        action = str(step.get("action") or step.get("type") or "").strip().lower()
        x = step.get("x")
        y = step.get("y")
        selector = step.get("selector")
        text = step.get("text")
        key = step.get("key")
        url = step.get("url")
        dx = int(step.get("dx", 0))
        dy = int(step.get("dy", 400))
        clear = bool(step.get("clear", False))
        press_enter = bool(step.get("press_enter", False))
        expression = step.get("expression") or step.get("js")
        button = str(step.get("button") or "left")
        mod_mask = _modifier_mask(step.get("modifiers"))

        if action in ("click", "double_click"):
            if selector:
                tx, ty = self._resolve_selector_center_unlocked(str(selector))
            elif x is not None and y is not None:
                tx, ty = float(x), float(y)
            else:
                raise ValueError("click requires either selector or (x, y).")
            clicks = 2 if action == "double_click" else max(1, min(3, int(step.get("count", 1))))
            self._dispatch_click_pipelined_unlocked(
                tx, ty, button=button, clicks=clicks, modifiers=mod_mask
            )
            return {
                "ok": True,
                "action": action,
                "x": round(tx),
                "y": round(ty),
                "moved_cursor": False,
                "stole_focus": False,
            }

        if action == "move":
            if x is None or y is None:
                raise ValueError("move requires x and y.")
            tx, ty = float(x), float(y)
            self._last_cursor_xy = (round(tx), round(ty))
            self._emit_virtual_cursor_unlocked(tx, ty, clicked=False)
            self._cdp_unlocked(
                "Input.dispatchMouseEvent",
                {"type": "mouseMoved", "x": tx, "y": ty, "modifiers": mod_mask},
            )
            return {"ok": True, "action": "move", "x": round(tx), "y": round(ty), "moved_cursor": False, "stole_focus": False}

        if action == "drag":
            sx = float(step["start_x"])
            sy = float(step["start_y"])
            ex = float(step["end_x"])
            ey = float(step["end_y"])
            steps = max(2, min(40, int(step.get("steps", 8))))
            self._last_cursor_xy = (round(sx), round(sy))
            self._emit_virtual_cursor_unlocked(sx, sy, clicked=True, button=button)
            self._ws_send_fire_and_forget("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": sx, "y": sy})
            self._ws_send_fire_and_forget(
                "Input.dispatchMouseEvent",
                {"type": "mousePressed", "x": sx, "y": sy, "button": button, "clickCount": 1},
            )
            for i in range(1, steps + 1):
                frac = i / float(steps)
                ix = sx + (ex - sx) * frac
                iy = sy + (ey - sy) * frac
                self._last_cursor_xy = (round(ix), round(iy))
                self._emit_virtual_cursor_unlocked(ix, iy, clicked=False)
                self._ws_send_fire_and_forget(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseMoved", "x": ix, "y": iy, "button": button, "buttons": 1},
                )
            self._cdp_unlocked(
                "Input.dispatchMouseEvent",
                {"type": "mouseReleased", "x": ex, "y": ey, "button": button, "clickCount": 1},
            )
            return {"ok": True, "action": "drag", "x": round(ex), "y": round(ey), "moved_cursor": False, "stole_focus": False}

        if action == "scroll":
            tx = float(x) if x is not None else self._viewport[0] / 2.0
            ty = float(y) if y is not None else self._viewport[1] / 2.0
            self._emit_virtual_cursor_unlocked(tx, ty, clicked=False)
            self._cdp_unlocked(
                "Input.dispatchMouseEvent",
                {"type": "mouseWheel", "x": tx, "y": ty, "deltaX": float(dx), "deltaY": float(dy)},
            )
            return {"ok": True, "action": "scroll", "dx": dx, "dy": dy, "moved_cursor": False, "stole_focus": False}

        if action == "type":
            if text is None:
                raise ValueError("type requires text.")
            if selector:
                tx, ty = self._resolve_selector_center_unlocked(str(selector))
                self._dispatch_click_pipelined_unlocked(tx, ty, button="left", clicks=1)
                if clear:
                    self._eval_unlocked(
                        f"(() => {{ const el = document.querySelector({json.dumps(str(selector))}); if (el && 'value' in el) el.value = ''; }})()",
                        await_promise=False,
                    )
            self._cdp_unlocked("Input.insertText", {"text": str(text)})
            if press_enter:
                self._ws_send_fire_and_forget(
                    "Input.dispatchKeyEvent",
                    {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "text": "\r"},
                )
                self._cdp_unlocked(
                    "Input.dispatchKeyEvent",
                    {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13},
                )
            return {"ok": True, "action": "type", "length": len(str(text)), "moved_cursor": False, "stole_focus": False}

        if action == "keypress":
            if not key:
                raise ValueError("keypress requires key e.g. 'Enter', 'Escape', 'Tab'.")
            k = str(key)
            vk = _VK_MAP.get(k, ord(k.upper()) if len(k) == 1 else 0)
            kd: dict[str, Any] = {
                "type": "keyDown",
                "key": " " if k == "Space" else k,
                "windowsVirtualKeyCode": vk,
                "modifiers": mod_mask,
            }
            if len(k) == 1 and not mod_mask:
                kd["text"] = k
            elif k == "Enter":
                kd["text"] = "\r"
            self._ws_send_fire_and_forget("Input.dispatchKeyEvent", kd)
            self._cdp_unlocked(
                "Input.dispatchKeyEvent",
                {
                    "type": "keyUp",
                    "key": " " if k == "Space" else k,
                    "windowsVirtualKeyCode": vk,
                    "modifiers": mod_mask,
                },
            )
            return {"ok": True, "action": "keypress", "key": k, "moved_cursor": False, "stole_focus": False}

        if action == "wait":
            ms = max(0, min(10000, int(step.get("ms", 100))))
            if ms > 0:
                time.sleep(ms / 1000.0)
            return {"ok": True, "action": "wait", "ms": ms, "moved_cursor": False, "stole_focus": False}

        if action == "wait_for":
            opts = {
                "selector": selector,
                "text": text,
                "url_contains": step.get("url_contains"),
                "js": expression,
                "timeout_ms": max(50, min(30000, int(step.get("timeout_ms", 5000)))),
            }
            if not any((opts["selector"], opts["text"], opts["url_contains"], opts["js"])):
                raise ValueError("wait_for requires at least one of selector, text, url_contains, or expression.")
            res = self._eval_unlocked(
                f"({_WAIT_FOR_JS})({json.dumps(opts)})",
                await_promise=True,
                timeout_s=opts["timeout_ms"] / 1000.0 + 3.0,
            ) or {}
            if res.get("url"):
                self._cached_url = str(res["url"])
            if res.get("title"):
                self._cached_title = str(res["title"])
            return {
                "ok": bool(res.get("matched")),
                "action": "wait_for",
                **res,
                "moved_cursor": False,
                "stole_focus": False,
            }

        if action == "if_exists":
            if not selector:
                raise ValueError("if_exists requires selector.")
            js = (
                f"(() => {{ const el = document.querySelector({json.dumps(str(selector))}); "
                "if (!el) return null; const r = el.getBoundingClientRect(); const st = window.getComputedStyle(el); "
                "if (r.width < 1 || r.height < 1 || st.display === 'none' || st.visibility === 'hidden') return null; "
                "el.scrollIntoView({block:'center', inline:'center'}); "
                "const r2 = el.getBoundingClientRect(); return {x: r2.left + r2.width/2, y: r2.top + r2.height/2}; })()"
            )
            pos = self._eval_unlocked(js, await_promise=False)
            if not pos:
                return {
                    "ok": True,
                    "action": "if_exists",
                    "matched": False,
                    "skipped": True,
                    "selector": selector,
                    "moved_cursor": False,
                    "stole_focus": False,
                }
            tx, ty = float(pos["x"]), float(pos["y"])
            then_steps = step.get("then")
            if isinstance(then_steps, list) and then_steps:
                for sub in then_steps:
                    self._exec_single_unlocked(sub)
            else:
                self._dispatch_click_pipelined_unlocked(tx, ty, button=button, clicks=1, modifiers=mod_mask)
            return {
                "ok": True,
                "action": "if_exists",
                "matched": True,
                "x": round(tx),
                "y": round(ty),
                "selector": selector,
                "moved_cursor": False,
                "stole_focus": False,
            }

        if action == "wait_and_click":
            if not selector:
                raise ValueError("wait_and_click requires selector.")
            optional = bool(step.get("optional", False))
            w = self._exec_single_unlocked(
                {
                    "action": "wait_for",
                    "selector": selector,
                    "timeout_ms": int(step.get("timeout_ms", 5000)),
                }
            )
            if not w.get("ok"):
                if optional:
                    return {
                        "ok": True,
                        "action": "wait_and_click",
                        "matched": False,
                        "skipped": True,
                        "selector": selector,
                        "moved_cursor": False,
                        "stole_focus": False,
                    }
                return {
                    "ok": False,
                    "action": "wait_and_click",
                    "matched": False,
                    "selector": selector,
                    "error": f"Timed out waiting for selector: {selector!r}",
                    "moved_cursor": False,
                    "stole_focus": False,
                }
            detail = w.get("detail") or {}
            if detail.get("x") is not None and detail.get("y") is not None:
                tx, ty = float(detail["x"]), float(detail["y"])
            else:
                tx, ty = self._resolve_selector_center_unlocked(str(selector))
            self._dispatch_click_pipelined_unlocked(tx, ty, button=button, clicks=1, modifiers=mod_mask)
            return {
                "ok": True,
                "action": "wait_and_click",
                "matched": True,
                "elapsed_ms": w.get("elapsed_ms", 0),
                "x": round(tx),
                "y": round(ty),
                "selector": selector,
                "moved_cursor": False,
                "stole_focus": False,
            }

        if action == "fill_form":
            fields = step.get("fields")
            if not isinstance(fields, dict) or not fields:
                raise ValueError("fill_form requires a non-empty 'fields' dict of {css_selector: text}.")
            do_clear = bool(step.get("clear", True))
            filled = 0
            last_xy: tuple[int, int] | None = None
            for fsel, fval in fields.items():
                tx, ty = self._resolve_selector_center_unlocked(str(fsel))
                self._dispatch_click_pipelined_unlocked(tx, ty, button="left", clicks=1)
                if do_clear:
                    self._eval_unlocked(
                        f"(() => {{ const el = document.querySelector({json.dumps(str(fsel))}); if (el && 'value' in el) el.value = ''; }})()",
                        await_promise=False,
                    )
                self._cdp_unlocked("Input.insertText", {"text": str(fval)})
                filled += 1
                last_xy = (round(tx), round(ty))
            submit_sel = step.get("submit_selector")
            if submit_sel:
                sx, sy = self._resolve_selector_center_unlocked(str(submit_sel))
                self._dispatch_click_pipelined_unlocked(sx, sy, button="left", clicks=1)
                last_xy = (round(sx), round(sy))
            elif press_enter:
                self._ws_send_fire_and_forget(
                    "Input.dispatchKeyEvent",
                    {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "text": "\r"},
                )
                self._cdp_unlocked(
                    "Input.dispatchKeyEvent",
                    {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13},
                )
            out_ff: dict[str, Any] = {
                "ok": True,
                "action": "fill_form",
                "filled_fields": filled,
                "submitted": bool(submit_sel or press_enter),
                "moved_cursor": False,
                "stole_focus": False,
            }
            if last_xy is not None:
                out_ff["x"], out_ff["y"] = last_xy
            return out_ff

        if action == "navigate":
            if not url:
                raise ValueError("navigate requires url.")
            safe_url = _validate_browser_url(str(url))
            self._cdp_unlocked("Page.navigate", {"url": safe_url})
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                try:
                    rs = self._eval_unlocked("document.readyState", await_promise=False)
                    if rs in ("interactive", "complete"):
                        break
                except Exception:
                    pass
                time.sleep(0.04)
            info = self._eval_unlocked("({url: location.href, title: document.title})", await_promise=False) or {}
            self._cached_url = str(info.get("url", url))
            self._cached_title = str(info.get("title", ""))
            return {
                "ok": True,
                "action": "navigate",
                "url": self._cached_url,
                "title": self._cached_title,
                "moved_cursor": False,
                "stole_focus": False,
            }

        if action == "back":
            self._eval_unlocked("history.back()", await_promise=False)
            return {"ok": True, "action": "back", "moved_cursor": False, "stole_focus": False}

        if action == "forward":
            self._eval_unlocked("history.forward()", await_promise=False)
            return {"ok": True, "action": "forward", "moved_cursor": False, "stole_focus": False}

        if action == "reload":
            self._cdp_unlocked("Page.reload", {})
            return {"ok": True, "action": "reload", "moved_cursor": False, "stole_focus": False}

        if action == "eval_js":
            if not expression:
                raise ValueError("eval_js requires expression.")
            val = self._eval_unlocked(str(expression), await_promise=True)
            return {"ok": True, "action": "eval_js", "result": val, "moved_cursor": False, "stole_focus": False}

        raise ValueError(f"Unsupported browser action: {action!r}")

    def act(
        self,
        action: BrowserActionKind,
        x: int | None = None,
        y: int | None = None,
        selector: str | None = None,
        text: str | None = None,
        key: str | None = None,
        url: str | None = None,
        dx: int = 0,
        dy: int = 400,
        clear: bool = False,
        press_enter: bool = False,
        expression: str | None = None,
        timeout_ms: int = 5000,
        url_contains: str | None = None,
        ms: int = 100,
        fields: dict[str, str] | None = None,
        submit_selector: str | None = None,
        optional: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if not self.is_running:
                if action == "navigate" and url:
                    self._ensure_started(headless=True)
                else:
                    raise RuntimeError("Background browser is not running. Call browser_open(url) first.")
            t0 = time.perf_counter()
            res = self._exec_single_unlocked(
                {
                    "action": action,
                    "x": x,
                    "y": y,
                    "selector": selector,
                    "text": text,
                    "key": key,
                    "url": url,
                    "dx": dx,
                    "dy": dy,
                    "clear": clear,
                    "press_enter": press_enter,
                    "expression": expression,
                    "timeout_ms": timeout_ms,
                    "url_contains": url_contains,
                    "ms": ms,
                    "fields": fields,
                    "submit_selector": submit_selector,
                    "optional": optional,
                }
            )
            res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
            return res

    def act_batch(
        self,
        actions: list[dict[str, Any]],
        pace_ms: int = 0,
        stop_check: Callable[[], str | None] | None = None,
    ) -> dict[str, Any]:
        """Execute 1..4000 CDP actions in one ultra-fast round-trip (~2-5 ms per click)."""
        if not actions:
            raise ValueError("actions must contain at least 1 step.")
        pace_s = max(0.0, min(2.0, pace_ms / 1000.0))
        with self._lock:
            if not self.is_running:
                raise RuntimeError("Background browser is not running. Call browser_open(url) first.")
            t0 = time.perf_counter()
            completed = 0
            last_res: dict[str, Any] = {}
            results: list[dict[str, Any]] = []
            interrupted_by: str | None = None
            for idx, step in enumerate(actions):
                if stop_check is not None:
                    reason = stop_check()
                    if reason is not None:
                        interrupted_by = str(reason)
                        break
                res = self._exec_single_unlocked(step)
                completed += 1
                last_res = res
                # Include compact step result only when it returns data (eval_js/wait_for) or fails
                if "result" in res or res.get("action") == "wait_for" or not res.get("ok", True):
                    results.append({"step": idx, **res})
                if not res.get("ok", True):
                    break
                if pace_s > 0 and idx + 1 < len(actions):
                    time.sleep(pace_s)
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            out: dict[str, Any] = {
                "ok": bool(last_res.get("ok", True)) and interrupted_by is None,
                "action": "batch",
                "completed_steps": completed,
                "total_steps": len(actions),
                "elapsed_ms": elapsed,
                "ms_per_step": round(elapsed / max(1, completed), 2),
                "moved_cursor": False,
                "stole_focus": False,
            }
            if interrupted_by is not None:
                out["interrupted_by"] = interrupted_by
            if last_res.get("x") is not None and last_res.get("y") is not None:
                out["x"] = last_res["x"]
                out["y"] = last_res["y"]
            if results:
                out["step_results"] = results
            return out

    def reflex(
        self,
        selector: str | None = None,
        js_condition: str | None = None,
        action: str = "click",
        key: str | None = None,
        text: str | None = None,
        timeout_ms: int = 5000,
        max_fires: int = 1,
        cooldown_ms: int = 80,
        stop_check: Callable[[], str | None] | None = None,
    ) -> dict[str, Any]:
        """Local high-speed CDP reflex: waits via MutationObserver/rAF (<16 ms), fires trusted CDP input, supports {stop:true} early exit and up to 2000 fires."""
        if not selector and not js_condition:
            raise ValueError("reflex requires selector or js_condition.")
        with self._lock:
            if not self.is_running:
                raise RuntimeError("Background browser is not running. Call browser_open(url) first.")
            t0 = time.perf_counter()
            deadline = t0 + max(50, min(120000, int(timeout_ms))) / 1000.0
            fires = 0
            events: list[dict[str, Any]] = []
            max_f = max(1, min(2000, int(max_fires)))
            cool_s = max(0.0, min(5.0, int(cooldown_ms) / 1000.0))
            stopped_reason: str | None = None
            stop_detail: Any = None
            interrupted_by: str | None = None

            while fires < max_f:
                if stop_check is not None:
                    reason = stop_check()
                    if reason is not None:
                        interrupted_by = str(reason)
                        break
                rem_ms = int((deadline - time.perf_counter()) * 1000.0)
                if rem_ms <= 0:
                    break
                slice_ms = min(rem_ms, 500) if stop_check is not None else rem_ms
                w = self._exec_single_unlocked(
                    {
                        "action": "wait_for",
                        "selector": selector,
                        "expression": js_condition,
                        "timeout_ms": slice_ms,
                    }
                )
                if not w.get("ok"):
                    if stop_check is not None and (deadline - time.perf_counter()) > 0.02:
                        continue
                    break
                detail = w.get("detail")
                if isinstance(detail, dict) and detail.get("stop"):
                    stopped_reason = str(detail.get("reason") or "detector_stop")
                    stop_detail = detail
                    break
                tx = ty = None
                if isinstance(detail, dict) and detail.get("x") is not None and detail.get("y") is not None:
                    tx, ty = float(detail["x"]), float(detail["y"])

                act_res: dict[str, Any]
                if isinstance(detail, dict) and isinstance(detail.get("actions"), list):
                    safe_subs = []
                    for sub in detail["actions"][:50]:
                        if isinstance(sub, dict):
                            sub_kind = str(sub.get("action") or sub.get("type") or "").strip().lower()
                            if sub_kind in _SAFE_REFLEX_ACTIONS:
                                safe_subs.append(sub)
                    for sub in safe_subs:
                        self._exec_single_unlocked(sub)
                    act_res = {"ok": True, "action": "dynamic_batch", "count": len(safe_subs)}
                elif action == "click":
                    if tx is not None and ty is not None:
                        self._dispatch_click_pipelined_unlocked(tx, ty)
                        act_res = {"ok": True, "action": "click", "x": round(tx), "y": round(ty)}
                    elif selector:
                        act_res = self._exec_single_unlocked({"action": "click", "selector": selector})
                    else:
                        act_res = {"ok": False, "error": "No target coordinates returned for click reflex."}
                elif action == "keypress":
                    k = (detail.get("key") if isinstance(detail, dict) else None) or key
                    act_res = self._exec_single_unlocked({"action": "keypress", "key": k})
                elif action == "type":
                    t = (detail.get("text") if isinstance(detail, dict) else None) or text
                    act_res = self._exec_single_unlocked({"action": "type", "selector": selector, "text": t})
                else:
                    act_res = {"ok": True, "action": action, "detail": detail}

                fires += 1
                events.append(
                    {
                        "fire": fires,
                        "at_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                        "reaction": act_res,
                    }
                )
                if fires < max_f and cool_s > 0:
                    time.sleep(cool_s)

            out: dict[str, Any] = {
                "ok": (fires > 0 or stopped_reason is not None) and interrupted_by is None,
                "action": "reflex",
                "fires": fires,
                "max_fires": max_f,
                "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                "events": events[-20:],
                "moved_cursor": False,
                "stole_focus": False,
            }
            if stopped_reason is not None:
                out["stopped_reason"] = stopped_reason
                out["stop_detail"] = stop_detail
            if interrupted_by is not None:
                out["interrupted_by"] = interrupted_by
            return out

    def list_tabs(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self.is_running:
                return []
            pages = self._list_pages_http()
            return [
                {
                    "index": idx,
                    "title": p.get("title", ""),
                    "url": p.get("url", ""),
                    "active": p.get("webSocketDebuggerUrl") == self._ws_url,
                }
                for idx, p in enumerate(pages)
            ]

    def close(self) -> None:
        ephemeral_dir: str | None = None
        with self._lock:
            if self._ws is not None:
                try:
                    if self._screencast_active:
                        self._ws_send_fire_and_forget("Page.stopScreencast", {})
                    self._cdp_unlocked("Browser.close", {}, timeout_s=2.0)
                except Exception:
                    pass
            self._close_ws()
            proc = self._proc
            self._proc = None
            self._port = 0
            self._ready = False
            self._cached_url = ""
            self._cached_title = ""
            ephemeral_dir = self._ephemeral_profile_dir
            self._ephemeral_profile_dir = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if ephemeral_dir and os.path.isdir(ephemeral_dir):
            try:
                shutil.rmtree(ephemeral_dir, ignore_errors=True)
            except Exception:
                pass
