"""CLI entrypoint for PrismDesk MCP server (stdio, authenticated Streamable HTTP, and MsRdpEx setup)."""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import secrets
import sys

import anyio
from mcp.server.stdio import stdio_server

from .browser_installer import install_managed_browser, uninstall_managed_browser
from .capture import DEFAULT_IMAGE_FORMAT
from .client_connect import (
    CLIENT_SPECS,
    connect_client,
    disconnect_client,
    list_clients,
)
from .coords import DEFAULT_MAX_DIM
from .doctor import format_doctor_report, run_doctor
from .overlay import CAPTURE_VISIBLE_DEFAULT, parse_capture_visible
from .remote_target import (
    DEFAULT_CHILD_PORT,
    MSRDPEX_PINNED_VERSION,
    download_msrdpex,
    install_child_autostart,
    uninstall_child_autostart,
)
from .tray import setup_file_logging
from .server import (
    DEFAULT_MAX_BATCH_ACTIONS,
    PrismDeskRuntime,
    build_authenticated_http_app,
    create_server,
    parse_max_batch_actions,
)


async def _run_clean_stdio(mcp) -> None:
    """Run MCP stdio transport on a dedicated dup'd stdout fd while routing print() to stderr.

    Prevents third-party libraries (such as dxcam's background capture thread) from ever
    corrupting the JSON-RPC stdout pipe.
    """
    real_stdout_buf = os.fdopen(os.dup(1), "wb", buffering=0)
    sys.stdout = sys.stderr
    stdout_file = anyio.wrap_file(io.TextIOWrapper(real_stdout_buf, encoding="utf-8"))
    try:
        async with stdio_server(stdout=stdout_file) as (read_stream, write_stream):
            await mcp._mcp_server.run(
                read_stream,
                write_stream,
                mcp._mcp_server.create_initialization_options(),
            )
    finally:
        try:
            real_stdout_buf.close()
        except Exception:
            pass


def _run_doctor(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        prog="prismdesk doctor",
        description=(
            "Run one-shot environment diagnostics for PrismDesk (DPI, DXGI/MSS capture, "
            "Liquid Glass UI, CDP browser, UIA, offline Speech, Child Sessions, SQLite WAL) "
            "and print a ready-to-paste MCP client config."
        ),
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON instead of the formatted human report.",
    )
    p.add_argument(
        "--no-speech",
        action="store_true",
        help="Skip probing Windows SAPI offline speech recognition (faster).",
    )
    ns = p.parse_args(argv)
    report = run_doctor(check_speech=not ns.no_speech)
    if ns.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(format_doctor_report(report))
    return 0 if report.get("ok") else 1


def _run_setup_msrdpex(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        prog="prismdesk setup-msrdpex",
        description=(
            "Download and SHA-256 verify Devolutions MsRdpEx (MIT-licensed) for native Windows Child Sessions."
        ),
    )
    p.add_argument(
        "--version",
        default=MSRDPEX_PINNED_VERSION,
        help=f"Devolutions MsRdpEx release tag or 'latest' (default: {MSRDPEX_PINNED_VERSION}).",
    )
    p.add_argument(
        "--arch",
        choices=("x64", "arm64", "x86"),
        default=None,
        help="Target Windows architecture (default: auto-detect).",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Re-download even if MsRdpEx is already installed.",
    )
    ns = p.parse_args(argv)
    try:
        res = download_msrdpex(version=ns.version, arch=ns.arch, force=ns.force)
        print(json.dumps(res, indent=2))
        return 0
    except Exception as exc:
        print(f"[prismdesk] Failed to install MsRdpEx: {exc}", file=sys.stderr)
        return 1


def _run_install_child_autostart(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        prog="prismdesk install-child-autostart",
        description=(
            "Add the Child-Session-only PrismDesk worker to Windows Startup (Startup shortcut + "
            "HKCU Run entry). It exits immediately outside an active Windows Child Session."
        ),
    )
    p.add_argument(
        "--port",
        type=int,
        default=DEFAULT_CHILD_PORT,
        help=f"Child Session HTTP port (default: {DEFAULT_CHILD_PORT}).",
    )
    ns = p.parse_args(argv)
    try:
        res = install_child_autostart(port=ns.port)
        print(json.dumps(res, indent=2))
        return 0
    except Exception as exc:
        print(f"[prismdesk] Failed to install Child Session autostart: {exc}", file=sys.stderr)
        return 1


def _run_uninstall_child_autostart(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        prog="prismdesk uninstall-child-autostart",
        description=(
            "Remove the PrismDesk Child Session Startup shortcut and HKCU Run entry. "
            "Leaves %LOCALAPPDATA%\\PrismDesk (token, logs, MsRdpEx cache) in place."
        ),
    )
    p.parse_args(argv)
    res = uninstall_child_autostart()
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


def _run_install_browser(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        prog="prismdesk install-browser",
        description=(
            "Optional fallback: download and Authenticode-verify Google's lightweight "
            "chrome-headless-shell (~124 MB, low RAM) in case no compatible Chrome/Edge/Brave "
            "browser is installed on this machine."
        ),
    )
    p.add_argument(
        "--full",
        action="store_true",
        help="Install full Chrome for Testing (~208 MB, supports visible browser windows) instead of chrome-headless-shell.",
    )
    p.add_argument(
        "--channel",
        choices=("Stable", "Beta", "Dev", "Canary"),
        default="Stable",
        help="Chrome for Testing release channel (default: Stable).",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Re-download even if a managed browser is already installed.",
    )
    ns = p.parse_args(argv)
    variant = "chrome" if ns.full else "chrome-headless-shell"
    try:
        res = install_managed_browser(variant=variant, channel=ns.channel, force=ns.force)
        print(json.dumps(res, indent=2))
        return 0
    except Exception as exc:
        print(f"[prismdesk] Failed to install managed browser: {exc}", file=sys.stderr)
        return 1


def _run_uninstall_browser(argv: list[str]) -> int:
    p = argparse.ArgumentParser(
        prog="prismdesk uninstall-browser",
        description="Remove PrismDesk's managed Chrome for Testing browser cache.",
    )
    p.parse_args(argv)
    res = uninstall_managed_browser()
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


def _run_connect(argv: list[str]) -> int:
    supported = sorted(CLIENT_SPECS.keys())
    p = argparse.ArgumentParser(
        prog="prismdesk connect",
        description=(
            "Auto-register PrismDesk as an MCP server in an AI client's config file "
            "(atomic write, preserves existing servers and UTF-8 BOM). "
            f"Clients: {', '.join(supported)}, or `list`."
        ),
    )
    p.add_argument(
        "client",
        nargs="?",
        default="list",
        help=f"Target client ({', '.join(supported)}) or 'list' to inspect detected clients.",
    )
    p.add_argument("--name", default="prismdesk", help="MCP server key name (default: prismdesk).")
    p.add_argument("--path", default=None, help="Override target config file path.")
    p.add_argument("--show-bar", action="store_true", help="Include --show-bar in registered args.")
    p.add_argument("--hands-free", action="store_true", help="Include --hands-free in registered args.")
    p.add_argument("--guide", action="store_true", help="Include --guide in registered args.")
    p.add_argument("--capture-visible", default=None, help="Include --capture-visible <spec> in registered args.")
    p.add_argument("--dry-run", action="store_true", help="Preview changes without modifying the config file.")
    p.add_argument("--json", action="store_true", help="Print machine-readable JSON output.")
    ns = p.parse_args(argv)

    if str(ns.client).strip().lower() == "list":
        rows = list_clients(server_name=ns.name)
        if ns.json:
            print(json.dumps({"ok": True, "clients": rows}, indent=2, ensure_ascii=False))
        else:
            print("PrismDesk MCP Client Status")
            print("=" * 60)
            for r in rows:
                state = "CONNECTED" if r["connected"] else ("detected" if r["detected"] else "not found")
                print(f"  {r['client']:<15} [{state:<9}]  {r['config_path']}")
            print("\nConnect with: prismdesk connect <client>")
        return 0

    extra_args: list[str] = []
    if ns.show_bar:
        extra_args.append("--show-bar")
    if ns.hands_free:
        extra_args.append("--hands-free")
    if ns.guide:
        extra_args.append("--guide")
    if ns.capture_visible:
        extra_args.extend(["--capture-visible", ns.capture_visible])

    try:
        res = connect_client(
            ns.client,
            server_name=ns.name,
            config_path=ns.path,
            extra_args=extra_args or None,
            dry_run=ns.dry_run,
        )
    except Exception as exc:
        print(f"[prismdesk] Failed to connect client: {exc}", file=sys.stderr)
        return 1

    if ns.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        prefix = "[dry-run] Would register" if res["dry_run"] else "Registered"
        print(f"[prismdesk] {prefix} '{res['server_name']}' for {res['label']} in {res['config_path']}")
        print(f"[prismdesk] Restart {res['label']} to load PrismDesk.")
    return 0


def _run_disconnect(argv: list[str]) -> int:
    supported = sorted(CLIENT_SPECS.keys())
    p = argparse.ArgumentParser(
        prog="prismdesk disconnect",
        description=f"Remove PrismDesk from an MCP client's config file ({', '.join(supported)}).",
    )
    p.add_argument("client", help=f"Target client ({', '.join(supported)}).")
    p.add_argument("--name", default="prismdesk", help="MCP server key name (default: prismdesk).")
    p.add_argument("--path", default=None, help="Override target config file path.")
    p.add_argument("--dry-run", action="store_true", help="Preview without modifying the config file.")
    p.add_argument("--json", action="store_true", help="Print machine-readable JSON output.")
    ns = p.parse_args(argv)

    try:
        res = disconnect_client(
            ns.client,
            server_name=ns.name,
            config_path=ns.path,
            dry_run=ns.dry_run,
        )
    except Exception as exc:
        print(f"[prismdesk] Failed to disconnect client: {exc}", file=sys.stderr)
        return 1

    if ns.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
    else:
        if res["removed"]:
            prefix = "[dry-run] Would remove" if res["dry_run"] else "Removed"
            print(f"[prismdesk] {prefix} '{res['server_name']}' from {res['label']} ({res['config_path']})")
        else:
            print(f"[prismdesk] '{res['server_name']}' was not present in {res['label']} ({res['config_path']})")
    return 0


def _announce_generated_token(token: str, host: str, port: int) -> str | None:
    """Show an auto-generated HTTP token without leaking it into captured logs.

    Interactive console: print it. Otherwise (stderr captured by another app's log), write it to
    %LOCALAPPDATA%\\PrismDesk\\http_token_<port>.txt and print only the path and a short prefix.
    Returns the written token file path (or None if printed to interactive stderr).
    """
    url = f"http://{host}:{port}"
    try:
        interactive = sys.stderr.isatty()
    except Exception:
        interactive = False
    if interactive:
        print(f"[prismdesk] Generated session Bearer token for {url}: {token}", file=sys.stderr)
        return None
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    folder = os.path.join(base, "PrismDesk")
    path = os.path.join(folder, f"http_token_{int(port)}.txt")
    try:
        os.makedirs(folder, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(token + "\n")
        print(
            f"[prismdesk] Generated session Bearer token for {url} ({token[:4]}...) saved to {path}",
            file=sys.stderr,
        )
        return path
    except OSError:
        print(
            f"[prismdesk] Generated session Bearer token for {url} ({token[:4]}...); could not save it. "
            "Pass --auth-token-file or set PRISMDESK_AUTH_TOKEN to choose your own.",
            file=sys.stderr,
        )
        return None


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="prismdesk",
        description=(
            "PrismDesk — Universal Windows Computer-Use MCP server with multi-backend routing, "
            "Liquid Glass HUD & Live PiP, and hardware-aware safety. "
            "Run `prismdesk doctor` for environment diagnostics or `prismdesk setup-msrdpex` "
            "to install Devolutions MsRdpEx for Windows Child Sessions."
        ),
    )
    p.add_argument(
        "--http",
        action="store_true",
        help="Run with authenticated Streamable HTTP transport (+ /stream/mjpeg & /api/steer routes) instead of stdio.",
    )
    p.add_argument(
        "--host",
        default="127.0.0.1",
        help="Bind address for --http mode (default: 127.0.0.1; non-loopback requires --auth-token).",
    )
    p.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port for --http mode (default: 8765).",
    )
    p.add_argument(
        "--auth-token",
        default=None,
        help="Bearer token for --http mode (or set PRISMDESK_AUTH_TOKEN; auto-generated on loopback if omitted).",
    )
    p.add_argument(
        "--auth-token-file",
        default=None,
        help=(
            "Read the --http Bearer token from this file instead of the command line "
            "(command-line arguments are visible to other local processes)."
        ),
    )
    p.add_argument(
        "--hands-free",
        action="store_true",
        help="Start in unattended Hands-Free autonomous mode (enables display keep-awake, auto-approves confirmations; double-Esc still stops).",
    )
    p.add_argument(
        "--guide",
        action="store_true",
        help="Start in read-only Guide mode (AI can see and draw visual overlay annotations, while all input/launch actions are blocked).",
    )
    p.add_argument(
        "--exclude-app",
        action="append",
        default=None,
        help=(
            "Process name(s) to redact/mask from screenshots & captures (repeatable or comma-separated, "
            "e.g. --exclude-app 1password.exe --exclude-app signal.exe; also reads PRISMDESK_EXCLUDE_APPS). "
            "Built-in password managers are masked by default unless --no-default-exclude-apps is passed."
        ),
    )
    p.add_argument(
        "--no-default-exclude-apps",
        action="store_true",
        help="Disable the built-in password manager capture redaction list (1Password, Bitwarden, KeePass, etc.).",
    )
    p.add_argument(
        "--allow-private-clipboard",
        action="store_true",
        help=(
            "Let the AI read clipboard content that the copying app marked private or that came from an "
            "excluded app (e.g. a password manager). Off by default."
        ),
    )
    p.add_argument(
        "--cursor-speed",
        choices=("fast", "balanced", "deliberate"),
        default="balanced",
        help="Cursor pacing preset (default: balanced).",
    )
    p.add_argument(
        "--show-bar",
        action="store_true",
        help="Show the Floating Command Bar immediately on startup (always toggleable via Ctrl+Alt+Space).",
    )
    p.add_argument(
        "--no-bar",
        action="store_true",
        help="Disable the Floating Command Bar and interactive popup UI (pure headless).",
    )
    p.add_argument(
        "--max-batch-actions",
        type=int,
        default=None,
        help=(
            f"Max actions allowed per batched tool call across act, bg_action, and browser_act "
            f"(default: {DEFAULT_MAX_BATCH_ACTIONS}; or PRISMDESK_MAX_BATCH_ACTIONS env var)."
        ),
    )
    p.add_argument(
        "--max-dim",
        type=int,
        default=DEFAULT_MAX_DIM,
        help=f"Default canonical max dimension in px (default: {DEFAULT_MAX_DIM}, 0=unscaled).",
    )
    p.add_argument(
        "--default-format",
        choices=("jpeg", "webp", "png"),
        default=DEFAULT_IMAGE_FORMAT,
        help=f"Default screenshot format (default: {DEFAULT_IMAGE_FORMAT}).",
    )
    p.add_argument(
        "--no-overlay",
        action="store_true",
        help="Disable the click-through screen overlay, cursor aura, and status HUD.",
    )
    p.add_argument(
        "--no-hooks",
        action="store_true",
        help="Disable low-level physical mouse/keyboard takeover hooks.",
    )
    p.add_argument(
        "--capture-visible",
        default=None,
        help=(
            "Comma-separated overlays visible in screenshots & screen recordings: "
            "none, all, overlay (canvas+hud), canvas (drawings/cursor trail), hud (status pill), "
            f"bar (command bar & confirm popups), pip (live PiP). Default: {CAPTURE_VISIBLE_DEFAULT} "
            "(or PRISMDESK_CAPTURE_VISIBLE env var)."
        ),
    )
    p.add_argument(
        "--include-overlay-in-capture",
        action="store_true",
        help="Shorthand for --capture-visible all (shows all overlays, bar, and PiP in screenshots & recordings).",
    )
    p.add_argument(
        "--no-tray",
        action="store_true",
        help="Do not show the PrismDesk system tray icon (status, live activity log, pause).",
    )
    p.add_argument(
        "--no-log-file",
        action="store_true",
        help=r"Do not write the activity log to %%LOCALAPPDATA%%\PrismDesk\logs (kept 7 days, 1 MB per file).",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not inject OS input events (useful for testing).",
    )
    p.add_argument(
        "--log-level",
        default="WARNING",
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Logging level on stderr (default: WARNING).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "doctor":
        return _run_doctor(raw_argv[1:])
    if raw_argv and raw_argv[0] in ("setup-msrdpex", "download-msrdpex"):
        return _run_setup_msrdpex(raw_argv[1:])
    if raw_argv and raw_argv[0] == "install-child-autostart":
        return _run_install_child_autostart(raw_argv[1:])
    if raw_argv and raw_argv[0] == "uninstall-child-autostart":
        return _run_uninstall_child_autostart(raw_argv[1:])
    if raw_argv and raw_argv[0] == "install-browser":
        return _run_install_browser(raw_argv[1:])
    if raw_argv and raw_argv[0] == "uninstall-browser":
        return _run_uninstall_browser(raw_argv[1:])
    if raw_argv and raw_argv[0] == "connect":
        return _run_connect(raw_argv[1:])
    if raw_argv and raw_argv[0] == "disconnect":
        return _run_disconnect(raw_argv[1:])

    args = _build_parser().parse_args(raw_argv)

    # Never write anything to stdout in stdio mode — route all logs strictly to stderr.
    logging.basicConfig(
        stream=sys.stderr,
        level=getattr(logging, args.log_level),
        format="[prismdesk] %(levelname)s %(name)s: %(message)s",
    )
    log_path = None if args.no_log_file else setup_file_logging()

    is_loopback = args.host in ("127.0.0.1", "localhost", "::1")
    if args.auth_token_file:
        try:
            with open(args.auth_token_file, encoding="utf-8") as f:
                file_token = f.read().strip()
        except OSError as exc:
            print(f"[prismdesk] ERROR: Cannot read --auth-token-file: {exc}", file=sys.stderr)
            return 2
        if not file_token:
            print("[prismdesk] ERROR: --auth-token-file is empty.", file=sys.stderr)
            return 2
        args.auth_token = file_token
    auth_token = (args.auth_token or os.environ.get("PRISMDESK_AUTH_TOKEN", "")).strip() or None
    generated_token_path: str | None = None
    if args.http:
        if not is_loopback and not auth_token:
            print(
                "[prismdesk] ERROR: Refusing to bind non-loopback --host without --auth-token "
                "(or PRISMDESK_AUTH_TOKEN).",
                file=sys.stderr,
            )
            return 2
        if not auth_token:
            auth_token = secrets.token_urlsafe(32)
            generated_token_path = _announce_generated_token(auth_token, args.host, args.port)

    raw_capture_visible = (
        args.capture_visible
        if args.capture_visible is not None
        else (os.environ.get("PRISMDESK_CAPTURE_VISIBLE", "").strip() or None)
    )
    try:
        capture_vis = parse_capture_visible(
            raw_capture_visible,
            include_overlay_in_capture=args.include_overlay_in_capture,
        )
    except ValueError as exc:
        print(f"[prismdesk] ERROR: {exc}", file=sys.stderr)
        return 2

    raw_exclude_apps: list[str] = []
    env_ex = os.environ.get("PRISMDESK_EXCLUDE_APPS", "").strip()
    if env_ex:
        raw_exclude_apps.append(env_ex)
    if args.exclude_app:
        raw_exclude_apps.extend(args.exclude_app)

    try:
        max_batch_actions = parse_max_batch_actions(args.max_batch_actions)
    except ValueError as exc:
        print(f"[prismdesk] ERROR: {exc}", file=sys.stderr)
        return 2

    start_mode = "guide" if args.guide else ("hands_free" if args.hands_free else "supervised")

    rt = PrismDeskRuntime(
        enable_overlay=not args.no_overlay,
        enable_hooks=not args.no_hooks,
        enable_control_bar=not args.no_bar,
        show_bar_on_start=args.show_bar,
        exclude_overlay_from_capture=not args.include_overlay_in_capture,
        capture_visible=capture_vis,
        dry_run=args.dry_run,
        mode=start_mode,
        cursor_speed=args.cursor_speed,
        default_max_dim=args.max_dim,
        default_format=args.default_format,
        exclude_apps=raw_exclude_apps if raw_exclude_apps else None,
        include_default_exclude_apps=not args.no_default_exclude_apps,
        max_batch_actions=max_batch_actions,
        allow_private_clipboard=args.allow_private_clipboard,
    )
    mcp, _ = create_server(runtime=rt, host=args.host, port=args.port)
    if not args.no_tray:
        rt.start_tray(
            transport="http" if args.http else "stdio",
            http_url=f"http://{args.host}:{args.port}" if args.http else None,
            log_path=log_path,
        )

    try:
        if args.http:
            import uvicorn

            mcp.settings.stateless_http = True
            mcp.settings.json_response = True
            asgi_app = build_authenticated_http_app(
                mcp=mcp,
                auth_token=auth_token,
                host=args.host,
                port=args.port,
            )
            uvicorn.run(
                asgi_app,
                host=args.host,
                port=args.port,
                log_level=args.log_level.lower(),
            )
        else:
            anyio.run(_run_clean_stdio, mcp)
    except KeyboardInterrupt:
        pass
    finally:
        rt.close()
        if generated_token_path:
            try:
                if os.path.isfile(generated_token_path):
                    os.remove(generated_token_path)
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
