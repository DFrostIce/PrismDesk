"""Windows UI Automation (UIA) accessibility tree inspection and element targeting."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import re
import sys
import threading
from typing import Any

from . import ensure_dpi_aware
from .coords import CoordSpace, canonical_to_physical, physical_rect_to_canonical

# Standard UIA ControlType IDs -> human-readable names
CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
    50039: "SemanticZoom",
    50040: "AppBar",
}

INTERACTIVE_CONTROL_TYPES: set[int] = {
    50000,  # Button
    50002,  # CheckBox
    50003,  # ComboBox
    50004,  # Edit
    50005,  # Hyperlink
    50007,  # ListItem
    50011,  # MenuItem
    50013,  # RadioButton
    50015,  # Slider
    50016,  # Spinner
    50019,  # TabItem
    50024,  # TreeItem
    50029,  # DataItem
    50030,  # Document
    50031,  # SplitButton
}

UIA_VALUE_PATTERN_ID = 10002
UIA_TOGGLE_PATTERN_ID = 10015
UIA_INVOKE_PATTERN_ID = 10000
UIA_CONTROL_TYPE_PROPERTY_ID = 30003
TREE_SCOPE_SUBTREE = 7
CLSID_CUIAutomation = "{ff48dba4-60ef-4201-aa87-54103eef594e}"

_tls = threading.local()


def _get_uia():
    """Return a thread-local (uia_client, uia_mod) initialized with COM."""
    if sys.platform != "win32":
        raise RuntimeError("Windows UI Automation is only available on Windows.")
    cached = getattr(_tls, "uia", None)
    if cached is not None:
        return cached
    import comtypes
    import comtypes.client

    try:
        comtypes.CoInitialize()
    except OSError:
        pass
    mod = comtypes.client.GetModule("UIAutomationCore.dll")
    client = comtypes.client.CreateObject(CLSID_CUIAutomation, interface=mod.IUIAutomation)
    _tls.uia = (client, mod)
    return client, mod


def _safe_rect(el) -> tuple[int, int, int, int] | None:
    try:
        r = el.CurrentBoundingRectangle
        left, top, right, bottom = int(r.left), int(r.top), int(r.right), int(r.bottom)
        if right <= left or bottom <= top:
            return None
        return left, top, right, bottom
    except Exception:
        return None


def _extract_value(el, mod) -> str | None:
    try:
        try:
            if bool(el.CurrentIsPassword):
                return "[REDACTED PASSWORD]"
        except Exception:
            pass
        pat = el.GetCurrentPattern(UIA_VALUE_PATTERN_ID)
        if pat:
            vp = pat.QueryInterface(mod.IUIAutomationValuePattern)
            val = vp.CurrentValue
            if val:
                s = str(val)
                return s if len(s) <= 200 else s[:197] + "..."
    except Exception:
        pass
    return None


def _extract_toggle(el, mod) -> str | None:
    try:
        pat = el.GetCurrentPattern(UIA_TOGGLE_PATTERN_ID)
        if pat:
            tp = pat.QueryInterface(mod.IUIAutomationTogglePattern)
            state = int(tp.CurrentToggleState)
            return {0: "off", 1: "on", 2: "indeterminate"}.get(state, str(state))
    except Exception:
        pass
    return None


def _element_to_dict(el, mod, cs: CoordSpace, depth: int) -> dict[str, Any] | None:
    rect = _safe_rect(el)
    if rect is None:
        return None
    left, top, right, bottom = rect
    try:
        ctype_id = int(el.CurrentControlType)
    except Exception:
        ctype_id = 50025
    try:
        name = str(el.CurrentName or "").strip()
    except Exception:
        name = ""
    try:
        auto_id = str(el.CurrentAutomationId or "").strip()
    except Exception:
        auto_id = ""
    try:
        enabled = bool(el.CurrentIsEnabled)
    except Exception:
        enabled = True
    try:
        focused = bool(el.CurrentHasKeyboardFocus)
    except Exception:
        focused = False
    try:
        offscreen = bool(el.CurrentIsOffscreen)
    except Exception:
        offscreen = False

    if offscreen:
        return None

    item: dict[str, Any] = {
        "control_type": CONTROL_TYPE_NAMES.get(ctype_id, f"Type_{ctype_id}"),
        "name": name[:160],
        "rect": physical_rect_to_canonical(cs, left, top, right, bottom),
        "enabled": enabled,
        "depth": depth,
    }
    if auto_id:
        item["automation_id"] = auto_id[:80]
    if focused:
        item["focused"] = True
    val = _extract_value(el, mod)
    if val is not None:
        item["value"] = val
    tog = _extract_toggle(el, mod)
    if tog is not None:
        item["toggle"] = tog
    return item


def _resolve_root(uia, cs: CoordSpace, hwnd: int | None, x: int | None, y: int | None):
    if x is not None and y is not None:
        px, py = canonical_to_physical(cs, x, y)
        pt = wt.POINT(px, py)
        return uia.ElementFromPoint(pt), "point"
    if hwnd is not None:
        return uia.ElementFromHandle(wt.HWND(hwnd)), "hwnd"
    fg = ctypes.windll.user32.GetForegroundWindow()
    if fg:
        return uia.ElementFromHandle(wt.HWND(fg)), "foreground_window"
    return uia.GetRootElement(), "desktop"


def _build_interactive_condition(uia):
    """Build a native C++ UIA OrCondition matching all interactive control types."""
    conds = [
        uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, ct)
        for ct in sorted(INTERACTIVE_CONTROL_TYPES)
    ]
    cur = conds[0]
    for nxt in conds[1:]:
        cur = uia.CreateOrCondition(cur, nxt)
    return cur


def inspect_ui(
    cs: CoordSpace,
    hwnd: int | None = None,
    x: int | None = None,
    y: int | None = None,
    max_depth: int = 8,
    max_elements: int = 120,
    interactive_only: bool = True,
) -> dict[str, Any]:
    """Inspect Windows UI Automation tree and return compact canonical element descriptors."""
    ensure_dpi_aware()
    uia, mod = _get_uia()
    root, scope = _resolve_root(uia, cs, hwnd=hwnd, x=x, y=y)
    if not root:
        return {"ok": False, "error": "Could not resolve UI Automation root element."}

    root_info = _element_to_dict(root, mod, cs, depth=0)
    elements: list[dict[str, Any]] = []
    truncated = False

    if scope == "point" and root_info is not None:
        elements.append(root_info)

    # Fast native C++ FindAll(Subtree) works even on deep Electron/Chromium trees
    try:
        cond = _build_interactive_condition(uia) if interactive_only else uia.CreateTrueCondition()
        arr = root.FindAll(TREE_SCOPE_SUBTREE, cond)
        if arr:
            total = int(arr.Length)
            for i in range(total):
                if len(elements) >= max_elements:
                    truncated = True
                    break
                el = arr.GetElement(i)
                desc = _element_to_dict(el, mod, cs, depth=1)
                if desc is not None:
                    elements.append(desc)
        return {
            "ok": True,
            "scope": scope,
            "root": root_info,
            "count": len(elements),
            "truncated": truncated,
            "elements": elements,
        }
    except Exception:
        pass

    # Fallback: iterative DFS via ControlViewWalker
    walker = uia.ControlViewWalker
    stack: list[tuple[Any, int]] = [(root, 0)]
    visited = 0
    max_visits = max(max_elements * 12, 800)

    while stack:
        node, depth = stack.pop()
        if depth >= max_depth:
            continue
        try:
            child = walker.GetFirstChildElement(node)
        except Exception:
            continue

        children: list[Any] = []
        while child:
            visited += 1
            if visited > max_visits:
                truncated = True
                break
            children.append(child)
            try:
                child = walker.GetNextSiblingElement(child)
            except Exception:
                break

        for ch in reversed(children):
            try:
                ctype_id = int(ch.CurrentControlType)
            except Exception:
                ctype_id = 50025

            include = True
            if interactive_only:
                is_inter = ctype_id in INTERACTIVE_CONTROL_TYPES
                try:
                    has_name = bool(str(ch.CurrentName or "").strip())
                except Exception:
                    has_name = False
                include = is_inter or (scope == "point" and ctype_id == 50020 and has_name)

            if include:
                desc = _element_to_dict(ch, mod, cs, depth=depth + 1)
                if desc is not None:
                    elements.append(desc)
                    if len(elements) >= max_elements:
                        truncated = True
                        break

            if depth + 1 < max_depth:
                stack.append((ch, depth + 1))

        if truncated:
            break

    return {
        "ok": True,
        "scope": scope,
        "root": root_info,
        "count": len(elements),
        "truncated": truncated,
        "elements": elements,
    }


def find_ui_elements(
    cs: CoordSpace,
    name: str | None = None,
    name_regex: str | None = None,
    control_type: str | None = None,
    automation_id: str | None = None,
    hwnd: int | None = None,
    max_depth: int = 12,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Search the UIA tree for elements matching name/regex/control_type/automation_id."""
    ensure_dpi_aware()
    uia, mod = _get_uia()
    root, _scope = _resolve_root(uia, cs, hwnd=hwnd, x=None, y=None)
    if not root:
        return []

    name_lower = name.strip().lower() if name else None
    if name_regex and len(name_regex) > 256:
        raise ValueError("name_regex exceeds maximum length of 256 characters.")
    try:
        name_re = re.compile(name_regex, re.IGNORECASE) if name_regex else None
    except re.error as exc:
        raise ValueError(f"Invalid name_regex: {exc}") from exc
    ctype_lower = control_type.strip().lower() if control_type else None
    auto_lower = automation_id.strip().lower() if automation_id else None

    matches: list[dict[str, Any]] = []
    try:
        # Narrow C++ FindAll by control_type if specified, otherwise search all subtree nodes
        target_ct_id = None
        if ctype_lower:
            for cid, cname in CONTROL_TYPE_NAMES.items():
                if cname.lower() == ctype_lower:
                    target_ct_id = cid
                    break
        cond = (
            uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY_ID, target_ct_id)
            if target_ct_id is not None
            else uia.CreateTrueCondition()
        )
        arr = root.FindAll(TREE_SCOPE_SUBTREE, cond)
        if arr:
            total = int(arr.Length)
            for i in range(total):
                el = arr.GetElement(i)
                desc = _element_to_dict(el, mod, cs, depth=1)
                if desc is None:
                    continue
                if ctype_lower and desc["control_type"].lower() != ctype_lower:
                    continue
                if auto_lower and desc.get("automation_id", "").lower() != auto_lower:
                    continue
                if name_lower is not None:
                    el_name = desc["name"].lower()
                    if el_name != name_lower and name_lower not in el_name:
                        continue
                if name_re is not None and not name_re.search(desc["name"]):
                    continue
                matches.append(desc)
                if len(matches) >= limit:
                    break
        return matches
    except Exception:
        return matches
