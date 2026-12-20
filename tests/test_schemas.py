"""Tests ensuring JSON Schemas stay flat and cross-client safe across all MCP clients."""

from __future__ import annotations

from pydantic import TypeAdapter

from prismdesk.schemas import Action, OverlayItem


def _assert_no_null_anyof_or_oneof(node, path="root"):
    if isinstance(node, dict):
        assert "oneOf" not in node, f"Unexpected oneOf at {path}"
        assert "discriminator" not in node, f"Unexpected discriminator at {path}"
        any_of = node.get("anyOf")
        if isinstance(any_of, list):
            assert {"type": "null"} not in any_of, f"Unflattened null anyOf at {path}: {any_of}"
        for k, v in node.items():
            _assert_no_null_anyof_or_oneof(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, item in enumerate(node):
            _assert_no_null_anyof_or_oneof(item, f"{path}[{i}]")


def test_action_union_schema_is_clean():
    schema = TypeAdapter(Action).json_schema()
    _assert_no_null_anyof_or_oneof(schema)
    assert "anyOf" in schema
    assert len(schema["anyOf"]) == 17


def test_overlay_union_schema_is_clean():
    schema = TypeAdapter(OverlayItem).json_schema()
    _assert_no_null_anyof_or_oneof(schema)
    assert "anyOf" in schema
    assert len(schema["anyOf"]) == 6
