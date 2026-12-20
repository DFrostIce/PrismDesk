"""Cross-client-safe Pydantic schemas for PrismDesk MCP actions and overlays.

Designed for maximum compatibility across all MCP clients and LLM providers:
- Unwraps `anyOf: [T, {"type": "null"}]` on optional fields into `T` so strict
  JSON Schema renderers never collapse branches to `unknown`.
- Uses plain `Union` (`anyOf`, never `oneOf` or `discriminator`) with required
  `Literal` tags.
- Keeps defaults, ranges, and units explicit in field descriptions.
"""

from __future__ import annotations

from typing import Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, GetJsonSchemaHandler, field_validator
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

Button = Literal["left", "right", "middle"]
ScrollDirection = Literal["up", "down", "left", "right"]
TypeMethod = Literal["auto", "keyboard", "clipboard"]
ImageFormat = Literal["jpeg", "webp", "png"]
ClipboardAction = Literal["get", "set", "clear"]


class _CleanModel(BaseModel):
    """Base model emitting compact, null-unwrapped JSON Schemas."""

    model_config = ConfigDict(extra="forbid")

    @classmethod
    def __get_pydantic_json_schema__(
        cls,
        core_schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        schema = handler(core_schema)
        resolved = handler.resolve_ref_schema(schema)
        required = set(resolved.get("required", ()))
        props = resolved.get("properties")
        if isinstance(props, dict):
            for name, prop in props.items():
                if name in required or not isinstance(prop, dict):
                    continue
                any_of = prop.get("anyOf")
                if (
                    isinstance(any_of, list)
                    and len(any_of) == 2
                    and {"type": "null"} in any_of
                ):
                    non_null = next(
                        (branch for branch in any_of if branch != {"type": "null"}),
                        None,
                    )
                    if isinstance(non_null, dict):
                        prop.pop("anyOf")
                        for k, v in non_null.items():
                            prop.setdefault(k, v)
        return schema


# ---- Input Action Schemas ----


class ClickAction(_CleanModel):
    """Move to canonical (x, y) and click."""

    type: Literal["click"] = Field(..., description="Action type: 'click'.")
    x: int = Field(..., description="Canonical X px (screenshot coords).")
    y: int = Field(..., description="Canonical Y px (screenshot coords).")
    button: Button = Field(
        default="left", description="Button: left|right|middle (default 'left')."
    )
    count: int = Field(default=1, ge=1, le=3, description="Click count 1..3 (default 1).")
    modifiers: Optional[list[str]] = Field(
        default=None,
        description="Held modifier keys e.g. ['ctrl','shift'] (default none).",
    )


class DoubleClickAction(_CleanModel):
    """Move to canonical (x, y) and double-click."""

    type: Literal["double_click"] = Field(..., description="Action type: 'double_click'.")
    x: int = Field(..., description="Canonical X px (screenshot coords).")
    y: int = Field(..., description="Canonical Y px (screenshot coords).")
    button: Button = Field(
        default="left", description="Button: left|right|middle (default 'left')."
    )
    modifiers: Optional[list[str]] = Field(
        default=None,
        description="Held modifier keys e.g. ['ctrl'] (default none).",
    )


class TripleClickAction(_CleanModel):
    """Move to canonical (x, y) and triple-click."""

    type: Literal["triple_click"] = Field(..., description="Action type: 'triple_click'.")
    x: int = Field(..., description="Canonical X px (screenshot coords).")
    y: int = Field(..., description="Canonical Y px (screenshot coords).")
    button: Button = Field(
        default="left", description="Button: left|right|middle (default 'left')."
    )
    modifiers: Optional[list[str]] = Field(
        default=None,
        description="Held modifier keys (default none).",
    )


class MoveAction(_CleanModel):
    """Move pointer to canonical (x, y) (or relative dx, dy) without clicking."""

    type: Literal["move"] = Field(..., description="Action type: 'move'.")
    x: int = Field(..., description="Canonical X px (or relative delta X when relative=true).")
    y: int = Field(..., description="Canonical Y px (or relative delta Y when relative=true).")
    relative: bool = Field(
        default=False,
        description="Treat (x, y) as relative offset from current cursor (default false).",
    )
    speed: Optional[float] = Field(
        default=None,
        ge=1.0,
        le=50000.0,
        description="Optional cursor speed override in pts/s (>5200 = instant; omit for active preset).",
    )


class MouseDownAction(_CleanModel):
    """Press and hold a mouse button (optionally moving to (x, y) first)."""

    type: Literal["mouse_down"] = Field(..., description="Action type: 'mouse_down'.")
    button: Button = Field(
        default="left", description="Button: left|right|middle (default 'left')."
    )
    x: Optional[int] = Field(default=None, description="Optional canonical X px before press.")
    y: Optional[int] = Field(default=None, description="Optional canonical Y px before press.")


class MouseUpAction(_CleanModel):
    """Release a mouse button (optionally moving to (x, y) first)."""

    type: Literal["mouse_up"] = Field(..., description="Action type: 'mouse_up'.")
    button: Button = Field(
        default="left", description="Button: left|right|middle (default 'left')."
    )
    x: Optional[int] = Field(default=None, description="Optional canonical X px before release.")
    y: Optional[int] = Field(default=None, description="Optional canonical Y px before release.")


class DragAction(_CleanModel):
    """Smoothly drag from (start_x, start_y) to (end_x, end_y)."""

    type: Literal["drag"] = Field(..., description="Action type: 'drag'.")
    start_x: int = Field(..., description="Start canonical X px.")
    start_y: int = Field(..., description="Start canonical Y px.")
    end_x: int = Field(..., description="End canonical X px.")
    end_y: int = Field(..., description="End canonical Y px.")
    button: Button = Field(
        default="left", description="Button: left|right|middle (default 'left')."
    )
    steps: int = Field(default=12, ge=2, le=60, description="Interpolation steps 2..60 (default 12).")
    duration_ms: int = Field(
        default=180, ge=0, le=5000, description="Total drag duration in ms 0..5000 (default 180)."
    )


class PathAction(_CleanModel):
    """Draw a continuous multi-point stroke (brushes/lasso/curves) or click polygon vertices along canonical waypoints."""

    type: Literal["path"] = Field(..., description="Action type: 'path'.")
    points: list[list[int]] = Field(
        ...,
        min_length=2,
        max_length=2000,
        description="Ordered canonical [[x, y], ...] waypoints (2..2000 points).",
    )
    button: Button = Field(
        default="left", description="Mouse button: left|right|middle (default 'left')."
    )
    mode: Literal["stroke", "click"] = Field(
        default="stroke",
        description=(
            "'stroke' holds button down continuously across all waypoints (freehand brush/pen/lasso/curves); "
            "'click' drags p0->p1 then clicks each remaining vertex (Paint/CAD Polygon tools)."
        ),
    )
    closed: bool = Field(
        default=False,
        description="Close the path back to points[0] at the end (default false).",
    )
    duration_ms: int = Field(
        default=180,
        ge=0,
        le=15000,
        description="Total path duration ms 0..15000 (default 180; 0=instant).",
    )
    steps_per_segment: int = Field(
        default=3,
        ge=1,
        le=30,
        description="Interpolation steps per segment in 'stroke' mode (default 3).",
    )

    @field_validator("points")
    @classmethod
    def _validate_points(cls, value: list[list[int]]) -> list[list[int]]:
        for pt in value:
            if len(pt) != 2:
                raise ValueError("Each path waypoint must be a 2-element [x, y] pair.")
        return value


class ScrollAction(_CleanModel):
    """Scroll mouse wheel at optional (x, y)."""

    type: Literal["scroll"] = Field(..., description="Action type: 'scroll'.")
    direction: ScrollDirection = Field(
        default="down", description="Direction: up|down|left|right (default 'down')."
    )
    amount: int = Field(default=3, ge=1, le=50, description="Wheel notches 1..50 (default 3).")
    x: Optional[int] = Field(default=None, description="Optional canonical X px to move to first.")
    y: Optional[int] = Field(default=None, description="Optional canonical Y px to move to first.")


class TypeAction(_CleanModel):
    """Type literal UTF-8 text into the focused window (layout-independent)."""

    type: Literal["type"] = Field(..., description="Action type: 'type'.")
    text: str = Field(..., description="Literal UTF-8 text to input.")
    method: TypeMethod = Field(
        default="auto",
        description="Method: auto|keyboard|clipboard (default 'auto': Unicode typing <=120 chars, clipboard paste for longer/multiline).",
    )
    paste_combo: Optional[list[str]] = Field(
        default=None,
        description="Custom paste chord for clipboard method e.g. ['ctrl','shift','v'] (default ['ctrl','v']).",
    )


class KeypressAction(_CleanModel):
    """Press and release a key or chord (e.g. ['ctrl','l'], ['enter'], ['alt','f4'])."""

    type: Literal["keypress"] = Field(..., description="Action type: 'keypress'.")
    keys: list[str] = Field(
        ...,
        min_length=1,
        max_length=6,
        description="Key chord e.g. ['ctrl','c'], ['win','r'], ['enter'], ['f5'].",
    )


class KeyDownAction(_CleanModel):
    """Press and hold a single key."""

    type: Literal["key_down"] = Field(..., description="Action type: 'key_down'.")
    key: str = Field(..., description="Key name e.g. 'ctrl', 'shift', 'alt', 'a', 'space'.")


class KeyUpAction(_CleanModel):
    """Release a held key."""

    type: Literal["key_up"] = Field(..., description="Action type: 'key_up'.")
    key: str = Field(..., description="Key name to release.")


class HoldKeyAction(_CleanModel):
    """Press and hold a key for duration_ms milliseconds, then release."""

    type: Literal["hold_key"] = Field(..., description="Action type: 'hold_key'.")
    key: str = Field(..., description="Key name to hold.")
    duration_ms: int = Field(
        default=250, ge=10, le=5000, description="Hold duration ms 10..5000 (default 250)."
    )


class WaitAction(_CleanModel):
    """Pause for ms milliseconds (interruptible by user takeover)."""

    type: Literal["wait"] = Field(..., description="Action type: 'wait'.")
    ms: int = Field(default=250, ge=0, le=10000, description="Sleep ms 0..10000 (default 250).")


class WaitForChangeAction(_CleanModel):
    """Wait at 60 Hz until desktop pixels change (or match target_color) before continuing the batch."""

    type: Literal["wait_for_change"] = Field(..., description="Action type: 'wait_for_change'.")
    timeout_ms: int = Field(default=3000, ge=50, le=30000, description="Max wait ms (default 3000).")
    min_change_pct: float = Field(default=0.25, ge=0.01, le=100.0, description="Min % changed pixels (default 0.25).")
    region: Optional[list[int]] = Field(
        default=None, min_length=4, max_length=4, description="Optional canonical ROI [x, y, width, height]."
    )
    target_color: Optional[str] = Field(
        default=None, description="Optional '#RRGGBB' RGB color to wait for instead of pixel diff."
    )
    color_tolerance: int = Field(default=24, ge=1, le=200, description="RGB channel tolerance (default 24).")
    settle_ms: int = Field(default=40, ge=0, le=2000, description="Brief settle ms after change (default 40).")


class ClickElementAction(_CleanModel):
    """Find a Windows UI Automation control by name/role/id and click it inside an act() batch."""

    type: Literal["click_element"] = Field(..., description="Action type: 'click_element'.")
    name: Optional[str] = Field(default=None, description="Case-insensitive element name or substring.")
    name_regex: Optional[str] = Field(default=None, description="Optional regex matching element name.")
    control_type: Optional[str] = Field(default=None, description="Optional UIA control type e.g. 'Button', 'Edit'.")
    automation_id: Optional[str] = Field(default=None, description="Optional UIA AutomationId.")
    hwnd: Optional[int] = Field(default=None, description="Optional window HWND to scope UIA search.")
    button: Button = Field(default="left", description="Mouse button: left|right|middle (default 'left').")
    count: int = Field(default=1, ge=1, le=3, description="Click count 1..3 (default 1).")
    wait_ms: int = Field(
        default=0, ge=0, le=15000, description="Retry until element appears for up to wait_ms (default 0)."
    )
    optional: bool = Field(
        default=False, description="If true, skip silently instead of failing when element is not found (ideal for popups)."
    )


class TypeElementAction(_CleanModel):
    """Find a Windows UIA input by name/role/id, click it, optionally clear it, type text, and optionally press Enter."""

    type: Literal["type_element"] = Field(..., description="Action type: 'type_element'.")
    text: str = Field(..., description="Literal UTF-8 text to type into the matched element.")
    name: Optional[str] = Field(default=None, description="Case-insensitive element name or substring.")
    name_regex: Optional[str] = Field(default=None, description="Optional regex matching element name.")
    control_type: Optional[str] = Field(default=None, description="Optional UIA control type e.g. 'Edit', 'ComboBox'.")
    automation_id: Optional[str] = Field(default=None, description="Optional UIA AutomationId.")
    hwnd: Optional[int] = Field(default=None, description="Optional window HWND to scope UIA search.")
    clear: bool = Field(default=False, description="Select-all and clear existing text before typing (default false).")
    press_enter: bool = Field(default=False, description="Press Enter after typing (default false).")
    method: TypeMethod = Field(default="auto", description="Typing method: auto|keyboard|clipboard (default 'auto').")
    wait_ms: int = Field(default=0, ge=0, le=15000, description="Retry until element appears for up to wait_ms (default 0).")
    optional: bool = Field(default=False, description="Skip silently if element is not found (default false).")


class FocusWindowAction(_CleanModel):
    """Restore and focus a matching Windows window right inside an act() batch (zero extra round-trip)."""

    type: Literal["focus_window"] = Field(..., description="Action type: 'focus_window'.")
    hwnd: Optional[int] = Field(default=None, description="Exact Win32 window handle.")
    title_regex: Optional[str] = Field(default=None, description="Case-insensitive regex matching window title.")
    process_name: Optional[str] = Field(default=None, description="Executable name e.g. 'chrome.exe' or 'notepad'.")
    pid: Optional[int] = Field(default=None, description="Process ID.")
    optional: bool = Field(default=False, description="Skip silently if no matching window exists (default false).")


class WaitForWindowAction(_CleanModel):
    """Wait until a matching Windows window appears (and optionally focus it) inside an act() batch."""

    type: Literal["wait_for_window"] = Field(..., description="Action type: 'wait_for_window'.")
    title_regex: Optional[str] = Field(default=None, description="Case-insensitive regex matching window title.")
    process_name: Optional[str] = Field(default=None, description="Executable name e.g. 'notepad.exe' or 'Code'.")
    timeout_ms: int = Field(default=5000, ge=50, le=30000, description="Max wait ms 50..30000 (default 5000).")
    focus: bool = Field(default=True, description="Focus the matched window once it appears (default true).")
    optional: bool = Field(default=False, description="Skip silently on timeout instead of failing (default false).")


Action = Union[
    ClickAction,
    DoubleClickAction,
    TripleClickAction,
    MoveAction,
    MouseDownAction,
    MouseUpAction,
    DragAction,
    PathAction,
    ScrollAction,
    TypeAction,
    KeypressAction,
    KeyDownAction,
    KeyUpAction,
    HoldKeyAction,
    WaitAction,
    WaitForChangeAction,
    ClickElementAction,
    TypeElementAction,
    FocusWindowAction,
    WaitForWindowAction,
]


# ---- Screen Overlay Schemas ----


class OverlayBox(_CleanModel):
    """Draw a rectangular outline, filled highlight, or frosted glass platter at canonical (x, y, width, height)."""

    kind: Literal["box", "rect", "highlight", "fill", "platter"] = Field(
        ...,
        description="Shape kind: 'box'|'rect' (outline), 'highlight'|'fill' (tinted), or 'platter' (frosted glass card).",
    )
    x: int = Field(..., description="Left canonical X px.")
    y: int = Field(..., description="Top canonical Y px.")
    width: int = Field(..., ge=1, description="Width in canonical px.")
    height: int = Field(..., ge=1, description="Height in canonical px.")
    color: str = Field(
        default="cyan",
        description="Color name (cyan|blue|green|yellow|orange|red|purple|pink|white) or '#RRGGBB'.",
    )
    label: str = Field(default="", description="Optional floating text tag or platter title.")
    thickness: int = Field(default=3, ge=1, le=12, description="Border px 1..12 (default 3).")
    radius: Optional[int] = Field(
        default=None, ge=0, le=60, description="Corner radius px for 'platter' (default 14)."
    )
    ttl_ms: Optional[int] = Field(
        default=None, ge=100, le=60000, description="Auto-hide after ms (default stays until cleared)."
    )
    id: Optional[str] = Field(default=None, description="Optional custom ID for later removal.")


class OverlayArrow(_CleanModel):
    """Draw an arrow or line from canonical (x1, y1) to (x2, y2)."""

    kind: Literal["arrow", "line"] = Field(..., description="Shape kind: 'arrow' or 'line'.")
    x1: int = Field(..., description="Start canonical X px.")
    y1: int = Field(..., description="Start canonical Y px.")
    x2: int = Field(..., description="End canonical X px (arrowhead target).")
    y2: int = Field(..., description="End canonical Y px (arrowhead target).")
    color: str = Field(default="cyan", description="Color name or '#RRGGBB' (default 'cyan').")
    label: str = Field(default="", description="Optional text tag near midpoint.")
    thickness: int = Field(default=3, ge=1, le=12, description="Line px 1..12 (default 3).")
    ttl_ms: Optional[int] = Field(
        default=None, ge=100, le=60000, description="Auto-hide after ms (default stays until cleared)."
    )
    id: Optional[str] = Field(default=None, description="Optional custom ID.")


class OverlayCircle(_CleanModel):
    """Draw a circle centered at canonical (x, y)."""

    kind: Literal["circle"] = Field(..., description="Shape kind: 'circle'.")
    x: int = Field(..., description="Center canonical X px.")
    y: int = Field(..., description="Center canonical Y px.")
    radius: int = Field(default=24, ge=4, le=500, description="Radius in canonical px (default 24).")
    color: str = Field(default="cyan", description="Color name or '#RRGGBB' (default 'cyan').")
    label: str = Field(default="", description="Optional text tag.")
    thickness: int = Field(default=3, ge=1, le=12, description="Stroke px 1..12 (default 3).")
    ttl_ms: Optional[int] = Field(
        default=None, ge=100, le=60000, description="Auto-hide after ms (default stays until cleared)."
    )
    id: Optional[str] = Field(default=None, description="Optional custom ID.")


class OverlayArc(_CleanModel):
    """Draw a circular arc centered at canonical (x, y) from start_degrees to end_degrees."""

    kind: Literal["arc"] = Field(..., description="Shape kind: 'arc'.")
    x: int = Field(..., description="Center canonical X px.")
    y: int = Field(..., description="Center canonical Y px.")
    radius: int = Field(default=32, ge=4, le=500, description="Radius in canonical px (default 32).")
    start_degrees: int = Field(default=0, ge=-360, le=360, description="Start angle in degrees (default 0).")
    end_degrees: int = Field(default=180, ge=-360, le=360, description="End angle in degrees (default 180).")
    color: str = Field(default="cyan", description="Color name or '#RRGGBB' (default 'cyan').")
    label: str = Field(default="", description="Optional text tag.")
    thickness: int = Field(default=3, ge=1, le=12, description="Stroke px 1..12 (default 3).")
    ttl_ms: Optional[int] = Field(
        default=None, ge=100, le=60000, description="Auto-hide after ms (default stays until cleared)."
    )
    id: Optional[str] = Field(default=None, description="Optional custom ID.")


class OverlayPath(_CleanModel):
    """Draw a multi-segment polyline or smooth freehand ink stroke."""

    kind: Literal["polyline", "ink"] = Field(
        ..., description="Shape kind: 'polyline' (angular path) or 'ink' (smooth freehand pen stroke)."
    )
    points: list[list[int]] = Field(
        ...,
        min_length=2,
        max_length=200,
        description="List of [x, y] canonical points e.g. [[100,100],[180,140],[260,120]].",
    )
    color: str = Field(default="cyan", description="Color name or '#RRGGBB' (default 'cyan').")
    label: str = Field(default="", description="Optional text tag near midpoint.")
    thickness: int = Field(default=4, ge=1, le=16, description="Stroke px 1..16 (default 4).")
    ttl_ms: Optional[int] = Field(
        default=None, ge=100, le=60000, description="Auto-hide after ms (default stays until cleared)."
    )
    id: Optional[str] = Field(default=None, description="Optional custom ID.")


class OverlayLabel(_CleanModel):
    """Draw a floating pill text label at canonical (x, y)."""

    kind: Literal["label"] = Field(..., description="Shape kind: 'label'.")
    x: int = Field(..., description="Top-left canonical X px.")
    y: int = Field(..., description="Top-left canonical Y px.")
    label: str = Field(..., min_length=1, description="Text to display.")
    color: str = Field(default="cyan", description="Border accent color name or '#RRGGBB'.")
    ttl_ms: Optional[int] = Field(
        default=None, ge=100, le=60000, description="Auto-hide after ms (default stays until cleared)."
    )
    id: Optional[str] = Field(default=None, description="Optional custom ID.")


OverlayItem = Union[OverlayBox, OverlayArrow, OverlayCircle, OverlayArc, OverlayPath, OverlayLabel]
