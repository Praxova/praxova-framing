"""PropertyGroups for object tagging and scene-level UI state.

In Blender 5.0+ the legacy dict-style custom properties (obj["foo"] = ...) are
deprecated for add-on use. The proper pattern is to register a PropertyGroup
and attach it via PointerProperty - which is what this module does.
"""

from math import ceil

import bpy
from bpy.props import (
    BoolProperty,
    CollectionProperty,
    StringProperty,
    IntProperty,
    FloatProperty,
    EnumProperty,
    PointerProperty,
)

from . import post_frame, templates


# ---------------------------------------------------------------------------
# Shared enum-items source
# ---------------------------------------------------------------------------

# Module-level constant list of (key, label, description) tuples for the
# lumber-type enums. Multiple PropertyGroups need to drive a dropdown over
# the same LUMBER_TYPES catalog (PraxovaSceneProps.wall_nominal,
# PraxovaWallOpening.header_nominal), so the items live here in one place.
#
# Passed directly as items=_LUMBER_TYPE_ITEMS (a static list) rather than
# via a callback because Blender 5.x enforces "default must be an integer
# when items is a function" — a callback would force us to drop our
# string default='2x4' or convert it to a numeric ID. A module-level
# list keeps both behaviors: string default works, AND a single source
# of truth feeds both fields.
_LUMBER_TYPE_ITEMS: list[tuple[str, str, str]] = [
    (nominal, nominal, f"{nominal} dimensional lumber")
    for nominal in templates.LUMBER_TYPES
]


# ---------------------------------------------------------------------------
# Update callbacks
# ---------------------------------------------------------------------------

def _on_fill_span_change(self, context):
    """Auto-compute fill_count = ceil(fill_span_in / width) for the active obj.

    Runs whenever fill_span_in changes (preset button press, manual edit).
    Silent no-op when no Praxova SHEET or PANEL is active - the user is
    free to type a span first and select the source after, in which case
    they'll need to nudge the span to re-fire this callback.

    Writes via the dict-style assignment (`self["fill_count"] = ...`) rather
    than attribute assignment to avoid going through Blender's property
    setter machinery, which can interact poorly with UI redraws when the
    callback chain gets long.
    """
    obj = context.active_object
    if obj is None:
        return
    width_in = templates.fill_axis_width_in(obj)
    if width_in <= 0:
        return
    # IntProperty bounds clamp - protects against absurd typed spans.
    self["fill_count"] = int(max(1, min(500, ceil(self.fill_span_in / width_in))))


# ---------------------------------------------------------------------------
# Feet getters/setters (v0.6.25)
# ---------------------------------------------------------------------------

# Inch storage is canonical (the operators and bridge handlers all
# read *_length_in / *_span_in directly); these get/set pairs back
# derived FloatProperty fields that the N-panel displays in decimal
# feet, letting carpenters input "12.333" rather than "148". Setting
# the ft field goes through the inch field's setter so any update
# callback on the inch property (e.g. _on_fill_span_change) still
# fires correctly. Same pair shared between PraxovaSceneProps and
# PraxovaWallProps because both expose wall_length_in with the
# same attribute name.

def _wall_length_ft_get(self):
    return self.wall_length_in / 12.0


def _wall_length_ft_set(self, value):
    self.wall_length_in = value * 12.0


def _fill_span_ft_get(self):
    return self.fill_span_in / 12.0


def _fill_span_ft_set(self, value):
    self.fill_span_in = value * 12.0


# ---------------------------------------------------------------------------
# Object tag
# ---------------------------------------------------------------------------

class PraxovaLumberProps(bpy.types.PropertyGroup):
    """Per-object tag identifying a Praxova-managed material.

    Attached to bpy.types.Object via PointerProperty in __init__.register().
    Survives obj.copy() automatically, so duplicates remain tagged for
    cut-list generation without any extra bookkeeping.

    The class name is kept as 'PraxovaLumberProps' for backward compatibility
    with v0.1 scene data, but it now covers lumber, sheet goods, and panels
    via the 'category' enum.
    """

    is_lumber: BoolProperty(  # noqa: F821
        name="Is Praxova Material",
        description="Marks this object as Praxova-managed material",
        default=False,
    )
    category: EnumProperty(  # noqa: F821
        name="Category",
        description="Material category",
        items=[
            ('LUMBER', "Lumber", "Dimensional lumber or post"),
            ('SHEET',  "Sheet",  "Sheet good (plywood, OSB)"),
            ('PANEL',  "Panel",  "Panel (metal roofing or siding)"),
        ],
        default='LUMBER',
    )

    # --- Lumber-specific fields (used when category == 'LUMBER') ---
    nominal_size: StringProperty(  # noqa: F821
        name="Nominal Size",
        description='Nominal cross-section, e.g. "2x4" or "6x6"',
        default="",
    )
    length_in: FloatProperty(  # noqa: F821
        name="Length (inches)",
        description=(
            "Final cut length of this lumber piece in inches. For pieces "
            "used at full stock length (e.g. via add_lumber) this equals "
            "stock_length_in. For pieces cut down by a composite operator "
            "(e.g. studs from frame_wall) this is the cut dimension."
        ),
        default=0.0,
        precision=4,
    )
    stock_length_in: FloatProperty(  # noqa: F821
        name="Stock Length (inches)",
        description=(
            "Length of the purchased stock this piece is cut from, in "
            "inches. Drives the cut list's ORDER SUMMARY aggregation. "
            "Defaults to 0.0 for v0.3.x-era objects that pre-date this "
            "field; the cut list treats 0 as 'no explicit stock, treat as "
            "equal to length_in (no cut)'."
        ),
        default=0.0,
        precision=4,
    )

    # --- Sheet-specific fields (used when category == 'SHEET') ---
    sheet_material: EnumProperty(  # noqa: F821
        name="Sheet Material",
        items=[
            ('PLYWOOD', "Plywood", ""),
            ('OSB',     "OSB",     ""),
        ],
        default='PLYWOOD',
    )
    sheet_thickness_callout: StringProperty(  # noqa: F821
        name="Thickness Call-out",
        description='Nominal thickness call-out, e.g. "1/2" or "3/4"',
        default="",
    )
    sheet_size_key: StringProperty(  # noqa: F821
        name="Sheet Size",
        description='Sheet size key, e.g. "4x8"',
        default="",
    )

    # --- Panel-specific fields (used when category == 'PANEL') ---
    panel_material: EnumProperty(  # noqa: F821
        name="Panel Material",
        items=[
            ('METAL', "Metal", "Metal roofing or siding panel"),
        ],
        default='METAL',
    )
    panel_size_key: StringProperty(  # noqa: F821
        name="Panel Size",
        description='Panel size key, e.g. "36x8" (coverage width in inches x length in feet)',
        default="",
    )

    # --- Common fields ---
    orientation: EnumProperty(  # noqa: F821
        name="Orientation",
        description="Long-axis orientation",
        items=[
            ('VERTICAL',   "Vertical",   "Long axis along Z (stud / standing sheet)"),
            ('HORIZONTAL', "Horizontal", "Long axis along X (plate / flat sheet)"),
            ('ANGLED',     "Angled",     "Long axis along an arbitrary slope (truss top chord, web)"),
        ],
        default='VERTICAL',
    )
    cut_angle_start_deg: FloatProperty(  # noqa: F821
        name="Start Cut Angle (deg)",
        description=(
            "Cut angle at the 'start' end of the member (the x=0 end in "
            "the member's local frame), in degrees from a square cut. "
            "0.0 = square (perpendicular to the long axis). Magnitude "
            "only — the geometric orientation of the cut is determined "
            "by the member's role in its parent assembly. Used for "
            "truss top chords (plumb cuts at pitch angle), webs (web-"
            "to-chord cuts), and any future angle-cut piece. Defaults "
            "to 0.0 so existing v0.6.x lumber pieces stay square-cut "
            "without any migration."
        ),
        default=0.0,
        min=0.0,
        max=89.9,
        precision=3,
    )
    cut_angle_end_deg: FloatProperty(  # noqa: F821
        name="End Cut Angle (deg)",
        description=(
            "Cut angle at the 'end' end of the member (the x=length_in "
            "end in the member's local frame), in degrees from a square "
            "cut. See cut_angle_start_deg for full semantics."
        ),
        default=0.0,
        min=0.0,
        max=89.9,
        precision=3,
    )
    treated: BoolProperty(  # noqa: F821
        name="Pressure Treated",
        description="Order this piece as pressure-treated stock",
        default=False,
    )
    cutlist_label: StringProperty(  # noqa: F821
        name="Cut List Label",
        description="Denormalized label used for grouping in the cut list",
        default="",
    )


# ---------------------------------------------------------------------------
# Wall opening (v0.5)
# ---------------------------------------------------------------------------

class PraxovaWallOpening(bpy.types.PropertyGroup):
    """One door or window opening within a wall framed by frame_wall.

    Held in a CollectionProperty on PraxovaSceneProps. The frame_wall
    operator reads the collection and places king studs, jacks, headers,
    rough sills (windows), and cripples around each opening.

    Geometry convention: all dimensions and offsets are in inches, with
    x_offset_in measured from the wall's left edge (x=0) to the left edge
    of the rough opening, and sill_height_in measured from the bottom of
    the bottom plate stack (z=0 of the wall).
    """

    opening_type: EnumProperty(  # noqa: F821
        name="Opening Type",
        items=[
            ('DOOR',   "Door",   "Door opening - RO starts at bottom plate"),
            ('WINDOW', "Window", "Window opening - rough sill at sill_height_in"),
        ],
        default='DOOR',
    )
    x_offset_in: FloatProperty(  # noqa: F821
        name="X Offset (in)",
        description="Distance from wall left edge to left edge of rough opening",
        min=0.0,
        default=0.0,
        unit='LENGTH',
    )
    ro_width_in: FloatProperty(  # noqa: F821
        name="RO Width (in)",
        min=1.0,
        default=38.0,
        unit='LENGTH',
    )
    ro_height_in: FloatProperty(  # noqa: F821
        name="RO Height (in)",
        min=1.0,
        default=82.0,
        unit='LENGTH',
        description=(
            "Clear opening height between rough sill top (or bottom "
            "plate) and header bottom"
        ),
    )
    sill_height_in: FloatProperty(  # noqa: F821
        name="Sill Height (in)",
        min=0.0,
        default=36.0,
        unit='LENGTH',
        description=(
            "For windows: z-coord of rough sill top, measured from "
            "bottom of bottom plate. Ignored for doors."
        ),
    )
    header_nominal: EnumProperty(  # noqa: F821
        name="Header Size",
        items=_LUMBER_TYPE_ITEMS,
        default='2x4',
        description=(
            "Header lumber size. Defaults to wall nominal; upsize for "
            "real load spans per IRC R602.7."
        ),
    )
    jack_count: IntProperty(  # noqa: F821
        name="Jacks Per Side",
        min=1,
        max=3,
        default=1,
    )


# ---------------------------------------------------------------------------
# Per-wall props (v0.6)
# ---------------------------------------------------------------------------

class PraxovaWallProps(bpy.types.PropertyGroup):
    """Per-wall framing parameters, attached to every Object as PointerProperty.

    `is_wall == True` identifies a wall Empty (created by frame_wall). The
    remaining fields mirror the wall_* fields on PraxovaSceneProps exactly
    in shape and defaults — PraxovaSceneProps' versions live on as the
    "scratch / defaults" the Wall Framing tab edits when no wall Empty is
    active, and that frame_wall copies onto a new wall's props at create
    time. The CollectionProperty(type=PraxovaWallOpening) holds the
    wall's openings; v0.5's scene-level wall_openings collection serves
    the same scratch-defaults role.

    Per-wall storage is what enables v0.6's multi-wall workflow: each wall
    Empty remembers its own dimensions, openings, and OC spacing, so
    re-framing one wall in place doesn't disturb the others.
    """

    is_wall: BoolProperty(  # noqa: F821
        name="Is Praxova Wall",
        description="Marks this Object as a Praxova-managed wall Empty",
        default=False,
    )

    # --- Migrated from PraxovaSceneProps wall_* fields ---
    wall_length_in: FloatProperty(  # noqa: F821
        name="Wall Length (in)",
        description="Wall length along +X in inches",
        default=96.0,
        min=12.0,
        soft_max=1200.0,
        precision=2,
    )
    # v0.6.25: decimal-feet display proxy for wall_length_in. Inch
    # storage stays authoritative; this field is what the Wall Framing
    # tab binds for user input ("12.333" = 12' 4"). See module-level
    # _wall_length_ft_get/_set near the top of this file.
    wall_length_ft: FloatProperty(  # noqa: F821
        name="Wall Length",
        description="Wall length in feet (decimal). Example: 12.333 = 12' 4\"",
        unit='NONE',
        min=0.0,
        soft_min=1.0,
        soft_max=64.0,
        precision=3,
        get=_wall_length_ft_get,
        set=_wall_length_ft_set,
    )
    wall_height_in: FloatProperty(  # noqa: F821
        name="Wall Height (in)",
        description="Wall height (floor to top of top plate) in inches",
        default=96.0,
        min=12.0,
        soft_max=240.0,
        precision=2,
    )
    wall_nominal: EnumProperty(  # noqa: F821
        name="Stud Size",
        description="Dimensional lumber size used for studs and plates",
        items=_LUMBER_TYPE_ITEMS,
        default='2x4',
    )
    wall_spacing_oc_in: FloatProperty(  # noqa: F821
        name="Stud Spacing OC (in)",
        description="On-center stud spacing in inches (typically 16 or 24)",
        default=16.0,
        min=0.001,
        soft_max=48.0,
        precision=2,
    )
    wall_top_plate_count: IntProperty(  # noqa: F821
        name="Top Plate Count",
        description="Number of top plates (2 for load-bearing, 1 for partition)",
        default=2,
        min=1,
        max=4,
    )
    wall_bottom_plate_count: IntProperty(  # noqa: F821
        name="Bottom Plate Count",
        description="Number of bottom plates (typically 1)",
        default=1,
        min=1,
        max=4,
    )
    wall_openings: CollectionProperty(  # noqa: F821
        type=PraxovaWallOpening,
        name="Wall Openings",
    )
    wall_openings_active: IntProperty(  # noqa: F821
        name="Active Opening",
        default=0,
    )


# ---------------------------------------------------------------------------
# Joint + Level + Building (v0.6)
# ---------------------------------------------------------------------------

class PraxovaJoint(bpy.types.PropertyGroup):
    """One joint between two walls within a Level.

    v0.6.50 ships two joint_types: L_CORNER (two walls meet at 90° at
    their ends) and T_JOINT (one wall butts into the side of a through
    wall at a position along its length). IN_LINE_SPLICE (joining two
    walls end-to-end as if they were one continuous wall) remains
    deferred — distinct from v0.6.40's in-wall plate-splice feature.

    L_CORNER: Wall A is the MAIN wall (plates / corner-side studs
    mostly preserved); Wall B is the ABUTTING wall (plates shortened
    by A's stud thickness at the joint end). Top plate continuity is
    controlled by `extending_wall`: AUTO picks the LONGER wall (tie
    to A) per the residential convention that longer walls form the
    outside and shorter walls butt in.

    T_JOINT: wall_a is always the through wall (continuous plates);
    wall_b is always the abutting wall whose end butts into wall_a's
    side. `wall_a_position_in` gives wall_b's near-edge connection
    point along wall_a's length. `extending_wall` and `wall_a_end`
    are unused. `wall_a_position_in` is unused for L_CORNER joints.
    """

    joint_type: EnumProperty(  # noqa: F821
        name="Joint Type",
        items=[
            ('L_CORNER', "L Corner", "Two walls meet at 90 degrees at their ends"),
            ('T_JOINT',  "T Joint",  "One wall (wall_b) butts into the side of a through wall (wall_a) at a position along its length"),
        ],
        default='L_CORNER',
    )
    # v0.6.25: labels softened from "Wall A (main)" / "Wall B
    # (abutting)" — the main/abutting role is no longer derived from
    # wall_a/wall_b slot. It now follows resolve_extending_wall (see
    # templates.py). The Building tab's joint detail panel shows the
    # resolved MAIN as a live readout below the extending_wall
    # dropdown so users see which wall is currently MAIN.
    wall_a: bpy.props.PointerProperty(  # noqa: F821
        name="Wall A",
        type=bpy.types.Object,
        description=(
            "First wall in the joint. For L_CORNER: role (MAIN vs "
            "ABUTTING) depends on extending_wall resolution — see the "
            "Resolved MAIN readout below the extending_wall dropdown. "
            "For T_JOINT: wall_a is always the THROUGH wall (plates "
            "continue through the joint position; the abutting wall_b "
            "butts into wall_a's side at wall_a_position_in)."
        ),
    )
    wall_b: bpy.props.PointerProperty(  # noqa: F821
        name="Wall B",
        type=bpy.types.Object,
        description=(
            "Second wall in the joint. For L_CORNER: role (MAIN vs "
            "ABUTTING) depends on extending_wall resolution. For "
            "T_JOINT: wall_b is always the ABUTTING wall (its near "
            "end butts into wall_a's side at wall_a_position_in)."
        ),
    )
    wall_a_end: EnumProperty(  # noqa: F821
        name="Wall A end",
        items=[
            ('START', "Start", "End at local x=0"),
            ('END',   "End",   "End at local x=wall_length_in"),
        ],
        default='END',
    )
    wall_b_end: EnumProperty(  # noqa: F821
        name="Wall B end",
        items=[
            ('START', "Start", "End at local x=0"),
            ('END',   "End",   "End at local x=wall_length_in"),
        ],
        default='START',
    )
    wall_a_position_in: FloatProperty(  # noqa: F821
        name="Wall A position (in)",
        description=(
            "For T_JOINT joints only: wall_a-local x coordinate where "
            "wall_b's near edge connects. wall_b's footprint on wall_a "
            "spans [position, position + wt_b] where wt_b is wall_b's "
            "wall thickness (3.5\" for 2x4, 5.5\" for 2x6, etc). Must "
            "satisfy st_a <= position <= wall_a_length - wt_b - st_a "
            "so the two backing studs fit (st_a = wall_a's wall "
            "thickness). Ignored for L_CORNER joints."
        ),
        default=0.0,
        min=0.0,
        soft_max=1200.0,
        precision=2,
        unit='LENGTH',
    )
    corner_style: EnumProperty(  # noqa: F821
        name="Corner style",
        items=[
            ('AUTO',             "Auto (resolve from joint_type)", "Resolves to the Building's default L-corner style for L_CORNER, T_BACKING_STUDS for T_JOINT"),
            ('THREE_STUD',       "Three-stud",       "Three vertical studs forming a corner-post bundle (L_CORNER only)"),
            ('CALIFORNIA',       "California",       "End stud + one drywall backer rotated 90° flat for energy-efficient framing (L_CORNER only)"),
            ('LADDER_BLOCKING',  "Ladder blocking",  "End stud + horizontal drywall backing blocks; no vertical filler stud, maximum insulation cavity (L_CORNER only)"),
            ('T_BACKING_STUDS',  "T backing studs",  "Two backing studs on the through wall flanking the abutting wall's end-stud footprint (T_JOINT only)"),
        ],
        default='AUTO',
    )
    extending_wall: EnumProperty(  # noqa: F821
        name="Extending wall",
        items=[
            ('AUTO', "Auto (shorter wall)", "Shorter wall's cap plate extends across the corner"),
            ('A',    "Wall A (main)",       "Wall A's cap plate extends"),
            ('B',    "Wall B (abutting)",   "Wall B's cap plate extends"),
        ],
        default='AUTO',
    )


class PraxovaLevelProps(bpy.types.PropertyGroup):
    """Per-Level container props attached to every Object.

    A Level is a single story of a Building — walls in the same Level
    share a top-plate elevation and may be joined. `joints` lives here
    (rather than on individual walls) because joints relate two walls
    and naturally belong to their containing structure.
    """

    is_level: BoolProperty(  # noqa: F821
        name="Is Praxova Level",
        default=False,
    )
    level_index: IntProperty(  # noqa: F821
        name="Level Index",
        description="0 = ground, 1 = second, etc. v0.6 only frames one Level at a time",
        default=0,
        min=0,
    )
    level_height_in: FloatProperty(  # noqa: F821
        name="Level Height (in)",
        description="Floor-to-floor reference dimension for this Level",
        default=96.0,
        min=12.0,
        soft_max=240.0,
        precision=2,
    )
    joints: CollectionProperty(  # noqa: F821
        type=PraxovaJoint,
        name="Joints",
    )
    joints_active: IntProperty(  # noqa: F821
        name="Active Joint",
        default=0,
    )


class PraxovaBuildingProps(bpy.types.PropertyGroup):
    """Per-Building container props attached to every Object."""

    is_building: BoolProperty(  # noqa: F821
        name="Is Praxova Building",
        default=False,
    )
    default_corner_style: EnumProperty(  # noqa: F821
        name="Default corner style",
        description=(
            "L-corner style applied to joints with corner_style='AUTO'. "
            "T-joint joints with corner_style='AUTO' resolve to "
            "T_BACKING_STUDS unconditionally (a sibling default_t_style "
            "field will be added when a second T-joint style ships)."
        ),
        items=[
            ('THREE_STUD',      "Three-stud",      "Three vertical studs forming a corner-post bundle"),
            ('CALIFORNIA',      "California",      "End stud + one drywall backer rotated 90° flat for energy-efficient framing"),
            ('LADDER_BLOCKING', "Ladder blocking", "End stud + horizontal drywall backing blocks; no vertical filler stud, maximum insulation cavity"),
        ],
        default='THREE_STUD',
    )


# ---------------------------------------------------------------------------
# Per-truss props (v0.7)
# ---------------------------------------------------------------------------

class PraxovaTrussProps(bpy.types.PropertyGroup):
    """Per-truss marker, attached to every Object as PointerProperty.

    `is_truss == True` identifies a truss Empty (created by frame_roof,
    one per generated truss as a child of the Roof Empty). v0.7.0 carries
    only the marker — all truss design parameters live on the parent
    Roof's PraxovaRoofProps. v0.7.50 adds per-truss variation fields
    here for scissor / attic / room-in-attic styles where individual
    trusses in the same Roof can differ.

    The early-stage marker hook avoids a data-model migration in
    v0.7.50: the PropertyGroup is already attached to Object, so adding
    per-truss fields then is a pure additive change.
    """

    is_truss: BoolProperty(  # noqa: F821
        name="Is Praxova Truss",
        description="Marks this Object as a Praxova-managed truss Empty",
        default=False,
    )


# ---------------------------------------------------------------------------
# Roof props (v0.7)
# ---------------------------------------------------------------------------

class PraxovaRoofProps(bpy.types.PropertyGroup):
    """Roof design parameters, attached to every Object as PointerProperty.

    `is_roof == True` identifies a Roof Empty (created by add_roof, parented
    under a Level). Carries the full Fink truss design spec for v0.7.0:
    bearing walls (PointerProperty pair driving span), pitch (enum + custom
    rise), eave overhang, heel height, member nominals, and OC spacing.

    The Roof Empty's world position is decorative — frame_roof computes
    each truss's world placement from the bearing walls' world transforms,
    not from the Roof Empty's position. Moving the Roof Empty in the
    viewport has no geometric effect; moving a bearing wall does.

    Single source of truth for the truss layout: all six v0.7.0
    templates.py helpers (resolve_pitch_ratio, compute_bearing_wall_geometry,
    compute_truss_layout, truss_member_lengths_and_angles,
    compute_truss_placements, validate_roof) read directly off a
    PraxovaRoofProps instance and the parent Level's children.

    v0.7.50 extends truss_type to add KING_POST / QUEEN_POST / SCISSOR /
    ATTIC / MONO_PITCH; v0.7.60 may add rake_overhang_in and gable-end
    truss flags; v0.7.70 may convert truss_type to a richer structure for
    Gambrel composite roofs. Keep the field set minimal in v0.7.0 to keep
    those extensions clean.
    """

    is_roof: BoolProperty(  # noqa: F821
        name="Is Praxova Roof",
        description="Marks this Object as a Praxova-managed Roof Empty",
        default=False,
    )

    # --- Truss type ---
    truss_type: EnumProperty(  # noqa: F821
        name="Truss Type",
        description="Truss geometry family (v0.7.0 supports Fink only)",
        items=[
            ('FINK', "Fink", "Standard W-web Fink truss (TPI/SBCA simple-symmetric)"),
        ],
        default='FINK',
    )

    # --- Bearing walls (drive span and orientation) ---
    bearing_wall_a: PointerProperty(  # noqa: F821
        name="Bearing Wall A",
        description="One of the two parallel walls the trusses bear on",
        type=bpy.types.Object,
    )
    bearing_wall_b: PointerProperty(  # noqa: F821
        name="Bearing Wall B",
        description="The other bearing wall (parallel to A, same length and height)",
        type=bpy.types.Object,
    )

    # --- Pitch ---
    pitch: EnumProperty(  # noqa: F821
        name="Pitch",
        description="Roof pitch expressed as rise/run (run fixed at 12)",
        items=[
            ('P_3_12',  "3/12",   "3\" rise per 12\" run (low slope)"),
            ('P_4_12',  "4/12",   ""),
            ('P_5_12',  "5/12",   ""),
            ('P_6_12',  "6/12",   "Common residential pitch"),
            ('P_7_12',  "7/12",   ""),
            ('P_8_12',  "8/12",   ""),
            ('P_9_12',  "9/12",   ""),
            ('P_10_12', "10/12",  ""),
            ('P_12_12', "12/12",  "45° / steep gable"),
            ('CUSTOM',  "Custom", "Use pitch_rise_in (run fixed at 12)"),
        ],
        default='P_6_12',
    )
    pitch_rise_in: FloatProperty(  # noqa: F821
        name="Custom Pitch Rise (in)",
        description=(
            "Rise in inches per 12-inch run. Used only when pitch == "
            "'CUSTOM'. Carpenter-format: a 6/12 pitch is 6.0 here."
        ),
        default=6.0,
        min=1.0,
        max=24.0,
        precision=2,
    )

    # --- Eave detail ---
    eave_overhang_in: FloatProperty(  # noqa: F821
        name="Eave Overhang (in)",
        description=(
            "Horizontal projection of the top chord past the bearing "
            "wall's exterior face. 0 = Monopoly-style flush eave. "
            "Rake overhang (on the gable sides) deferred to v0.7.60."
        ),
        default=12.0,
        min=0.0,
        max=48.0,
        precision=2,
    )
    heel_height_in: FloatProperty(  # noqa: F821
        name="Heel Height (in)",
        description=(
            "Vertical height of the heel block at each bearing point. "
            "0 = standard heel (top chord meets bottom chord directly). "
            ">0 = energy heel for R-49+ insulation over the wall — "
            "typical values 12\" to 16\"."
        ),
        default=0.0,
        min=0.0,
        max=24.0,
        precision=2,
    )

    # --- Member nominals ---
    top_chord_nominal: EnumProperty(  # noqa: F821
        name="Top Chord Nominal",
        description="Dimensional lumber size for the top chords",
        items=_LUMBER_TYPE_ITEMS,
        default='2x6',
    )
    bottom_chord_nominal: EnumProperty(  # noqa: F821
        name="Bottom Chord Nominal",
        description="Dimensional lumber size for the bottom chord",
        items=_LUMBER_TYPE_ITEMS,
        default='2x6',
    )
    web_nominal: EnumProperty(  # noqa: F821
        name="Web Nominal",
        description="Dimensional lumber size for the web members",
        items=_LUMBER_TYPE_ITEMS,
        default='2x4',
    )

    # --- Spacing ---
    oc_spacing_in: EnumProperty(  # noqa: F821
        name="Truss OC Spacing",
        description="On-center spacing between adjacent trusses",
        items=[
            ('12',   "12\"",   "12 inches"),
            ('16',   "16\"",   "16 inches"),
            ('19.2', "19.2\"", "19.2 inches (engineered-lumber spacing)"),
            ('24',   "24\"",   "24 inches (typical for trusses)"),
        ],
        default='24',
    )


# ---------------------------------------------------------------------------
# Scene state
# ---------------------------------------------------------------------------

def _post_frame_annotations() -> dict:
    """Build one Blender property per post_frame.FIELDS entry."""
    out = {"is_post_frame": BoolProperty(
        name="Is Praxova Post Frame",
        description="Marks this Object as a post-frame building container",
        default=False,
    ), "is_piece": BoolProperty(
        name="Is Generated Piece",
        description="Generated by a post-frame building; replaced on rebuild",
        default=False,
    )}
    for key, spec in post_frame.FIELDS.items():
        default = spec[0]
        label = key.removesuffix("_in").replace("_", " ").title()
        if isinstance(default, bool):
            out[key] = BoolProperty(name=label, default=default)
        elif isinstance(default, str):
            out[key] = EnumProperty(
                name=label, items=[(c, c, "") for c in spec[1]],
                default=default)
        elif isinstance(default, int):
            out[key] = IntProperty(
                name=label, default=default, min=spec[1], max=spec[2])
        else:
            out[key] = FloatProperty(
                name=f"{label} (in)", default=default,
                min=spec[1], max=spec[2], precision=2)
    return out


# Generated from post_frame.FIELDS so defaults and ranges live in one place.
PraxovaPostFrameProps = type(
    "PraxovaPostFrameProps", (bpy.types.PropertyGroup,),
    {"__annotations__": _post_frame_annotations(),
     "__module__": __name__,
     "__doc__": "Mono-slope post-frame building settings (see post_frame.py)."},
)


class PraxovaSceneProps(bpy.types.PropertyGroup):
    """Scene-level UI state for the N-panel.

    Holds OC duplicator state, fill state, MCP bridge port, and v0.6
    Building/Level active-selection pointers. Also holds the wall_*
    fields which, since v0.6, serve as SCRATCH / DEFAULTS for newly-
    created walls — the active wall's own PraxovaWallProps is the
    authoritative storage. The Wall Framing tab edits whichever is
    appropriate per context (active wall vs scratch).
    """

    # --- OC duplicator (existing) ---
    spacing_in: FloatProperty(  # noqa: F821
        name="Spacing (in)",
        description="On-center spacing in inches",
        default=16.0,
        min=0.001,
        soft_max=48.0,
        precision=2,
    )
    count: IntProperty(  # noqa: F821
        name="Count",
        description="Number of duplicates to create",
        default=5,
        min=1,
        max=500,
    )
    direction: EnumProperty(  # noqa: F821
        name="Direction",
        description="Duplicate along positive (right) or negative (left) local X",
        items=[
            ('RIGHT', "Right", "Duplicate along +local X"),
            ('LEFT',  "Left",  "Duplicate along -local X"),
        ],
        default='RIGHT',
    )

    # --- Fill / edge-to-edge duplicator (v0.3.3) ---
    # fill_span_in is a UI helper; its update callback recomputes fill_count
    # from the active object's width. The operator uses fill_count directly,
    # so editing fill_count is the authoritative override.
    fill_span_in: FloatProperty(  # noqa: F821
        name="Fill Length (in)",
        description="Target span to cover. Auto-computes Fill Count from "
                    "the active object's width. Edit Fill Count after to "
                    "override the auto-computed value.",
        default=192.0,  # 16 ft - common wall span
        min=1.0,
        soft_max=1200.0,  # 100 ft soft cap
        precision=2,
        update=_on_fill_span_change,
    )
    # v0.6.25: decimal-feet display proxy for fill_span_in. Setting
    # this goes through fill_span_in's update callback, so the auto
    # fill_count recompute still fires.
    fill_span_ft: FloatProperty(  # noqa: F821
        name="Fill Length",
        description="Fill length in feet (decimal). Example: 16.0 = 16'",
        unit='NONE',
        min=0.0,
        soft_min=1.0,
        soft_max=100.0,
        precision=3,
        get=_fill_span_ft_get,
        set=_fill_span_ft_set,
    )
    fill_count: IntProperty(  # noqa: F821
        name="Fill Count",
        description="Number of edge-to-edge duplicates to create",
        default=4,  # 16ft / 48" = 4 for a 4x8 sheet
        min=1,
        max=500,
    )
    fill_direction: EnumProperty(  # noqa: F821
        name="Fill Direction",
        description="Duplicate edge-to-edge along +local Y (forward) or -local Y (back)",
        items=[
            ('FORWARD', "Forward", "Duplicate along +local Y"),
            ('BACK',    "Back",    "Duplicate along -local Y"),
        ],
        default='FORWARD',
    )

    # --- Wall framing (v0.4) ---
    # Drives the frame_wall composite operator. Geometry convention: the
    # bottom-front-left corner of the framed wall lands at world origin
    # (an Empty parent at that position); the user transforms the parent
    # afterward to place the wall in the larger model. Cross-field
    # validation (height must leave room for at least some stud given the
    # plate stack) lives in the operator's execute(), not here, because
    # PropertyGroup bounds can't reference other fields.
    wall_length_in: FloatProperty(  # noqa: F821
        name="Wall Length (in)",
        description="Wall length along +X in inches",
        default=96.0,  # 8 ft
        min=12.0,
        soft_max=1200.0,  # 100 ft soft cap
        precision=2,
    )
    # v0.6.25: decimal-feet display proxy. See PraxovaWallProps'
    # wall_length_ft for the same pattern on a per-wall basis.
    wall_length_ft: FloatProperty(  # noqa: F821
        name="Wall Length",
        description="Wall length in feet (decimal). Example: 12.333 = 12' 4\"",
        unit='NONE',
        min=0.0,
        soft_min=1.0,
        soft_max=64.0,
        precision=3,
        get=_wall_length_ft_get,
        set=_wall_length_ft_set,
    )
    wall_height_in: FloatProperty(  # noqa: F821
        name="Wall Height (in)",
        description="Wall height (floor to top of top plate) in inches",
        default=96.0,  # 8 ft
        min=12.0,
        soft_max=240.0,  # 20 ft soft cap (high-ceiling great room)
        precision=2,
    )
    # wall_nominal items come from the module-level _LUMBER_TYPE_ITEMS
    # list so the dropdown stays in sync with templates.LUMBER_TYPES.
    # PraxovaWallOpening.header_nominal (v0.5) shares the same list -
    # one source of truth. The dict's small-to-large insertion order is
    # preserved (Python 3.7+), matching the existing Add menu order.
    wall_nominal: EnumProperty(  # noqa: F821
        name="Stud Size",
        description="Dimensional lumber size used for studs and plates",
        items=_LUMBER_TYPE_ITEMS,
        default='2x4',
    )
    wall_spacing_oc_in: FloatProperty(  # noqa: F821
        name="Stud Spacing OC (in)",
        description="On-center stud spacing in inches (typically 16 or 24)",
        default=16.0,
        min=0.001,
        soft_max=48.0,
        precision=2,
    )
    wall_top_plate_count: IntProperty(  # noqa: F821
        name="Top Plate Count",
        description="Number of top plates (2 for load-bearing, 1 for partition)",
        default=2,
        min=1,
        max=4,
    )
    wall_bottom_plate_count: IntProperty(  # noqa: F821
        name="Bottom Plate Count",
        description="Number of bottom plates (typically 1)",
        default=1,
        min=1,
        max=4,
    )

    # --- Wall openings (v0.5) ---
    # CollectionProperty of PraxovaWallOpening — each entry describes one
    # door or window opening within the wall. The frame_wall operator
    # iterates this list and places king studs, jacks, headers, rough
    # sills, and cripples per the geometry of each opening. The active
    # index drives the N-panel's UIList selection so the detail panel
    # below the list shows the highlighted opening's fields. Because
    # CollectionProperty(type=...) references PraxovaWallOpening, that
    # class MUST register before this one in __init__.register().
    wall_openings: CollectionProperty(  # noqa: F821
        type=PraxovaWallOpening,
        name="Wall Openings",
    )
    wall_openings_active: IntProperty(  # noqa: F821
        name="Active Opening",
        default=0,
    )

    # --- v0.6: active Building / Level selection ---
    # User's current selection in the Building tab. Set by add_building /
    # add_level operators on creation, by UI dropdowns afterward, and by
    # the Building tab's "select in viewport" affordances. frame_building
    # reads active_level to know which Level's walls to orchestrate.
    # PointerProperty(type=Object) is the cleanest fit — rename-safe via
    # datablock pointers, survives object deletion as None.
    active_building: bpy.props.PointerProperty(  # noqa: F821
        name="Active Building",
        type=bpy.types.Object,
        description="The Building Empty currently selected for editing",
    )
    active_level: bpy.props.PointerProperty(  # noqa: F821
        name="Active Level",
        type=bpy.types.Object,
        description="The Level Empty currently selected for framing",
    )

    # --- v0.3: MCP bridge ---
    # The bridge running-state is intentionally NOT a PropertyGroup field;
    # it's transient process state and lives in server/bridge.py. Only the
    # user-configured port lives here, since it's a UI input.
    bridge_port: IntProperty(  # noqa: F821
        name="Bridge Port",
        description="TCP port for the local MCP bridge (127.0.0.1 only)",
        default=9876,
        min=1024,
        max=65535,
    )
