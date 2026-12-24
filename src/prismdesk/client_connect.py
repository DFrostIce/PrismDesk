"""One-command MCP client registration: ``prismdesk connect <client>`` & ``prismdesk disconnect <client>``.

Automatically registers (or removes) PrismDesk in popular MCP client configuration files
without disturbing any existing servers or settings, using atomic file replacement and
preserving UTF-8 BOM markers commonly written by Windows PowerShell and editors.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sys
from dataclasses import dataclass
from typing import Any

_UTF8_BOM = b"\xef\xbb\xbf"


@dataclass(frozen=True)
class ClientSpec:
    id: str
    label: str
    fmt: str  # "json" | "toml"
    root_key: str  # "mcpServers" | "servers" | "mcp_servers"
    include_stdio_type: bool = False


CLIENT_SPECS: dict[str, ClientSpec] = {
    "claude-desktop": ClientSpec("claude-desktop", "Claude Desktop", "json", "mcpServers"),
    "claude-code": ClientSpec("claude-code", "Claude Code", "json", "mcpServers"),
    "cursor": ClientSpec("cursor", "Cursor", "json", "mcpServers"),
    "antigravity": ClientSpec("antigravity", "Antigravity", "json", "mcpServers"),
    "vscode": ClientSpec("vscode", "VS Code", "json", "servers", include_stdio_type=True),
    "windsurf": ClientSpec("windsurf", "Windsurf", "json", "mcpServers"),
    "codex": ClientSpec("codex", "Codex CLI", "toml", "mcp_servers"),
}

CLIENT_ALIASES: dict[str, str] = {
    "claude": "claude-desktop",
    "claudedesktop": "claude-desktop",
    "claudecode": "claude-code",
    "code": "vscode",
    "vs-code": "vscode",
    "agy": "antigravity",
}


def normalize_client_name(name: str) -> str:
    key = str(name or "").strip().lower().replace("_", "-")
    key = CLIENT_ALIASES.get(key, key)
    if key not in CLIENT_SPECS:
        valid = ", ".join(sorted(CLIENT_SPECS.keys()))
        raise ValueError(f"Unknown MCP client {name!r}. Supported clients: {valid}")
    return key


def default_config_path(client_id: str) -> str:
    """Resolve the default configuration file path for ``client_id`` on the active OS."""
    cid = normalize_client_name(client_id)
    home = os.path.expanduser("~")
    appdata = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")

    if cid == "claude-desktop":
        if sys.platform == "win32":
            return os.path.join(appdata, "Claude", "claude_desktop_config.json")
        if sys.platform == "darwin":
            return os.path.join(home, "Library", "Application Support", "Claude", "claude_desktop_config.json")
        return os.path.join(home, ".config", "Claude", "claude_desktop_config.json")

    if cid == "claude-code":
        return os.path.join(home, ".claude.json")

    if cid == "cursor":
        return os.path.join(home, ".cursor", "mcp.json")

    if cid == "antigravity":
        return os.path.join(home, ".gemini", "antigravity", "mcp_config.json")

    if cid == "vscode":
        if sys.platform == "win32":
            return os.path.join(appdata, "Code", "User", "mcp.json")
        if sys.platform == "darwin":
            return os.path.join(home, "Library", "Application Support", "Code", "User", "mcp.json")
        return os.path.join(home, ".config", "Code", "User", "mcp.json")

    if cid == "windsurf":
        return os.path.join(home, ".codeium", "windsurf", "mcp_config.json")

    if cid == "codex":
        return os.path.join(home, ".codex", "config.toml")

    raise ValueError(f"Unsupported client: {cid}")


def build_server_entry(
    spec: ClientSpec,
    *,
    extra_args: list[str] | None = None,
    command: str | None = None,
) -> dict[str, Any]:
    """Build the MCP server entry dict for ``spec``."""
    args = ["-m", "prismdesk.cli"]
    if extra_args:
        args.extend(extra_args)
    entry: dict[str, Any] = {
        "command": command or sys.executable,
        "args": args,
    }
    if spec.include_stdio_type:
        entry = {"type": "stdio", **entry}
    return entry


def _read_text_preserving_bom(path: str) -> tuple[str, bool]:
    if not os.path.isfile(path):
        return ("", False)
    with open(path, "rb") as fh:
        raw = fh.read()
    has_bom = raw.startswith(_UTF8_BOM)
    text = raw[len(_UTF8_BOM) :].decode("utf-8") if has_bom else raw.decode("utf-8")
    return (text, has_bom)


def _write_text_atomic(path: str, text: str, *, with_bom: bool = False) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    raw = (_UTF8_BOM if with_bom else b"") + text.encode("utf-8")
    tmp = f"{path}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(raw)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def _toml_quote(s: str) -> str:
    return json.dumps(str(s), ensure_ascii=False)


def _render_toml_section(section_header: str, entry: dict[str, Any]) -> str:
    args_toml = ", ".join(_toml_quote(a) for a in entry["args"])
    return (
        f"[{section_header}]\n"
        f"command = {_toml_quote(entry['command'])}\n"
        f"args = [{args_toml}]\n"
    )


def _update_toml_server(text: str, root_key: str, server_name: str, entry: dict[str, Any] | None) -> tuple[str, bool]:
    """Insert, replace, or remove a ``[root_key.server_name]`` TOML table without touching other tables."""
    header = f"{root_key}.{server_name}"
    pattern = re.compile(
        rf"(?ms)^\[{re.escape(header)}\][ \t]*\r?\n.*?(?=^\[|\Z)"
    )
    had_existing = bool(pattern.search(text))

    if entry is None:
        if not had_existing:
            return (text, False)
        updated = pattern.sub("", text).rstrip() + ("\n" if text.strip() else "")
        return (updated, True)

    block = _render_toml_section(header, entry)
    if had_existing:
        updated = pattern.sub(lambda _m: block + "\n", text, count=1)
        updated = re.sub(r"\n{3,}", "\n\n", updated).rstrip() + "\n"
        return (updated, True)

    stripped = text.rstrip()
    updated = (stripped + "\n\n" + block) if stripped else block
    return (updated, True)


def _toml_has_server(text: str, root_key: str, server_name: str) -> bool:
    header = f"{root_key}.{server_name}"
    return bool(re.search(rf"(?m)^\[{re.escape(header)}\][ \t]*$", text))


def connect_client(
    client_id: str,
    *,
    server_name: str = "prismdesk",
    config_path: str | None = None,
    extra_args: list[str] | None = None,
    command: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Register PrismDesk in an MCP client's config file (preserving BOM and existing servers)."""
    cid = normalize_client_name(client_id)
    spec = CLIENT_SPECS[cid]
    path = os.path.abspath(config_path) if config_path else default_config_path(cid)
    entry = build_server_entry(spec, extra_args=extra_args, command=command)

    text, has_bom = _read_text_preserving_bom(path)
    existed = os.path.isfile(path)

    if spec.fmt == "json":
        if text.strip():
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Existing config {path} is not valid JSON: {exc}") from exc
            if not isinstance(data, dict):
                raise ValueError(f"Existing config {path} must be a JSON object.")
        else:
            data = {}
        servers = data.get(spec.root_key)
        if servers is None:
            servers = {}
            data[spec.root_key] = servers
        elif not isinstance(servers, dict):
            raise ValueError(f"Expected {spec.root_key!r} in {path} to be a JSON object.")
        updated_existing = server_name in servers
        servers[server_name] = entry
        out_text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    else:
        updated_existing = _toml_has_server(text, spec.root_key, server_name)
        out_text, _ = _update_toml_server(text, spec.root_key, server_name, entry)

    if not dry_run:
        _write_text_atomic(path, out_text, with_bom=has_bom)

    return {
        "ok": True,
        "action": "connect",
        "client": cid,
        "label": spec.label,
        "server_name": server_name,
        "config_path": path,
        "config_existed": existed,
        "updated_existing": updated_existing,
        "bom_preserved": has_bom,
        "dry_run": bool(dry_run),
        "entry": entry,
    }


def disconnect_client(
    client_id: str,
    *,
    server_name: str = "prismdesk",
    config_path: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Remove PrismDesk from an MCP client's config file (preserving BOM and all other servers)."""
    cid = normalize_client_name(client_id)
    spec = CLIENT_SPECS[cid]
    path = os.path.abspath(config_path) if config_path else default_config_path(cid)

    if not os.path.isfile(path):
        return {
            "ok": True,
            "action": "disconnect",
            "client": cid,
            "label": spec.label,
            "server_name": server_name,
            "config_path": path,
            "removed": False,
            "dry_run": bool(dry_run),
        }

    text, has_bom = _read_text_preserving_bom(path)
    removed = False

    if spec.fmt == "json":
        if text.strip():
            data = json.loads(text)
            if isinstance(data, dict) and isinstance(data.get(spec.root_key), dict):
                if server_name in data[spec.root_key]:
                    del data[spec.root_key][server_name]
                    removed = True
                    out_text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
                    if not dry_run:
                        _write_text_atomic(path, out_text, with_bom=has_bom)
    else:
        out_text, removed = _update_toml_server(text, spec.root_key, server_name, None)
        if removed and not dry_run:
            _write_text_atomic(path, out_text, with_bom=has_bom)

    return {
        "ok": True,
        "action": "disconnect",
        "client": cid,
        "label": spec.label,
        "server_name": server_name,
        "config_path": path,
        "removed": removed,
        "bom_preserved": has_bom,
        "dry_run": bool(dry_run),
    }


def list_clients(*, server_name: str = "prismdesk") -> list[dict[str, Any]]:
    """Inspect all supported MCP clients and report whether their config exists & has PrismDesk connected."""
    out: list[dict[str, Any]] = []
    for cid, spec in CLIENT_SPECS.items():
        path = default_config_path(cid)
        exists = os.path.isfile(path)
        parent_exists = os.path.isdir(os.path.dirname(path))
        connected = False
        if exists:
            try:
                text, _ = _read_text_preserving_bom(path)
                if spec.fmt == "json" and text.strip():
                    data = json.loads(text)
                    connected = isinstance(data, dict) and isinstance(data.get(spec.root_key), dict) and server_name in data[spec.root_key]
                elif spec.fmt == "toml":
                    connected = _toml_has_server(text, spec.root_key, server_name)
            except Exception:
                connected = False
        out.append(
            {
                "client": cid,
                "label": spec.label,
                "config_path": path,
                "detected": exists or parent_exists,
                "config_exists": exists,
                "connected": connected,
            }
        )
    return out
