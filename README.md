<p align="center">
  <img src="assets/prismdesk_logo.png" alt="PrismDesk Logo" width="128" />
</p>

<h1 align="center">PrismDesk</h1>

<p align="center">
  <strong>Zero-Cursor-Steal Windows Computer-Use &amp; Multi-Agent MCP Server</strong><br/>
  4-tier background routing (CDP pool · occluded Win32 · Child Sessions · RDP) · Set-of-Mark &amp; DXGI reflexes · Luminous Aurora HUD/PiP · Hardware-aware safety
</p>

---

Unlike foreground-only desktop controllers that hijack your mouse and window focus, **PrismDesk** lets **any** MCP-compatible AI client (Claude Desktop, Claude Code, Cursor, Antigravity, VS Code, Windsurf, Codex, Ollama, custom agents) drive parallel browsers, background Windows apps, and isolated Windows Child Sessions while **your real mouse and desktop stay free**, with one-command `prismdesk connect <client>` setup and zero vendor lock-in.

## Showcase

<p align="center">
  <img src="assets/showcase_multi_cursor.gif" alt="PrismDesk v0.2 Simultaneous Multi-Cursor Desktop Engine" width="880" />
  <br/>
  <sub><strong>Simultaneous Multi-Cursor Desktop Engine (<code>session_id</code> + <code>headless=False</code>)</strong> — 3 parallel visible Chrome CDP sessions driven simultaneously with independent color-coded virtual cursors and click ripples while your real mouse stays completely free.</sub>
</p>

<p align="center">
  <img src="assets/showcase_command_bar.png" alt="PrismDesk Floating Command Bar" width="760" />
  <br/>
  <sub><strong>Floating Command Bar (<code>Ctrl+Alt+Space</code>)</strong> — freely draggable across monitors, Supervised ↔ Hands-Free toggle, <code>1x / 2x / 3x</code> cursor speed, continuous toggle-to-stop voice steering, live text steering, PiP toggle, and Stop/Resume.</sub>
</p>

<p align="center">
  <img src="assets/showcase_bar_pip.png" alt="PrismDesk Floating Command Bar and Live CDP PiP Viewport" width="880" />
  <br/>
  <sub><strong>Zero-Interference Background Browser (CDP) + Live PiP</strong> — keep coding while your AI browses with an independent virtual cursor streamed live into the bottom-right PiP card.</sub>
</p>

<p align="center">
  <img src="assets/showcase_annotations.png" alt="PrismDesk Liquid Frosted Glass Screen Annotations" width="880" />
  <br/>
  <sub><strong>Click-Through Liquid Frosted Glass Screen Overlays (<code>overlay_draw</code>)</strong> — luminous focus frames, highlights, callout arrows, and glass platters rendered directly over any Windows app.</sub>
</p>

<p align="center">
  <img src="assets/showcase_batched_approvals.png" alt="PrismDesk v0.2 Batched Multi-Agent Approval Tray" width="460" />
  <br/>
  <sub><strong>Batched Multi-Agent Approval Tray (<code>confirm_action</code>)</strong> — when multiple parallel agents request confirmation at once, approvals automatically queue into one frosted glass tray with color-coded agent badges, per-item <strong>Allow / Deny</strong>, and one-click <strong>Allow All / Deny All</strong>.</sub>
</p>

## Highlights

- **4-Backend Zero-Interference Routing:** Automatically pick the least intrusive path so your AI can work without hijacking your cursor or window focus:
  1. **Multi-Session Background Browser Pool (CDP):** Drives your installed Chrome or Edge across one or many parallel isolated profiles (`session_id="agent-1"`, `"agent-2"`, …) with independent virtual cursors, push-based live PiP screencast, pipelined clicks (~0.6 ms/click), up to 4,000-step compound batches (`if_exists`, `wait_and_click`, `fill_form`, `wait_for`), and ~1 ms local DOM reflexes. Pass `headless=False` to auto-tile multiple visible browser sessions side-by-side on your desktop with simultaneous color-coded AI cursors and trails!
  2. **Background Native Windows Apps (`bg_screenshot`, `bg_action`):** Captures occluded windows via `PrintWindow(PW_RENDERFULLCONTENT)` and controls them via Windows UI Automation Control Patterns (`invoke`, `set_value`, `toggle`, `select`) + `PostMessageW` (up to 4,000-step batches) with zero cursor or focus steal, optional `agent_id` virtual cursor projection, and automatic HWND lock checks.
  3. **Native Windows Child Session / Sandbox / Remote VM (`remote_target`):** Runs a full second Windows desktop on the same PC via Microsoft's Windows Child Sessions API (`WTSEnableChildSessions`) and on-demand SHA-256-verified Devolutions `MsRdpEx`, or routes into a read-only Windows Sandbox (`.wsb`) or remote VM over authenticated Streamable HTTP.
  4. **Live Foreground Desktop:** Warm 60 Hz DXGI Desktop Duplication (with GDI fallback), per-monitor DPI v2 canonical coordinates (mixed resolutions, rotations, negative multi-monitor origins), smart `diff_only` vision cropping, Windows UIA (`inspect_ui`, `click_element`), smooth logarithmic cursor pacing, and 60 Hz `watch_screen` ROI/color reflexes.
- **Read-Only `guide` Mode, Privacy Masking & Instant Voice Controls (v0.3):**
  - **One-Command Diagnostics (`prismdesk doctor`):** Probes Python/OS, Per-Monitor DPI v2, 60 Hz DXGI + MSS capture, PySide6 Liquid Glass UI, Chrome/Edge CDP, UIA, offline Windows Speech, Child Sessions/MsRdpEx, SQLite WAL storage, and capture privacy masks — printing actionable fixes plus a ready-to-paste MCP client config (`--json`, `--no-speech`).
  - **Read-Only `guide` Mode (`--guide` / `set_control_mode(mode="guide")`):** Indigo HUD + bar pill where the AI can see, inspect UIA, and draw crisp luminous `overlay_draw` arrows/highlights/callouts on screen to coach you step by step, while **all** clicks, typing, app launches, browser actions, and clipboard writes are hard-blocked (and leaving `guide` mode prompts for your approval).
  - **Sensitive-App Capture Masking (`--exclude-app` / `PRISMDESK_EXCLUDE_APPS`):** Automatically paints opaque dark privacy masks over password managers (`1Password`, `Bitwarden`, `KeePass`, `KeePassXC`, `Dashlane`, `Enpass`, `NordPass`, `ProtonPass`, `LastPass`) and any custom `--exclude-app` processes across `screenshot`, `zoom`, `watch_screen`, `frame_stream`, MJPEG, and `bg_screenshot` before pixels are ever encoded or sent to an LLM.
  - **Instant ~1 ms Local Voice Shortcuts:** Unambiguous spoken/typed bar commands (`stop`, `pause`, `resume`, `clear screen`, `hide bar`, `show/hide pip`, `guide/supervised/hands free mode`, `speed slow/balanced/fast`, with optional `Prism ...` wake prefix) execute locally with zero LLM round-trip while multi-word steering instructions continue straight to your connected AI.
- **Parallel Multi-Agent Coordination & Audit (v0.2):**
  - **Simultaneous Multi-Cursor Desktop Overlay:** Watch multiple parallel agents act across tiled visible CDP windows or background Win32 windows at once — each agent gets a deterministic color-coded virtual pointer arrow, tapered glowing comet trail, click ripple, and Liquid Glass agent pill (`research-1`, `coder-2`, …) while your real OS mouse stays 100% free.
  - **Batched Human-in-the-Loop Approval Tray:** Concurrent `confirm_action(..., agent_id=...)` calls from parallel agents automatically merge into a single amber-rimmed glass tray with color-coded agent badges, per-item **Allow / Deny**, and one-click **Allow All / Deny All**.
  - **Cross-Process Resource Conflict Locks (`resource_lock`):** SQLite WAL lease table (`BEGIN IMMEDIATE`, TTL auto-expiry, optional bounded waiting) preventing parallel agents from silently colliding on `foreground`, `hwnd:<id>`, `cdp:<session_id>`, or `file:<path>`.
  - **Per-Task Audit & Proof Ledger (`task_record`):** Persistent JSON + self-contained dark Liquid-Glass HTML report (`%LOCALAPPDATA%\PrismDesk\runs\`) capturing each task's goal, step timeline, files touched, verification proof, duration, and optional cost/tokens.
- **Liquid Frosted Glass Companion UI (PySide6 Qt6 + Tkinter Fallback):**
  - **Bottom-Center Floating Command Bar (`Ctrl+Alt+Space`):** Freely draggable across monitors (position persisted; double-click bar/grip to reset), **Supervised ↔ Guide ↔ Hands-Free** toggle, `1x / 2x / 3x` cursor speed capsule, continuous toggle-to-stop offline Windows Speech voice steering (`Mic` — stays on until clicked again so you can steer hands-free without stealing focus, with instant ~1 ms local shortcuts), live text steering straight into MCP `user_messages`, PiP toggle, and Stop/Resume pill.
  - **Live Picture-in-Picture (PiP) Viewport:** Real-time 60 Hz preview card showing what the AI is doing inside background CDP tabs, background windows, or a headless Child Session.
  - **Interactive On-Screen Confirmations (`confirm_action`):** Amber-rimmed glass Approval Tray with single-card and batched multi-agent modes, countdown bar, and 500 ms `Enter`-key grace guard.
- **Sub-Millisecond Click-Through Screen Overlay (`overlay_draw`):** Capture-excluded (`WDA_EXCLUDEFROMCAPTURE`) Win32 layered canvas with tight dirty-rect updates (~0.9 ms/frame at 1440p), live glowing AI cursor halo & tapered comet trail, radial click ripples, floating status HUD, and luminous vector/ink annotations (`box`, `rect`, `highlight`, `fill`, `platter`, `arrow`, `line`, `circle`, `arc`, `polyline`, `ink`, `label`).
- **Defense-in-Depth Safety:**
  - **Supervised (default):** Physical mouse movement or click during an active batch immediately aborts, releases all held inputs (`RELEASE_ALL`), and pauses control.
  - **Guide (`--guide`):** Read-only visual coaching mode — AI can observe and draw `overlay_draw` guides, while all input injection, window focusing, launches, and writes are hard-blocked.
  - **Hands-Free (`--hands-free`):** Keeps Windows awake for unattended runs while keeping **Double-`Esc`** active as an unconditional emergency stop across all 4 backends.
  - **Sensitive-App Capture Masking:** Password managers and any `--exclude-app` processes are automatically redacted before encoding so credentials never leave your screen.
  - **Authenticated HTTP (`--http`):** Constant-time Bearer token auth, `Host` DNS-rebinding checks, cross-origin CSRF rejection, and `Cross-Origin-Resource-Policy: same-origin` on every route.

---

## Installation

**Requirements:** Windows 10/11 (x64).

### Option 1: 1-Line PowerShell Installer (Recommended, no SmartScreen prompt)

Installs PrismDesk into `%LOCALAPPDATA%\PrismDesk\app` (auto-provisions Python 3.12 via `uv` if missing, adds `prismdesk` to your User `PATH`, and runs `prismdesk doctor`):

```powershell
irm https://raw.githubusercontent.com/DFrostIce/PrismDesk/main/install.ps1 | iex
```

To uninstall cleanly later:
```powershell
irm https://raw.githubusercontent.com/DFrostIce/PrismDesk/main/uninstall.ps1 | iex
```

### Option 2: Windows Setup Wizard (`.exe`) or Portable `.zip`

Download the latest **`PrismDesk-v*-Setup-x64.exe`** (per-user installer with Start Menu shortcuts, PATH option, and Windows Add/Remove Programs uninstaller) or **`PrismDesk-v*-Windows-x64-portable.zip`** from [GitHub Releases](https://github.com/DFrostIce/PrismDesk/releases/latest) (verify checksums with `SHA256SUMS.txt`).

*Note: The standalone `.exe` setup is unsigned, so Windows SmartScreen may show "More info -> Run anyway" on first launch. If Smart App Control is enabled, use Option 1 above.*

### Option 3: Developer Install from Source

```powershell
git clone https://github.com/DFrostIce/PrismDesk.git
cd PrismDesk
python -m venv .venv
.\.venv\Scripts\pip install -e ".[dev]"
.\.venv\Scripts\prismdesk doctor
```

### Optional: Setup Native Windows Child Sessions (`MsRdpEx`)

PrismDesk does **not** commit third-party `.exe`/`.dll` binaries. To use native Windows Child Sessions (`remote_target(action="launch_child_session")`):

1. Download and SHA-256 verify the official MIT-licensed Devolutions `MsRdpEx` release:
   ```powershell
   .\.venv\Scripts\prismdesk setup-msrdpex
   ```
   *(Or call `remote_target(action="setup_msrdpex")` from any MCP client.)*
2. Enable Windows Child Sessions once from an **Administrator** PowerShell (then sign out and back in once):
   ```powershell
   Add-Type -MemberDefinition '[DllImport("wtsapi32.dll")] public static extern bool WTSEnableChildSessions(bool bEnable);' -Name Wts -Namespace Native
   [Native.Wts]::WTSEnableChildSessions($true)
   ```
   *Note: When launching a Child Session, PrismDesk installs a Child-Session-only Startup entry (`%APPDATA%\...\Startup\PrismDesk-ChildSession.lnk` and `HKCU\...\Run\PrismDeskChildSession`) that verifies `current_session_id == WTSGetChildSessionId()` and exits immediately on your normal Console or standard RDP sessions. In `supervised` mode PrismDesk asks for your approval (Allow/Cancel popup) before adding this entry; with `--no-bar` the AI cannot add it, so run `prismdesk install-child-autostart` yourself. Remove it anytime with `prismdesk uninstall-child-autostart` (or `remote_target(action="uninstall_child_autostart")`).*

---

## Connecting Any MCP Client

### 1-Command Auto-Connect (`prismdesk connect`)

Register PrismDesk automatically in Claude Desktop, Claude Code, Cursor, Antigravity, VS Code, Windsurf, or Codex (preserves existing MCP servers and UTF-8 BOM, atomic write):

```powershell
prismdesk connect list              # see detected MCP clients & status
prismdesk connect claude-desktop    # or: claude-code, cursor, antigravity, vscode, windsurf, codex
prismdesk connect cursor --show-bar # pass startup flags like --show-bar / --guide / --hands-free
prismdesk disconnect cursor         # remove cleanly anytime
```

### Manual `stdio` JSON (Any MCP Client)

Point any MCP client (Claude Desktop, Claude Code, Cursor, VS Code, LM Studio, etc.) at the installed `prismdesk` executable (or `run-mcp.cmd`):

```json
{
  "mcpServers": {
    "prismdesk": {
      "command": "<path-to-repo>\\.venv\\Scripts\\prismdesk.exe",
      "args": []
    }
  }
}
```

Pass `"args": ["--show-bar"]` to show the Floating Command Bar immediately on startup, `"args": ["--hands-free"]` for unattended sessions, or `"args": ["--capture-visible", "all"]` to make all overlays visible in screenshots & screen recordings (OBS / Snipping Tool / Discord).

### Authenticated Streamable HTTP + Live MJPEG / Steering Server

```powershell
.\.venv\Scripts\prismdesk --http --host 127.0.0.1 --port 8765 --show-bar
```

- When `--auth-token` / `PRISMDESK_AUTH_TOKEN` is omitted on loopback, PrismDesk generates a random per-session Bearer token, writes it to `%LOCALAPPDATA%\PrismDesk\http_token_<port>.txt` (removed on clean shutdown), and logs only the file path so secret values never appear in stderr or log output.
- Prefer `--auth-token-file <path>` (or `PRISMDESK_AUTH_TOKEN`) over `--auth-token`, because command-line arguments are visible to other local processes.
- Non-loopback bindings (e.g., `--host 0.0.0.0`) **require** an explicit `--auth-token` / `PRISMDESK_AUTH_TOKEN`.
- Pass `Authorization: Bearer <token>` on all HTTP endpoints:
  - MCP endpoint: `http://127.0.0.1:8765/mcp`
  - State snapshot: `GET http://127.0.0.1:8765/api/state`
  - Live desktop MJPEG stream: `GET http://127.0.0.1:8765/stream/mjpeg?fps=10&monitor=0`
  - Live steering injection: `POST http://127.0.0.1:8765/api/steer` (`Content-Type: application/json`, body `{"text": "click the blue tab", "source": "voice"}`)

### Controlling Remote RDP Sessions & VMs

To control any remote Windows RDP session (remote PC, Windows Server, VM, or Cloud PC) without hijacking your local cursor, **the PrismDesk MCP server must be started inside that remote machine's active RDP session first**:

1. Inside the remote RDP session, start PrismDesk in authenticated HTTP mode:
   ```powershell
   prismdesk --http --host 0.0.0.0 --port 8765 --auth-token-file C:\path\to\token.txt --hands-free --no-bar
   ```
2. From your local MCP client / local PrismDesk instance, connect to it:
   ```text
   remote_target(action="connect", remote_url="http://<remote-ip>:8765/mcp", auth_token="<token>")
   ```

*Notes:*
- Driving a local `mstsc.exe` window purely from the outside without running PrismDesk on the remote machine is not supported for zero-steal control (because `mstsc.exe` does not expose remote UIA trees and requires foreground focus for clicks).
- Keep the remote RDP session connected and do not minimize the `mstsc.exe` client window (minimizing or disconnecting causes Windows to switch the remote display to `WinDisc` and pause GUI rendering, unless `RemoteDesktop_SuppressWhenMinimized = 2` is configured in the Windows registry). For local same-PC isolation, use built-in **Windows Child Sessions** above, which automatically keeps the loopback RDP window active off-screen.

---

## System Tray Icon & Activity Log

While PrismDesk runs, a **single shared prism icon** sits in the Windows notification area so background servers are never invisible, even when multiple MCP clients (Antigravity, Claude, Cursor, Codex, etc.) are open at once:

- **Single-Instance & Lazy UI:** Multiple open MCP clients coordinate via a kernel lock and shared instance registry so only **one** tray icon appears for the whole desktop (automatically failing over if the tray-owning client exits), and idle `stdio` clients do not boot the ~130 MB PySide6 Liquid Glass UI until `--show-bar` is passed or a tool actually runs.
- **Color** shows the mode at a glance: cyan = Supervised, gold = Hands-Free, violet = Guide, rose with a pause symbol = paused.
- **Hover** for mode, state (Idle/Working/Paused), connected clients / transport, and the last tool call.
- **Click** (left or right) for details, connected clients, recent activity, and actions: *Open live activity log* (a console that follows the log), *Open Child Session worker log*, *Open logs folder*, *Show/hide Command Bar*, *Pause AI control* (pauses all connected PrismDesk instances), and *Switch to Guide mode* (switches all instances to read-only Guide mode). Double-click opens the live log.
- The tray can only pause or reduce permissions; it never resumes control or enables Hands-Free, so an agent clicking it cannot escalate itself.

Each PrismDesk process writes an activity log to `%LOCALAPPDATA%\PrismDesk\logs\prismdesk-<pid>.log` (tool name, outcome, and duration per call; never arguments, typed text, or screen content; 1 MB per file, kept 7 days). Use `--no-tray` and `--no-log-file` to turn these off. The Child Session worker runs without a tray icon.

---

## Global Hotkeys

| Hotkey | Action |
|---|---|
| `Ctrl+Alt+Space` | Summon / hide the Floating Command Bar |
| `Double-Esc` | Unconditional emergency stop + release all held inputs + pause all backends |
| `Ctrl+Alt+Shift+R` | Resume AI control after a pause |

---

## CLI Options & Environment Variables

| CLI Flag | Default | Description |
|---|---|---|
| `doctor` | — | Subcommand: run environment diagnostics & print ready-to-paste MCP client config (`--json`, `--no-speech`) |
| `connect` | — | Subcommand: auto-register PrismDesk in `claude-desktop`, `claude-code`, `cursor`, `antigravity`, `vscode`, `windsurf`, `codex`, or `list` (`--dry-run`, `--show-bar`, `--guide`, `--hands-free`, `--json`) |
| `disconnect` | — | Subcommand: cleanly remove PrismDesk from an MCP client config (`--dry-run`, `--json`) |
| `setup-msrdpex` | — | Subcommand: download & SHA-256 verify Devolutions `MsRdpEx` (`--version`, `--arch`, `--force`) |
| `install-child-autostart` | — | Subcommand: add the Child-Session-only worker to Windows Startup (`--port`) |
| `uninstall-child-autostart` | — | Subcommand: remove the Child Session Startup shortcut & HKCU Run entry |
| `install-browser` | — | Subcommand (optional fallback): download & Authenticode-verify lightweight `chrome-headless-shell` (`--full` for full Chrome for Testing, `--channel`, `--force`) |
| `uninstall-browser` | — | Subcommand: remove PrismDesk's optional managed browser cache |
| `--http` | `false` | Run Streamable HTTP server instead of `stdio` |
| `--host` | `127.0.0.1` | Bind address for `--http` (non-loopback requires `--auth-token`) |
| `--port` | `8765` | Port for `--http` |
| `--auth-token` | auto | Bearer token for `--http` (env: `PRISMDESK_AUTH_TOKEN`) |
| `--auth-token-file` | — | Read the `--http` Bearer token from a file instead of the command line |
| `--hands-free` | `false` | Start in unattended Hands-Free mode (Double-`Esc` still stops) |
| `--guide` | `false` | Start in read-only Guide mode (AI can see & draw `overlay_draw` guides; all input/launch actions blocked) |
| `--exclude-app` | password managers | Process name(s) to mask/redact from captures (repeatable or comma-separated, e.g. `--exclude-app signal.exe`; env: `PRISMDESK_EXCLUDE_APPS`; also configurable live via `set_control_mode(exclude_apps=...)`) |
| `--no-default-exclude-apps` | `false` | Disable the built-in password manager capture redaction list |
| `--allow-private-clipboard` | `false` | Let the AI read clipboard content marked private by the copying app or copied from an excluded app (withheld by default) |
| `--cursor-speed` | `balanced` | Cursor pacing: `fast`, `balanced` (5200 pts/s), or `deliberate` (2600 pts/s) |
| `--show-bar` | `false` | Show the Floating Command Bar on startup |
| `--no-bar` | `false` | Disable the Floating Command Bar & confirmation popups (pure headless) |
| `--no-overlay` | `false` | Disable click-through screen overlays, cursor aura, and status HUD |
| `--no-hooks` | `false` | Disable low-level Win32 takeover hooks |
| `--capture-visible` | `pip` | Comma-separated overlays visible in screenshots & recordings: `none`, `all`, `overlay` (`canvas`+`hud`), `canvas` (drawings/cursor trail), `hud` (status pill), `bar` (command bar & confirm popups), `pip` (live PiP). Env: `PRISMDESK_CAPTURE_VISIBLE`. Also changeable live via `set_control_mode(capture_visible=...)`. |
| `--include-overlay-in-capture` | `false` | Shorthand for `--capture-visible all` (shows all overlays, bar, and PiP in captures) |
| `--max-batch-actions` | `4000` | Max actions allowed per batched tool call across `act`, `bg_action`, and `browser_act` (1..100000; env: `PRISMDESK_MAX_BATCH_ACTIONS`) |
| `--max-dim` | `1920` | Default canonical max dimension in px (`0` = unscaled; env: `PRISMDESK_MAX_DIM`) |
| `--default-format` | `jpeg` | Default screenshot format: `jpeg`, `webp`, `png` (env: `PRISMDESK_DEFAULT_FORMAT`) |
| `--no-tray` | `false` | Do not show the system tray icon |
| `--no-log-file` | `false` | Do not write the activity log under `%LOCALAPPDATA%\PrismDesk\logs` |
| `--dry-run` | `false` | Do not inject OS input events (for testing) |
| `--log-level` | `WARNING` | Stderr logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |

Additional environment variables:
- `PRISMDESK_MAX_BATCH_ACTIONS`: Override default max actions per batched call (`act`, `bg_action`, `browser_act`; default: `4000`).
- `PRISMDESK_EXCLUDE_APPS`: Comma-separated process names to mask from captures (e.g., `1password.exe,signal.exe`, or `none` to disable built-in password manager masking).
- `PRISMDESK_DATA_DIR`: Override persistent data directory for SQLite resource locks (`coordination.db`) and per-task audit records (`runs/*.json`, `runs/*.html`) (default: `%LOCALAPPDATA%\PrismDesk`).
- `PRISMDESK_CAPTURE_VISIBLE`: Default `--capture-visible` value (e.g., `all`, `none`, `canvas,pip`, `bar,pip`; default: `pip`).
- `PRISMDESK_UI_BACKEND`: `auto` (default PySide6 Liquid Glass with Tkinter fallback) or `tk` (force Tkinter).
- `PRISMDESK_UI_STATE_PATH`: Override saved bar/PiP position JSON file path (default: `%LOCALAPPDATA%\PrismDesk\ui_state.json`).
- `PRISMDESK_CDP_ALLOW_ELEVATED`: Set `1` to pass `--do-not-de-elevate` when launching CDP Chromium from an elevated process.

---

## MCP Tools (34)

| Category | Tools |
|---|---|
| **Zero-Steal Browser Pool (CDP)** | `browser_open`, `browser_screenshot`, `browser_dom`, `browser_act` |
| **Zero-Steal Background Windows** | `bg_screenshot`, `bg_action` |
| **Multi-Agent Coordination & Audit** | `resource_lock`, `task_record` |
| **Isolated Desktop / Child Session / VM** | `remote_target` |
| **Vision & Real-Time Streaming** | `screenshot`, `zoom`, `frame_stream`, `watch_screen` |
| **Windows UI Automation** | `inspect_ui`, `click_element` |
| **Input Actions** | `act` (configurable up to 4,000+ batched steps, incl. continuous `path` strokes/polygons), `click`, `drag`, `scroll`, `type_text`, `keypress`, `wait` |
| **Desktop & Apps** | `get_state`, `list_windows`, `focus_window`, `launch_app`, `switch_desktop`, `clipboard` |
| **Overlay, Safety & Live Steering** | `overlay_draw`, `overlay_clear`, `confirm_action`, `set_control_mode`, `resume_control`, `listen_for_user` |

---

## Testing

```powershell
.\.venv\Scripts\pytest -v
```

## License & Security

- Licensed under the **MIT License** — see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
- For security model details and vulnerability reporting, see [SECURITY.md](SECURITY.md).

[![M8ven Score](https://m8ven.ai/badge/mcp/dfrostice-prismdesk-837mq8?v=97486295baa2b9cfc088783ae42b5eef)](https://m8ven.ai/mcp/dfrostice-prismdesk-837mq8?s=readme)
