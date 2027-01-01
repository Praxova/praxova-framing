"""Praxova Framing MCP server.

Exposes the in-Blender bridge as a set of MCP tools so an LLM client (Claude
Desktop, etc.) can place lumber, place sheets, place metal panels, duplicate
on-center, fill edge-to-edge, frame a wall with optional door and window
openings, organize walls into Buildings and Levels with multi-wall re-framing
in place, manage L-corner joints in three styles (three-stud, California, or
ladder-blocking) and T joints between walls (v0.6 / v0.6.51 / v0.6.61),
frame site-built Fink roof trusses on a Level's bearing-wall pair (v0.7.1),
and generate cut lists in a live Blender session.

Configuration (env vars, read at startup):
    PRAXOVA_BRIDGE_HOST     default: 127.0.0.1
    PRAXOVA_BRIDGE_PORT     default: 9876

Each tool opens a fresh TCP connection to the bridge - stateless, robust to
bridge restarts. Latency over loopback is sub-millisecond, so the per-call
connection cost is irrelevant.
"""

from __future__ import annotations

import os
from typing import Literal

from importlib.metadata import PackageNotFoundError, version as _pkg_version

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

try:
    __version__ = _pkg_version("praxova-framing-mcp")
except PackageNotFoundError:  # running from a bare checkout
    __version__ = "0.0.0+local"

from .client import BridgeClient, BridgeRPCError, BridgeUnavailableError


mcp = MCPServer("praxova-framing", version=__version__)


# ---------------------------------------------------------------------------
# Bridge plumbing
# ---------------------------------------------------------------------------

def _bridge_endpoint() -> tuple[str, int]:
    host = os.environ.get("PRAXOVA_BRIDGE_HOST", "127.0.0.1")
    try:
        port = int(os.environ.get("PRAXOVA_BRIDGE_PORT", "9876"))
    except ValueError as e:
        raise ToolError(
            f"PRAXOVA_BRIDGE_PORT is not a valid integer: "
            f"{os.environ.get('PRAXOVA_BRIDGE_PORT')!r}"
        ) from e
    return host, port


def _call(method: str, params: dict | None = None):
    """Send one JSON-RPC request, surface failures as informative errors.

    BridgeUnavailableError -> a clear "start the bridge" message, since
    that's the most common cause of trouble during real use.

    BridgeRPCError -> re-raised as ToolError carrying its str(), which
    already contains the bridge-side error message and any data payload
    (e.g. valid_lengths_ft) so the LLM agent has enough to self-correct.

    mcp 2.x masks any exception that isn't ToolError as a generic
    "Error executing tool X", so every failure path must raise ToolError.
    """
    host, port = _bridge_endpoint()
    try:
        with BridgeClient(host, port) as cli:
            return cli.call(method, params)
    except BridgeUnavailableError as e:
        raise ToolError(
            f"Praxova Framing MCP bridge unavailable at {host}:{port}. "
            f"In Blender, click 'Start MCP Bridge' in the Praxova N-panel "
            f"(or run bpy.ops.praxova.start_bridge() in the Python console). "
            f"Underlying error: {e}"
        ) from e
    except BridgeRPCError as e:
        raise ToolError(str(e)) from e


# ===========================================================================
# Read-only context tools
# ===========================================================================

@mcp.tool()
def list_materials() -> dict:
    """List every material the add-on can place.

    Call this BEFORE add_lumber, add_sheet, or add_panel to discover valid
    options. Returns lumber types with their actual cross-sections and
    standard stock lengths, sheet sizes and (material, thickness)
    combinations with their actual thicknesses (these differ from the
    call-out per APA Performance Category standards), and metal panel
    sizes plus per-material profile height placeholders.

    Returns:
        lumber_types: dict mapping nominal (e.g. "2x4") to
            {actual_thickness_in, actual_width_in, lengths_ft}
        sheet_sizes: dict mapping size key (e.g. "4x8") to
            {width_in, length_in}
        sheet_thicknesses: list of {material, thickness_callout, actual_in}
        panel_sizes: dict mapping size key (e.g. "36x8") to
            {coverage_width_in, length_in}
        panel_materials: list of {material, label, profile_height_in}.
            profile_height_in is a generic placeholder (rib geometry
            varies widely by manufacturer); see README "Metal panels"
            section.
        orientations: list of valid orientation strings
    """
    return _call("list_materials")


@mcp.tool()
def list_objects(praxova_only: bool = True) -> dict:
    """List objects in the current Blender scene.

    Defaults to Praxova-managed pieces (v0.4 lumber/sheets/panels plus
    v0.6 Building/Level/Wall hierarchy Empties). Pass
    praxova_only=False to include every Object in the scene.

    Each entry's shape depends on its `category`:

      LUMBER, SHEET, PANEL (v0.4): name, category, label, orientation,
        location_m, dimensions_m, plus category-specific fields —
        nominal_size + length_in for LUMBER; sheet_material +
        sheet_thickness_callout + sheet_size_key for SHEET;
        panel_material + panel_size_key for PANEL.

      BUILDING (v0.6.1): name, category, location_m,
        default_corner_style, contained_level_names (sorted by
        level_index), level_count.

      LEVEL (v0.6.1): name, category, level_index, level_height_in,
        parent_building (name or None), contained_wall_names (sorted),
        wall_count, joints_count (full joint serialization is v0.6.2).

      WALL (v0.6.1): name, category, location_m, rotation_deg_z,
        parent_level (name or None), length_in, height_in, nominal,
        spacing_oc_in, top_plate_count, bottom_plate_count, openings
        (list of opening dicts in v0.5.1 wire format — so a wall
        returned here can be round-tripped back into frame_wall via
        wall_target= + openings=).

    Returns:
        count: number of objects in the result
        objects: list of object descriptions
    """
    return _call("list_objects", {"praxova_only": praxova_only})


@mcp.tool()
def get_scene_info() -> dict:
    """Get current Blender scene state.

    Returns the .blend file path (None if unsaved), the active unit
    system, the 3D cursor location, the active object name, and total
    object count. Useful for deciding whether to set imperial units, or
    to check where new pieces will be placed when location_m is omitted.

    Returns:
        blend_filepath: str or None
        scene_name: str
        unit_system: str (typically "IMPERIAL" or "METRIC")
        length_unit: str (e.g. "INCHES", "FEET", "METERS")
        cursor_location_m: [x, y, z] in meters (world space)
        active_object_name: str or None
        object_count: int
    """
    return _call("get_scene_info")


@mcp.tool()
def list_joints_in_level(level_name: str) -> dict:
    """Enumerate the joints in a Praxova Level with full per-joint detail.

    Fills the gap v0.6.1's list_objects extension deliberately left —
    the LEVEL category there reported only a joint count. Now that
    v0.6.2 standardized the joint wire format (add_joint /
    remove_joint), this method returns full per-joint detail in the
    same shape, so a list -> mutate -> add_joint round-trip works
    without translation.

    Args:
        level_name: Name of the Praxova Level Empty (created via
            add_building or add_level). Same resolution rules as
            add_joint / remove_joint / frame_building:
            APP_OBJECT_NOT_FOUND (-32004) if missing,
            INVALID_PARAMS (-32602) if the named object isn't a
            Praxova Level.

    Returns:
        level_name: echo
        n_joints: number of joints in the Level (matches the
            joints_count field of list_objects' LEVEL entries).
        joints: list of per-joint dicts, one per joint (sorted by
            joint_index, which matches insertion order). Each entry
            shares its shape with add_joint's returned `joint`:

              {
                "joint_index":        int,                 # 0-based
                "joint_type":         "L_CORNER" | "T_JOINT",
                "wall_a_name":        str | None,          # None when a UI-
                                                           #   added joint hasn't
                                                           #   had walls picked
                                                           #   yet
                "wall_b_name":        str | None,          # same
                "wall_a_end":         "START" | "END",
                "wall_b_end":         "START" | "END",
                "wall_a_position_in": float,               # always present; 0.0
                                                           #   for L_CORNER
                                                           #   (ignored), real
                                                           #   position for T_JOINT
                "corner_style":       "AUTO"
                                    | "THREE_STUD"
                                    | "T_BACKING_STUDS"
                                    | "CALIFORNIA"
                                    | "LADDER_BLOCKING",
                "extending_wall":     "AUTO" | "A" | "B",  # ignored for T_JOINT
              }

    Scope is per-Level — v0.6 joints live on the Level (they
    coordinate two walls in the same Level). A multi-Level
    aggregator (list_joints_in_building) would just be sugar over
    N calls to this one and is deferred to v0.7+.
    """
    return _call("list_joints_in_level", {"level_name": level_name})


# ===========================================================================
# Material placement
# ===========================================================================

@mcp.tool()
def add_lumber(
    nominal: Literal[
        "1x2", "2x3", "2x4", "2x6", "2x8", "2x10", "2x12",
        "4x4", "4x6", "6x6",
    ],
    length_ft: int,
    orientation: Literal["VERTICAL", "HORIZONTAL"] = "VERTICAL",
    location_m: list[float] | None = None,
) -> dict:
    """Place one tagged dimensional lumber piece in the scene.

    Args:
        nominal: Nominal cross-section call-out. Geometry uses the
            actual planed dimensions (e.g. a "2x4" is actually 1.5"x3.5"),
            but the cut-list label uses the call-out so material orders
            match. See list_materials for available types and stock
            lengths. v0.3.1 added 1x2 (furring), 2x3 (interior partition),
            4x4 (post), and 4x6 (mid-weight beam) to the original
            2x4..2x12 + 6x6 set.
        length_ft: Length in feet. Must be a standard stock length for
            the chosen nominal - call list_materials first if uncertain.
            Common: 8, 10, 12, 14, 16. 4x6 and 6x6 also stock 20.
            1x2 is 8' only.
        orientation: VERTICAL = long axis along +Z (a stud);
            HORIZONTAL = long axis along +X (a plate, joist, header).
        location_m: Optional [x, y, z] in meters, world-space, of the
            min-corner origin. If omitted, the piece is placed at
            Blender's 3D cursor (preserves the human-driven workflow).

    Returns the placed object's metadata. The 'name' field is what to
    pass to duplicate_oc as target_name to spread an array of pieces.
    """
    params: dict = {
        "nominal": nominal,
        "length_ft": length_ft,
        "orientation": orientation,
    }
    if location_m is not None:
        params["location_m"] = location_m
    return _call("add_lumber", params)


@mcp.tool()
def add_sheet(
    material: Literal["PLYWOOD", "OSB"],
    thickness: Literal["1/2", "3/4"],
    size: Literal["4x8"] = "4x8",
    orientation: Literal["VERTICAL", "HORIZONTAL"] = "VERTICAL",
    location_m: list[float] | None = None,
) -> dict:
    """Place one tagged sheet good (plywood or OSB) in the scene.

    Args:
        material: PLYWOOD or OSB. Both come at 1/2" and 3/4" call-outs.
        thickness: APA Performance Category call-out, NOT actual thickness.
            1/2" plywood is 15/32" actual; 1/2" OSB is 7/16" actual;
            3/4" both are 23/32" actual. The cut-list label uses the
            call-out (matches material orders); geometry uses the actual.
        size: Sheet dimensions. Currently only 4x8 is supported.
        orientation: VERTICAL = standing up (long axis +Z, e.g. wall
            sheathing); HORIZONTAL = lying flat (long axis +X, e.g.
            subfloor or roof decking).
        location_m: Optional [x, y, z] world-space meters. If omitted,
            uses Blender's 3D cursor.

    Returns the placed object's metadata.
    """
    params: dict = {
        "material": material,
        "thickness": thickness,
        "size": size,
        "orientation": orientation,
    }
    if location_m is not None:
        params["location_m"] = location_m
    return _call("add_sheet", params)


@mcp.tool()
def add_panel(
    material: Literal["METAL"] = "METAL",
    size: Literal["36x8", "36x12", "36x16"] = "36x8",
    orientation: Literal["VERTICAL", "HORIZONTAL"] = "VERTICAL",
    location_m: list[float] | None = None,
) -> dict:
    """Place one tagged metal roofing or siding panel in the scene.

    Args:
        material: Currently only METAL. Real metal-panel rib geometry
            varies widely by manufacturer and profile (5V crimp ~0.5",
            AG/corrugated ~0.75", R-panel ~1.25", standing seam 1.5-3");
            v0.3 models all panels as flat slabs with a 0.75" generic
            profile placeholder. Layout (coverage width, length, count)
            is what matters for ordering and on-roof placement; rib
            geometry is cosmetic and will get its own generator later.
        size: Panel size as 'WIDTH_in x LENGTH_ft'. "36x8" = 36" wide
            (on-roof coverage width after side-seam overlap) by 8 feet
            long. Available: 36x8, 36x12, 36x16. Default 36x8.
        orientation: VERTICAL = standing tall (long axis +Z, e.g. wall
            siding panel); HORIZONTAL = lying flat (long axis +X). Most
            roof and wall installs are VERTICAL. Default VERTICAL.
        location_m: Optional [x, y, z] world-space meters at the
            min-corner origin. If omitted, uses Blender's 3D cursor.

    Returns the placed object's metadata.
    """
    params: dict = {
        "material": material,
        "size": size,
        "orientation": orientation,
    }
    if location_m is not None:
        params["location_m"] = location_m
    return _call("add_panel", params)


# ===========================================================================
# Duplication
# ===========================================================================

@mcp.tool()
def duplicate_oc(
    spacing_in: float,
    count: int,
    direction: Literal["LEFT", "RIGHT"] = "RIGHT",
    target_name: str | None = None,
) -> dict:
    """Duplicate an object on-center along its local X axis.

    For a vertical stud in default orientation, local X is the 1.5"
    thin axis - so this is the standard wall-spacing motion (16" OC,
    24" OC, etc). Each duplicate is its own Object (so the cut list
    is correct) but shares mesh data with the source for memory
    efficiency. Object-level tags are copied automatically.

    Args:
        spacing_in: On-center spacing in inches (e.g. 12.0, 16.0, 19.2,
            24.0). Common values: 12 (close stud), 16 (standard wall),
            19.2 (engineered floor truss), 24 (advanced framing). For
            timber/post framing pass the foot-equivalent in inches:
            96 = 8', 120 = 10'.
        count: Number of new pieces to create (1-500).
        direction: RIGHT = +local X; LEFT = -local X. Default RIGHT.
        target_name: Object to duplicate. Pass the 'name' returned by
            add_lumber/add_sheet/add_panel for deterministic chains.
            If omitted, uses Blender's currently active object.

    Returns a description of the duplication including the names of
    each new object.
    """
    params: dict = {
        "spacing_in": spacing_in,
        "count": count,
        "direction": direction,
    }
    if target_name is not None:
        params["target_name"] = target_name
    return _call("duplicate_oc", params)


@mcp.tool()
def duplicate_e2e(
    count: int,
    direction: Literal["FORWARD", "BACK"] = "FORWARD",
    target_name: str | None = None,
) -> dict:
    """Duplicate a sheet or panel edge-to-edge along its local Y axis.

    The Fill operator. Pick a source sheet or panel, get N copies marching
    along its local +Y (Forward) or -Y (Back) at edge-to-edge spacing.
    Use to sheathe a wall or cover a roof in one call.

    Spacing is automatic - it's the source's own width, retrieved from
    the tag (48" for a 4x8 sheet, 36" for a metal panel). If you need a
    specific span instead of a count, do `count = ceil(span_in / width)`
    where width comes from list_materials (sheet_sizes.width_in or
    panel_sizes.coverage_width_in). For custom-spaced arrays where the
    step isn't the source's own width (e.g. studs at 16" OC), use
    duplicate_oc with explicit spacing instead.

    Lumber is refused with INVALID_PARAMS: a 2x4's local-Y is 3.5" (its
    cross-section width), which isn't a meaningful fill spacing. The
    error message redirects to duplicate_oc.

    Args:
        count: Number of new pieces to create (1-500).
        direction: FORWARD = +local Y; BACK = -local Y. Default FORWARD.
        target_name: Source to duplicate. Pass the 'name' returned by
            add_sheet or add_panel. If omitted, uses Blender's currently
            active object - which must still be a sheet or panel.

    Returns:
        source: name of the source object
        width_in: the spacing that was actually used (so you can verify)
        count: matches input
        direction: matches input
        new_objects: sorted list of new object names
    """
    params: dict = {
        "count": count,
        "direction": direction,
    }
    if target_name is not None:
        params["target_name"] = target_name
    return _call("duplicate_e2e", params)


# ===========================================================================
# Building / Level containers (v0.6.1)
# ===========================================================================

@mcp.tool()
def add_building(
    name: str | None = None,
    location_m: list[float] | None = None,
    default_corner_style: Literal["THREE_STUD"] = "THREE_STUD",
) -> dict:
    """Create a Building Empty with a default Level child under it.

    The Building Empty is a grouping container with no geometry of its
    own. Walls land under a Level Empty (one is auto-created on the
    first add_building call; add more with add_level), so the typical
    flow is:

        add_building() -> {"building_name": "Building_01",
                           "level_name": "Level_01", ...}
        frame_wall(level="Level_01", length_in=120, height_in=96, ...)

    Args:
        name: Override the auto-generated Building_NN name. Must not
            collide with any existing scene object. Defaults to
            auto-numbered (Building_01, Building_02, ...).
        location_m: Optional [x, y, z] world-space meters for the
            Building Empty. The default Level + future child walls
            inherit this transform.
        default_corner_style: Default corner style used at L joints in
            this Building when the joint's own corner_style is AUTO.
            One of "THREE_STUD" (the v0.6.0 default — three vertical
            studs forming a corner-post bundle), "CALIFORNIA" (an end
            stud plus one drywall backer rotated 90° flat, leaving a
            partial insulation cavity), or "LADDER_BLOCKING" (an end
            stud plus three horizontal blocks at staggered heights,
            maximum insulation cavity). Switching defaults after walls
            are framed has no geometric effect until frame_building
            runs again.

    Returns:
        building_name: name of the new Building Empty
        level_name: name of the auto-created default Level child
        level_index: always 0 for the default Level
        location_m: echo of the Building's world location
        default_corner_style: echo of the resolved style
    """
    params: dict = {
        "default_corner_style": default_corner_style,
    }
    if name is not None:
        params["name"] = name
    if location_m is not None:
        params["location_m"] = location_m
    return _call("add_building", params)


@mcp.tool()
def add_level(
    building: str,
    name: str | None = None,
    level_height_in: float | None = None,
) -> dict:
    """Add a new Level under an existing Building.

    Levels are children of a Building; walls created via
    frame_wall(level=<this Level's name>, ...) land as children of the
    Level so they share the Building's transform and can be joined at
    corners. v0.6 only frames one Level at a time; multi-story support
    (multiple Levels actively framed in one orchestrator call) is
    v0.8+.

    Args:
        building: Name of the Building Empty to add the Level under.
            Must already exist and be a Praxova-managed Building
            (is_building=True). Create one via add_building first.
        name: Override the auto-generated Level_NN name. Must not
            collide with any existing scene object. Defaults to
            auto-numbered within this Building's children.
        level_height_in: Floor-to-floor reference height in inches.
            Defaults to the standard residential 8' (96"). Affects no
            geometry directly in v0.6 — it's metadata the framing
            heuristics in later cycles will use.

    Returns:
        level_name: name of the new Level Empty
        level_index: auto-assigned (one higher than the highest
            existing Level under this Building, starting at 0)
        building: echo of the input
        level_height_in: echo of the resolved value (defaults from
            the PraxovaLevelProps default when omitted)

    Raises APP_OBJECT_NOT_FOUND (-32004) when `building` doesn't
    resolve to a Praxova Building Empty in the scene. Raises
    INVALID_PARAMS (-32602) when `name` collides with an existing
    object or when `level_height_in` is non-positive.
    """
    params: dict = {"building": building}
    if name is not None:
        params["name"] = name
    if level_height_in is not None:
        params["level_height_in"] = level_height_in
    return _call("add_level", params)


# ===========================================================================
# Joint lifecycle (v0.6.2)
# ===========================================================================

@mcp.tool()
def add_joint(level_name: str, joint: dict) -> dict:
    """Append a new joint to a Praxova Level's joints collection.

    Two joint types ship in v0.6.51. L_CORNER (the historical default):
    two walls meet at 90° at their ends; the MAIN wall keeps plate
    continuity through the corner while the ABUTTING wall's plates are
    shortened by the main wall's wall thickness. T_JOINT (v0.6.51):
    one wall (the THROUGH wall, wall_a) continues past the joint while
    the other (the ABUTTING wall, wall_b) butts into wall_a's side at
    a position along wall_a's length. frame_building reads these joints
    and re-frames every wall in the Level with the corner geometry
    applied.

    Args:
        level_name: Name of the Praxova Level Empty (created via
            add_building or add_level). Resolved against
            bpy.context.scene.objects; APP_OBJECT_NOT_FOUND (-32004)
            if missing, INVALID_PARAMS (-32602) if the named object
            isn't a Praxova Level.

        joint: dict carrying the wire-format joint spec:

            {
              "joint_type":         "L_CORNER" | "T_JOINT",   # OPTIONAL,
                                                              #   default "L_CORNER"
              "wall_a_name":        "Wall_01",                # REQUIRED;
                                                              #   L: MAIN (default);
                                                              #   T: THROUGH wall
              "wall_b_name":        "Wall_02",                # REQUIRED;
                                                              #   L: ABUTTING;
                                                              #   T: ABUTTING
              "wall_a_end":         "END" | "START",          # REQUIRED (schema
                                                              #   regularity);
                                                              #   IGNORED for T_JOINT
                                                              #   (T joints don't bind
                                                              #   an end of wall_a)
              "wall_b_end":         "END" | "START",          # REQUIRED for both
              "wall_a_position_in": 96.0,                     # REQUIRED for T_JOINT
                                                              #   (wall_a-local x at
                                                              #   wall_b's near edge);
                                                              #   OPTIONAL for L_CORNER
                                                              #   (default 0.0, ignored)
              "corner_style":       "AUTO"                    # OPTIONAL, default
                                  | "THREE_STUD"              #   "AUTO". For L_CORNER,
                                  | "T_BACKING_STUDS"         #   AUTO resolves to the
                                  | "CALIFORNIA"              #   parent Building's
                                  | "LADDER_BLOCKING",        #   default_corner_style;
                                                              #   for T_JOINT it
                                                              #   resolves to
                                                              #   T_BACKING_STUDS.
              "extending_wall":     "AUTO" | "A" | "B",       # OPTIONAL,
                                                              #   default "AUTO"
                                                              #   (LONGER wall is MAIN
                                                              #   per residential
                                                              #   convention; ties to A);
                                                              #   IGNORED for T_JOINT
                                                              #   (through/abutting is
                                                              #   slot-fixed)
            }

          wall_a_name / wall_b_name must resolve to Praxova-managed
          wall Empties parented under `level_name` — cross-Level
          joints are out of scope. INVALID_PARAMS otherwise, with
          the message naming both the bad value AND the Level it
          was checked against so the LLM knows which param to fix.

          joint_type / corner_style compatibility is enforced at
          add_joint time (NOT deferred to frame_building): the
          three L-corner styles (THREE_STUD, CALIFORNIA,
          LADDER_BLOCKING) reject with INVALID_PARAMS if used
          with joint_type='T_JOINT', and T_BACKING_STUDS rejects
          if used with joint_type='L_CORNER'. AUTO is uncondi-
          tionally valid for either joint_type (resolves at
          frame_building time per the bullet above). Error
          messages mirror templates.validate_joints verbatim
          (minus the "Joint {i}:" prefix, since the joint has no
          index at parse time). T-joint position bounds
          (wall_a_position_in must satisfy st_a <= position <=
          length - wt_b - st_a so backing studs fit) and the
          LADDER_BLOCKING wall-height pre-flight (MAIN wall's
          stud cavity height >= 24 + 2*wt_self) are checked at
          frame_building time via validate_joints — the bridge
          doesn't read wall dimensions at parse time.

    Returns:
        level_name: echo
        joint_index: 0-based index of the new joint in the Level's
            joints collection. Pass to remove_joint or use as the
            wire key for round-tripping via list_joints_in_level.
        joint: full filled spec — all wire fields above with
            defaults made explicit, plus joint_index. Identical
            shape to list_joints_in_level entries.

    Known footgun — wall name brittleness:
        wall_a_name / wall_b_name are Object name strings, not
        stable PropertyGroup IDs. Renaming a wall in Blender
        invalidates any joint spec the LLM previously cached (the
        PointerProperty on the existing PraxovaJoint will follow
        the rename, but a fresh add_joint call with the old name
        will hit INVALID_PARAMS). Same brittleness as target_name
        in duplicate_oc / duplicate_e2e. Workaround: call
        list_joints_in_level to refresh the canonical names before
        further joint mutation.

    Implementation note: the bridge writes directly to
    level.praxova_level.joints (CollectionProperty.add + field
    assignment) rather than invoking bpy.ops.praxova.add_joint, so
    every field is set in one step. The UI op stays unchanged for
    human-driven "click + then fill fields" flows.

    Worked examples:

      L corner — Wall_01's END meets Wall_02's START (default
      joint_type, AUTO corner_style and extending_wall):

        add_joint(
            level_name="Level_01",
            joint={
                "wall_a_name": "Wall_01",
                "wall_b_name": "Wall_02",
                "wall_a_end":  "END",
                "wall_b_end":  "START",
            },
        )

      T joint — Wall_02's START butts into the side of Wall_01 at
      96" along Wall_01's length (interior partition meets exterior
      wall, AUTO corner_style resolves to T_BACKING_STUDS):

        add_joint(
            level_name="Level_01",
            joint={
                "joint_type":         "T_JOINT",
                "wall_a_name":        "Wall_01",        # the through wall
                "wall_b_name":        "Wall_02",        # the abutting wall
                "wall_a_end":         "END",            # required, ignored
                "wall_b_end":         "START",
                "wall_a_position_in": 96.0,
            },
        )

      L corner with explicit corner_style — Wall_01's END meets
      Wall_02's START, California style overrides the Building's
      default for this one joint (useful when most corners use
      three-stud but a south-facing wall needs the larger
      insulation cavity):

        add_joint(
            level_name="Level_01",
            joint={
                "wall_a_name":  "Wall_01",
                "wall_b_name":  "Wall_02",
                "wall_a_end":   "END",
                "wall_b_end":   "START",
                "corner_style": "CALIFORNIA",
            },
        )
    """
    return _call("add_joint", {
        "level_name": level_name,
        "joint": joint,
    })


@mcp.tool()
def remove_joint(level_name: str, joint_index: int) -> dict:
    """Remove one joint from a Praxova Level by 0-based index.

    Returns the full pre-removal joint spec as an undo handle. If a
    caller deleted the wrong joint, calling add_joint with the
    `removed` dict from the response immediately puts it back — no
    scene-state caching required client-side.

    Args:
        level_name: Name of the Praxova Level Empty. Same resolution
            rules as add_joint (APP_OBJECT_NOT_FOUND if missing,
            INVALID_PARAMS if not a Praxova Level).
        joint_index: 0-based index into level.praxova_level.joints.
            Out of range -> INVALID_PARAMS with the current joint
            count in the message.

    Returns:
        level_name: echo
        joint_index: echo
        removed: the joint's full wire spec captured BEFORE removal:
            joint_index, joint_type, wall_a_name, wall_b_name,
            wall_a_end, wall_b_end, wall_a_position_in,
            corner_style, extending_wall. Same shape add_joint
            accepts on the way in (minus the joint_index, which is
            reassigned on re-add).

    The Level's `joints_active` index is clamped to the new bounds
    after removal, matching the UI op (max(0, min(joints_active,
    len(joints) - 1))).
    """
    return _call("remove_joint", {
        "level_name": level_name,
        "joint_index": joint_index,
    })


# ===========================================================================
# Composite framing
# ===========================================================================

@mcp.tool()
def frame_wall(
    length_in: float | None = None,
    height_in: float | None = None,
    nominal: Literal[
        "1x2", "2x3", "2x4", "2x6", "2x8", "2x10", "2x12",
        "4x4", "4x6", "6x6",
    ] = "2x4",
    spacing_oc_in: float = 16.0,
    top_plate_count: int = 2,
    bottom_plate_count: int = 1,
    location_m: list[float] | None = None,
    openings: list[dict] | None = None,
    level: str | None = None,
    wall_target: str | None = None,
    rotation_deg_z: float | None = None,
) -> dict:
    """Frame a wall — CREATE a new one or REBUILD an existing one in place.

    Builds top plates, bottom plates, and studs for a single isolated
    wall, parented to a new Empty for one-handle transform. Sheathing-
    aligned stud layout: end studs flush with wall ends, intermediate
    studs at on-center spacing measured from x=0, the final bay tight
    when length isn't a multiple of spacing — preserves 4'/8' sheathing
    seam alignment.

    v0.5.1 adds the optional `openings` parameter — a list of door and
    window opening dicts. Each opening produces king studs, jack studs,
    a (2) 2x lumber + 1/2" plywood spacer header build-up, an optional
    rough sill (windows), and cripples above the header and below the
    rough sill. Regular OC studs that would collide with any king
    bracket are dropped automatically (so n_studs reports the survivors,
    not the raw OC count).

    Geometry conventions:
        +X = wall length, +Y = wall thickness, +Z = wall height.
        The Empty parent lands at world (0, 0, 0) by default; pass
        location_m to place it elsewhere. Children stay parented and
        follow the Empty - no per-child updates needed.

    Stock vs cut length: every cut piece is sourced from the smallest
    stock that fits. For an 8' wall with 1 bottom + 2 top plates of 2x4,
    studs are 91.5" cut from 96" (8 ft) stock. The returned
    stud_stock_in tells you what to order for studs. v0.6.41 added
    in-line plate splices for walls whose plates exceed the longest
    available stock (capped at 16' / 192" per IRC residential
    practice); each spliced piece carries its own stock size which
    appears in the cut list and in the splice_summary return field.
    Jack, header, and cripple stock sizes follow the same rule and
    surface in the cut list.

    Args:
        length_in: Wall length along +X in inches. Must be > 0 and at
            least 2 × stud thickness so end studs don't overlap.
        height_in: Wall height (floor to top of top plate) in inches.
            Must leave room for at least some stud after the plate
            stack: height_in > (top_plate_count + bottom_plate_count)
            × thickness.
        nominal: Stud size from LUMBER_TYPES. All studs, kings, jacks,
            and cripples use this nominal; plates too. Default 2x4
            (US residential standard).
        spacing_oc_in: On-center stud spacing in inches. Default 16.0
            (residential standard). 24" is also common (commercial,
            advanced framing).
        top_plate_count: Number of top plates. Default 2 (US residential
            load-bearing standard); 1 for a non-load-bearing partition
            wall. Range 1-4.
        bottom_plate_count: Number of bottom plates. Default 1
            (standard). Range 1-4.
        location_m: Optional [x, y, z] world-space meters for the Empty
            parent. If omitted, the Empty lands at world origin and you
            transform it in Blender (or via a separate API call)
            afterward.
        openings: Optional list of door and window opening dicts. Each:

            {
              "type":            "door" | "window",      # REQUIRED
              "x_offset_in":     number >= 0,            # REQUIRED
              "ro_width_in":     number > 0,             # REQUIRED
              "ro_height_in":    number > 0,             # REQUIRED
              "sill_height_in":  number >= 0,            # REQUIRED for window,
                                                          #   optional for door
                                                          #   (default 0.0)
              "header_nominal":  "2x4" | "2x6" | ...,    # OPTIONAL; defaults
                                                          #   to wall `nominal`
              "jack_count":      1 | 2 | 3,              # OPTIONAL; defaults
                                                          #   to 2 if RO ≥ 72"
                                                          #   else 1
            }

            Field semantics:
              - type: "door" or "window" — lowercase on the wire.
              - x_offset_in: wall-left to RO-left in inches.
              - ro_width_in, ro_height_in: rough opening size in inches.
                ro_height_in is clear from rough sill top (or bottom plate
                top for doors) to header bottom.
              - sill_height_in: z-coord of the rough sill top measured
                from bottom of bottom plate. Required for windows; for
                doors any provided value is ignored (doors sit on the
                bottom plate).
              - header_nominal: defaults to the wall `nominal` — this
                default is GEOMETRIC, not structural. For real load spans
                see README "Header sizing" and IRC R602.7.
              - jack_count: 1 or 2 per side is conventional; defaults to
                2 for RO ≥ 72" per IRC R602.7 typical loading.

            Examples:

            Single 36"×80" door centered in a 96" wall:
              openings=[{
                "type": "door",
                "x_offset_in": 30.0,
                "ro_width_in": 36.0,
                "ro_height_in": 80.0,
              }]

            Door + window in the same wall (jack_count auto-derived,
            header_nominal defaults to "2x4"):
              openings=[
                {"type": "door",  "x_offset_in": 12.0,
                 "ro_width_in": 36.0, "ro_height_in": 82.0},
                {"type": "window", "x_offset_in": 60.0,
                 "ro_width_in": 36.0, "ro_height_in": 48.0,
                 "sill_height_in": 36.0},
              ]

            Validation: each opening dict is checked for required fields,
            types, and choice membership with 1-based opening indices in
            error messages ("Opening 2: ..."). Cross-field rules (within
            wall, no pairwise overlap, header fits under top plates,
            window sill clears bottom plate) run against the same
            validator the in-Blender N-panel preview uses, so an LLM
            agent and a human see identical failure modes.

    Returns:
        wall_name: name of the new Empty parent (e.g. "Wall_03")
        length_in, height_in, nominal, spacing_oc_in, top_plate_count,
            bottom_plate_count: echoes of input with defaults filled in
        n_studs: REGULAR OC stud count AFTER filtering around any king
            brackets. With openings, kings/jacks/cripples are counted
            separately in openings_summary below. With no openings, this
            matches the raw OC count.
        n_plates: top_plate_count + bottom_plate_count
        stud_length_in: cut length of each regular stud (height - plate
            stack)
        stud_stock_in: purchased stock the studs are cut from (smallest
            standard length that fits)
        splice_summary (v0.6.41): per-plate splice details. Replaces
            the v0.4.1 plate_stock_in field. Each plate may now be
            spliced into multiple cut pieces with different stocks,
            so a single plate_stock_in field is no longer meaningful.
            Shape:

              {
                "n_splices": int,
                "bottom":    {"pieces": int, "splice_xs": [float, ...]},
                "lower_top": {"pieces": int, "splice_xs": [float, ...]},
                "cap":       {"pieces": int, "splice_xs": [float, ...]},
              }

            pieces is the number of cut pieces (1 means no splice).
            For walls that are wall_a (the through wall) in T joints,
            cap.pieces may exceed 1 because of cap-plate notches at
            each T joint position — those are NOT splices. n_splices
            is the authoritative splice count (it subtracts notch-
            induced pieces); cap.splice_xs lists only true butt-joint
            positions. splice_xs are the butt-joint x-coords in wall-
            local coordinates, in order from x=0 to wall end (empty
            when n_splices on this plate role is 0). Cap splice_xs
            always offset >=24" from lower_top splice_xs per IRC
            R602.3.2 — enforced as a HARD constraint via pre-flight:
            a wall whose stud layout can't satisfy the offset returns
            INVALID_PARAMS with the specific failing range and offset
            constraint inline, rather than framing a non-compliant
            splice. n_splices counts every stack-level instance:
            bottom splices * bottom_plate_count + lower_top splices *
            (top_plate_count - 1) + cap splices.
        n_openings: always present (0 when openings omitted)
        openings_summary: always present (empty list when none). One dict
            per opening with the ACTUAL values used after default-fill:

              {
                "type":              "door" | "window",
                "jack_count":        int,
                "header_nominal":    str,
                "jack_length_in":    float,
                "header_length_in":  float,
                "n_header_cripples": int,  # 0 if cripple zone too short
                "n_sill_cripples":   int,  # 0 for doors
              }

        new_objects: sorted list of every new object name — the Empty,
            all plates (with `_pN` suffix when spliced, e.g.
            BottomPlate_01_p1, BottomPlate_01_p2), all regular studs,
            plus per-opening kings, jacks, two header members, the
            untagged 1/2" plywood spacer, an optional rough sill
            (windows), and any header / sill cripples.

    Raises INVALID_PARAMS (-32602) for impossible geometry: wall too
    short for two end studs, wall too short for the plate stack,
    stud length exceeding any available stock for the chosen nominal,
    per-opening dict shape errors (with 1-based index), cross-field
    opening errors (overlap, off-wall, header too tall, sill in plate),
    or splice failures (no eligible stud anchors a required splice, or
    the 24" cap-vs-lower-top offset rule can't be satisfied — v0.6.41).
    Splice errors carry a "{wall_name}: ..." prefix and the specific
    failing range so the LLM can see exactly which stud layout to
    adjust.

    Building hierarchy and re-framing (v0.6.1):

      level: Name of a Praxova Level Empty (created via add_level
        and/or add_building). In CREATE mode the new wall is parented
        under this Level so it can later be joined with sibling walls
        in the same Level. In REBUILD mode, if `level` differs from
        the wall's current parent the wall is re-parented; joints in
        the OLD Level still reference the wall, so clean them up in
        Blender before re-parenting if that matters.

      wall_target: Name of a Praxova wall Empty (is_wall=True). When
        set, switches the tool to REBUILD mode: the wall's children
        are deleted and rebuilt, but the Empty itself (and its name,
        joint references, transform unless overridden) is preserved.
        Each scalar param you provide WRITES THROUGH to the wall's
        stored props; each one you omit preserves the existing value.
        length_in and height_in become OPTIONAL in this mode — omit
        them to keep the wall's current dimensions, supply them to
        change. Same for openings (omit = preserve, [] = clear,
        provided list = replace).

      rotation_deg_z: Z-axis rotation in degrees applied to the wall
        Empty. CREATE: 0 if omitted. REBUILD: preserves the wall's
        current rotation if omitted. **JOINTS LOCK ROTATION**: in
        REBUILD mode, if rotation_deg_z differs from the wall's
        current rotation AND the wall's parent Level has any joint
        referencing this wall, the call is REFUSED with
        INVALID_PARAMS. Remove the joint via the Joints UIList in
        Blender first, rotate, then re-add the joint and run
        frame_building (v0.6.2).

    The return shape gains three v0.6.1 fields alongside the existing
    ones: wall_target_used (bool — True if REBUILD), level_name (str
    or None — the wall's parent Level name), and rotation_deg_z (the
    wall Empty's final Z rotation in degrees).

    Worked example — build a wall under a Level, then edit it in place:

      add_building(name="HouseA")
      # -> {"building_name": "HouseA", "level_name": "Level_01", ...}
      frame_wall(level="Level_01", length_in=120, height_in=96,
                 nominal="2x4")
      # -> {"wall_name": "Wall_01", "level_name": "Level_01", ...,
      #     "wall_target_used": false}
      frame_wall(wall_target="Wall_01", length_in=144)
      # -> rebuilds Wall_01 in place at 144" length; height/nominal/
      #    openings preserved. {"wall_target_used": true,
      #    "wall_name": "Wall_01", "length_in": 144.0, ...}
    """
    params: dict = {
        "nominal": nominal,
        "spacing_oc_in": spacing_oc_in,
        "top_plate_count": top_plate_count,
        "bottom_plate_count": bottom_plate_count,
    }
    if length_in is not None:
        params["length_in"] = length_in
    if height_in is not None:
        params["height_in"] = height_in
    if location_m is not None:
        params["location_m"] = location_m
    if openings is not None:
        params["openings"] = openings
    if level is not None:
        params["level"] = level
    if wall_target is not None:
        params["wall_target"] = wall_target
    if rotation_deg_z is not None:
        params["rotation_deg_z"] = rotation_deg_z
    return _call("frame_wall", params)


# ===========================================================================
# Multi-wall orchestration (v0.6.2)
# ===========================================================================

@mcp.tool()
def frame_building(level_name: str) -> dict:
    """Re-frame every wall in a Praxova Level, applying joint context.

    The orchestrator wraps N individual frame_wall calls — one per
    wall under the Level — with the v0.6 joint geometry resolved in
    one pass. Cap-plate laps land correctly across corners, abutting-
    wall plates shorten by the main wall's wall thickness, and three-
    stud corners get their interior filler stud automatically.

    Pre-flight runs the same joint validator the Building tab's live
    indicator runs — same single source of truth — so a bad joint
    surfaces as one clean INVALID_PARAMS error with the verbatim
    "Joint N: ..." message before any wall is touched. Pre-flight
    order: resolve `level_name`, gather walls under the Level (empty
    list -> INVALID_PARAMS naming the Level), validate the joints
    list (first failure surfaces verbatim). Then the underlying
    praxova.frame_building op runs and walls get re-framed in place.

    Args:
        level_name: Name of the Praxova Level Empty (created via
            add_building or add_level). Same resolution rules as
            add_joint / remove_joint: APP_OBJECT_NOT_FOUND (-32004)
            if missing, INVALID_PARAMS (-32602) if the named object
            isn't a Praxova Level.

    Returns:
        level_name: echo
        n_walls_framed: number of walls iterated (same as
            len(walls_framed))
        n_joints_resolved: number of joints in the Level. Every joint
            was successfully resolved by the orchestrator
            (validate_joints passed in pre-flight — no orphan refs).
        walls_framed: list of per-wall dicts, one per wall in the
            Level after framing. Each entry:

              {
                "wall_name":               str,        # preserved across
                                                       #   in-place re-frame
                "n_studs":                 int,        # regular OC studs
                                                       #   after opening
                                                       #   filtering (same
                                                       #   semantics as
                                                       #   frame_wall's
                                                       #   n_studs)
                "n_corner_fillers":        int,        # interior corner
                                                       #   fillers placed
                                                       #   under this wall
                                                       #   (MAIN walls of
                                                       #   THREE_STUD joints
                                                       #   only)
                "n_backing_studs":         int,        # T-joint backing studs
                                                       #   placed under this wall
                                                       #   (non-zero only when
                                                       #   this wall is the
                                                       #   THROUGH wall in one
                                                       #   or more T joints;
                                                       #   two backing studs
                                                       #   per T joint per the
                                                       #   T_BACKING_STUDS style)
                "n_corner_backers":        int,        # v0.6.61 — CALIFORNIA
                                                       #   corner backers
                                                       #   (CornerBacker_Joint
                                                       #   <NN>) placed under
                                                       #   this wall (non-zero
                                                       #   only when this wall
                                                       #   is MAIN in one or
                                                       #   more L joints whose
                                                       #   resolved corner_style
                                                       #   is CALIFORNIA; one
                                                       #   backer per joint end)
                "n_ladder_blocks":         int,        # v0.6.61 — LADDER_
                                                       #   BLOCKING horizontal
                                                       #   blocks (LadderBlock_
                                                       #   Joint<NN>_<n>, n=1..3
                                                       #   bottom-up) placed
                                                       #   under this wall (non-
                                                       #   zero only when MAIN
                                                       #   in one or more
                                                       #   LADDER_BLOCKING L
                                                       #   joints; THREE blocks
                                                       #   per joint end, so
                                                       #   MAIN at both ends of
                                                       #   two such joints
                                                       #   reports 6)
                "joint_indices_touching":  [int, ...] # 0-based indices
                                                       #   into the Level's
                                                       #   joints collection
                                                       #   that reference
                                                       #   this wall (in
                                                       #   either wall_a or
                                                       #   wall_b slot)
                "splice_summary":          dict        # v0.6.41 — per-
                                                       #   plate splice
                                                       #   details; same
                                                       #   shape as
                                                       #   frame_wall's
                                                       #   splice_summary
                                                       #   field. See
                                                       #   frame_wall for
                                                       #   the n_splices /
                                                       #   bottom /
                                                       #   lower_top / cap
                                                       #   rundown.
              }

    For per-wall opening detail (jack lengths, header lengths, cripple
    counts), call frame_wall(wall_target=<wall_name>) afterward — the
    per-wall summary here keeps the frame_building response focused on
    joint coordination, which is the actual point of orchestration
    over N separate frame_wall calls.

    Raises INVALID_PARAMS (-32602) for: missing/non-Level `level_name`,
    Level with no walls, any joint validation failure (orphaned
    wall_a/wall_b, walls outside the Level, self-joint, or duplicate
    (wall, end) pair), or any per-wall splice failure (v0.6.41 — same
    SpliceError conditions frame_wall raises, surfaced as
    "{wall_name}: ..." with the specific failing range so the LLM can
    identify which wall needs adjustment).
    """
    return _call("frame_building", {"level_name": level_name})


# ===========================================================================
# Roof / truss framing (v0.7.1)
# ===========================================================================

@mcp.tool()
def frame_roof(
    level_name: str,
    name: str | None = None,
    bearing_wall_a_name: str | None = None,
    bearing_wall_b_name: str | None = None,
    truss_type: Literal["FINK"] = "FINK",
    pitch: Literal[
        "3/12", "4/12", "5/12", "6/12", "7/12",
        "8/12", "9/12", "10/12", "12/12", "CUSTOM",
    ] = "6/12",
    pitch_rise_in: float = 6.0,
    eave_overhang_in: float = 12.0,
    heel_height_in: float = 0.0,
    top_chord_nominal: str = "2x6",
    bottom_chord_nominal: str = "2x6",
    web_nominal: str = "2x4",
    oc_spacing_in: Literal["12", "16", "19.2", "24"] = "24",
) -> dict:
    """Create-and-frame or reconfigure-and-reframe a Level's Roof.

    Site-built Fink trusses, generated from a Roof container under a
    Praxova Level. Mirrors frame_wall's single-method CREATE/REBUILD
    shape:

      - CREATE (the Level has no Roof yet): create a Roof Empty under
        the Level and frame the trusses. Returns created=True.
      - REBUILD (the Level already has a Roof): reconfigure the
        existing Roof in place with omit-preserves semantics, then
        re-frame the trusses. The Roof Empty is preserved (any
        external references stay intact); only its truss children
        are delete-and-regenerated. Returns created=False.

    Mode is picked automatically by the presence of a Roof under the
    Level — v0.7.0/.1 allows exactly one Roof per Level, so the
    decision is unambiguous from `level_name`. There is no separate
    add_roof / remove_roof / configure_roof tool — CREATE/REBUILD is
    one tool, mirroring frame_wall.

    Omit-preserves on REBUILD: omitted params preserve the Roof's
    current values, so changing just the heel is
    `frame_roof(level_name=..., heel_height_in=16)`. This is how you
    reconfigure or replace a roof — no separate remove step.

    Omit-preserves CAVEAT for this typed tool: scalar design params
    (truss_type, pitch, pitch_rise_in, eave_overhang_in,
    heel_height_in, the three nominals, oc_spacing_in) have typed
    Python defaults and are ALWAYS sent to the bridge, so a REBUILD
    via this tool re-asserts those defaults rather than preserving
    prior values for scalars the caller didn't mention. This matches
    frame_wall's tool behavior exactly. To preserve a non-default
    scalar (e.g. an existing 12/12 pitch) across a REBUILD, pass it
    explicitly. The conditional params — `name`, `bearing_wall_a_name`,
    `bearing_wall_b_name` — DO preserve on omit through the typed tool
    (sent only when not None). A raw JSON-RPC caller gets full
    preserve-on-omit for every field.

    Convention-agnostic bearing walls: any two parallel, equal-length,
    equal-height walls under this Level can bear the trusses. Eave-
    bearing (the residential convention, trusses spanning the long
    walls) and gable-bearing (the chicken-coop case, trusses spanning
    the short walls) are the same code path — you pick which two
    walls bear the load.

    Pitch: carpenter rise/run string ("6/12" = 6" of rise per 12" of
    run). Use "CUSTOM" to dial in a non-standard rise via
    `pitch_rise_in`. Monopoly-style flush eave via
    `eave_overhang_in=0`; energy heel (full insulation depth over the
    wall plate) via `heel_height_in > 0` (adds vertical heel blocks
    at each bottom-chord end).

    Bearing-wall requirement: required in practice for CREATE
    (validate_roof rejects unset bearing walls — pass both
    `bearing_wall_a_name` and `bearing_wall_b_name`). On REBUILD,
    omit to keep the current pair, or pass one or both to swap them.

    Validation errors the caller may see (all INVALID_PARAMS,
    verbatim "Roof: ..." messages matching what the in-Blender Roof
    Framing panel's live indicator shows): bearing walls unset,
    bearing walls not parallel (Z-rotation difference > 0.5° from
    parallel or anti-parallel), span too small for the eave overhang,
    custom pitch out of range. CREATE atomicity: if validate_roof
    rejects the freshly-written config, the just-created Roof Empty
    is removed before the error surfaces — no stranded Roof.
    REBUILD: a snapshot is taken before writing, and validation
    failure restores the prior config — a failed REBUILD leaves the
    existing Roof entirely unchanged.

    Known footgun: `bearing_wall_a_name` / `bearing_wall_b_name` are
    Object-name strings, not handles. Renaming a wall in Blender (or
    via another tool call) invalidates any cached bearing-wall name
    from a prior frame_roof response — re-resolve before a
    subsequent REBUILD. Same shape as add_joint's wall_a_name /
    wall_b_name footgun.

    Args:
        level_name: Name of the Praxova Level Empty hosting the Roof.
            Resolved with the standard error shapes:
            APP_OBJECT_NOT_FOUND (-32004) if missing,
            INVALID_PARAMS (-32602) if the named object isn't a
            Praxova Level.
        name: Optional override for the auto-generated Roof_NN name
            on CREATE. Must not collide with any existing scene
            object. Ignored in REBUILD (the Roof already has a name;
            renaming via this tool is out of scope).
        bearing_wall_a_name: Object name of the first bearing wall.
            Resolved against `level_name` — must be a Praxova wall
            parented under THIS Level. CREATE without it fails
            validate_roof.
        bearing_wall_b_name: Object name of the second bearing wall.
            Must be parallel to bearing_wall_a (validate_roof
            checks).
        truss_type: Truss family. Only "FINK" in v0.7.0/.1 (Howe,
            Pratt, Modified Queen, scissor, mono in v0.7.50).
        pitch: Roof pitch as a carpenter rise/run string, or "CUSTOM"
            (then `pitch_rise_in` applies). Common residential range
            "4/12" - "10/12"; "3/12" is a low-slope cap; "12/12"
            (45°) is the steep end of the preset list.
        pitch_rise_in: Inches of rise per 12" of run, used only when
            the effective pitch is "CUSTOM". Range 1.0-24.0.
        eave_overhang_in: Top-chord projection past the bearing
            wall's exterior face. 0 = Monopoly-style flush eave.
            Range 0.0-48.0.
        heel_height_in: Heel block height at each bottom-chord end.
            0 = standard heel (top chord meets bottom chord at the
            bearing line); > 0 = energy heel (vertical heel blocks
            lift the truss off the cap plate for full insulation
            depth over the wall plate). Range 0.0-24.0.
        top_chord_nominal: Dimensional lumber nominal for the two
            top chords. Same set add_lumber accepts (e.g. "2x4",
            "2x6", "2x8").
        bottom_chord_nominal: Dimensional lumber nominal for the
            bottom chord.
        web_nominal: Dimensional lumber nominal for the four Fink
            web members.
        oc_spacing_in: Truss on-center spacing, sent as the stored
            EnumProperty key (a string, not a number): one of "12",
            "16", "19.2", "24".

    Returns:
        roof_name: Object name of the Roof Empty (new on CREATE,
            preserved on REBUILD).
        level_name: Echo of `level_name`.
        created: True for CREATE (a new Roof was created and framed),
            False for REBUILD (the existing Roof was reconfigured and
            reframed). Parallels frame_wall's wall_target_used
            CREATE/REBUILD flag.
        truss_count: Number of Truss Empties under the Roof after
            framing. Derived from the bearing-wall length and OC
            spacing via stud_positions semantics.
        span_in: Computed exterior-face-to-exterior-face perpendicular
            distance between the two bearing walls.
        pitch: Effective carpenter pitch string after the write
            (e.g. "6/12" or "CUSTOM").
        peak_height_in: Peak height above the bearing-wall cap plate,
            including any energy heel.
        bearing_wall_a_name: Effective Object name of bearing wall A
            (or null if unset).
        bearing_wall_b_name: Effective Object name of bearing wall B
            (or null if unset).
        config: Full effective config echo — every design field made
            explicit, including the ones the caller didn't pass but
            that exist on the Roof (defaults on CREATE, preserved
            values on REBUILD). Mirrors the same field set listed in
            Args.
        trusses_framed: List of per-truss dicts, one per Truss Empty
            under the Roof after framing. Parallels frame_building's
            walls_framed. Each entry:

              {
                "truss_name":      str,  # e.g. "Truss_03"
                "n_top_chords":    int,  # 2 for Fink
                "n_bottom_chords": int,  # 1
                "n_webs":          int,  # 4 for Fink
                "n_heel_blocks":   int,  # 0 (standard) or 2 (energy)
                "n_members":       int,  # sum of the four counts
              }

    Raises:
        APP_OBJECT_NOT_FOUND (-32004): `level_name` doesn't resolve
            to a Praxova Level Empty.
        INVALID_PARAMS (-32602): any param-level rejection
            (out-of-range numeric, non-wall or wrong-Level bearing
            wall), name collision on CREATE, or any validate_roof
            failure (verbatim "Roof: ..." message).
        APP_OPERATOR_FAILED (-32004): the underlying add_roof
            (CREATE) or frame_roof operator returned a non-FINISHED
            result.
    """
    params: dict = {
        "level_name":           level_name,
        "truss_type":           truss_type,
        "pitch":                pitch,
        "pitch_rise_in":        pitch_rise_in,
        "eave_overhang_in":     eave_overhang_in,
        "heel_height_in":       heel_height_in,
        "top_chord_nominal":    top_chord_nominal,
        "bottom_chord_nominal": bottom_chord_nominal,
        "web_nominal":          web_nominal,
        "oc_spacing_in":        oc_spacing_in,
    }
    if name is not None:
        params["name"] = name
    if bearing_wall_a_name is not None:
        params["bearing_wall_a_name"] = bearing_wall_a_name
    if bearing_wall_b_name is not None:
        params["bearing_wall_b_name"] = bearing_wall_b_name
    return _call("frame_roof", params)


# ===========================================================================
# Mono-slope post-frame building
# ===========================================================================

@mcp.tool()
def frame_post_building(
    target: str | None = None,
    name: str | None = None,
    location_m: list[float] | None = None,
    rotation_deg_z: float | None = None,
    length_in: float | None = None,
    depth_in: float | None = None,
    front_height_in: float | None = None,
    pitch_rise_in: float | None = None,
    eave_overhang_in: float | None = None,
    rake_overhang_in: float | None = None,
    posts_per_side: int | None = None,
    post_nominal: Literal["4x4", "4x6", "6x6"] | None = None,
    post_base_in: float | None = None,
    pier_diameter_in: float | None = None,
    pier_depth_in: float | None = None,
    beam_nominal: Literal["2x4", "2x6", "2x8", "2x10", "2x12"] | None = None,
    rafter_nominal: Literal["2x4", "2x6", "2x8", "2x10", "2x12"] | None = None,
    rafter_spacing_in: float | None = None,
    purlin_spacing_in: float | None = None,
    roof_panels: bool | None = None,
    floor: bool | None = None,
    floor_clearance_in: float | None = None,
    joist_nominal: Literal["2x4", "2x6", "2x8", "2x10", "2x12"] | None = None,
    joist_spacing_in: float | None = None,
    wall_studs: bool | None = None,
    stud_nominal: Literal["2x4", "2x6"] | None = None,
    stud_spacing_in: float | None = None,
    sheathing: Literal["NONE", "OSB", "PLYWOOD"] | None = None,
    door_wall: Literal["NONE", "FRONT", "BACK", "LEFT", "RIGHT"] | None = None,
    door_offset_in: float | None = None,
    door_ro_width_in: float | None = None,
    door_ro_height_in: float | None = None,
    door_header_nominal: Literal["2x4", "2x6", "2x8", "2x10", "2x12"] | None = None,
    solar_rows: int | None = None,
    solar_columns: int | None = None,
    solar_length_in: float | None = None,
    solar_width_in: float | None = None,
    solar_thickness_in: float | None = None,
    solar_gap_in: float | None = None,
) -> dict:
    """Create or rebuild a mono-slope (lean-to / shed roof) post-frame building.

    Generates posts on concrete piers, two-ply beams, sloped rafters,
    purlins, metal roofing, an optional raised floor, stud infill between
    posts, optional 1/2" sheathing, one optional door, and optional solar
    modules for checking array fit. Everything is tagged for
    generate_cutlist; piers and solar modules are reference-only.

    Omit `target` to CREATE (omitted settings use the defaults below). Pass
    `target` to REBUILD that building in place (omitted settings keep their
    current values). A rejected configuration never changes the scene.

    Orientation: local +X is length, +Y runs from the FRONT (low) wall to
    the BACK (high) wall, LEFT/RIGHT are the x=0 / x=length end walls. For
    solar, face FRONT toward the equator. Local z=0 is grade.

    NOT a structural design. It checks that pieces fit and come from
    standard stock, not that they carry snow, wind or floor loads. Connector
    hardware, birdsmouths and blocking at sheathing seams are not modeled.
    Tell the user to have sizes and footings checked before building.

    Args (inches unless noted; defaults apply on CREATE):
        length_in, depth_in: Outside-of-post footprint (240 x 120).
        front_height_in: Floor (or grade) to rafter underside at the front
            wall (72). The beam hangs below this.
        pitch_rise_in: Rise per 12" of run (4); 8 means 8/12.
        eave_overhang_in: Horizontal overhang, front and back (6).
        rake_overhang_in: Overhang past each end wall (12); under 3 omits
            the fly rafters.
        posts_per_side: Posts along front and along back (4).
        post_nominal: "6x6". post_base_in: Pier top above grade (6).
        pier_diameter_in, pier_depth_in: 16 x 48 below grade; 0 omits.
        beam_nominal: "2x8", doubled. rafter_nominal: "2x6".
        rafter_spacing_in: 16 OC. purlin_spacing_in: 24 OC, 2x4 flat.
        roof_panels: 36"-coverage metal (true).
        floor: Raised treated floor (true). floor_clearance_in: Grade to
            joist underside (6). joist_nominal: "2x8". joist_spacing_in: 16.
        wall_studs: Stud infill (true); required by sheathing and doors.
        stud_nominal: "2x6". stud_spacing_in: 24 OC.
        sheathing: "NONE", "OSB" or "PLYWOOD" (1/2", "NONE").
        door_wall: Wall holding the door ("NONE"). door_offset_in: Left/front
            corner to rough opening (72). door_ro_width_in,
            door_ro_height_in: Rough opening (38 x 85).
        solar_rows, solar_columns: Portrait modules (0 x 0). solar_length_in,
            solar_width_in, solar_thickness_in, solar_gap_in: Module size and
            clamp gap (68.8 x 41.5 x 1.6, 0.75).
        name: Name for a new building. location_m: [x, y, z] meters.
        rotation_deg_z: Rotation about Z in degrees.

    Returns:
        name: building container; pass as `target` to rebuild.
        created: True on CREATE, False on REBUILD.
        summary: roof angle and size, wall heights, post spacing, concrete
            volume, solar margins and piece counts.
        config: every effective setting.
    """
    params = {k: v for k, v in locals().items() if v is not None}
    return _call("frame_post_building", params)


# ===========================================================================
# Cut list
# ===========================================================================

@mcp.tool()
def generate_cutlist() -> dict:
    """Walk the scene, count tagged pieces by label, write the cut list.

    Output goes to two places:
      - Always: a Blender Text datablock named 'Praxova Cut List'
        (visible by switching an editor area to Text Editor).
      - If the .blend has been saved: a sidecar
        '<blendfile>_cutlist.txt' next to the .blend file.

    The body has up to three sections - LUMBER, SHEETS, PANELS - each
    listed alphabetically by canonical label, with subtotals when more
    than one section is populated, plus a grand total. As of v0.4 the
    LUMBER section renders as two subsections: CUT LIST (per-piece with
    a 'cut to N"' annotation when a piece is shorter than its stock) and
    ORDER SUMMARY (aggregated by stock SKU across orientations, with an
    orientation parenthetical for traceability, one board per piece).
    It is followed by a BUYING LIST that packs the same cuts onto less
    stock by reusing offcuts - what you take to the lumberyard - and a
    CUTTING PLAN saying what to cut from each board.

    Errors with code -32003 if no Praxova-tagged material exists in the
    scene (place lumber, sheets, or panels first).

    Returns:
        text: full cut-list body as a string
        text_datablock: the in-Blender Text datablock name
        disk_path: path to the sidecar .txt, or None if the .blend
            hasn't been saved yet
    """
    return _call("generate_cutlist")


# ===========================================================================
# Units
# ===========================================================================

@mcp.tool()
def set_imperial_units() -> dict:
    """Switch the Blender scene to imperial (inches) units.

    Idempotent - safe to call when units are already imperial. Useful
    at the start of a fresh framing session. Use get_scene_info first
    if you want to skip this when already configured.

    Returns:
        unit_system: confirmed unit system after the change
        length_unit: confirmed length unit
    """
    return _call("set_imperial_units")
