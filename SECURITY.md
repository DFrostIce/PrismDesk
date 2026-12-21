# Security Policy

## Threat Model & Safety Controls

PrismDesk is a local Windows Computer-Use MCP server capable of capturing screens, reading UI Automation trees, and injecting OS input events on behalf of a connected MCP client. Because desktop automation is inherently privileged, PrismDesk enforces multiple defense-in-depth layers:

1. **Human-Takeover & Emergency Stop (`SafetyController`)**
   - **Supervised mode (default):** Physical mouse movement (>28 px) or click during an active batch immediately aborts, releases all held keys/buttons (`RELEASE_ALL`), and locks control in paused state.
   - **Unconditional Double-`Esc`:** Immediately halts all desktop, background-window, CDP browser, and remote-target actions — even in Hands-Free mode.
   - **Anti-Self-Bypass:** When paused via emergency stop (`Double-Esc` or Stop button) or when escalating from `supervised` to `hands_free`, MCP tool requests (`resume_control`, `set_control_mode`) prompt the human via an on-screen confirmation dialog (with a 500 ms `Enter` grace guard) rather than allowing silent self-escalation.

2. **Authenticated HTTP Transport (`--http`)**
   - Every HTTP route (`/mcp`, `/api/state`, `/api/steer`, `/stream/mjpeg`) enforces constant-time **Bearer token authentication** (`Authorization: Bearer <token>`), `Host` header DNS-rebinding checks on loopback binds, strict cross-origin CSRF rejection (`Origin` validation + `Content-Type: application/json`), `Cross-Origin-Resource-Policy: same-origin`, and MJPEG concurrency limits.
   - Non-loopback bindings (e.g., `--host 0.0.0.0`) are refused unless an explicit `--auth-token` (or `PRISMDESK_AUTH_TOKEN`) is configured.

3. **Input, App-Launch & Browser Hardening**
   - `launch_app` blocks UNC network paths, unsafe URI schemes (`file://`, `javascript:`, `vbscript:`, etc.), and dangerous script extensions, and requires human confirmation in Supervised mode for programs that can run commands, change system configuration, install software, or download files (shells and terminals, script interpreters, `rundll32`, `regsvr32`, `msiexec`, `certutil`, `schtasks`, `wmic`, and similar), for scripts, installers, `.reg` files and shortcuts, and when any of these appear in the arguments. Without an approval UI (`--no-bar`) such launches are refused in Supervised mode.
   - `clipboard(action="get")` withholds content the copying app marked private (`ExcludeClipboardContentFromMonitorProcessing`, `Clipboard Viewer Ignore`, `CanIncludeInClipboardHistory=0`) or copied from an excluded app such as a password manager, unless `--allow-private-clipboard` is set. Type-via-clipboard never re-writes private clipboard content.
   - `browser_open` / `browser_act(navigate)` allowlist `http://`, `https://`, `about:blank`, and `data:text/html`. Dynamic actions returned from in-page `reflex` scripts are restricted to safe pointer/keyboard primitives.
   - Windows UI Automation (`inspect_ui`) redacts fields where `CurrentIsPassword` is set, and capturable PiP tickers never echo raw typed text.
   - Generated Windows Sandbox `.wsb` configurations map the host environment `<ReadOnly>true</ReadOnly>` and inject a per-session Bearer token.

4. **Verified Third-Party Child Session Extension**
   - PrismDesk does **not** bundle precompiled `.exe`/`.dll` binaries in this repository.
   - `prismdesk setup-msrdpex` downloads official Devolutions `MsRdpEx` archives over HTTPS and verifies their exact **SHA-256 checksum** before extraction, then verifies the Authenticode signature (valid, signed by `DEVOLUTIONS INC.`) before installing `mstscex.exe` / `MsRdpEx.dll`. Unpinned versions (`--version latest`) are refused if the signature cannot be verified.
   - The Child Session Bearer token in `%LOCALAPPDATA%\PrismDesk\child_session.json` is encrypted with Windows DPAPI (current user); older plaintext files are upgraded on first read.
   - The Child Session autostart worker verifies `current_session_id == WTSGetChildSessionId()` before starting so it never activates on the main Console or arbitrary incoming RDP logins.

## Reporting a Vulnerability

Please report security issues privately via GitHub Security Advisories (or directly to the repository maintainers) rather than opening a public issue. Include reproduction steps, Windows version, and impact.
