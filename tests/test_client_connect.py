"""Tests for `prismdesk connect` and `prismdesk disconnect` MCP client registration."""

from __future__ import annotations

import json

import pytest

from prismdesk import client_connect
from prismdesk.cli import main as cli_main


def test_connect_and_disconnect_json_preserves_existing_servers_and_bom(tmp_path):
    cfg = tmp_path / "mcp_config.json"
    initial = json.dumps(
        {"mcpServers": {"other-tool": {"command": "node", "args": ["server.js"]}}, "theme": "dark"},
        indent=2,
    )
    # Write with a Windows UTF-8 BOM
    cfg.write_bytes(b"\xef\xbb\xbf" + initial.encode("utf-8"))

    res = client_connect.connect_client(
        "antigravity",
        config_path=str(cfg),
        extra_args=["--show-bar"],
        command=r"C:\PrismDesk\runtime\python.exe",
    )
    assert res["ok"] is True
    assert res["bom_preserved"] is True
    assert res["updated_existing"] is False

    raw = cfg.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")  # BOM preserved!
    data = json.loads(raw[3:].decode("utf-8"))
    assert data["theme"] == "dark"
    assert "other-tool" in data["mcpServers"]
    assert data["mcpServers"]["prismdesk"] == {
        "command": r"C:\PrismDesk\runtime\python.exe",
        "args": ["-m", "prismdesk.cli", "--show-bar"],
    }

    # Disconnect removes only prismdesk, preserving BOM and other-tool
    dis = client_connect.disconnect_client("antigravity", config_path=str(cfg))
    assert dis["ok"] is True and dis["removed"] is True and dis["bom_preserved"] is True
    raw2 = cfg.read_bytes()
    assert raw2.startswith(b"\xef\xbb\xbf")
    data2 = json.loads(raw2[3:].decode("utf-8"))
    assert "prismdesk" not in data2["mcpServers"]
    assert "other-tool" in data2["mcpServers"]


def test_vscode_uses_servers_key_with_stdio_type(tmp_path):
    cfg = tmp_path / "mcp.json"
    res = client_connect.connect_client("vscode", config_path=str(cfg), command="python.exe")
    assert res["ok"] is True
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["servers"]["prismdesk"] == {
        "type": "stdio",
        "command": "python.exe",
        "args": ["-m", "prismdesk.cli"],
    }


def test_codex_toml_connect_update_and_disconnect(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text('model = "gpt-5"\n\n[mcp_servers.other]\ncommand = "npx"\nargs = ["-y", "other"]\n', encoding="utf-8")

    res = client_connect.connect_client("codex", config_path=str(cfg), command=r"C:\py\python.exe")
    assert res["ok"] is True and res["updated_existing"] is False
    txt = cfg.read_text(encoding="utf-8")
    assert 'model = "gpt-5"' in txt
    assert "[mcp_servers.other]" in txt
    assert "[mcp_servers.prismdesk]" in txt
    assert 'command = "C:\\\\py\\\\python.exe"' in txt

    # Updating replaces in place without duplicating the section
    res2 = client_connect.connect_client(
        "codex", config_path=str(cfg), command=r"C:\py\python.exe", extra_args=["--guide"]
    )
    assert res2["updated_existing"] is True
    txt2 = cfg.read_text(encoding="utf-8")
    assert txt2.count("[mcp_servers.prismdesk]") == 1
    assert '"--guide"' in txt2

    # Disconnect removes only prismdesk
    dis = client_connect.disconnect_client("codex", config_path=str(cfg))
    assert dis["removed"] is True
    txt3 = cfg.read_text(encoding="utf-8")
    assert "[mcp_servers.prismdesk]" not in txt3
    assert "[mcp_servers.other]" in txt3


def test_connect_dry_run_does_not_write_file(tmp_path):
    cfg = tmp_path / "cursor_mcp.json"
    res = client_connect.connect_client("cursor", config_path=str(cfg), dry_run=True)
    assert res["ok"] is True and res["dry_run"] is True
    assert not cfg.exists()


def test_unknown_client_raises():
    with pytest.raises(ValueError, match="Unknown MCP client"):
        client_connect.normalize_client_name("not-a-real-client")


def test_cli_connect_disconnect_and_list(tmp_path, capsys):
    cfg = tmp_path / "claude.json"
    rc = cli_main(["connect", "claude-code", "--path", str(cfg), "--show-bar", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["client"] == "claude-code"
    assert "--show-bar" in out["entry"]["args"]

    rc_dis = cli_main(["disconnect", "claude-code", "--path", str(cfg), "--json"])
    assert rc_dis == 0
    out_dis = json.loads(capsys.readouterr().out)
    assert out_dis["ok"] is True and out_dis["removed"] is True

    rc_list = cli_main(["connect", "list", "--json"])
    assert rc_list == 0
    out_list = json.loads(capsys.readouterr().out)
    assert out_list["ok"] is True and len(out_list["clients"]) == len(client_connect.CLIENT_SPECS)
