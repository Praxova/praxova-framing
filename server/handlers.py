"""JSON-RPC method implementations for the Praxova Framing bridge.

Every function in this module is invoked on Blender's main thread (scheduled
by bridge._run_on_main_thread) so they may freely use bpy.* without any
threading concerns.

Each handler accepts a single dict of params and returns a JSON-serialisable
result, or raises bridge.RPCError for client-visible errors. Anything else
that escapes is wrapped as INTERNAL_ERROR by the bridge.

The METHODS dict at the bottom of this module is the canonical RPC surface.
"""

from __future__ import annotations

import math
from typing import Any

import bpy
from mathutils import Vector

from . import bridge
from .. import ops_post_frame
from .. import post_frame
from .. import templates
from .. import __version__
from ..ops_cutlist import TEXT_DATABLOCK_NAME, _disk_path_for_current_blend


# ---------------------------------------------------------------------------
# App-defined error codes (must be in [-32000, -32099])
# ---------------------------------------------------------------------------

APP_NO_ACTIVE_OBJECT = -32001
APP_OBJECT_NOT_FOUND = -32002
APP_EMPTY_CUTLIST = -32003
APP_OPERATOR_FAILED = -32004


# ---------------------------------------------------------------------------
# Param validation helpers
# ---------------------------------------------------------------------------

def _require(params: dict, key: str, type_, *, choices: tuple = ()) -> Any:
    if key not in params:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f'Missing required parameter "{key}"',
        )
    val = params[key]
    if not isinstance(val, type_):
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f'Parameter "{key}" must be {_type_label(type_)}, '
            f'got {type(val).__name__}',
        )
    if choices and val not in choices:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f'Parameter "{key}" must be one of {sorted(choices)}, got {val!r}',
        )
    return val


def _optional(params: dict, key: str, type_, default=None,
              *, choices: tuple = ()):
    if key not in params or params[key] is None:
        return default
    val = params[key]
    if not isinstance(val, type_):
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f'Parameter "{key}" must be {_type_label(type_)}, '
            f'got {type(val).__name__}',
        )
    if choices and val not in choices:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f'Parameter "{key}" must be one of {sorted(choices)}, got {val!r}',
        )
    return val


def _type_label(type_) -> str:
    if isinstance(type_, tuple):
        return " or ".join(t.__name__ for t in type_)
    return type_.__name__


def _location_param(params: dict) -> Vector | None:
    """Validate optional 'location_m' = [x, y, z] world-space meters."""
    if "location_m" not in params or params["location_m"] is None:
        return None
    loc = params["location_m"]
    if (not isinstance(loc, (list, tuple))
            or len(loc) != 3
            or not all(isinstance(c, (int, float)) and not isinstance(c, bool)
                       for c in loc)):
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            '"location_m" must be a 3-element [x, y, z] list of numbers in meters',
        )
    return Vector((float(loc[0]), float(loc[1]), float(loc[2])))


# ---------------------------------------------------------------------------
# Level resolution (v0.6.2)
# ---------------------------------------------------------------------------

def _resolve_level(level_name: str) -> bpy.types.Object:
    """Look up a Praxova-managed Level Empty by Object name.

    Single place the joint handlers (add_joint, remove_joint,
    frame_building, list_joints_in_level) reach into bpy.data to
    resolve a string from the wire into a Level. Errors map cleanly
    to JSON-RPC codes:

      APP_OBJECT_NOT_FOUND (-32004) when no Object of that name
        exists. Same code add_level uses when its `building` doesn't
        resolve — consistent semantics across the bridge.
      INVALID_PARAMS (-32602) when an Object exists but isn't a
        Praxova Level (lacks praxova_level or is_level=False). The
        message names the Object so the LLM can correct the spec.
    """
    obj = bpy.context.scene.objects.get(level_name)
    if obj is None:
        raise bridge.RPCError(
            APP_OBJECT_NOT_FOUND,
            f"No object named {level_name!r} in scene",
        )
    if (getattr(obj, 'praxova_level', None) is None
            or not obj.praxova_level.is_level):
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f"Object {level_name!r} is not a Praxova Level "
            "(praxova_level.is_level=False)",
        )
    return obj


# ---------------------------------------------------------------------------
# Wall opening param validation (v0.5.1)
# ---------------------------------------------------------------------------

def _opening_number(op_dict: dict, idx: int, field: str, *,
                    required: bool, allow_zero: bool) -> float | None:
    """Pull a numeric field out of one opening dict with consistent error
    messaging. idx is 1-based for client-facing messages. allow_zero=True
    means >= 0 is permitted; False means strictly > 0.
    """
    val = op_dict.get(field)
    if val is None:
        if required:
            raise bridge.RPCError(
                bridge.INVALID_PARAMS,
                f'Opening {idx}: missing required "{field}"',
            )
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f'Opening {idx}: "{field}" must be a number, '
            f'got {type(val).__name__}',
        )
    if allow_zero:
        if val < 0:
            raise bridge.RPCError(
                bridge.INVALID_PARAMS,
                f'Opening {idx}: "{field}" must be >= 0',
            )
    else:
        if val <= 0:
            raise bridge.RPCError(
                bridge.INVALID_PARAMS,
                f'Opening {idx}: "{field}" must be > 0',
            )
    return float(val)


def _parse_openings(raw, wall_nominal: str) -> list[dict]:
    """Validate and normalize the wire-format openings list.

    Returns a list of dicts with all defaults filled in and the wire-format
    lowercase "door"/"window" translated to internal 'DOOR'/'WINDOW' for
    PraxovaWallOpening.opening_type. 1-based opening indices in error
    messages match what the UI's live preview shows.

    The cross-field rules (within wall, no overlap, fits under top plates,
    sill clears bottom plate) are NOT checked here — those run after the
    CollectionProperty is populated, via templates.validate_openings, so
    the bridge and the UI share one validator.
    """
    if not isinstance(raw, list):
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f'"openings" must be a list of opening dicts, '
            f'got {type(raw).__name__}',
        )
    out: list[dict] = []
    for i, op in enumerate(raw, start=1):
        if not isinstance(op, dict):
            raise bridge.RPCError(
                bridge.INVALID_PARAMS,
                f"Opening {i}: must be a dict, got {type(op).__name__}",
            )

        t = op.get("type")
        if not isinstance(t, str) or t not in ("door", "window"):
            raise bridge.RPCError(
                bridge.INVALID_PARAMS,
                f'Opening {i}: "type" must be "door" or "window"',
            )

        x_offset_in = _opening_number(
            op, i, "x_offset_in", required=True, allow_zero=True,
        )
        ro_width_in = _opening_number(
            op, i, "ro_width_in", required=True, allow_zero=False,
        )
        ro_height_in = _opening_number(
            op, i, "ro_height_in", required=True, allow_zero=False,
        )

        # sill_height_in is required for windows, optional (default 0)
        # for doors per the design doc — doors sit on the bottom plate.
        if t == "window":
            sill_height_in = _opening_number(
                op, i, "sill_height_in", required=True, allow_zero=True,
            )
        else:
            sh = _opening_number(
                op, i, "sill_height_in", required=False, allow_zero=True,
            )
            sill_height_in = 0.0 if sh is None else sh

        # header_nominal defaults to wall_nominal (the spec's
        # "geometric default, not structural" rule).
        header_nominal = op.get("header_nominal")
        if header_nominal is None:
            header_nominal = wall_nominal
        elif (not isinstance(header_nominal, str)
                or header_nominal not in templates.LUMBER_TYPES):
            raise bridge.RPCError(
                bridge.INVALID_PARAMS,
                f'Opening {i}: "header_nominal" must be one of '
                f'{sorted(templates.LUMBER_TYPES)}',
            )

        # jack_count defaults via recommend_jack_count (2 for ≥72" RO).
        jack_count = op.get("jack_count")
        if jack_count is None:
            jack_count = templates.recommend_jack_count(ro_width_in)
        elif (isinstance(jack_count, bool)
                or not isinstance(jack_count, int)
                or jack_count not in (1, 2, 3)):
            raise bridge.RPCError(
                bridge.INVALID_PARAMS,
                f'Opening {i}: "jack_count" must be 1, 2, or 3',
            )

        out.append({
            "opening_type": "DOOR" if t == "door" else "WINDOW",
            "type_lower": t,
            "x_offset_in": x_offset_in,
            "ro_width_in": ro_width_in,
            "ro_height_in": ro_height_in,
            "sill_height_in": sill_height_in,
            "header_nominal": header_nominal,
            "jack_count": jack_count,
        })
    return out


# ---------------------------------------------------------------------------
# Joint param validation (v0.6.2)
# ---------------------------------------------------------------------------

# Choices come from PraxovaJoint's EnumProperty items in properties.py.
# Kept inline here so the bridge enforces the wire-format contract
# without import-time coupling to properties; the joint-type /
# corner-style compatibility sets (L_CORNER_STYLES, T_JOINT_STYLES)
# are imported from templates instead — single source of truth for
# the combo check shared with templates.validate_joints.
_JOINT_TYPE_CHOICES = ("L_CORNER", "T_JOINT")
_JOINT_END_CHOICES = ("START", "END")
_JOINT_CORNER_STYLE_CHOICES = (
    "AUTO", "THREE_STUD", "T_BACKING_STUDS",
    "CALIFORNIA", "LADDER_BLOCKING",
)
_JOINT_EXTENDING_CHOICES = ("AUTO", "A", "B")

# v0.7.1: roof pitch wire-format <-> PraxovaRoofProps enum-key mapping.
# The wire accepts carpenter strings ("6/12"); the PropertyGroup stores
# P_N_12 / CUSTOM enum keys. Both directions mapped here so frame_roof's
# request parser and response builder share one source of truth.
_PITCH_STR_TO_KEY = {
    "3/12":  "P_3_12",
    "4/12":  "P_4_12",
    "5/12":  "P_5_12",
    "6/12":  "P_6_12",
    "7/12":  "P_7_12",
    "8/12":  "P_8_12",
    "9/12":  "P_9_12",
    "10/12": "P_10_12",
    "12/12": "P_12_12",
    "CUSTOM": "CUSTOM",
}
_PITCH_KEY_TO_STR = {v: k for k, v in _PITCH_STR_TO_KEY.items()}
_PITCH_WIRE_CHOICES = tuple(_PITCH_STR_TO_KEY.keys())


def _resolve_wall_in_level(name: str, level: bpy.types.Object, field: str) -> bpy.types.Object:
    """Resolve a wall-name string to a wall Empty parented under `level`.

    Three failure shapes, all INVALID_PARAMS so the LLM gets a single
    error code to inspect, with the message naming both the bad value
    AND the Level it was checked against:

      - not in scene at all
      - in scene but not a Praxova wall (missing praxova_wall or
        is_wall=False)
      - is a Praxova wall but parented under a different Level (or
        no Level — cross-Level joints are explicitly out of scope)

    `field` is the wire-format field name ("wall_a_name" / "wall_b_name")
    so errors point the LLM at the exact param to correct.
    """
    obj = bpy.context.scene.objects.get(name)
    if obj is None:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f"{field} {name!r} not found in scene",
        )
    if (getattr(obj, 'praxova_wall', None) is None
            or not obj.praxova_wall.is_wall):
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f"{field} {name!r} is not a Praxova-managed wall",
        )
    if obj.parent is not level:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f"{field} {name!r} is not parented under Level "
            f"{level.name!r}",
        )
    return obj


def _parse_joint(raw, level: bpy.types.Object) -> dict:
    """Validate one joint wire-format dict against a Level's walls.

    Returns a dict with every field default-filled (joint_type,
    wall_a_end / wall_b_end, corner_style, extending_wall,
    wall_a_position_in) plus the resolved wall Object references
    (wall_a, wall_b) AND the original name strings (wall_a_name,
    wall_b_name) so add_joint can both write the PointerProperty
    refs onto the new PraxovaJoint and echo the names back in its
    response without a second lookup.

    wall_a_position_in is REQUIRED when joint_type == "T_JOINT" (the
    joint's position along wall_a's length) and OPTIONAL with default
    0.0 when joint_type == "L_CORNER" (the field exists on every
    PraxovaJoint but is ignored for L corners). joint_type and
    corner_style are cross-checked against each other — THREE_STUD is
    only valid with L_CORNER and T_BACKING_STUDS is only valid with
    T_JOINT; AUTO is unconditionally valid (resolves later via
    templates.resolve_corner_style). Mirrors templates.validate_joints
    so the LLM sees consistent error text whether the failure surfaces
    at add_joint time or at frame_building time.

    Mirrors v0.5.1's _parse_openings structurally: required-vs-optional
    per the wire spec, choices enforced via _require / _optional's
    `choices` kwarg, names normalised before they touch the
    PropertyGroup. _resolve_wall_in_level guards against cross-Level
    joints (per the v0.6.2 design — joints belong to one Level).
    """
    if not isinstance(raw, dict):
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f'"joint" must be a dict, got {type(raw).__name__}',
        )

    joint_type = _optional(
        raw, "joint_type", str, default="L_CORNER",
        choices=_JOINT_TYPE_CHOICES,
    )
    wall_a_name = _require(raw, "wall_a_name", str)
    wall_b_name = _require(raw, "wall_b_name", str)
    wall_a_end = _require(
        raw, "wall_a_end", str, choices=_JOINT_END_CHOICES,
    )
    wall_b_end = _require(
        raw, "wall_b_end", str, choices=_JOINT_END_CHOICES,
    )
    corner_style = _optional(
        raw, "corner_style", str, default="AUTO",
        choices=_JOINT_CORNER_STYLE_CHOICES,
    )

    # AUTO is unconditionally valid (resolved at frame_building time
    # via templates.resolve_corner_style). Explicit values are gated
    # by joint_type via the L_CORNER_STYLES / T_JOINT_STYLES sets —
    # single source of truth shared with templates.validate_joints, so
    # the LLM sees the same message body whether the error surfaces at
    # add_joint or frame_building time. (validate_joints prepends
    # "Joint {i}:"; here the joint has no index yet.)
    if corner_style != "AUTO":
        if (joint_type == "L_CORNER"
                and corner_style in templates.T_JOINT_STYLES):
            raise bridge.RPCError(
                bridge.INVALID_PARAMS,
                f"corner_style {corner_style!r} is T-joint-only and "
                f"can't be used with L_CORNER",
            )
        if (joint_type == "T_JOINT"
                and corner_style in templates.L_CORNER_STYLES):
            raise bridge.RPCError(
                bridge.INVALID_PARAMS,
                f"corner_style {corner_style!r} is L-corner-only and "
                f"can't be used with T_JOINT",
            )

    extending_wall = _optional(
        raw, "extending_wall", str, default="AUTO",
        choices=_JOINT_EXTENDING_CHOICES,
    )

    # wall_a_position_in: REQUIRED for T_JOINT (no sensible default —
    # the position IS the joint), OPTIONAL with 0.0 default for
    # L_CORNER (the PraxovaJoint always carries the field; L corners
    # ignore it). isinstance(val, (int, float)) accepts both — JSON
    # integers shouldn't fail validation for what's stored as a
    # FloatProperty.
    if joint_type == "T_JOINT":
        wall_a_position_in = float(_require(
            raw, "wall_a_position_in", (int, float),
        ))
    else:
        wall_a_position_in = float(_optional(
            raw, "wall_a_position_in", (int, float), default=0.0,
        ))

    wall_a = _resolve_wall_in_level(wall_a_name, level, "wall_a_name")
    wall_b = _resolve_wall_in_level(wall_b_name, level, "wall_b_name")

    return {
        "joint_type": joint_type,
        "wall_a_name": wall_a_name,
        "wall_b_name": wall_b_name,
        "wall_a_end": wall_a_end,
        "wall_b_end": wall_b_end,
        "wall_a_position_in": wall_a_position_in,
        "corner_style": corner_style,
        "extending_wall": extending_wall,
        "wall_a": wall_a,
        "wall_b": wall_b,
    }


def _joint_to_wire(joint, joint_index: int) -> dict:
    """Render one PraxovaJoint as the canonical wire-format dict.

    Shared between list_joints_in_level (called once per joint) and
    remove_joint (called once with the to-be-removed joint, before the
    .remove() call). Same key set _parse_joint accepts on the way in
    — so a removed joint can be round-tripped back via add_joint with
    no field mapping.

    wall_a / wall_b come over the wire as Empty-name strings; this
    helper handles the rare case where a UI-added joint has unset
    PointerProperty refs (the user added the joint before picking
    walls) by surfacing them as None instead of crashing on .name.

    wall_a_position_in is always emitted (0.0 placeholder for
    L_CORNER joints, the actual position for T_JOINT joints) — same
    schema-regularity principle as extending_wall, which is emitted
    on T_JOINT rows even though it's ignored.
    """
    return {
        "joint_index": joint_index,
        "joint_type": joint.joint_type,
        "wall_a_name": joint.wall_a.name if joint.wall_a else None,
        "wall_b_name": joint.wall_b.name if joint.wall_b else None,
        "wall_a_end": joint.wall_a_end,
        "wall_b_end": joint.wall_b_end,
        "wall_a_position_in": joint.wall_a_position_in,
        "corner_style": joint.corner_style,
        "extending_wall": joint.extending_wall,
    }


# ---------------------------------------------------------------------------
# Object serialization
# ---------------------------------------------------------------------------

def _is_praxova_managed(obj: bpy.types.Object) -> bool:
    """True if obj carries any v0.4 / v0.6 Praxova role discriminator.

    v0.4 walls had only praxova_lumber.is_lumber to check. v0.6 added
    Building / Level / Wall Empties, each with its own PropertyGroup
    + is_* flag, so the bridge's praxova_only filter has to look at
    all four to enumerate the full hierarchy.
    """
    lumber_tag = getattr(obj, 'praxova_lumber', None)
    if lumber_tag is not None and lumber_tag.is_lumber:
        return True
    wall_tag = getattr(obj, 'praxova_wall', None)
    if wall_tag is not None and wall_tag.is_wall:
        return True
    level_tag = getattr(obj, 'praxova_level', None)
    if level_tag is not None and level_tag.is_level:
        return True
    building_tag = getattr(obj, 'praxova_building', None)
    if building_tag is not None and building_tag.is_building:
        return True
    post_tag = getattr(obj, 'praxova_post_frame', None)
    if post_tag is not None and post_tag.is_post_frame:
        return True
    return False


def _serialize_post_frame(obj: bpy.types.Object) -> dict:
    """Post-frame Empty -> dict with the config frame_post_building accepts."""
    return {
        "name": obj.name,
        "category": "POST_FRAME",
        "location_m": list(obj.location),
        "rotation_deg_z": math.degrees(obj.rotation_euler[2]),
        "config": ops_post_frame.read_config(obj),
        "piece_count": len(obj.children),
    }


def _serialize_opening(op) -> dict:
    """Render one PraxovaWallOpening as a v0.5.1 wire-format dict.

    Inverse of the bridge's _parse_openings — so a wall returned by
    list_objects can be round-tripped back into frame_wall(
    wall_target=..., openings=...) without translation.
    """
    return {
        "type": op.opening_type.lower(),
        "x_offset_in": float(op.x_offset_in),
        "ro_width_in": float(op.ro_width_in),
        "ro_height_in": float(op.ro_height_in),
        "sill_height_in": float(op.sill_height_in),
        "header_nominal": op.header_nominal,
        "jack_count": int(op.jack_count),
    }


def _serialize_building(obj: bpy.types.Object) -> dict:
    """Building Empty -> dict with contained Level names + count."""
    bp = obj.praxova_building
    levels = [
        c for c in obj.children
        if getattr(c, 'praxova_level', None) is not None
        and c.praxova_level.is_level
    ]
    levels.sort(key=lambda lv: lv.praxova_level.level_index)
    return {
        "name": obj.name,
        "category": "BUILDING",
        "location_m": list(obj.location),
        "default_corner_style": bp.default_corner_style,
        "contained_level_names": [lv.name for lv in levels],
        "level_count": len(levels),
    }


def _serialize_level(obj: bpy.types.Object) -> dict:
    """Level Empty -> dict with parent Building + contained walls + joint count."""
    lp = obj.praxova_level
    parent = obj.parent
    parent_building = (
        parent.name
        if (parent is not None
            and getattr(parent, 'praxova_building', None) is not None
            and parent.praxova_building.is_building)
        else None
    )
    walls = [
        c for c in obj.children
        if getattr(c, 'praxova_wall', None) is not None
        and c.praxova_wall.is_wall
    ]
    walls.sort(key=lambda w: w.name)
    return {
        "name": obj.name,
        "category": "LEVEL",
        "level_index": int(lp.level_index),
        "level_height_in": float(lp.level_height_in),
        "parent_building": parent_building,
        "contained_wall_names": [w.name for w in walls],
        "wall_count": len(walls),
        "joints_count": len(lp.joints),
    }


def _serialize_wall(obj: bpy.types.Object) -> dict:
    """Wall Empty -> dict with PraxovaWallProps fields + openings."""
    wp = obj.praxova_wall
    parent = obj.parent
    parent_level = (
        parent.name
        if (parent is not None
            and getattr(parent, 'praxova_level', None) is not None
            and parent.praxova_level.is_level)
        else None
    )
    return {
        "name": obj.name,
        "category": "WALL",
        "location_m": list(obj.location),
        "rotation_deg_z": math.degrees(obj.rotation_euler[2]),
        "parent_level": parent_level,
        "length_in": float(wp.wall_length_in),
        "height_in": float(wp.wall_height_in),
        "nominal": wp.wall_nominal,
        "spacing_oc_in": float(wp.wall_spacing_oc_in),
        "top_plate_count": int(wp.wall_top_plate_count),
        "bottom_plate_count": int(wp.wall_bottom_plate_count),
        "openings": [_serialize_opening(op) for op in wp.wall_openings],
    }


def _serialize_material(obj: bpy.types.Object) -> dict:
    """v0.4 lumber/sheet/panel serialization. Branches on tag.category.

    Until v0.3.2 the LUMBER branch was followed by a bare else that
    hard-coded sheet fields — so PANEL objects (added in v0.3.1) were
    silently serializing with empty sheet_* fields. Now each category
    gets its own branch.
    """
    tag = obj.praxova_lumber
    out: dict = {
        "name": obj.name,
        "category": tag.category,
        "label": tag.cutlist_label,
        "orientation": tag.orientation,
        "location_m": list(obj.location),
        "dimensions_m": list(obj.dimensions),
    }
    if tag.category == 'LUMBER':
        out["nominal_size"] = tag.nominal_size
        out["length_in"] = tag.length_in
    elif tag.category == 'SHEET':
        out["sheet_material"] = tag.sheet_material
        out["sheet_thickness_callout"] = tag.sheet_thickness_callout
        out["sheet_size_key"] = tag.sheet_size_key
    elif tag.category == 'PANEL':
        out["panel_material"] = tag.panel_material
        out["panel_size_key"] = tag.panel_size_key
    return out


def _serialize_object(obj: bpy.types.Object) -> dict:
    """Render a Praxova-managed object as a JSON-friendly dict.

    Dispatches on role discriminators in priority order: wall, level,
    building, then v0.4 material (LUMBER/SHEET/PANEL via tag.category).
    Callers should have checked _is_praxova_managed first — this
    function assumes the object is Praxova-managed in some way and
    falls through to the material branch if no v0.6 discriminator
    matches.
    """
    wall_tag = getattr(obj, 'praxova_wall', None)
    if wall_tag is not None and wall_tag.is_wall:
        return _serialize_wall(obj)
    level_tag = getattr(obj, 'praxova_level', None)
    if level_tag is not None and level_tag.is_level:
        return _serialize_level(obj)
    building_tag = getattr(obj, 'praxova_building', None)
    if building_tag is not None and building_tag.is_building:
        return _serialize_building(obj)
    post_tag = getattr(obj, 'praxova_post_frame', None)
    if post_tag is not None and post_tag.is_post_frame:
        return _serialize_post_frame(obj)
    return _serialize_material(obj)


def _check_op_result(result: set, op_name: str) -> None:
    """Translate a bpy.ops result set into an RPCError if it didn't FINISH."""
    if 'FINISHED' in result:
        return
    if 'CANCELLED' in result:
        raise bridge.RPCError(
            APP_OPERATOR_FAILED,
            f"Operator {op_name} was cancelled",
            data={"result": sorted(result)},
        )
    raise bridge.RPCError(
        bridge.INTERNAL_ERROR,
        f"Operator {op_name} returned unexpected result: {sorted(result)}",
    )


# ===========================================================================
# Read-only context tools
# ===========================================================================

def list_materials(params: dict) -> dict:
    """Enumerate every material the add-on can place. Read-only."""
    return {
        "lumber_types": {
            nominal: {
                "actual_thickness_in": cross[0],
                "actual_width_in": cross[1],
                "lengths_ft": templates.LENGTHS_BY_TYPE.get(nominal, []),
            }
            for nominal, cross in templates.LUMBER_TYPES.items()
        },
        "sheet_sizes": {
            key: {"width_in": w, "length_in": ln}
            for key, (w, ln) in templates.SHEET_SIZES.items()
        },
        "sheet_thicknesses": [
            {
                "material": mat,
                "thickness_callout": cal,
                "actual_in": actual,
            }
            for (mat, cal), actual in templates.SHEET_THICKNESS_ACTUAL.items()
        ],
        "panel_sizes": {
            key: {"coverage_width_in": w, "length_in": ln}
            for key, (w, ln) in templates.PANEL_SIZES.items()
        },
        "panel_materials": [
            {
                "material": mat,
                "label": templates.PANEL_MATERIAL_LABELS.get(mat, mat),
                "profile_height_in": profile,
            }
            for mat, profile in templates.PANEL_MATERIAL_PROFILE.items()
        ],
        "orientations": ["VERTICAL", "HORIZONTAL"],
    }


def list_objects(params: dict) -> dict:
    """List scene objects. Defaults to Praxova-managed only.

    v0.6.1: "Praxova-managed" includes the v0.4 lumber/sheet/panel
    pieces AND the v0.6 hierarchy Empties (Building, Level, Wall).
    Each is reported via its own category — see _serialize_object.
    Pass praxova_only=False to include every scene Object.
    """
    praxova_only = _optional(params, "praxova_only", bool, default=True)
    objs: list[dict] = []
    for obj in bpy.context.scene.objects:
        is_praxova = _is_praxova_managed(obj)
        if praxova_only and not is_praxova:
            continue
        if is_praxova:
            objs.append(_serialize_object(obj))
        else:
            objs.append({
                "name": obj.name,
                "category": None,
                "location_m": list(obj.location),
                "dimensions_m": list(obj.dimensions),
            })
    return {"count": len(objs), "objects": objs}


def get_scene_info(params: dict) -> dict:
    """Cursor location, units, active object, save state."""
    scene = bpy.context.scene
    cursor = scene.cursor.location
    active = bpy.context.view_layer.objects.active
    return {
        "blend_filepath": bpy.data.filepath or None,
        "scene_name": scene.name,
        "unit_system": scene.unit_settings.system,
        "length_unit": scene.unit_settings.length_unit,
        "cursor_location_m": [cursor.x, cursor.y, cursor.z],
        "active_object_name": active.name if active else None,
        "object_count": len(scene.objects),
    }


def list_joints_in_level(params: dict) -> dict:
    """Enumerate the joints in a Praxova Level with full per-joint detail.

    Fills the gap v0.6.1's list_objects extension deliberately left —
    the LEVEL category there reported `joints_count` only because
    full joint serialization needed the joint wire format that
    v0.6.2's add_joint / remove_joint just standardized. Now that
    the wire format is fixed, this method returns the same per-joint
    dict shape add_joint produces, so a list -> mutate -> add_joint
    round-trip works without translation.

    Required:
        level_name (str): name of the Praxova Level Empty.

    Returns:
        level_name: echo
        n_joints: len(joints) — same as the joints_count field on
            the LEVEL entry of list_objects.
        joints: list of per-joint wire-format dicts (same shape as
            add_joint's returned `joint` field and remove_joint's
            `removed` field):

              {
                "joint_index":     int,        # 0-based
                "joint_type":      str,
                "wall_a_name":     str | None, # None when a UI-
                                               #   added joint hasn't
                                               #   picked walls yet
                "wall_b_name":     str | None, # same
                "wall_a_end":      "START" | "END",
                "wall_b_end":      "START" | "END",
                "corner_style":    str,
                "extending_wall":  str,
              }

    Per-Level scope (not per-Building): v0.6.x joints live on the
    Level, not the Building, since they coordinate two walls in the
    same Level. A multi-Level discovery method (list_joints_in_
    building) would just be sugar over N calls to this one and is
    deferred to v0.7+ (along with list_buildings,
    list_levels_in_building, list_walls_in_level — v0.6.1's
    list_objects with category filtering already covers structural
    discovery without those convenience surfaces).
    """
    level_name = _require(params, "level_name", str)
    level = _resolve_level(level_name)
    joints = level.praxova_level.joints
    return {
        "level_name": level.name,
        "n_joints": len(joints),
        "joints": [
            _joint_to_wire(j, i) for i, j in enumerate(joints)
        ],
    }


# ===========================================================================
# Material placement
# ===========================================================================

def add_lumber(params: dict) -> dict:
    """Place a tagged lumber piece. See README for parameter semantics."""
    nominal = _require(
        params, "nominal", str, choices=tuple(templates.LUMBER_TYPES),
    )
    length_ft = _require(params, "length_ft", int)
    if length_ft < 1 or length_ft > 24:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS, "length_ft must be between 1 and 24",
        )
    valid_lengths = templates.LENGTHS_BY_TYPE.get(nominal, [])
    if valid_lengths and length_ft not in valid_lengths:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f"length_ft={length_ft} not standard for {nominal}; "
            f"valid: {valid_lengths}",
            data={"nominal": nominal, "valid_lengths_ft": valid_lengths},
        )
    orientation = _optional(
        params, "orientation", str, default="VERTICAL",
        choices=("VERTICAL", "HORIZONTAL"),
    )
    location = _location_param(params)

    result = bpy.ops.praxova.add_lumber(
        'EXEC_DEFAULT',
        nominal=nominal,
        length_ft=length_ft,
        orientation=orientation,
    )
    _check_op_result(result, "praxova.add_lumber")

    obj = bpy.context.view_layer.objects.active
    if obj is None:
        raise bridge.RPCError(
            bridge.INTERNAL_ERROR,
            "add_lumber finished but produced no active object",
        )

    if location is not None:
        obj.location = location

    return _serialize_object(obj)


def add_sheet(params: dict) -> dict:
    """Place a tagged sheet good. See README for parameter semantics."""
    material = _require(params, "material", str, choices=("PLYWOOD", "OSB"))
    thickness = _require(params, "thickness", str, choices=("1/2", "3/4"))
    size = _require(
        params, "size", str, choices=tuple(templates.SHEET_SIZES),
    )
    orientation = _optional(
        params, "orientation", str, default="VERTICAL",
        choices=("VERTICAL", "HORIZONTAL"),
    )
    if (material, thickness) not in templates.SHEET_THICKNESS_ACTUAL:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f'No actual thickness defined for {material} {thickness}"',
        )
    location = _location_param(params)

    result = bpy.ops.praxova.add_sheet(
        'EXEC_DEFAULT',
        material=material,
        thickness=thickness,
        size=size,
        orientation=orientation,
    )
    _check_op_result(result, "praxova.add_sheet")

    obj = bpy.context.view_layer.objects.active
    if obj is None:
        raise bridge.RPCError(
            bridge.INTERNAL_ERROR,
            "add_sheet finished but produced no active object",
        )

    if location is not None:
        obj.location = location

    return _serialize_object(obj)


def add_panel(params: dict) -> dict:
    """Place a tagged metal roofing/siding panel.

    Mirrors add_sheet's contract. Required: 'material', 'size'.
    Optional: 'orientation' (default VERTICAL), 'location_m'.

    Profile height is intentionally NOT a bridge parameter in v0.3.2 -
    the per-material default in templates.PANEL_MATERIAL_PROFILE is
    the source of truth (currently 0.75" for METAL). A profile_height
    override could be added later if a use case appears, but for now
    LLM agents shouldn't have to think about rib geometry.
    """
    material = _require(
        params, "material", str,
        choices=tuple(templates.PANEL_MATERIAL_PROFILE),
    )
    size = _require(
        params, "size", str, choices=tuple(templates.PANEL_SIZES),
    )
    orientation = _optional(
        params, "orientation", str, default="VERTICAL",
        choices=("VERTICAL", "HORIZONTAL"),
    )
    location = _location_param(params)

    result = bpy.ops.praxova.add_panel(
        'EXEC_DEFAULT',
        material=material,
        size=size,
        orientation=orientation,
    )
    _check_op_result(result, "praxova.add_panel")

    obj = bpy.context.view_layer.objects.active
    if obj is None:
        raise bridge.RPCError(
            bridge.INTERNAL_ERROR,
            "add_panel finished but produced no active object",
        )

    if location is not None:
        obj.location = location

    return _serialize_object(obj)


# ===========================================================================
# Duplication
# ===========================================================================

def duplicate_oc(params: dict) -> dict:
    """Duplicate `target_name` (or active object) on-center along its local X."""
    spacing_in = _require(params, "spacing_in", (int, float))
    if isinstance(spacing_in, bool) or spacing_in <= 0:
        raise bridge.RPCError(bridge.INVALID_PARAMS, "spacing_in must be > 0")
    count = _require(params, "count", int)
    if count < 1 or count > 500:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS, "count must be between 1 and 500",
        )
    direction = _optional(
        params, "direction", str, default="RIGHT",
        choices=("LEFT", "RIGHT"),
    )
    target_name = _optional(params, "target_name", str, default=None)

    scene = bpy.context.scene

    # Resolve target object.
    if target_name is not None:
        target = scene.objects.get(target_name)
        if target is None:
            raise bridge.RPCError(
                APP_OBJECT_NOT_FOUND,
                f"No object named {target_name!r} in scene",
            )
        for o in bpy.context.selected_objects:
            o.select_set(False)
        target.select_set(True)
        bpy.context.view_layer.objects.active = target
    else:
        target = bpy.context.view_layer.objects.active
        if target is None:
            raise bridge.RPCError(
                APP_NO_ACTIVE_OBJECT,
                "No active object to duplicate. "
                "Pass 'target_name' or select an object in Blender first.",
            )

    # Configure scene-level operator inputs.
    sp = scene.praxova_framing
    sp.spacing_in = float(spacing_in)
    sp.count = count
    sp.direction = direction

    # Snapshot existing names so we can identify exactly the new ones - more
    # robust than reading selected_objects after the operator.
    before = {o.name for o in scene.objects}
    result = bpy.ops.praxova.duplicate_oc('EXEC_DEFAULT')
    _check_op_result(result, "praxova.duplicate_oc")
    after = {o.name for o in scene.objects}
    new_names = sorted(after - before)

    return {
        "source": target.name,
        "spacing_in": float(spacing_in),
        "count": count,
        "direction": direction,
        "new_objects": new_names,
    }


def duplicate_e2e(params: dict) -> dict:
    """Duplicate `target_name` (or active) edge-to-edge along its local Y.

    Mirrors duplicate_oc's contract but with no spacing parameter - spacing
    is automatically the source's own width (48" for a 4x8 sheet, 36" for
    a metal panel). Same constraint that the UI Fill operator has, and
    intentionally so: keeping the bridge tool and the UI tool in lockstep
    means an LLM agent and a human will get the same result for the same
    inputs. For custom-spaced arrays, use duplicate_oc.

    Refuses LUMBER targets with INVALID_PARAMS - lumber's local-Y is its
    cross-section width (3.5" for a 2x4), not a meaningful fill spacing.
    Validating here gives the LLM a clean error code, rather than waiting
    for the operator to fail and surfacing as APP_OPERATOR_FAILED.
    """
    count = _require(params, "count", int)
    if count < 1 or count > 500:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS, "count must be between 1 and 500",
        )
    direction = _optional(
        params, "direction", str, default="FORWARD",
        choices=("FORWARD", "BACK"),
    )
    target_name = _optional(params, "target_name", str, default=None)

    scene = bpy.context.scene

    # Resolve target object.
    if target_name is not None:
        target = scene.objects.get(target_name)
        if target is None:
            raise bridge.RPCError(
                APP_OBJECT_NOT_FOUND,
                f"No object named {target_name!r} in scene",
            )
        for o in bpy.context.selected_objects:
            o.select_set(False)
        target.select_set(True)
        bpy.context.view_layer.objects.active = target
    else:
        target = bpy.context.view_layer.objects.active
        if target is None:
            raise bridge.RPCError(
                APP_NO_ACTIVE_OBJECT,
                "No active object to fill. "
                "Pass 'target_name' or select a sheet or panel in Blender first.",
            )

    # Validate target is SHEET or PANEL. Clean error code here is more
    # useful to LLM agents than the operator's generic APP_OPERATOR_FAILED.
    tag = getattr(target, "praxova_lumber", None)
    if tag is None or not tag.is_lumber:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f"Target {target.name!r} is not a Praxova-tagged piece. "
            f"Add a sheet or panel first via add_sheet or add_panel.",
        )
    if tag.category not in {'SHEET', 'PANEL'}:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f"Fill works on sheets and panels, not {tag.category.lower()}. "
            f"For lumber arrays, use duplicate_oc with explicit spacing.",
        )

    # Capture the width before the operator runs - the operator uses it
    # but doesn't return it, and callers (especially LLM agents) often
    # want to verify what spacing was actually applied.
    width_in = templates.fill_axis_width_in(target)

    # Configure scene-level operator inputs. (No spacing field; the
    # operator derives it from the active object's width.)
    sp = scene.praxova_framing
    sp.fill_count = count
    sp.fill_direction = direction

    before = {o.name for o in scene.objects}
    result = bpy.ops.praxova.duplicate_e2e('EXEC_DEFAULT')
    _check_op_result(result, "praxova.duplicate_e2e")
    after = {o.name for o in scene.objects}
    new_names = sorted(after - before)

    return {
        "source": target.name,
        "width_in": width_in,
        "count": count,
        "direction": direction,
        "new_objects": new_names,
    }


# ===========================================================================
# Building / Level containers (v0.6.1 bridge parity for v0.6 hierarchy)
# ===========================================================================

def add_building(params: dict) -> dict:
    """Create a Building Empty with a default Level child under it.

    The Building Empty is a grouping container; the default Level is
    where walls land when frame_wall is called with level=<this Level's
    name>. Both new Empties are set as the scene's active Building /
    active Level, matching the UI operator's behavior.

    Optional:
        name (str): override the auto-generated Building_NN name. Must
            not collide with any existing scene object.
        location_m ([x, y, z] meters): position the Building Empty in
            world space. Children (the default Level + future walls)
            follow via parent-child transform inheritance.
        default_corner_style (str): one of "THREE_STUD" (default),
            "CALIFORNIA", or "LADDER_BLOCKING". Used as the resolved
            style for L-corner joints in this Building whose own
            corner_style is "AUTO" (see templates.resolve_corner_style).
            Switching defaults after walls are framed has no effect
            until frame_building runs again.

    Returns:
        building_name: name of the new Building Empty
        level_name: name of the auto-created default Level child
        level_index: always 0 for the default Level
        location_m: echo of the Building's world location
        default_corner_style: echo of the resolved style
    """
    requested_name = _optional(params, "name", str, default=None)
    if (requested_name is not None
            and requested_name in bpy.data.objects):
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f"name {requested_name!r} already exists in the scene",
        )
    location = _location_param(params)
    default_corner_style = _optional(
        params, "default_corner_style", str, default="THREE_STUD",
        choices=("THREE_STUD", "CALIFORNIA", "LADDER_BLOCKING"),
    )

    scene = bpy.context.scene
    sp = scene.praxova_framing

    result = bpy.ops.praxova.add_building('EXEC_DEFAULT')
    _check_op_result(result, "praxova.add_building")

    building = sp.active_building
    level = sp.active_level
    if building is None or level is None:
        raise bridge.RPCError(
            bridge.INTERNAL_ERROR,
            "add_building finished but produced no active Building/Level",
        )

    if requested_name is not None:
        building.name = requested_name
    if location is not None:
        building.location = location
    building.praxova_building.default_corner_style = default_corner_style

    return {
        "building_name": building.name,
        "level_name": level.name,
        "level_index": level.praxova_level.level_index,
        "location_m": list(building.location),
        "default_corner_style": (
            building.praxova_building.default_corner_style
        ),
    }


def add_level(params: dict) -> dict:
    """Add a new Level under an existing Building.

    Required:
        building (str): name of the Building Empty to add the Level
            under. Must be a Praxova-managed Building (is_building=True
            on its praxova_building PropertyGroup).

    Optional:
        name (str): override the auto-generated Level_NN name. Must
            not collide with any existing scene object.
        level_height_in (number): floor-to-floor reference height for
            this Level. Defaults to the value on PraxovaLevelProps,
            which the UI uses as the standard residential 8' (96").

    Returns:
        level_name: name of the new Level Empty
        level_index: auto-assigned (one higher than the highest
            existing Level under this Building, starting at 0)
        building: echo of the input
        level_height_in: echo of the resolved value
    """
    building_name = _require(params, "building", str)
    requested_name = _optional(params, "name", str, default=None)
    if (requested_name is not None
            and requested_name in bpy.data.objects):
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f"name {requested_name!r} already exists in the scene",
        )

    building = bpy.data.objects.get(building_name)
    if (building is None
            or getattr(building, 'praxova_building', None) is None
            or not building.praxova_building.is_building):
        raise bridge.RPCError(
            APP_OBJECT_NOT_FOUND,
            f"No Praxova Building named {building_name!r} in scene",
        )

    level_height_in = _optional(
        params, "level_height_in", (int, float), default=None,
    )
    if level_height_in is not None:
        if isinstance(level_height_in, bool) or level_height_in <= 0:
            raise bridge.RPCError(
                bridge.INVALID_PARAMS,
                "level_height_in must be > 0",
            )
        level_height_in = float(level_height_in)

    scene = bpy.context.scene
    sp = scene.praxova_framing

    # The UI op reads sp.active_building. Briefly point it at the
    # requested Building so the op parents the new Level there; v0.6
    # already updates sp.active_level after creation so we don't need
    # to track that ourselves.
    sp.active_building = building

    result = bpy.ops.praxova.add_level('EXEC_DEFAULT')
    _check_op_result(result, "praxova.add_level")

    level = sp.active_level
    if level is None or level.parent is not building:
        raise bridge.RPCError(
            bridge.INTERNAL_ERROR,
            "add_level finished but no new Level was attached to "
            f"{building_name!r}",
        )

    if requested_name is not None:
        level.name = requested_name
    if level_height_in is not None:
        level.praxova_level.level_height_in = level_height_in

    return {
        "level_name": level.name,
        "level_index": level.praxova_level.level_index,
        "building": building.name,
        "level_height_in": level.praxova_level.level_height_in,
    }


# ===========================================================================
# Joint lifecycle (v0.6.2 bridge parity for v0.6 joints)
# ===========================================================================

def add_joint(params: dict) -> dict:
    """Append a new joint to a Level's joints collection.

    The bridge writes directly to level.praxova_level.joints
    (CollectionProperty.add + field assignment) rather than invoking
    bpy.ops.praxova.add_joint — the UI op exists for the "click the +
    button then fill fields in the detail panel" flow, but a bridge
    caller has all the fields up front, so the one-step direct write
    matches the v0.5.1 frame_wall openings pattern.

    Required:
        level_name (str): name of the Praxova Level Empty the joint
            belongs to (resolved via _resolve_level).
        joint (dict): wire-format spec with these fields:
              joint_type (str, OPTIONAL, default "L_CORNER"):
                "L_CORNER" (two walls meet at 90° at their ends) or
                "T_JOINT" (v0.6.51 — one wall butts into the side of
                a through wall at a position along its length).
                v0.6.6+ may add IN_LINE_SPLICE.
              wall_a_name (str, REQUIRED): Object name of the wall
                in slot A. For L_CORNER: usually the MAIN wall
                (resolution via `extending_wall`). For T_JOINT:
                always the through wall (continuous plates past the
                joint). Must be a Praxova wall parented under
                `level_name` — cross-Level joints are out of scope.
              wall_b_name (str, REQUIRED): Object name of the wall
                in slot B. For L_CORNER: usually the ABUTTING wall.
                For T_JOINT: always the abutting wall (butts into
                wall_a's side; cap extends OUTBOARD by wall_a's
                wall thickness). Same constraints.
              wall_a_end (str, REQUIRED): "START" (joint at x=0) or
                "END" (joint at x=wall_length_in) for wall A. Ignored
                for T_JOINT (a T joint isn't at an end of wall_a),
                but the field is still required for schema regularity.
              wall_b_end (str, REQUIRED): same for wall B (always
                meaningful — a T joint IS at one end of wall_b).
              wall_a_position_in (number, REQUIRED when joint_type ==
                "T_JOINT", OPTIONAL default 0.0 otherwise): wall_a-
                local x where wall_b's near edge connects. wall_b's
                footprint on wall_a spans
                [position, position + wt_b]. Must satisfy
                st_a <= position <= wall_a_length - wt_b - st_a so
                the backing studs fit. Ignored for L_CORNER joints.
              corner_style (str, OPTIONAL, default "AUTO"): "AUTO"
                resolves contextually — for L_CORNER, to the parent
                Building's default_corner_style (one of THREE_STUD /
                CALIFORNIA / LADDER_BLOCKING); for T_JOINT, to
                T_BACKING_STUDS. Explicit values must match
                joint_type — THREE_STUD, CALIFORNIA, and
                LADDER_BLOCKING are L_CORNER-only; T_BACKING_STUDS
                is T_JOINT-only. The combo check fires at add_joint
                time with the same message body as
                templates.validate_joints (minus the "Joint {i}:"
                prefix).
              extending_wall (str, OPTIONAL, default "AUTO"):
                L_CORNER ONLY — determines which wall is MAIN at the
                corner (the wall whose lower plates run full length,
                gets the interior corner-filler stud, and keeps its
                end stud flush with the wall end). The other wall is
                ABUTTING (lower plates shortened by MAIN's wall
                thickness, end stud moved inboard).
                "AUTO" picks the LONGER wall as MAIN — matches the
                residential convention that longer walls form the
                outside and shorter walls butt in. Equal-length
                walls tie-break to wall_a.
                "A" / "B" explicit override. Ignored for T_JOINT
                (T joints have a fixed through/abutting topology —
                wall_a is always the through wall, no resolution).

    Returns:
        level_name (echo)
        joint_index (int, 0-based): index of the new joint in the
            Level's joints collection. Pass to remove_joint or use
            as the wire-format key for round-tripping.
        joint (dict): full filled spec — all six wire fields above
            with defaults made explicit, plus joint_index for
            symmetry with list_joints_in_level entries.

    Known footgun: wall_a_name / wall_b_name are Object name strings,
    not stable PropertyGroup IDs. Renaming a wall Empty in Blender
    invalidates any joint spec the LLM previously cached (the
    PointerProperty on the existing PraxovaJoint will follow the
    rename, but a fresh add_joint call with the old name will hit
    INVALID_PARAMS). Same brittleness as target_name in duplicate_oc
    / duplicate_e2e — consistent trade-off across the bridge.
    Workaround: call list_joints_in_level to refresh the canonical
    names before further joint mutation.
    """
    level_name = _require(params, "level_name", str)
    level = _resolve_level(level_name)

    raw_joint = _require(params, "joint", dict)
    parsed = _parse_joint(raw_joint, level)

    joints = level.praxova_level.joints
    item = joints.add()
    item.joint_type = parsed["joint_type"]
    item.wall_a = parsed["wall_a"]
    item.wall_b = parsed["wall_b"]
    item.wall_a_end = parsed["wall_a_end"]
    item.wall_b_end = parsed["wall_b_end"]
    item.wall_a_position_in = parsed["wall_a_position_in"]
    item.corner_style = parsed["corner_style"]
    item.extending_wall = parsed["extending_wall"]

    new_index = len(joints) - 1
    level.praxova_level.joints_active = new_index

    return {
        "level_name": level.name,
        "joint_index": new_index,
        "joint": _joint_to_wire(item, new_index),
    }


def remove_joint(params: dict) -> dict:
    """Remove one joint from a Level's joints collection by index.

    Returns the full spec of the removed joint as an "undo handle":
    a caller that deleted the wrong joint can immediately call
    add_joint with the echoed spec to put it back, no scene-state
    caching required client-side.

    Required:
        level_name (str): name of the Praxova Level Empty.
        joint_index (int): 0-based index into
            level.praxova_level.joints. Out-of-range → INVALID_PARAMS
            with the current joint count in the message.

    Returns:
        level_name (echo)
        joint_index (echo)
        removed (dict): the joint's full wire spec captured BEFORE
            the .remove() call — joint_type, wall_a_name,
            wall_b_name, wall_a_end, wall_b_end, corner_style,
            extending_wall, joint_index.

    Mirrors the UI op's joints_active clamp:
    max(0, min(joints_active, len(joints) - 1)) after removal. So
    after removing the last joint, joints_active is 0 (matching the
    UIList's "no selection visible" state).
    """
    level_name = _require(params, "level_name", str)
    level = _resolve_level(level_name)

    joint_index = _require(params, "joint_index", int)
    if isinstance(joint_index, bool):
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            'Parameter "joint_index" must be int, got bool',
        )
    joints = level.praxova_level.joints
    n = len(joints)
    if joint_index < 0 or joint_index >= n:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f"joint_index {joint_index} out of range "
            f"[0, {n}) for Level {level_name!r}",
        )

    removed_wire = _joint_to_wire(joints[joint_index], joint_index)
    joints.remove(joint_index)

    level.praxova_level.joints_active = max(
        0, min(level.praxova_level.joints_active, len(joints) - 1),
    )

    return {
        "level_name": level.name,
        "joint_index": joint_index,
        "removed": removed_wire,
    }


# ===========================================================================
# Composite framing (v0.4.1 bridge parity for v0.4 frame_wall operator)
# ===========================================================================

# ---------------------------------------------------------------------------
# v0.6.41 in-line splice pre-flight + summary builder
# ---------------------------------------------------------------------------
#
# The operator's commit-3 splice integration catches SpliceError and emits
# {'CANCELLED'} with a self.report({'ERROR'}, ...) message. _check_op_result
# below turns CANCELLED into a generic APP_OPERATOR_FAILED error that
# discards the operator's message — fine for an in-Blender user staring at
# the info bar, but useless for an LLM agent that only sees the JSON-RPC
# response. v0.6.41 pre-flights the splice planner here so SpliceError
# surfaces as a clean INVALID_PARAMS with the specific failing range and
# the offset constraint inline, matching the v0.5.1 validate_openings
# pre-flight pattern (same single-source-of-truth via the templates
# pure helpers — no divergence risk).
#
# _predict_wall_splice_plans mirrors the operator's pipeline:
#   stud_positions → end_stud_override → opening_framing_layout →
#   filter_studs_around_openings → collect_full_height_stud_centers →
#   plate_effective_ranges → plan_plate_splice_pieces per range (cap
#   consumes lower-top splice xs as the 24" exclusion list).
# It returns the same three-key dict the operator computes internally.
# The bridge then formats it into the user-facing splice_summary via
# _build_splice_summary.


def _predict_wall_splice_plans(
    *,
    wall_target_obj,
    length_in: float,
    height_in: float,
    nominal: str,
    spacing_oc_in: float,
    top_plate_count: int,
    bottom_plate_count: int,
    target_openings: list,
) -> dict:
    """Pre-flight splice planner for ONE wall. Mirrors frame_wall.execute().

    For REBUILD walls (wall_target_obj is a Praxova wall Empty), joint
    context is read from the wall's parent Level (if it's a Level with
    joints touching this wall). For CREATE walls (wall_target_obj is
    None), joint context is empty by definition — a not-yet-existing
    wall isn't referenced by any joint.

    v0.6.51 T-joint awareness: when this wall is the through wall
    (wall_a) in one or more T joints, the operator-side geometry is
    mirrored here so the bridge sees the same splice plans frame_wall
    would produce. Specifically: backing studs (two per T joint
    flanking wall_b's footprint) become eligible splice anchors;
    cap-plate notches partition CAP's effective range into sub-ranges
    that each go through the splice planner independently; OC studs
    overlapping any backing-stud footprint are filtered out. When
    this wall is the abutting wall (wall_b) in a T joint, its CAP
    range extends OUTBOARD past wall_length_in by paired_t — handled
    naturally by plate_effective_ranges and the splice planner.

    Returns:
        {
            'BOTTOM': pieces, 'LOWER_TOP': pieces, 'CAP': pieces,
            'plate_ranges_count': {'BOTTOM': int, 'LOWER_TOP': int,
                                   'CAP': int},
        }
        Each pieces value is a list of (start_x, end_x) tuples from
        templates.plan_plate_splice_pieces. Single-piece plates (wall
        fits in max stock, no T-joint notches) yield a single-element
        list. plate_ranges_count carries the number of disjoint
        sub-ranges per plate role — 1 for every L-corner-only or
        no-joint wall; >1 for the CAP of a wall_a in T joints (one
        sub-range per inter-notch span). _build_splice_summary
        consumes this to compute n_splices correctly when CAP is
        multi-piece due to notches rather than stock-fit splices.

    Raises:
        templates.SpliceError: if any plate's splice can't be placed.
            Caller turns this into a bridge.RPCError(INVALID_PARAMS).
    """
    thickness_in = templates.LUMBER_TYPES[nominal][0]
    max_stock_in = templates.max_stock_length_in(nominal)

    # Joint context (REBUILD with parent Level) or all-None defaults.
    # mid_joints is always present (empty list when not computed) so
    # downstream code can read joint_context['mid_joints'] without a
    # guard. Matches the shape templates.compute_wall_joint_context
    # returns since v0.6.50.
    joint_context: dict = {'START': None, 'END': None, 'mid_joints': []}
    paired_t_by_end: dict[str, float] = {'START': 0.0, 'END': 0.0}
    end_stud_override_by_end: dict = {'START': None, 'END': None}
    filler_left_xs: list[float] = []

    if wall_target_obj is not None:
        parent = wall_target_obj.parent
        if (parent is not None
                and getattr(parent, 'praxova_level', None) is not None
                and parent.praxova_level.is_level):
            level_joints = list(parent.praxova_level.joints)
            building_default = 'THREE_STUD'
            grand = parent.parent
            if (grand is not None
                    and getattr(grand, 'praxova_building', None) is not None
                    and grand.praxova_building.is_building):
                building_default = (
                    grand.praxova_building.default_corner_style
                )
            joint_context = templates.compute_wall_joint_context(
                wall_target_obj, level_joints, building_default,
            )
            for end in ('START', 'END'):
                ctx = joint_context[end]
                if ctx is None:
                    continue
                paired_wall = ctx['paired_wall']
                paired_nominal = paired_wall.praxova_wall.wall_nominal
                wt_other = templates.LUMBER_TYPES[paired_nominal][1]
                paired_t_by_end[end] = wt_other

                if ctx['joint_type'] == 'L_CORNER':
                    geom = templates.l_corner_geometry(
                        st_self=thickness_in,
                        wt_other=wt_other,
                        role=ctx['role'],
                        end=end,
                        wall_length_in=length_in,
                    )
                    end_stud_override_by_end[end] = (
                        geom['end_stud_x_override']
                    )
                    if geom['filler_stud_x'] is not None:
                        filler_left_xs.append(geom['filler_stud_x'])
                # T_JOINT ABUTTING: no filler stud, no end-stud
                # override; cap extends outboard via
                # plate_effective_ranges (joint_type_at_<end>='T_JOINT'
                # + paired_t_at_<end>=wt_other, both already set in
                # this branch).

    # T-joint geometry: this wall is the through wall (wall_a) in 0+
    # T joints. Each T joint produces two backing studs flanking
    # wall_b's footprint, plus a cap-plate notch at the joint
    # position. Empty lists when this wall has no mid_joints — the
    # downstream code paths handle empty inputs naturally.
    backing_stud_left_xs: list[float] = []
    backing_stud_intervals: list[tuple[float, float]] = []
    mid_joints_dicts: list[dict] = []
    for mj in joint_context['mid_joints']:
        paired_mj_nominal = mj['paired_wall'].praxova_wall.wall_nominal
        paired_mj_wt = templates.LUMBER_TYPES[paired_mj_nominal][1]
        t_geom = templates.t_joint_geometry_for_wall_a(
            position_in=mj['position_in'],
            st_a=thickness_in,
            wt_b=paired_mj_wt,
        )
        backing_stud_left_xs.extend(t_geom['backing_stud_xs'])
        for bs_left_x in t_geom['backing_stud_xs']:
            backing_stud_intervals.append(
                (bs_left_x, bs_left_x + thickness_in)
            )
        mid_joints_dicts.append({
            'position_in': mj['position_in'],
            'paired_wt': paired_mj_wt,
        })

    # OC studs with end-stud overrides applied (mirrors ops_frame.py).
    oc_stud_xs = templates.stud_positions(
        length_in, spacing_oc_in, thickness_in,
    )
    if end_stud_override_by_end['START'] is not None:
        oc_stud_xs[0] = end_stud_override_by_end['START']
    if end_stud_override_by_end['END'] is not None:
        oc_stud_xs[-1] = end_stud_override_by_end['END']

    # Opening layouts + filter studs around openings.
    opening_layouts = [
        templates.opening_framing_layout(
            item, nominal, height_in,
            top_plate_count, bottom_plate_count,
        )
        for item in target_openings
    ]
    if target_openings:
        oc_stud_xs = templates.filter_studs_around_openings(
            oc_stud_xs, thickness_in, target_openings, opening_layouts,
        )
    # v0.6.51: filter OC studs around T-joint backing-stud footprints.
    # Applied AFTER filter_studs_around_openings so a single OC stud
    # colliding with both a king bracket and a backing stud is dropped
    # by whichever filter sees it first (intersection-free filters
    # compose; idempotent ordering). Mirrors ops_frame.py.
    if backing_stud_intervals:
        oc_stud_xs = templates.filter_studs_around_intervals(
            oc_stud_xs, thickness_in, backing_stud_intervals,
        )

    eligible_stud_centers = templates.collect_full_height_stud_centers(
        oc_stud_left_xs=oc_stud_xs,
        opening_layouts=opening_layouts,
        stud_thickness_in=thickness_in,
        backing_stud_left_xs=backing_stud_left_xs,
    )

    role_at_start = (
        joint_context['START']['role'] if joint_context['START'] else None
    )
    role_at_end = (
        joint_context['END']['role'] if joint_context['END'] else None
    )
    plate_ranges = {
        role: templates.plate_effective_ranges(
            role, length_in,
            role_at_start=role_at_start,
            role_at_end=role_at_end,
            paired_t_at_start=paired_t_by_end['START'],
            paired_t_at_end=paired_t_by_end['END'],
            joint_type_at_start=(
                joint_context['START']['joint_type']
                if joint_context['START'] else None
            ),
            joint_type_at_end=(
                joint_context['END']['joint_type']
                if joint_context['END'] else None
            ),
            # CAP only — bottom and lower top continue through T joints
            # unmodified, per IRC R602.3.2 and the v0.6.50 design.
            mid_joints=(
                mid_joints_dicts if role == 'CAP' else None
            ),
        )
        for role in ('BOTTOM', 'LOWER_TOP', 'CAP')
    }

    # Splice plans. Cap consumes lower-top splice xs as the 24"
    # exclusion list (IRC R602.3.2). SpliceError propagates up.
    # v0.6.50: plate_ranges values are LISTS of disjoint ranges;
    # iterate and extend so the flattened pieces lists keep the
    # v0.6.41 shape for callers downstream.
    bot_pieces = []
    for r_start, r_end in plate_ranges['BOTTOM']:
        bot_pieces.extend(templates.plan_plate_splice_pieces(
            r_start, r_end, eligible_stud_centers, max_stock_in,
        ))
    lower_top_pieces = []
    for r_start, r_end in plate_ranges['LOWER_TOP']:
        lower_top_pieces.extend(templates.plan_plate_splice_pieces(
            r_start, r_end, eligible_stud_centers, max_stock_in,
        ))
    lower_top_splice_xs = tuple(
        end for start, end in lower_top_pieces[:-1]
    )
    cap_pieces = []
    for r_start, r_end in plate_ranges['CAP']:
        cap_pieces.extend(templates.plan_plate_splice_pieces(
            r_start, r_end, eligible_stud_centers, max_stock_in,
            excluded_splice_xs=lower_top_splice_xs,
        ))

    return {
        'BOTTOM': bot_pieces,
        'LOWER_TOP': lower_top_pieces,
        'CAP': cap_pieces,
        'plate_ranges_count': {
            'BOTTOM': len(plate_ranges['BOTTOM']),
            'LOWER_TOP': len(plate_ranges['LOWER_TOP']),
            'CAP': len(plate_ranges['CAP']),
        },
    }


def _splice_xs_from_pieces(
    pieces: list[tuple[float, float]],
) -> list[float]:
    """Per-plate butt-joint positions — only contiguous piece
    boundaries count. Pieces straddling a sub-range gap (T-joint
    cap notch) are skipped: their end-x is a notch boundary, not
    a splice position.

    math.isclose with abs_tol=1e-6 (sub-micron in inch units) is
    used rather than == because piece-end coords originate from
    stud_positions (arithmetic stream: spacing_oc_in * index) while
    notch boundaries come from position_in + wt_b (independent
    arithmetic stream); float equality across mixed sources is
    brittle.
    """
    return [
        pieces[i][1]
        for i in range(len(pieces) - 1)
        if math.isclose(
            pieces[i + 1][0], pieces[i][1], abs_tol=1e-6,
        )
    ]


def _build_splice_summary(
    splice_plans: dict,
    bottom_plate_count: int,
    top_plate_count: int,
) -> dict:
    """Format splice_plans into the frame_wall response shape.

    splice_xs are the per-plate butt-joint positions (one per piece
    beyond the first). n_splices counts every stack-level instance:
    bottom plate splices * bottom_plate_count
    + lower top plate splices * (top_plate_count - 1)
    + cap plate splices (the cap is one plate, the topmost in the
    stack). For default counts (1 bottom plate, 2 top plates) this
    equals bottom + lower_top + cap splice counts.

    v0.6.51: n_splices uses len(pieces) - plate_ranges_count[role]
    per plate role rather than len(pieces) - 1. For walls without
    T-joint cap notches, every plate_ranges_count is 1 and the new
    formula reduces to len(pieces) - 1 — byte-for-byte identical to
    v0.6.41. For wall_a with T-joint cap notches, a multi-piece CAP
    arising from notches (no actual splices in the sub-ranges)
    correctly contributes 0 to n_splices instead of 1+. Mirrors the
    operator-side n_splices fix from v0.6.50 commit 3.

    splice_xs filters out sub-range boundaries via piece-adjacency
    check (math.isclose with abs_tol=1e-6) so T-joint cap notches
    don't surface as false-positive splice positions.
    """
    bot = splice_plans['BOTTOM']
    lt = splice_plans['LOWER_TOP']
    cap = splice_plans['CAP']
    ranges_count = splice_plans['plate_ranges_count']

    bot_splice_xs = _splice_xs_from_pieces(bot)
    lt_splice_xs = _splice_xs_from_pieces(lt)
    cap_splice_xs = _splice_xs_from_pieces(cap)

    # Per-role splice count = total pieces - number of sub-ranges.
    # Reduces to len(pieces) - 1 for single-range plates (all v0.6.41
    # cases), so backward-compatible byte-for-byte on every non-T-
    # through wall.
    bot_splices = len(bot) - ranges_count['BOTTOM']
    lt_splices = len(lt) - ranges_count['LOWER_TOP']
    cap_splices = len(cap) - ranges_count['CAP']

    n_splices = (
        bot_splices * bottom_plate_count
        + lt_splices * (top_plate_count - 1)
        + cap_splices
    )

    return {
        "n_splices": n_splices,
        "bottom": {
            "pieces": len(bot),
            "splice_xs": bot_splice_xs,
        },
        "lower_top": {
            "pieces": len(lt),
            "splice_xs": lt_splice_xs,
        },
        "cap": {
            "pieces": len(cap),
            "splice_xs": cap_splice_xs,
        },
    }


def frame_wall(params: dict) -> dict:
    """Frame a wall — CREATE a new one or REBUILD an existing one in place.

    Two modes, picked by whether `wall_target` is set:

    CREATE (wall_target is None, default):
        Build a new wall Empty + children at world origin (or under a
        Level Empty via `level`). `length_in` and `height_in` are
        REQUIRED. Other scalars take their v0.4.1 defaults
        ("2x4"/16/2/1). The Empty is named by the v0.4 next_wall_name
        helper (Wall_NN).

    REBUILD (wall_target set):
        Re-frame an existing wall in place. The wall Empty itself is
        preserved (name, transform, joint references all survive);
        only its children get deleted and rebuilt. Each scalar param
        you provide is WRITTEN THROUGH to the wall's PraxovaWallProps;
        each one you omit preserves the existing value. So you can
        change just the length without re-passing height, nominal,
        etc. `openings` follows the same rule — provide a list and the
        wall's openings are fully replaced, omit it and they're
        preserved verbatim.

    Required when wall_target is None:
        length_in (number > 0): wall length along +X in inches.
        height_in (number > 0): wall height in inches.

    Optional in both modes:
        nominal (str): stud size from LUMBER_TYPES. CREATE default
            "2x4"; REBUILD default = the wall's current value.
        spacing_oc_in (number > 0): on-center stud spacing. CREATE
            default 16.0; REBUILD default = current.
        top_plate_count (int 1-4): CREATE default 2; REBUILD default
            = current.
        bottom_plate_count (int 1-4): CREATE default 1; REBUILD
            default = current.
        location_m ([x, y, z] meters): set the Empty's world location.
            In REBUILD mode, omitted means preserve current location.
        openings (list of opening dicts): see v0.5.1 docstring for the
            full opening dict shape. REBUILD with omitted = preserve;
            REBUILD with [] = clear; CREATE with omitted = no openings.

    v0.6.1 additions:
        level (str): name of a Praxova Level Empty (is_level=True). In
            CREATE mode, the new wall is parented under this Level. In
            REBUILD mode, if it differs from the wall's current parent
            the wall is re-parented (joints in the OLD Level still
            reference the wall — clean them up via the Joints UIList).
        wall_target (str): name of a Praxova wall Empty (is_wall=True)
            to re-frame in place. Mutually picks REBUILD over CREATE.
        rotation_deg_z (number): Z-axis rotation in degrees applied to
            the wall Empty. CREATE: 0 if omitted. REBUILD: preserves
            current rotation if omitted. **JOINTS LOCK ROTATION**: in
            REBUILD mode, if `rotation_deg_z` differs from the wall's
            current rotation AND the wall's parent Level has any joint
            referencing this wall, the call is refused with
            INVALID_PARAMS. Remove the joint via the Joints UIList in
            Blender before rotating, then re-add it after re-framing.

    Validation order: argument resolution (level / wall_target /
    rotation), then mode-specific scalar reads with their respective
    defaults, then the shared cross-field validation (length/thickness,
    stud length > 0, stock fits, openings within wall, etc.).

    Returns (in addition to the v0.5.1 fields wall_name, n_studs,
    n_plates, stud_length_in, stud_stock_in, n_openings,
    openings_summary, new_objects, plus the input echoes):
        wall_target_used (bool): True for REBUILD, False for CREATE.
        level_name (str | None): the wall's parent Level Empty name,
            None for top-level walls.
        rotation_deg_z (float): the wall Empty's Z rotation in degrees
            after the call.
        splice_summary (dict, v0.6.41): per-plate splice details.
            Replaces the v0.4.1 plate_stock_in field (each plate may
            now be multiple cut pieces with different stocks, so a
            single plate_stock_in field is no longer meaningful).
            Shape:
              n_splices (int): total splice joint count across all
                placed plates. Equal to bottom_splices *
                bottom_plate_count + lower_top_splices *
                (top_plate_count - 1) + cap_splices.
              bottom, lower_top, cap (dict): per-plate-type detail:
                pieces (int): number of cut pieces this plate role
                  is divided into. 1 means no splice; 2+ means
                  spliced (one fewer splice joint than pieces).
                splice_xs (list[float]): butt-joint x-coordinates in
                  wall-local coords, in order from x=0 to wall_end.
                  Empty when pieces == 1. Cap splice_xs always
                  offset >= 24" from lower_top splice_xs per IRC
                  R602.3.2 (enforced as a hard constraint — a wall
                  whose stud layout can't satisfy the offset returns
                  INVALID_PARAMS with a specific message rather than
                  framing).

    Splice failures (SpliceError raised by the pre-flight) surface
    as INVALID_PARAMS with a "{wall_name}: ..." prefix and the
    failing range + offset constraint inline.
    """
    # ------------------------------------------------------------------
    # Phase 1: meta-args resolution (level / wall_target / rotation)
    # ------------------------------------------------------------------
    scene = bpy.context.scene
    sp = scene.praxova_framing

    level_name = _optional(params, "level", str, default=None)
    level_obj = None
    if level_name is not None:
        level_obj = bpy.data.objects.get(level_name)
        if (level_obj is None
                or getattr(level_obj, 'praxova_level', None) is None
                or not level_obj.praxova_level.is_level):
            raise bridge.RPCError(
                APP_OBJECT_NOT_FOUND,
                f"No Praxova Level named {level_name!r} in scene",
            )

    wall_target_name = _optional(params, "wall_target", str, default=None)
    wall_target_obj = None
    if wall_target_name is not None:
        wall_target_obj = bpy.data.objects.get(wall_target_name)
        if (wall_target_obj is None
                or getattr(wall_target_obj, 'praxova_wall', None) is None
                or not wall_target_obj.praxova_wall.is_wall):
            raise bridge.RPCError(
                APP_OBJECT_NOT_FOUND,
                f"No Praxova wall named {wall_target_name!r} in scene",
            )

    rotation_deg_z_param = _optional(
        params, "rotation_deg_z", (int, float), default=None,
    )
    if rotation_deg_z_param is not None:
        if isinstance(rotation_deg_z_param, bool):
            raise bridge.RPCError(
                bridge.INVALID_PARAMS,
                'Parameter "rotation_deg_z" must be a number, got bool',
            )
        rotation_deg_z_param = float(rotation_deg_z_param)

    location = _location_param(params)
    is_rebuild = wall_target_obj is not None

    # ------------------------------------------------------------------
    # Phase 2: scalar param resolution (mode-specific defaults)
    # ------------------------------------------------------------------
    if is_rebuild:
        wp = wall_target_obj.praxova_wall
        length_in = _optional(
            params, "length_in", (int, float),
            default=float(wp.wall_length_in),
        )
        height_in = _optional(
            params, "height_in", (int, float),
            default=float(wp.wall_height_in),
        )
        nominal = _optional(
            params, "nominal", str, default=wp.wall_nominal,
            choices=tuple(templates.LUMBER_TYPES),
        )
        spacing_oc_in = _optional(
            params, "spacing_oc_in", (int, float),
            default=float(wp.wall_spacing_oc_in),
        )
        top_plate_count = _optional(
            params, "top_plate_count", int,
            default=int(wp.wall_top_plate_count),
        )
        bottom_plate_count = _optional(
            params, "bottom_plate_count", int,
            default=int(wp.wall_bottom_plate_count),
        )
    else:
        # CREATE: length_in and height_in are required.
        length_in = _require(params, "length_in", (int, float))
        height_in = _require(params, "height_in", (int, float))
        nominal = _optional(
            params, "nominal", str, default="2x4",
            choices=tuple(templates.LUMBER_TYPES),
        )
        spacing_oc_in = _optional(
            params, "spacing_oc_in", (int, float), default=16.0,
        )
        top_plate_count = _optional(
            params, "top_plate_count", int, default=2,
        )
        bottom_plate_count = _optional(
            params, "bottom_plate_count", int, default=1,
        )

    if isinstance(length_in, bool) or length_in <= 0:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS, "length_in must be > 0",
        )
    length_in = float(length_in)

    if isinstance(height_in, bool) or height_in <= 0:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS, "height_in must be > 0",
        )
    height_in = float(height_in)

    if isinstance(spacing_oc_in, bool) or spacing_oc_in <= 0:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS, "spacing_oc_in must be > 0",
        )
    spacing_oc_in = float(spacing_oc_in)

    if top_plate_count < 1 or top_plate_count > 4:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            "top_plate_count must be between 1 and 4",
        )
    if bottom_plate_count < 1 or bottom_plate_count > 4:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            "bottom_plate_count must be between 1 and 4",
        )

    # ------------------------------------------------------------------
    # Phase 3: shared scalar cross-field validation
    # ------------------------------------------------------------------
    thickness_in, _width_in = templates.LUMBER_TYPES[nominal]

    if length_in < 2 * thickness_in:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f"length_in={length_in:g} too short for two end studs of "
            f"{thickness_in:g}\" thickness ({nominal})",
        )

    plate_total_in = (top_plate_count + bottom_plate_count) * thickness_in
    stud_length_in = height_in - plate_total_in
    if stud_length_in <= 0:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f"height_in={height_in:g} too short for "
            f"{top_plate_count + bottom_plate_count} plates of "
            f"{thickness_in:g}\" thickness ({plate_total_in:g}\" total)",
        )

    try:
        stud_stock_in = templates.select_stock_length_in(
            nominal, stud_length_in,
        )
    except ValueError as e:
        raise bridge.RPCError(bridge.INVALID_PARAMS, str(e))
    # NOTE (v0.6.41): plate_stock_in lookup removed — spliced plates
    # have per-piece stocks that vary by cut length, so a single
    # plate_stock_in is meaningless. The actual splice plan is
    # computed in Phase 8.5 below; per-piece stocks land on each
    # placed plate Object via the operator's commit-3 placement loop.

    # ------------------------------------------------------------------
    # Phase 4: openings parse (per-dict validation, default-fill)
    # ------------------------------------------------------------------
    # CREATE mode: missing/None => empty list (no openings on the new wall).
    # REBUILD mode: missing/None => sentinel "preserve existing" (no
    # touch of wp.wall_openings); a provided list (including []) is a
    # full replacement.
    raw_openings = _optional(params, "openings", list, default=None)
    if raw_openings is not None:
        parsed_openings = _parse_openings(raw_openings, nominal)
        openings_provided = True
    elif is_rebuild:
        parsed_openings = []  # placeholder; we'll read from wp below
        openings_provided = False
    else:
        parsed_openings = []
        openings_provided = True  # CREATE always writes (empty list)

    # ------------------------------------------------------------------
    # Phase 5 (REBUILD only): joint check for rotation
    # ------------------------------------------------------------------
    # Refuse rotation if joints reference this wall in its current
    # parent Level. Done BEFORE write-through so a refusal leaves the
    # wall untouched. Level change is a separate concern — joints in
    # the OLD Level become orphaned references but that's a v0.6 data
    # invariant the user manages, not something v0.6.1 prevents.
    rotation_changed_in_rebuild = False
    if is_rebuild and rotation_deg_z_param is not None:
        new_rot_rad = math.radians(rotation_deg_z_param)
        current_rot_rad = wall_target_obj.rotation_euler[2]
        rotation_changed_in_rebuild = not math.isclose(
            new_rot_rad, current_rot_rad,
            rel_tol=1e-6, abs_tol=1e-9,
        )
        if rotation_changed_in_rebuild:
            current_parent = wall_target_obj.parent
            if (current_parent is not None
                    and getattr(current_parent, 'praxova_level', None) is not None
                    and current_parent.praxova_level.is_level):
                for joint in current_parent.praxova_level.joints:
                    if (joint.wall_a == wall_target_obj
                            or joint.wall_b == wall_target_obj):
                        raise bridge.RPCError(
                            bridge.INVALID_PARAMS,
                            f"Cannot rotate {wall_target_obj.name}: "
                            "joint(s) reference this wall. Remove the "
                            "joint via the Joints UIList in Blender "
                            "before rotating, then re-add after "
                            "re-framing.",
                        )

    # ------------------------------------------------------------------
    # Phase 6: write-through to the chosen target's props
    # ------------------------------------------------------------------
    if is_rebuild:
        wp.wall_length_in = length_in
        wp.wall_height_in = height_in
        wp.wall_nominal = nominal
        wp.wall_spacing_oc_in = spacing_oc_in
        wp.wall_top_plate_count = top_plate_count
        wp.wall_bottom_plate_count = bottom_plate_count
        if openings_provided:
            wp.wall_openings.clear()
            for parsed in parsed_openings:
                item = wp.wall_openings.add()
                item.opening_type = parsed["opening_type"]
                item.x_offset_in = parsed["x_offset_in"]
                item.ro_width_in = parsed["ro_width_in"]
                item.ro_height_in = parsed["ro_height_in"]
                item.sill_height_in = parsed["sill_height_in"]
                item.header_nominal = parsed["header_nominal"]
                item.jack_count = parsed["jack_count"]
        target_openings = list(wp.wall_openings)
    else:
        sp.wall_length_in = length_in
        sp.wall_height_in = height_in
        sp.wall_nominal = nominal
        sp.wall_spacing_oc_in = spacing_oc_in
        sp.wall_top_plate_count = top_plate_count
        sp.wall_bottom_plate_count = bottom_plate_count
        sp.wall_openings.clear()
        for parsed in parsed_openings:
            item = sp.wall_openings.add()
            item.opening_type = parsed["opening_type"]
            item.x_offset_in = parsed["x_offset_in"]
            item.ro_width_in = parsed["ro_width_in"]
            item.ro_height_in = parsed["ro_height_in"]
            item.sill_height_in = parsed["sill_height_in"]
            item.header_nominal = parsed["header_nominal"]
            item.jack_count = parsed["jack_count"]
        target_openings = list(sp.wall_openings)

    # Cross-field opening validation — same source of truth the UI
    # uses. Runs against whatever's now on the target (post-writethrough
    # for both modes), so REBUILD with omitted openings validates the
    # preserved set against the (possibly new) scalars.
    if target_openings:
        ok, msg = templates.validate_openings(
            target_openings,
            length_in, height_in, nominal,
            top_plate_count, bottom_plate_count,
        )
        if not ok:
            raise bridge.RPCError(bridge.INVALID_PARAMS, msg)

    # ------------------------------------------------------------------
    # Phase 7 (REBUILD only): re-parent if level differs
    # ------------------------------------------------------------------
    if is_rebuild and level_obj is not None and wall_target_obj.parent is not level_obj:
        wall_target_obj.parent = level_obj

    # ------------------------------------------------------------------
    # Phase 8: set active object for the op's mode detection
    # ------------------------------------------------------------------
    # The op picks its mode from context.view_layer.objects.active:
    #   wall Empty (is_wall=True)  -> REBUILD in place
    #   Level Empty (is_level=True) -> CREATE under the Level
    #   anything else / None       -> CREATE at top level
    # Be explicit to override whatever the user had selected before.
    for o in bpy.context.selected_objects:
        o.select_set(False)
    if is_rebuild:
        wall_target_obj.select_set(True)
        bpy.context.view_layer.objects.active = wall_target_obj
    elif level_obj is not None:
        level_obj.select_set(True)
        bpy.context.view_layer.objects.active = level_obj
        sp.active_level = level_obj
    else:
        bpy.context.view_layer.objects.active = None

    # ------------------------------------------------------------------
    # Phase 8.5: splice pre-flight (v0.6.41)
    # ------------------------------------------------------------------
    # Computed AFTER Phase 7's re-parenting so REBUILD walls see their
    # final parent Level's joint context. For CREATE, wall_target_obj
    # is None and the pre-flight skips joint reads. SpliceError gets
    # converted to a clean INVALID_PARAMS so the LLM client sees the
    # specific failing range and offset constraint inline — the
    # operator's commit-3 self.report on the same SpliceError would
    # otherwise be swallowed by _check_op_result's generic CANCELLED
    # translation. The plans computed here are the same ones the
    # operator computes in Phase 9, so Phase 11's splice_summary is
    # built from them rather than re-deriving from placed Objects.
    # target_openings is set by Phase 6 to the post-writethrough list
    # (wp.wall_openings for REBUILD, sp.wall_openings for CREATE) so
    # we read the same data the operator will.
    try:
        splice_plans = _predict_wall_splice_plans(
            wall_target_obj=wall_target_obj if is_rebuild else None,
            length_in=length_in,
            height_in=height_in,
            nominal=nominal,
            spacing_oc_in=spacing_oc_in,
            top_plate_count=top_plate_count,
            bottom_plate_count=bottom_plate_count,
            target_openings=target_openings,
        )
    except templates.SpliceError as e:
        wall_name_hint = (
            wall_target_obj.name if wall_target_obj is not None
            else "(new wall)"
        )
        raise bridge.RPCError(
            bridge.INVALID_PARAMS, f"{wall_name_hint}: {e}",
        )

    # ------------------------------------------------------------------
    # Phase 9: run the op
    # ------------------------------------------------------------------
    before = {o.name for o in scene.objects}
    result = bpy.ops.praxova.frame_wall('EXEC_DEFAULT')
    _check_op_result(result, "praxova.frame_wall")
    after = {o.name for o in scene.objects}
    new_names = sorted(after - before)

    # ------------------------------------------------------------------
    # Phase 10: locate the wall Empty (preserved for REBUILD, just
    # created for CREATE) and apply rotation / location overrides
    # ------------------------------------------------------------------
    if is_rebuild:
        empty = wall_target_obj
    else:
        empty = bpy.context.view_layer.objects.active
        if empty is None or getattr(empty, 'praxova_wall', None) is None:
            raise bridge.RPCError(
                bridge.INTERNAL_ERROR,
                "frame_wall finished but produced no active wall Empty",
            )

    if rotation_deg_z_param is not None:
        empty.rotation_euler[2] = math.radians(rotation_deg_z_param)
    elif not is_rebuild:
        # CREATE with no explicit rotation = 0 (matches the v0.5.1
        # behavior — newly-created wall Empties are unrotated).
        empty.rotation_euler[2] = 0.0
    if location is not None:
        empty.location = location

    # ------------------------------------------------------------------
    # Phase 11: compute return values from the wall's final state
    # ------------------------------------------------------------------
    raw_stud_xs = templates.stud_positions(
        length_in, spacing_oc_in, thickness_in,
    )
    if target_openings:
        opening_layouts = [
            templates.opening_framing_layout(
                item, nominal, height_in,
                top_plate_count, bottom_plate_count,
            )
            for item in target_openings
        ]
    else:
        opening_layouts = []
    # v0.6.51: count placed OC studs by Object name prefix
    # ({wall_name}_Stud_NN convention). Replaces the v0.6.41 pre-
    # flight derivation via filter_studs_around_openings — that
    # didn't apply the v0.6.50 backing-stud filter, so n_studs
    # over-counted on REBUILD walls that are wall_a in T joints.
    # raw_stud_xs and opening_layouts are still needed below for
    # the per-opening cripple count, so the derivation stays.
    n_studs = sum(
        1 for child in empty.children
        if child.name.startswith(f"{empty.name}_Stud_")
    )
    n_plates = top_plate_count + bottom_plate_count

    openings_summary: list[dict] = []
    for item, layout in zip(target_openings, opening_layouts):
        k_left_in = layout["king_left_x"] + thickness_in
        k_right_in = layout["king_right_x"] - thickness_in
        cripples_at_oc = sum(
            1 for x in raw_stud_xs
            if x >= k_left_in and x + thickness_in <= k_right_in
        )
        top_zone = layout["cripple_top_zone"]
        n_header_cripples = cripples_at_oc if top_zone[0] is not None else 0
        if item.opening_type == "WINDOW":
            bot_zone = layout["cripple_bottom_zone"]
            n_sill_cripples = (
                cripples_at_oc if bot_zone[0] is not None else 0
            )
        else:
            n_sill_cripples = 0
        openings_summary.append({
            "type": item.opening_type.lower(),
            "jack_count": int(item.jack_count),
            "header_nominal": item.header_nominal,
            "jack_length_in": layout["jack_length_in"],
            "header_length_in": layout["header_member_length_in"],
            "n_header_cripples": n_header_cripples,
            "n_sill_cripples": n_sill_cripples,
        })

    # Level / rotation report fields — derived from the wall Empty's
    # actual final state so REBUILD with preserve also reports correctly.
    parent_now = empty.parent
    level_name_out: str | None = None
    if (parent_now is not None
            and getattr(parent_now, 'praxova_level', None) is not None
            and parent_now.praxova_level.is_level):
        level_name_out = parent_now.name
    rotation_deg_z_out = math.degrees(empty.rotation_euler[2])

    return {
        "wall_name": empty.name,
        "length_in": length_in,
        "height_in": height_in,
        "nominal": nominal,
        "spacing_oc_in": spacing_oc_in,
        "top_plate_count": top_plate_count,
        "bottom_plate_count": bottom_plate_count,
        "n_studs": n_studs,
        "n_plates": n_plates,
        "stud_length_in": stud_length_in,
        "stud_stock_in": stud_stock_in,
        # v0.6.41: plate_stock_in replaced by splice_summary. Each
        # plate is potentially multiple cut pieces with different
        # stocks, so a single plate_stock_in field doesn't represent
        # what was actually placed.
        "splice_summary": _build_splice_summary(
            splice_plans, bottom_plate_count, top_plate_count,
        ),
        "n_openings": len(target_openings),
        "openings_summary": openings_summary,
        "new_objects": new_names,
        # v0.6.1 additions:
        "wall_target_used": is_rebuild,
        "level_name": level_name_out,
        "rotation_deg_z": rotation_deg_z_out,
    }


# ===========================================================================
# Multi-wall orchestration (v0.6.2 bridge parity for v0.6 frame_building)
# ===========================================================================

def frame_building(params: dict) -> dict:
    """Re-frame every wall in a Level, applying joint context to each.

    Bridge parity for v0.6's `praxova.frame_building` orchestrator.
    Pre-flight runs the same templates.validate_joints check the
    Building tab's live indicator runs — same single-source-of-truth
    pattern as v0.5.1's validate_openings integration — so a bad
    joint surfaces as one clean INVALID_PARAMS error before any wall
    is touched, with the verbatim "Joint N: ..." message the UI
    shows. Pre-flight order:

      1. Resolve level via _resolve_level (APP_OBJECT_NOT_FOUND for
         missing name, INVALID_PARAMS for not-a-Level).
      2. Gather walls parented under the Level (the v0.6 _walls_in_
         level convention). Empty list -> INVALID_PARAMS naming the
         Level so the LLM can correct.
      3. templates.validate_joints(joints, walls) — first failure
         surfaces with its "Joint N: ..." message verbatim.

    Then sets scene.praxova_framing.active_level so the UI op's
    invariants hold, and invokes bpy.ops.praxova.frame_building.

    v0.6.41 additionally pre-flights each wall's splice plan (via
    _predict_wall_splice_plans), surfacing SpliceError as a clean
    INVALID_PARAMS with a "{wall_name}: ..." prefix BEFORE the
    orchestrator runs. Without this, a SpliceError mid-orchestration
    would surface as a generic CANCELLED that doesn't tell the LLM
    which wall failed or why. The pre-computed plans then feed each
    wall's splice_summary in the walls_framed response.

    Required:
        level_name (str): name of the Praxova Level Empty.

    Returns:
        level_name: echo
        n_walls_framed: number of walls iterated (same as
            len(walls_framed))
        n_joints_resolved: number of joints in the Level. Every joint
            was resolved by the orchestrator (validate_joints passed
            in pre-flight, so there are no orphaned references).
        walls_framed: list of per-wall dicts, one per wall in the
            Level after framing. Each entry:

              wall_name: Object name (preserved across in-place re-
                frame).
              n_studs: regular OC studs after opening filtering
                (kings, jacks, and cripples counted separately —
                same semantics frame_wall's n_studs uses).
              n_corner_fillers: interior corner-filler studs the
                joint resolution placed under THIS wall (per v0.6's
                CornerFiller_Joint<NN> object-name convention; only
                MAIN walls of a THREE_STUD joint produce one).
              n_backing_studs (v0.6.51): count of T-joint backing
                studs placed under THIS wall — non-zero only when
                this wall is the through wall (wall_a) in one or
                more T joints. Two backing studs per T joint per
                the T_BACKING_STUDS style (the only T-joint corner
                style in v0.6.5x). Walls that are the abutting wall
                (wall_b) in a T joint contribute 0 here — backing
                studs sit on the through wall's Empty, not the
                abutting wall's.
              n_corner_backers (v0.6.61): count of CALIFORNIA-style
                L-corner backers (CornerBacker_Joint<NN>) placed
                under THIS wall — non-zero only when this wall is
                MAIN in one or more L joints whose resolved
                corner_style is CALIFORNIA (the joint's own style,
                or the parent Building's default_corner_style when
                the joint is AUTO). One backer per joint end on the
                MAIN wall. ABUTTING walls contribute 0 here —
                CornerBacker Objects sit on the MAIN wall's Empty.
              n_ladder_blocks (v0.6.61): count of LADDER_BLOCKING-
                style L-corner blocks (LadderBlock_Joint<NN>_<n>,
                n=1..3 bottom-up) placed under THIS wall — non-zero
                only when this wall is MAIN in one or more L joints
                whose resolved corner_style is LADDER_BLOCKING.
                THREE blocks per joint end on the MAIN wall, so a
                wall that is MAIN at both ends of two LADDER_BLOCKING
                joints reports n_ladder_blocks=6. ABUTTING walls
                contribute 0.
              joint_indices_touching: 0-based indices into the
                Level's joints collection for every joint
                referencing this wall (in either wall_a or wall_b
                slot). Always non-empty for walls that got corner
                fillers; can be empty for walls that have no joints
                touching them at all.
              splice_summary (v0.6.41): same shape as frame_wall's
                splice_summary field — n_splices total, plus per-
                plate {pieces, splice_xs} for bottom / lower_top /
                cap. See frame_wall docstring for details.
    """
    level_name = _require(params, "level_name", str)
    level = _resolve_level(level_name)

    # Same _walls_in_level convention ui.py uses (children that are
    # Praxova-managed wall Empties). Inlined rather than imported from
    # ui.py to keep server/ free of UI-layer dependencies.
    walls = [
        c for c in level.children
        if getattr(c, 'praxova_wall', None) is not None
        and c.praxova_wall.is_wall
    ]
    if not walls:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f"Level {level_name!r} has no walls to frame",
        )

    # Same validator the Building tab's live indicator uses. Surfaces
    # "Joint N: ..." verbatim so an LLM and a human in Blender see
    # identical failure modes for the same input.
    #
    # v0.6.61: thread the Building's default_corner_style through so
    # validate_joints can resolve corner_style='AUTO' against it for
    # the LADDER_BLOCKING wall-height pre-flight. Same walk-up pattern
    # ops_frame.frame_building uses (ops_frame.py:~1630); falls back to
    # 'THREE_STUD' when the Level has no Building parent (top-level
    # Level — validate_joints' default kwarg matches).
    building_default = 'THREE_STUD'
    parent_bldg = level.parent
    if (parent_bldg is not None
            and getattr(parent_bldg, 'praxova_building', None) is not None
            and parent_bldg.praxova_building.is_building):
        building_default = parent_bldg.praxova_building.default_corner_style
    ok, msg = templates.validate_joints(
        list(level.praxova_level.joints), walls,
        building_default_corner_style=building_default,
    )
    if not ok:
        raise bridge.RPCError(bridge.INVALID_PARAMS, msg)

    # v0.6.41: per-wall splice pre-flight. Same single-source-of-
    # truth pattern as the joint validator above — _predict_wall_
    # splice_plans mirrors the per-wall splice planning the orches-
    # trator will do, catching SpliceError BEFORE any wall is touched
    # rather than discovering it mid-orchestration via a generic
    # CANCELLED. The plans are keyed by wall name so Phase 4's per-
    # wall response builder can format each into a splice_summary
    # without re-running the planner.
    splice_plans_by_wall: dict = {}
    for wall in walls:
        wp = wall.praxova_wall
        try:
            splice_plans_by_wall[wall.name] = _predict_wall_splice_plans(
                wall_target_obj=wall,
                length_in=float(wp.wall_length_in),
                height_in=float(wp.wall_height_in),
                nominal=wp.wall_nominal,
                spacing_oc_in=float(wp.wall_spacing_oc_in),
                top_plate_count=int(wp.wall_top_plate_count),
                bottom_plate_count=int(wp.wall_bottom_plate_count),
                target_openings=list(wp.wall_openings),
            )
        except templates.SpliceError as e:
            raise bridge.RPCError(
                bridge.INVALID_PARAMS, f"{wall.name}: {e}",
            )

    scene = bpy.context.scene
    sp = scene.praxova_framing
    sp.active_level = level

    result = bpy.ops.praxova.frame_building('EXEC_DEFAULT')
    _check_op_result(result, "praxova.frame_building")

    # Re-fetch walls post-op. v0.6 in-place re-frame preserves the
    # wall Empties themselves (children deleted + rebuilt), so this
    # list should match the pre-op walls — but re-fetching keeps the
    # summary honest if something changes the topology in the future.
    walls = [
        c for c in level.children
        if getattr(c, 'praxova_wall', None) is not None
        and c.praxova_wall.is_wall
    ]

    joints_list = list(level.praxova_level.joints)
    walls_framed: list[dict] = []
    for wall in walls:
        # v0.6.51: Object-name-based count of OC studs placed by the
        # operator (per the {wall_name}_Stud_NN naming convention),
        # matching the n_corner_fillers / n_backing_studs pattern
        # below. Replaces the v0.6.41 pre-flight derivation via
        # filter_studs_around_openings — that derivation didn't apply
        # the v0.6.50 backing-stud filter, so n_studs over-counted on
        # walls that are wall_a in T joints. Object-name counting
        # matches the actual scene state and auto-tracks any future
        # operator-side stud filter additions.
        n_studs = sum(
            1 for child in wall.children
            if child.name.startswith(f"{wall.name}_Stud_")
        )

        # Object-name-based count per v0.6.0's "Three-stud corner
        # naming and ownership" architecture note. Blender may suffix
        # .001 on collision but the prefix stays — startswith handles
        # both clean and suffixed names.
        n_corner_fillers = sum(
            1 for child in wall.children
            if child.name.startswith("CornerFiller_Joint")
        )
        # Object-name-based count per v0.6.50's T-joint backing-stud
        # naming (TBacker_Joint<NN>_L / _R, parented to the through
        # wall's Empty). Same .001-suffix tolerance as n_corner_fillers.
        n_backing_studs = sum(
            1 for child in wall.children
            if child.name.startswith("TBacker_Joint")
        )
        # Object-name-based count per v0.6.60's CALIFORNIA corner-style
        # naming (CornerBacker_Joint<NN>, parented to the MAIN wall's
        # Empty — one per joint end). Same .001-suffix tolerance.
        n_corner_backers = sum(
            1 for child in wall.children
            if child.name.startswith("CornerBacker_Joint")
        )
        # Object-name-based count per v0.6.60's LADDER_BLOCKING corner-
        # style naming (LadderBlock_Joint<NN>_<n>, n=1..3 bottom-up,
        # parented to the MAIN wall's Empty — three blocks per joint
        # end). Same .001-suffix tolerance.
        n_ladder_blocks = sum(
            1 for child in wall.children
            if child.name.startswith("LadderBlock_Joint")
        )

        # PointerProperty identity comparison, not name comparison —
        # survives a wall rename that happened between joint creation
        # and frame_building.
        joint_indices_touching = [
            i for i, j in enumerate(joints_list)
            if j.wall_a == wall or j.wall_b == wall
        ]

        walls_framed.append({
            "wall_name": wall.name,
            "n_studs": n_studs,
            "n_corner_fillers": n_corner_fillers,
            "n_backing_studs": n_backing_studs,
            "n_corner_backers": n_corner_backers,
            "n_ladder_blocks": n_ladder_blocks,
            "joint_indices_touching": joint_indices_touching,
            # v0.6.41: per-wall splice details from pre-flight. Same
            # shape as frame_wall's splice_summary field — see that
            # docstring for the field-by-field rundown.
            "splice_summary": _build_splice_summary(
                splice_plans_by_wall[wall.name],
                int(wp.wall_bottom_plate_count),
                int(wp.wall_top_plate_count),
            ),
        })

    return {
        "level_name": level.name,
        "n_walls_framed": len(walls),
        "n_joints_resolved": len(joints_list),
        "walls_framed": walls_framed,
    }


# ===========================================================================
# Roof framing (v0.7.1 bridge parity for v0.7.0 frame_roof)
# ===========================================================================
#
# One method — frame_roof — covering both CREATE (Level has no Roof yet)
# and REBUILD (Level already has a Roof; reconfigure-and-reframe with
# omit-preserves semantics). Mirrors frame_wall's single-method shape.
#
# Param-level validation runs BEFORE any scene mutation (so a bad pitch
# or non-wall bearing wall never reaches the operator). CREATE uses
# delete-on-failure to keep atomicity (no stranded Roof Empty when
# validate_roof rejects post-write); REBUILD snapshots + restores so a
# failed validation leaves the existing Roof unchanged.
#
# Helpers live with the handler rather than near _parse_joint to keep
# the v0.7.1 surface grouped in one place — matches how frame_wall
# bundles _predict_wall_splice_plans / _splice_xs_from_pieces /
# _build_splice_summary right next to itself.


def _roof_in_level(level: bpy.types.Object):
    """Return the single Roof Empty under `level`, or None.

    One Roof per Level (v0.7.0/.1). Mirrors the walk frame_roof /
    add_roof / the Roof Framing panel use (is_roof == True among the
    Level's children). Inlined here rather than imported from ui.py to
    keep server/ free of UI-layer dependencies (same rationale as
    frame_building's inlined walls-in-level walk).
    """
    return next(
        (c for c in level.children
         if getattr(c, 'praxova_roof', None) is not None
         and c.praxova_roof.is_roof),
        None,
    )


def _reject_bool_and_range(
    value, lo: float, hi: float, field: str,
) -> None:
    """Reject bool (an int subclass) and out-of-range numerics for a
    roof param. INVALID_PARAMS with the field name and the accepted
    range. Mirrors add_level's inline `isinstance(x, bool) or x <= 0`
    pattern, factored out because _parse_roof_config uses it three
    times (pitch_rise_in, eave_overhang_in, heel_height_in).
    """
    if isinstance(value, bool) or not (lo <= value <= hi):
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f'"{field}" must be a number in [{lo}, {hi}]',
        )


def _parse_roof_config(
    params: dict, level: bpy.types.Object,
) -> dict:
    """Validate + normalize the roof design params present in `params`.

    Returns a dict containing ONLY the keys explicitly supplied by the
    caller, each normalized to its PraxovaRoofProps storage form:
    pitch as the P_N_12 / CUSTOM enum key under 'pitch_key';
    bearing walls as resolved Object refs under 'wall_a' / 'wall_b'
    (alongside their names for the response echo). Omitted params are
    absent from the result — the handler writes only what's present,
    which yields CREATE-defaults on a fresh Roof and preserve-on-omit
    on REBUILD with no mode-specific branching here.

    Param-level errors (unknown pitch string, out-of-range number,
    non-wall or wrong-Level bearing wall, bad nominal / oc value) raise
    RPCError(INVALID_PARAMS, ...) with the same shapes the rest of the
    bridge uses, BEFORE the caller mutates any scene state.

    'present' is tested with `key in params` so that a legitimately-
    zero numeric (e.g. heel_height_in=0 = standard heel, eave_overhang
    _in=0 = Monopoly flush eave) is distinguished from an omitted
    field. Bool is rejected for numeric fields (Python bool is an int
    subclass — same guard add_level uses for level_height_in).
    """
    out: dict = {}

    if "truss_type" in params:
        out["truss_type"] = _require(
            params, "truss_type", str, choices=("FINK",),
        )

    if "bearing_wall_a_name" in params:
        a_name = _require(params, "bearing_wall_a_name", str)
        out["wall_a"] = _resolve_wall_in_level(
            a_name, level, "bearing_wall_a_name",
        )
        out["wall_a_name"] = a_name
    if "bearing_wall_b_name" in params:
        b_name = _require(params, "bearing_wall_b_name", str)
        out["wall_b"] = _resolve_wall_in_level(
            b_name, level, "bearing_wall_b_name",
        )
        out["wall_b_name"] = b_name

    if "pitch" in params:
        pitch_str = _require(
            params, "pitch", str, choices=_PITCH_WIRE_CHOICES,
        )
        out["pitch_key"] = _PITCH_STR_TO_KEY[pitch_str]

    if "pitch_rise_in" in params:
        v = _require(params, "pitch_rise_in", (int, float))
        _reject_bool_and_range(v, 1.0, 24.0, "pitch_rise_in")
        out["pitch_rise_in"] = float(v)

    if "eave_overhang_in" in params:
        v = _require(params, "eave_overhang_in", (int, float))
        _reject_bool_and_range(v, 0.0, 48.0, "eave_overhang_in")
        out["eave_overhang_in"] = float(v)

    if "heel_height_in" in params:
        v = _require(params, "heel_height_in", (int, float))
        _reject_bool_and_range(v, 0.0, 24.0, "heel_height_in")
        out["heel_height_in"] = float(v)

    for key in (
        "top_chord_nominal", "bottom_chord_nominal", "web_nominal",
    ):
        if key in params:
            out[key] = _require(
                params, key, str,
                choices=tuple(templates.LUMBER_TYPES),
            )

    if "oc_spacing_in" in params:
        out["oc_spacing_in"] = _require(
            params, "oc_spacing_in", str,
            choices=("12", "16", "19.2", "24"),
        )

    return out


def _write_roof_config(rp, parsed: dict) -> None:
    """Write each provided field of `parsed` onto the Roof's
    PraxovaRoofProps. Omit-preserves: any field not in `parsed` is
    left untouched, which yields CREATE-defaults on a fresh Roof and
    preserve-on-omit on REBUILD with no mode-specific branching.
    """
    if "truss_type" in parsed:
        rp.truss_type = parsed["truss_type"]
    if "wall_a" in parsed:
        rp.bearing_wall_a = parsed["wall_a"]
    if "wall_b" in parsed:
        rp.bearing_wall_b = parsed["wall_b"]
    if "pitch_key" in parsed:
        rp.pitch = parsed["pitch_key"]
    if "pitch_rise_in" in parsed:
        rp.pitch_rise_in = parsed["pitch_rise_in"]
    if "eave_overhang_in" in parsed:
        rp.eave_overhang_in = parsed["eave_overhang_in"]
    if "heel_height_in" in parsed:
        rp.heel_height_in = parsed["heel_height_in"]
    if "top_chord_nominal" in parsed:
        rp.top_chord_nominal = parsed["top_chord_nominal"]
    if "bottom_chord_nominal" in parsed:
        rp.bottom_chord_nominal = parsed["bottom_chord_nominal"]
    if "web_nominal" in parsed:
        rp.web_nominal = parsed["web_nominal"]
    if "oc_spacing_in" in parsed:
        rp.oc_spacing_in = parsed["oc_spacing_in"]


def _snapshot_roof_config(rp) -> dict:
    """Capture all 11 design fields for REBUILD rollback.

    PointerProperties are captured as direct Object refs (restorable
    via assignment in _restore_roof_config). The snapshot pair gives
    REBUILD its "validation failure leaves the Roof unchanged"
    guarantee — analogous to frame_wall's REBUILD attempt-then-roll-
    back pattern.
    """
    return {
        "truss_type":           rp.truss_type,
        "bearing_wall_a":       rp.bearing_wall_a,
        "bearing_wall_b":       rp.bearing_wall_b,
        "pitch":                rp.pitch,
        "pitch_rise_in":        rp.pitch_rise_in,
        "eave_overhang_in":     rp.eave_overhang_in,
        "heel_height_in":       rp.heel_height_in,
        "top_chord_nominal":    rp.top_chord_nominal,
        "bottom_chord_nominal": rp.bottom_chord_nominal,
        "web_nominal":          rp.web_nominal,
        "oc_spacing_in":        rp.oc_spacing_in,
    }


def _restore_roof_config(rp, snap: dict) -> None:
    """Reassign every field captured by _snapshot_roof_config."""
    rp.truss_type           = snap["truss_type"]
    rp.bearing_wall_a       = snap["bearing_wall_a"]
    rp.bearing_wall_b       = snap["bearing_wall_b"]
    rp.pitch                = snap["pitch"]
    rp.pitch_rise_in        = snap["pitch_rise_in"]
    rp.eave_overhang_in     = snap["eave_overhang_in"]
    rp.heel_height_in       = snap["heel_height_in"]
    rp.top_chord_nominal    = snap["top_chord_nominal"]
    rp.bottom_chord_nominal = snap["bottom_chord_nominal"]
    rp.web_nominal          = snap["web_nominal"]
    rp.oc_spacing_in        = snap["oc_spacing_in"]


def _roof_config_to_wire(rp) -> dict:
    """Read the effective Roof config back into the wire format for
    the response's `config` echo. Pitch enum key round-trips to its
    carpenter string via _PITCH_KEY_TO_STR; bearing-wall Object refs
    round-trip to names (or None when unset).
    """
    return {
        "truss_type": rp.truss_type,
        "bearing_wall_a_name": (
            rp.bearing_wall_a.name if rp.bearing_wall_a else None
        ),
        "bearing_wall_b_name": (
            rp.bearing_wall_b.name if rp.bearing_wall_b else None
        ),
        "pitch":                _PITCH_KEY_TO_STR[rp.pitch],
        "pitch_rise_in":        rp.pitch_rise_in,
        "eave_overhang_in":     rp.eave_overhang_in,
        "heel_height_in":       rp.heel_height_in,
        "top_chord_nominal":    rp.top_chord_nominal,
        "bottom_chord_nominal": rp.bottom_chord_nominal,
        "web_nominal":          rp.web_nominal,
        "oc_spacing_in":        rp.oc_spacing_in,
    }


def frame_roof(params: dict) -> dict:
    """Create-and-frame or reconfigure-and-reframe a Level's Roof.

    Bridge parity for v0.7.0's `praxova.frame_roof` operator, mirroring
    the single-method CREATE/REBUILD shape of `frame_wall`:

      - **CREATE** (the Level has no Roof yet): create a Roof Empty
        under the Level via the `add_roof` operator, write the design
        params from `params` (omitted fields take the PraxovaRoofProps
        defaults — 6/12 pitch, 12" eave, 0 heel, 2x6/2x6/2x4 nominals,
        24" OC, FINK), run `validate_roof`, then delete-and-regenerate
        trusses via the `frame_roof` operator. Returns `created: true`.

      - **REBUILD** (the Level already has a Roof): reconfigure that
        Roof in place with omit-preserves semantics — each provided
        param is written; each omitted param is preserved at its
        current value — then re-validate and re-frame. Returns
        `created: false`. The Roof Empty is preserved (so any external
        references to it stay intact); only its truss children are
        delete-and-regenerated.

    Mode is picked automatically by the presence of a Roof under the
    Level — v0.7.0 allows exactly one Roof per Level, so the decision
    is unambiguous. There is no `add_roof` / `remove_roof` /
    `configure_roof` RPC in v0.7.1; the `add_roof` operator is invoked
    internally as part of CREATE.

    Atomicity:
      - CREATE: if `validate_roof` rejects the freshly-written config
        (e.g. bearing walls not parallel), the just-created Roof Empty
        is removed before the error surfaces — no stranded Roof on
        the Level. The Empty has no children yet (frame_roof hasn't
        run), so a plain delete suffices.
      - REBUILD: a snapshot is taken before writing, and on validation
        failure the Roof's config is restored from the snapshot — a
        failed REBUILD leaves the existing Roof entirely unchanged
        (config and any prior truss children).

    Param-level validation (unknown pitch string, out-of-range number,
    non-wall bearing wall, bearing wall in a different Level, bad
    nominal / oc value) runs in `_parse_roof_config` BEFORE any scene
    mutation, so those errors never produce a partially-applied state.

    Args (params):
        level_name (str, REQUIRED) — Praxova Level Empty hosting the
            Roof.
        name (str, OPTIONAL — CREATE only) — override the auto Roof_NN
            name. Name-collision rejected. Ignored in REBUILD.
        bearing_wall_a_name, bearing_wall_b_name (str, OPTIONAL) —
            Object names of the two parallel bearing walls, each
            resolved against `level_name`. CREATE typically supplies
            both (validate_roof rejects unset). REBUILD omit =
            preserve current.
        truss_type (str, OPTIONAL) — "FINK" only in v0.7.0/.1.
            CREATE default "FINK".
        pitch (str, OPTIONAL) — carpenter string: "3/12", "4/12",
            "5/12", "6/12", "7/12", "8/12", "9/12", "10/12", "12/12",
            or "CUSTOM" (use pitch_rise_in for the rise). CREATE
            default "6/12".
        pitch_rise_in (number, OPTIONAL) — rise per 12" run. Used only
            when the effective pitch is "CUSTOM". Range 1.0-24.0.
            CREATE default 6.0.
        eave_overhang_in (number, OPTIONAL) — top-chord projection
            past the bearing wall exterior face; 0 = Monopoly flush
            eave. Range 0.0-48.0. CREATE default 12.0.
        heel_height_in (number, OPTIONAL) — heel block height; 0 =
            standard heel, >0 = energy heel. Range 0.0-24.0. CREATE
            default 0.0.
        top_chord_nominal, bottom_chord_nominal, web_nominal (str,
            OPTIONAL) — dimensional lumber nominals (same set
            add_lumber accepts). CREATE defaults 2x6 / 2x6 / 2x4.
        oc_spacing_in (str, OPTIONAL) — truss OC spacing as an
            EnumProperty key: one of "12", "16", "19.2", "24" (the
            stored string form, not a number). CREATE default "24".

    Returns:
        {
          "roof_name":           str   — Object name of the Roof
                                         Empty (new or existing).
          "level_name":          str   — echo of `level_name`.
          "created":             bool  — True for CREATE, False for
                                         REBUILD.
          "truss_count":         int   — number of Truss Empties under
                                         the Roof after frame.
          "span_in":             float — computed exterior-face-to-
                                         exterior-face span from
                                         compute_truss_layout.
          "pitch":               str   — effective carpenter string
                                         after the write.
          "peak_height_in":      float — peak above cap plate
                                         (includes heel).
          "bearing_wall_a_name": str   — effective name, or null.
          "bearing_wall_b_name": str   — effective name, or null.
          "config":              dict  — full effective config echo
                                         (every design field made
                                         explicit, so the LLM sees
                                         exactly what the Roof now
                                         is).
          "trusses_framed":      list  — parallel to frame_building's
                                         walls_framed; per Truss entry:
            {
              "truss_name":      str   — e.g. "Truss_03".
              "n_top_chords":    int   — 2 for Fink.
              "n_bottom_chords": int   — 1.
              "n_webs":          int   — 4 for Fink.
              "n_heel_blocks":   int   — 0 (standard) or 2 (energy).
              "n_members":       int   — sum of the four.
            }
        }

    Errors:
        APP_OBJECT_NOT_FOUND — `level_name` doesn't resolve to a
            Praxova Level Empty.
        INVALID_PARAMS       — any param-level rejection from
            _parse_roof_config (bad pitch / numeric / nominal / oc
            value, bearing wall not in this Level, bearing wall isn't
            a Praxova wall), name collision on CREATE, or any
            validate_roof failure (verbatim "Roof: ..." message,
            matching what the Roof Framing panel's live indicator
            shows).
        APP_OPERATOR_FAILED  — `add_roof` (CREATE) or `frame_roof`
            operator returned a non-FINISHED result.
        INTERNAL_ERROR       — `add_roof` reported FINISHED but no
            Roof was found under the Level afterwards (should never
            happen; surfaces a Blender-side anomaly for debugging).

    Known footgun:
        bearing_wall_a_name / bearing_wall_b_name are Object-name
        strings, not handles. Renaming a wall in Blender (or via
        another bridge call) invalidates any cached bearing-wall name
        from a prior `frame_roof` response — re-resolve before a
        subsequent REBUILD. Same shape as add_joint's wall_a_name /
        wall_b_name footgun.
    """
    level_name = _require(params, "level_name", str)
    level = _resolve_level(level_name)

    existing = _roof_in_level(level)
    created = existing is None

    # Param-level validation + normalization BEFORE any scene mutation.
    # A bad pitch, out-of-range number, non-wall bearing wall, or
    # wrong-Level bearing wall raises INVALID_PARAMS here — the Roof
    # Empty is never created and existing-Roof config is never touched.
    parsed = _parse_roof_config(params, level)

    scene = bpy.context.scene
    sp = scene.praxova_framing

    if created:
        # CREATE: name-collision guard, create the Empty via the
        # operator, write the parsed config, validate; on validation
        # failure delete the just-created Empty so no stranded Roof
        # remains under the Level (atomicity).
        if "name" in params and params["name"] in bpy.data.objects:
            raise bridge.RPCError(
                bridge.INVALID_PARAMS,
                f'name {params["name"]!r} already exists in the scene',
            )
        sp.active_level = level
        result = bpy.ops.praxova.add_roof('EXEC_DEFAULT')
        _check_op_result(result, "praxova.add_roof")

        roof = _roof_in_level(level)
        if roof is None:
            raise bridge.RPCError(
                bridge.INTERNAL_ERROR,
                "add_roof finished but produced no Roof under the Level",
            )
        if "name" in params:
            roof.name = params["name"]

        _write_roof_config(roof.praxova_roof, parsed)
        ok, msg = templates.validate_roof(roof.praxova_roof, level)
        if not ok:
            # CREATE atomicity: the Empty has no children yet
            # (frame_roof hasn't run), so a plain remove suffices —
            # no recursive descendant cleanup needed.
            bpy.data.objects.remove(roof, do_unlink=True)
            raise bridge.RPCError(bridge.INVALID_PARAMS, msg)
    else:
        # REBUILD: snapshot the existing config, write the provided
        # fields, validate; on failure restore from the snapshot so
        # the Roof is byte-for-byte unchanged. Any prior truss
        # children are preserved on failure (frame_roof hasn't run
        # yet at the point validation fails).
        roof = existing
        snapshot = _snapshot_roof_config(roof.praxova_roof)
        _write_roof_config(roof.praxova_roof, parsed)
        ok, msg = templates.validate_roof(roof.praxova_roof, level)
        if not ok:
            _restore_roof_config(roof.praxova_roof, snapshot)
            raise bridge.RPCError(bridge.INVALID_PARAMS, msg)

    # Generate trusses (delete-and-regenerate). active_level set so
    # the operator's poll passes whether or not a CREATE just ran.
    sp.active_level = level
    result = bpy.ops.praxova.frame_roof('EXEC_DEFAULT')
    _check_op_result(result, "praxova.frame_roof")

    # Post-op: refetch trusses + read the canonical layout once for
    # the response numerics.
    rp = roof.praxova_roof
    trusses = sorted(
        (c for c in roof.children
         if getattr(c, 'praxova_truss', None) is not None
         and c.praxova_truss.is_truss),
        key=lambda t: t.name,
    )
    layout = templates.compute_truss_layout(rp)

    trusses_framed = []
    for truss in trusses:
        n_top = sum(
            1 for c in truss.children
            if c.name.startswith(f"{truss.name}_TopChord_")
        )
        n_bot = sum(
            1 for c in truss.children
            if c.name.startswith(f"{truss.name}_BottomChord")
        )
        n_web = sum(
            1 for c in truss.children
            if c.name.startswith(f"{truss.name}_Web_")
        )
        n_heel = sum(
            1 for c in truss.children
            if c.name.startswith(f"{truss.name}_HeelBlock_")
        )
        trusses_framed.append({
            "truss_name":      truss.name,
            "n_top_chords":    n_top,
            "n_bottom_chords": n_bot,
            "n_webs":          n_web,
            "n_heel_blocks":   n_heel,
            "n_members":       n_top + n_bot + n_web + n_heel,
        })

    config = _roof_config_to_wire(rp)
    return {
        "roof_name":           roof.name,
        "level_name":          level.name,
        "created":             created,
        "truss_count":         len(trusses),
        "span_in":             layout["span_in"],
        "pitch":               config["pitch"],
        "peak_height_in":      layout["peak_height_in"],
        "bearing_wall_a_name": config["bearing_wall_a_name"],
        "bearing_wall_b_name": config["bearing_wall_b_name"],
        "config":              config,
        "trusses_framed":      trusses_framed,
    }


# ===========================================================================
# Mono-slope post-frame building
# ===========================================================================

_POST_FRAME_META = ("name", "target", "location_m", "rotation_deg_z")


def frame_post_building(params: dict) -> dict:
    """Create a mono-slope post-frame building, or rebuild one in place.

    CREATE when `target` is omitted: settings not supplied take the
    post_frame.FIELDS defaults. REBUILD when `target` names an existing
    post-frame container: settings not supplied keep their current values.

    The whole layout is computed before the scene is touched, so a rejected
    configuration creates nothing and leaves an existing building unchanged.

    Errors: APP_OBJECT_NOT_FOUND (target missing); INVALID_PARAMS (target
    isn't a post frame, name collision, bad setting, or a configuration that
    can't be laid out - message starts "Post frame:").
    """
    name = _optional(params, "name", str)
    target_name = _optional(params, "target", str)
    location = _location_param(params)
    rotation = _optional(params, "rotation_deg_z", (int, float))
    if isinstance(rotation, bool):
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            'Parameter "rotation_deg_z" must be a number, got bool')

    target = None
    if target_name is not None:
        target = bpy.context.scene.objects.get(target_name)
        if target is None:
            raise bridge.RPCError(
                APP_OBJECT_NOT_FOUND,
                f"No object named {target_name!r} in scene")
        if not target.praxova_post_frame.is_post_frame:
            raise bridge.RPCError(
                bridge.INVALID_PARAMS,
                f"Object {target_name!r} is not a Praxova post-frame building")
    elif name is not None and name in bpy.data.objects:
        raise bridge.RPCError(
            bridge.INVALID_PARAMS,
            f'name {name!r} already exists in the scene')

    raw = {k: v for k, v in params.items()
           if k not in _POST_FRAME_META and v is not None}
    try:
        base = ops_post_frame.read_config(target) if target else None
        cfg = post_frame.normalize_config(raw, base)
        empty, summary = ops_post_frame.build(
            bpy.context, cfg, target=target, name=name)
    except post_frame.PostFrameError as e:
        raise bridge.RPCError(bridge.INVALID_PARAMS, str(e)) from e

    if location is not None:
        empty.location = location
    if rotation is not None:
        empty.rotation_euler[2] = math.radians(rotation)
    return {
        "name": empty.name,
        "created": target is None,
        "summary": summary,
        "config": ops_post_frame.read_config(empty),
    }


# ===========================================================================
# Cut list
# ===========================================================================

def generate_cutlist(params: dict) -> dict:
    """Walk the scene, write the cut-list Text datablock + .txt sidecar."""
    result = bpy.ops.praxova.generate_cutlist('EXEC_DEFAULT')
    if 'CANCELLED' in result:
        # The operator cancels specifically when there's nothing tagged.
        raise bridge.RPCError(
            APP_EMPTY_CUTLIST,
            "No tagged Praxova material found in scene",
        )
    _check_op_result(result, "praxova.generate_cutlist")

    text_db = bpy.data.texts.get(TEXT_DATABLOCK_NAME)
    body = text_db.as_string() if text_db else ""
    return {
        "text": body,
        "text_datablock": TEXT_DATABLOCK_NAME,
        "disk_path": _disk_path_for_current_blend(),
    }


# ===========================================================================
# Units
# ===========================================================================

def set_imperial_units(params: dict) -> dict:
    """Switch the scene to imperial units."""
    result = bpy.ops.praxova.set_imperial_units('EXEC_DEFAULT')
    _check_op_result(result, "praxova.set_imperial_units")
    scene = bpy.context.scene
    return {
        "unit_system": scene.unit_settings.system,
        "length_unit": scene.unit_settings.length_unit,
    }


# ===========================================================================
# Bridge meta
# ===========================================================================

def ping(params: dict) -> dict:
    """Liveness probe. Useful for the MCP server to verify connectivity.

    The reported addon_version is imported from the package's __version__
    constant in __init__.py, bumped on every release including UI-only
    cycles. blender_manifest.toml is the canonical version for Blender's
    extension loader (read at install time, not by Python); __version__
    in __init__.py is the canonical version for Python code. The two must
    be bumped together each release but Python callers have a single
    source of truth - the late-cycle bug from v0.4.0 (bridge hardcoded
    its own "0.3.4" while the manifest moved to "0.4.0") can't recur.
    """
    return {
        "ok": True,
        "addon_version": __version__,
        "method_count": len(METHODS),
    }


# ===========================================================================
# Method registry — canonical RPC surface
# ===========================================================================

METHODS = {
    "ping": ping,
    "list_materials": list_materials,
    "list_objects": list_objects,
    "get_scene_info": get_scene_info,
    # v0.6.2: per-Level joint discovery — fills the joint detail gap
    # v0.6.1's list_objects deliberately left.
    "list_joints_in_level": list_joints_in_level,
    "add_lumber": add_lumber,
    "add_sheet": add_sheet,
    "add_panel": add_panel,
    "duplicate_oc": duplicate_oc,
    "duplicate_e2e": duplicate_e2e,
    # v0.6.1: containers for the multi-wall hierarchy.
    "add_building": add_building,
    "add_level": add_level,
    # v0.6.2: joint lifecycle + multi-wall orchestrator.
    # list_joints_in_level lands in this same cycle.
    "add_joint": add_joint,
    "remove_joint": remove_joint,
    "frame_wall": frame_wall,
    "frame_building": frame_building,
    # v0.7.1: roof / truss bridge parity. One method covering both
    # CREATE (Level has no Roof yet) and REBUILD (omit-preserves
    # reconfigure-and-reframe) — mirrors frame_wall's single-method
    # shape. method_count 18 -> 19.
    "frame_roof": frame_roof,
    "frame_post_building": frame_post_building,
    "generate_cutlist": generate_cutlist,
    "set_imperial_units": set_imperial_units,
}
