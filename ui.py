"""Menus and N-panel for Praxova Framing."""

import math

import bpy

from . import ops_post_frame, post_frame, templates
from . import server as _server  # v0.3: bridge state for the MCP Bridge subpanel


def _fmt_ft_in(inches: float) -> str:
    """Format inches as feet-inches for a carpenter-eye readout, e.g.
    144.0 -> "12' 0.0\"". Used by the v0.7 Roof Framing tab's span /
    peak height / top chord readouts. Kept local to ui.py — same
    pattern the Building tab's wall_a_position_in readout inlines."""
    feet_whole = int(inches // 12)
    inches_rem = inches - feet_whole * 12
    return f"{feet_whole}' {inches_rem:.1f}\""


# ===========================================================================
# Add menu - top-level submenu and per-size submenus
# ===========================================================================

class PRAXOVA_MT_add_lumber_submenu(bpy.types.Menu):
    """Top-level Praxova submenu under the 3D View Add menu.

    Lists per-size submenus for lumber, then the Sheets and Panels submenus.
    """

    bl_idname = "PRAXOVA_MT_add_lumber_submenu"
    bl_label = "Praxova Lumber"

    def draw(self, context):
        layout = self.layout
        for nominal in templates.LUMBER_TYPES:
            safe = nominal.replace('x', '_')
            layout.menu(f"PRAXOVA_MT_lumber_{safe}", text=nominal)
        layout.separator()
        layout.menu(PRAXOVA_MT_sheets_submenu.bl_idname, text="Sheets")
        layout.menu(PRAXOVA_MT_panels_submenu.bl_idname, text="Panels")


class PRAXOVA_MT_sheets_submenu(bpy.types.Menu):
    """Sheet goods submenu: plywood and OSB at 1/2" and 3/4", V and H."""

    bl_idname = "PRAXOVA_MT_sheets_submenu"
    bl_label = "Sheets"

    def draw(self, context):
        layout = self.layout

        row = layout.row()

        # --- Vertical column ---
        col = row.column()
        col.label(text="Vertical", icon='EMPTY_SINGLE_ARROW')
        for material, thickness in _sheet_combinations():
            mat_label = templates.SHEET_MATERIAL_LABELS[material]
            op = col.operator(
                "praxova.add_sheet",
                text=f'{thickness}" {mat_label} 4x8',
            )
            op.material = material
            op.thickness = thickness
            op.size = '4x8'
            op.orientation = 'VERTICAL'

        # --- Horizontal column ---
        col = row.column()
        col.label(text="Horizontal", icon='EMPTY_ARROWS')
        for material, thickness in _sheet_combinations():
            mat_label = templates.SHEET_MATERIAL_LABELS[material]
            op = col.operator(
                "praxova.add_sheet",
                text=f'{thickness}" {mat_label} 4x8',
            )
            op.material = material
            op.thickness = thickness
            op.size = '4x8'
            op.orientation = 'HORIZONTAL'


class PRAXOVA_MT_panels_submenu(bpy.types.Menu):
    """Panel submenu: metal roofing/siding panels, V and H."""

    bl_idname = "PRAXOVA_MT_panels_submenu"
    bl_label = "Panels"

    def draw(self, context):
        layout = self.layout

        row = layout.row()

        # --- Vertical column ---
        col = row.column()
        col.label(text="Vertical", icon='EMPTY_SINGLE_ARROW')
        for material, size_key in _panel_combinations():
            mat_label = templates.PANEL_MATERIAL_LABELS[material]
            width_str, length_str = size_key.split('x')
            display = f'{mat_label} {width_str}" x {length_str}\''
            op = col.operator("praxova.add_panel", text=display)
            op.material = material
            op.size = size_key
            op.orientation = 'VERTICAL'

        # --- Horizontal column ---
        col = row.column()
        col.label(text="Horizontal", icon='EMPTY_ARROWS')
        for material, size_key in _panel_combinations():
            mat_label = templates.PANEL_MATERIAL_LABELS[material]
            width_str, length_str = size_key.split('x')
            display = f'{mat_label} {width_str}" x {length_str}\''
            op = col.operator("praxova.add_panel", text=display)
            op.material = material
            op.size = size_key
            op.orientation = 'HORIZONTAL'


def _sheet_combinations() -> list[tuple[str, str]]:
    """Stable ordering of (material, thickness_callout) for menu display."""
    out = []
    for material in ("PLYWOOD", "OSB"):
        for thickness in ("1/2", "3/4"):
            if (material, thickness) in templates.SHEET_THICKNESS_ACTUAL:
                out.append((material, thickness))
    return out


def _panel_combinations() -> list[tuple[str, str]]:
    """Stable ordering of (material, size_key) for panel menu display."""
    out = []
    for material in ("METAL",):
        for size_key in templates.PANEL_SIZES:
            out.append((material, size_key))
    return out


def create_size_menu_classes() -> list[type]:
    """Generate one Menu class per lumber size.

    Each class lists every available length in two columns: Vertical and
    Horizontal. Returned classes are registered alongside the static UI
    classes in __init__.register().
    """
    classes: list[type] = []

    for nominal in templates.LUMBER_TYPES:
        safe = nominal.replace('x', '_')
        idname = f"PRAXOVA_MT_lumber_{safe}"

        def _make_draw(nom: str):
            def draw(self, context):
                layout = self.layout
                lengths = templates.LENGTHS_BY_TYPE.get(nom, [])

                row = layout.row()

                col = row.column()
                col.label(text="Vertical", icon='EMPTY_SINGLE_ARROW')
                for L in lengths:
                    op = col.operator(
                        "praxova.add_lumber",
                        text=f"{nom} x {L}'",
                    )
                    op.nominal = nom
                    op.length_ft = L
                    op.orientation = 'VERTICAL'

                col = row.column()
                col.label(text="Horizontal", icon='EMPTY_ARROWS')
                for L in lengths:
                    op = col.operator(
                        "praxova.add_lumber",
                        text=f"{nom} x {L}'",
                    )
                    op.nominal = nom
                    op.length_ft = L
                    op.orientation = 'HORIZONTAL'
            return draw

        cls = type(
            idname,
            (bpy.types.Menu,),
            {
                "bl_idname": idname,
                "bl_label": nominal,
                "draw": _make_draw(nominal),
            },
        )
        classes.append(cls)

    return classes


def add_to_add_menu(self, context):
    """Append our submenu to the 3D Viewport's Add menu."""
    self.layout.separator()
    self.layout.menu(
        PRAXOVA_MT_add_lumber_submenu.bl_idname,
        icon='MESH_CUBE',
    )


# ===========================================================================
# Wall framing source resolution (v0.6)
# ===========================================================================

def _get_wall_source(context, active=None):
    """Return the PropertyGroup the Wall Framing tab should edit right now.

    v0.6 introduced per-wall PraxovaWallProps storage. When the active
    object is a Praxova-managed wall Empty (praxova_wall.is_wall == True),
    the tab edits that wall's own props — changes take effect on the
    next Frame Wall (which re-frames in place). Otherwise the tab edits
    the scene-level scratch on PraxovaSceneProps, and the next Frame
    Wall creates a new wall Empty from those values.

    Both PropertyGroups carry the same wall_* and wall_openings field
    shape, so callers can read uniformly off the returned `source`.

    Callers that need to gate UI on whether an active wall was resolved
    should pass `active` explicitly (the same value they'll use for the
    UI gate), to avoid a race where context.active_object returns
    different values across two reads within one draw call — observed
    in v0.6.0 when deleting the active object triggers a redraw whose
    two reads straddle Blender's context update.
    """
    if active is None:
        active = context.active_object
    if (active is not None
            and getattr(active, 'praxova_wall', None) is not None
            and active.praxova_wall.is_wall):
        return active.praxova_wall
    return context.scene.praxova_framing


# ===========================================================================
# Openings UIList + operators (v0.5)
# ===========================================================================

class PRAXOVA_UL_openings(bpy.types.UIList):
    """UIList row renderer for PraxovaSceneProps.wall_openings.

    Each row shows the opening type (Door/Win), x-offset, and rough-
    opening WxH at a glance. The Add Door / Add Window buttons next to
    the list create new rows; the icons next to each row come from
    here via item.opening_type.
    """

    def draw_item(self, context, layout, data, item, icon,
                  active_data, active_propname, index):
        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            type_short = "Door" if item.opening_type == 'DOOR' else "Win"
            icon_id = (
                'MESH_PLANE' if item.opening_type == 'DOOR'
                else 'OUTLINER_OB_LATTICE'
            )
            layout.label(
                text=(
                    f"{type_short}  x={item.x_offset_in:.1f}\"  "
                    f"{item.ro_width_in:.0f}×{item.ro_height_in:.0f}\""
                ),
                icon=icon_id,
            )
        elif self.layout_type == 'GRID':
            layout.alignment = 'CENTER'
            layout.label(text="D" if item.opening_type == 'DOOR' else "W")


class PRAXOVA_OT_add_door(bpy.types.Operator):
    """Append a door opening with standard 38" x 82" RO defaults."""

    bl_idname = "praxova.add_door"
    bl_label = "Add Door"
    bl_description = "Append a door opening with standard 38\" x 82\" RO defaults"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        # v0.6: target the active wall's openings if a wall is active,
        # else scratch on the scene. Both PropertyGroups expose the same
        # wall_openings / wall_openings_active fields.
        target = _get_wall_source(context)
        new = target.wall_openings.add()
        new.opening_type = 'DOOR'
        new.ro_width_in = 38.0
        new.ro_height_in = 82.0
        new.sill_height_in = 0.0
        new.header_nominal = target.wall_nominal
        new.jack_count = templates.recommend_jack_count(38.0)
        templates.redistribute_openings_evenly(
            target.wall_openings, target.wall_length_in,
        )
        target.wall_openings_active = len(target.wall_openings) - 1
        return {'FINISHED'}


class PRAXOVA_OT_add_window(bpy.types.Operator):
    """Append a window opening with standard 36" x 48" RO and 36" sill."""

    bl_idname = "praxova.add_window"
    bl_label = "Add Window"
    bl_description = (
        "Append a window opening with standard 36\" x 48\" RO at 36\" sill"
    )
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        # v0.6: target the active wall's openings if a wall is active,
        # else scratch on the scene.
        target = _get_wall_source(context)
        new = target.wall_openings.add()
        new.opening_type = 'WINDOW'
        new.ro_width_in = 36.0
        new.ro_height_in = 48.0
        new.sill_height_in = 36.0
        new.header_nominal = target.wall_nominal
        new.jack_count = templates.recommend_jack_count(36.0)
        templates.redistribute_openings_evenly(
            target.wall_openings, target.wall_length_in,
        )
        target.wall_openings_active = len(target.wall_openings) - 1
        return {'FINISHED'}


class PRAXOVA_OT_remove_opening(bpy.types.Operator):
    """Remove the active opening from the list."""

    bl_idname = "praxova.remove_opening"
    bl_label = "Remove Opening"
    bl_description = "Remove the active opening from the list"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        # v0.6: poll based on the current edit target (active wall or scratch).
        return len(_get_wall_source(context).wall_openings) > 0

    def execute(self, context):
        target = _get_wall_source(context)
        idx = target.wall_openings_active
        target.wall_openings.remove(idx)
        target.wall_openings_active = max(
            0, min(idx, len(target.wall_openings) - 1),
        )
        return {'FINISHED'}


class PRAXOVA_OT_distribute_openings(bpy.types.Operator):
    """Reset all opening x-offsets to evenly-spaced layout."""

    bl_idname = "praxova.distribute_openings"
    bl_label = "Distribute Evenly"
    bl_description = "Reset all opening x-offsets to evenly-spaced layout"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return len(_get_wall_source(context).wall_openings) > 0

    def execute(self, context):
        target = _get_wall_source(context)
        templates.redistribute_openings_evenly(
            target.wall_openings, target.wall_length_in,
        )
        return {'FINISHED'}


# ===========================================================================
# N-panel
# ===========================================================================

# OC spacing presets. (display_label, value_in_inches).
# Stud/joist spacing in inches on row 1; post spacing in feet on row 2.
# The underlying field is always inches, so 8' stores as 96.0.
_OC_PRESETS_INCHES: tuple[tuple[str, float], ...] = (
    ('12"',   12.0),
    ('16"',   16.0),
    ('19.2"', 19.2),
    ('24"',   24.0),
)
_OC_PRESETS_FEET: tuple[tuple[str, float], ...] = (
    ("8'",  96.0),
    ("10'", 120.0),
)

# Fill preset spans in feet (stored as inches). Used by the v0.3.3 Fill
# Edge-to-Edge duplicator. Six entries laid out in two rows of three so
# the buttons don't get cramped at the N-panel's default width.
_FILL_PRESETS_FEET: tuple[tuple[str, float], ...] = (
    ("8'",  96.0),
    ("12'", 144.0),
    ("16'", 192.0),
    ("20'", 240.0),
    ("24'", 288.0),
    ("32'", 384.0),
)


class PRAXOVA_PT_wall_framing(bpy.types.Panel):
    """Wall Framing panel — original v0.5 single-wall tab, made context-
    sensitive in v0.6.

    Class renamed from PRAXOVA_PT_main_panel for clarity once the
    Building tab arrives alongside it; bl_idname is deliberately kept
    at the v0.5 string so Blender's per-panel UI state (collapse,
    pinning) carries over from existing .blends.
    """

    bl_idname = "PRAXOVA_PT_main_panel"
    bl_label = "Wall Framing"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Praxova"

    def draw(self, context):
        layout = self.layout
        scn = context.scene.praxova_framing
        # v0.6.2 NoneType fix: cache context.active_object ONCE for the
        # duration of this draw and thread the same value through every
        # consumer below (Fill section's source check, Wall Framing's
        # source resolver + "Editing wall:" gate, Active Material
        # readout). Avoids a race where two reads within the same draw
        # call straddled Blender's mid-draw context update — deleting
        # the active object while this panel was visible crashed at
        # active_obj.name when the resolver saw the wall Empty but the
        # second read returned None.
        active_obj = context.active_object

        # --- Scene units check ---
        units = context.scene.unit_settings
        if units.system != 'IMPERIAL' or units.length_unit != 'INCHES':
            box = layout.box()
            box.label(text="Scene not set to imperial", icon='ERROR')
            # v0.6.25: custom imperial-unit icon (resources/imperial-
            # unit.png loaded into the praxova preview collection in
            # __init__.register_icons). Fall back to the built-in
            # SETTINGS icon if get_icon_id returns 0 (e.g. icon
            # collection not loaded — module reload edge case).
            from . import get_icon_id
            icon_id = get_icon_id("imperial_unit")
            if icon_id:
                box.operator(
                    "praxova.set_imperial_units",
                    icon_value=icon_id,
                )
            else:
                box.operator(
                    "praxova.set_imperial_units",
                    icon='SETTINGS',
                )

        # --- OC duplication ---
        box = layout.box()
        box.label(text="On-Center Duplicate", icon='MOD_ARRAY')

        # Row 1: stud/joist spacing in inches.
        row = box.row(align=True)
        for label, spacing_in in _OC_PRESETS_INCHES:
            op = row.operator("praxova.set_spacing", text=label)
            op.spacing = spacing_in

        # Row 2: post/timber spacing in feet (stored as inches).
        row = box.row(align=True)
        for label, spacing_in in _OC_PRESETS_FEET:
            op = row.operator("praxova.set_spacing", text=label)
            op.spacing = spacing_in

        box.prop(scn, "spacing_in")
        box.prop(scn, "count")

        row = box.row(align=True)
        row.prop(scn, "direction", expand=True)

        box.operator("praxova.duplicate_oc", icon='MOD_ARRAY')

        # --- Fill (edge-to-edge, v0.3.3) ---
        # Sister section to OC Duplicate above, but stepping along local Y
        # by the source's own width. Sheets and panels only - lumber is
        # refused by the operator with a pointer back to OC Duplicate.
        box = layout.box()
        box.label(text="Fill Edge-to-Edge", icon='SEQ_STRIP_DUPLICATE')

        # Status line - confirms what the operator will fill from, plus the
        # exact width that the spacing will use. When nothing compatible is
        # active, a hint replaces it (the operator will still error out on
        # click; this hint just front-loads the obvious case).
        fillable = (
            active_obj is not None
            and active_obj.praxova_lumber.is_lumber
            and active_obj.praxova_lumber.category in {'SHEET', 'PANEL'}
        )
        if fillable:
            width_in = templates.fill_axis_width_in(active_obj)
            box.label(
                text=f"Source: {active_obj.praxova_lumber.cutlist_label}  ({width_in:g}\" wide)",
                icon='OBJECT_DATA',
            )
        else:
            box.label(text="Select a sheet or panel", icon='INFO')

        # Preset distance buttons (two rows of three).
        # Clicking a preset fires praxova.set_fill_span which writes the
        # value into fill_span_in. That field's update callback then
        # recomputes fill_count from the active object's width.
        row = box.row(align=True)
        for label, span_in in _FILL_PRESETS_FEET[:3]:
            op = row.operator("praxova.set_fill_span", text=label)
            op.span = span_in
        row = box.row(align=True)
        for label, span_in in _FILL_PRESETS_FEET[3:]:
            op = row.operator("praxova.set_fill_span", text=label)
            op.span = span_in

        # v0.6.25: feet display via the derived fill_span_ft proxy.
        # Inch storage stays canonical for downstream consumers.
        box.prop(scn, "fill_span_ft")
        # Live carpenter-format readout — recomputes every redraw so
        # nudging the slider updates the feet+inches display in real
        # time. scale_y < 1 keeps the readout visually subordinate to
        # the editable field above.
        feet_whole = int(scn.fill_span_ft)
        inches_frac = (scn.fill_span_ft - feet_whole) * 12.0
        sub = box.column(align=True)
        sub.scale_y = 0.7
        sub.label(text=f"= {feet_whole}' {inches_frac:.1f}\"", icon='INFO')
        box.prop(scn, "fill_count")

        row = box.row(align=True)
        row.prop(scn, "fill_direction", expand=True)

        # Fill button reuses MOD_ARRAY for visual parity with OC's button
        # since both are array-style operations.
        box.operator("praxova.duplicate_e2e", icon='MOD_ARRAY', text="Fill")

        # --- Wall framing (v0.4 / v0.5 / v0.6) ---
        # Composite operator: places plates and studs (and v0.5 opening
        # pieces) parented to an Empty. v0.6 makes the tab context-
        # sensitive — when a Praxova wall Empty is active, the tab edits
        # that wall's own PraxovaWallProps (so its values persist across
        # Blender sessions and Frame Wall re-frames it in place); when
        # nothing relevant is active, the tab edits the scene-level
        # scratch on PraxovaSceneProps (Frame Wall then creates a new
        # wall from those values). The `source` resolver returns whichever
        # is correct for the current selection.
        box = layout.box()
        box.label(text="Wall Framing", icon='MOD_BUILD')

        # Pass the cached active_obj into _get_wall_source so the
        # resolver and the gate below share one consistent read of
        # context.active_object — see the v0.6.2 NoneType fix comment
        # at the top of draw().
        source = _get_wall_source(context, active=active_obj)
        is_active_wall = source is not scn
        if is_active_wall:
            box.label(
                text=f"Editing wall: {active_obj.name}",
                icon='OBJECT_DATA',
            )
        else:
            box.label(
                text="Editing scratch (creates new wall on Frame Wall)",
                icon='OBJECT_DATAMODE',
            )

        # v0.6.25: feet display via the derived wall_length_ft proxy
        # (works for both scratch and per-wall source). Inch storage
        # stays canonical for ops_frame and the bridge handlers.
        box.prop(source, "wall_length_ft")
        # Live carpenter-format readout. Same pattern as the Fill
        # Edge-to-Edge section above.
        feet_whole = int(source.wall_length_ft)
        inches_frac = (source.wall_length_ft - feet_whole) * 12.0
        sub = box.column(align=True)
        sub.scale_y = 0.7
        sub.label(text=f"= {feet_whole}' {inches_frac:.1f}\"", icon='INFO')
        box.prop(source, "wall_height_in")
        box.prop(source, "wall_nominal")
        box.prop(source, "wall_spacing_oc_in")
        box.prop(source, "wall_top_plate_count")
        box.prop(source, "wall_bottom_plate_count")

        # --- Openings sub-section (v0.5; v0.6 source-aware) ---
        # Sub-box inside the Wall Framing box: UIList of openings on the
        # left, per-row Add Door / Add Window / Remove / Distribute
        # column on the right, and a detail panel below for the active
        # opening's fields. The collection bound to template_list and
        # the active-opening readout both follow `source`, so editing an
        # active wall's openings doesn't mutate scene scratch (and
        # vice-versa).
        openings_box = box.box()
        openings_box.label(text="Openings:", icon='MOD_BOOLEAN')

        row = openings_box.row()
        row.template_list(
            "PRAXOVA_UL_openings", "",
            source, "wall_openings",
            source, "wall_openings_active",
            rows=3,
        )
        col = row.column(align=True)
        col.operator("praxova.add_door", text="", icon='MESH_PLANE')
        col.operator("praxova.add_window", text="", icon='OUTLINER_OB_LATTICE')
        col.operator("praxova.remove_opening", text="", icon='REMOVE')
        col.separator()
        col.operator("praxova.distribute_openings", text="", icon='MOD_ARRAY')

        if len(source.wall_openings) > 0:
            active_op = source.wall_openings[source.wall_openings_active]
            detail = openings_box.column(align=True)
            detail.prop(active_op, "opening_type")
            detail.prop(active_op, "x_offset_in")
            detail.prop(active_op, "ro_width_in")
            detail.prop(active_op, "ro_height_in")
            if active_op.opening_type == 'WINDOW':
                detail.prop(active_op, "sill_height_in")
            detail.prop(active_op, "header_nominal")
            detail.prop(active_op, "jack_count")

        # --- Live preview ---
        nominal = source.wall_nominal
        if nominal in templates.LUMBER_TYPES:
            plate_thickness_in = templates.LUMBER_TYPES[nominal][0]
            plate_stack_in = (
                source.wall_top_plate_count + source.wall_bottom_plate_count
            ) * plate_thickness_in
            stud_length_in = source.wall_height_in - plate_stack_in

            preview_col = box.column(align=True)
            preview_col.scale_y = 0.8

            if stud_length_in <= 0:
                preview_col.label(
                    text=f"Height too short for "
                         f"{plate_stack_in:g}\" plate stack",
                    icon='ERROR',
                )
            elif source.wall_length_in < 2 * plate_thickness_in:
                preview_col.label(
                    text=f"Length < {2 * plate_thickness_in:g}\" "
                         "needed for end studs",
                    icon='ERROR',
                )
            elif len(source.wall_openings) > 0:
                # v0.5: with openings, validate first so the user sees
                # the specific failing opening before any count summary.
                openings = list(source.wall_openings)
                ok, msg = templates.validate_openings(
                    openings,
                    source.wall_length_in, source.wall_height_in, nominal,
                    source.wall_top_plate_count, source.wall_bottom_plate_count,
                )
                if not ok:
                    preview_col.label(text=msg, icon='ERROR')
                else:
                    raw_xs = templates.stud_positions(
                        source.wall_length_in,
                        source.wall_spacing_oc_in,
                        plate_thickness_in,
                    )
                    layouts = [
                        templates.opening_framing_layout(
                            op, nominal, source.wall_height_in,
                            source.wall_top_plate_count,
                            source.wall_bottom_plate_count,
                        )
                        for op in openings
                    ]
                    filtered_xs = templates.filter_studs_around_openings(
                        raw_xs, plate_thickness_in, openings, layouts,
                    )
                    n_plates = (
                        source.wall_top_plate_count
                        + source.wall_bottom_plate_count
                    )
                    preview_col.label(
                        text=(
                            f"Preview: {len(filtered_xs)} studs + "
                            f"{len(openings)} opening"
                            f"{'s' if len(openings) != 1 else ''}, "
                            f"{n_plates} plates × "
                            f"{source.wall_length_in:g}\""
                        ),
                        icon='INFO',
                    )
            else:
                stud_xs = templates.stud_positions(
                    source.wall_length_in,
                    source.wall_spacing_oc_in,
                    plate_thickness_in,
                )
                n_studs = len(stud_xs)
                n_plates = (
                    source.wall_top_plate_count + source.wall_bottom_plate_count
                )
                preview_col.label(
                    text=f"Preview: {n_studs} studs x "
                         f"{stud_length_in:g}\", "
                         f"{n_plates} plates x "
                         f"{source.wall_length_in:g}\"",
                    icon='INFO',
                )

        box.operator("praxova.frame_wall", icon='MOD_BUILD')

        # --- Cut list ---
        box = layout.box()
        box.label(text="Cut List", icon='TEXT')
        box.operator("praxova.generate_cutlist", icon='FILE_TEXT')
        col = box.column(align=True)
        col.scale_y = 0.8
        col.label(text="Output: Text datablock", icon='DOT')
        col.label(text="\"Praxova Cut List\" + .txt", icon='BLANK1')
        col.label(text="next to .blend (if saved)", icon='BLANK1')

        # MCP Bridge lives in its own panel (PRAXOVA_PT_mcp_bridge) as of
        # v0.6 — it's a global add-on capability, not Wall Framing-specific.

        # --- Active object info ---
        # Re-use the cached active_obj from the top of draw() rather
        # than re-reading context.active_object — same race-avoidance
        # rationale as the Wall Framing source resolver above.
        if active_obj is not None and active_obj.praxova_lumber.is_lumber:
            box = layout.box()
            box.label(text="Active Material", icon='INFO')
            tag = active_obj.praxova_lumber
            col = box.column(align=True)

            if tag.category == 'LUMBER':
                col.label(text=f"Type:        {tag.nominal_size}")
                if tag.length_in:
                    col.label(
                        text=f"Length:      {tag.length_in}\" ({tag.length_in // 12}')",
                    )
            elif tag.category == 'SHEET':
                mat = templates.SHEET_MATERIAL_LABELS.get(
                    tag.sheet_material, tag.sheet_material,
                )
                col.label(text=f"Material:    {tag.sheet_thickness_callout}\" {mat}")
                col.label(text=f"Size:        {tag.sheet_size_key}")
                actual = templates.SHEET_THICKNESS_ACTUAL.get(
                    (tag.sheet_material, tag.sheet_thickness_callout),
                )
                if actual is not None:
                    col.label(text=f"Actual:      {actual:.4f}\" thick")
            elif tag.category == 'PANEL':
                mat = templates.PANEL_MATERIAL_LABELS.get(
                    tag.panel_material, tag.panel_material,
                )
                col.label(text=f"Material:    {mat}")
                col.label(text=f"Size:        {tag.panel_size_key}")
                profile = templates.PANEL_MATERIAL_PROFILE.get(tag.panel_material)
                if profile is not None:
                    col.label(
                        text=f"Profile:     {profile:.3f}\" (generic placeholder)",
                    )

            col.label(text=f"Orientation: {tag.orientation.title()}")
            col.label(text=f"Label:       {tag.cutlist_label}")


# ===========================================================================
# Building tab (v0.6)
# ===========================================================================

class PRAXOVA_UL_joints(bpy.types.UIList):
    """UIList row renderer for PraxovaLevelProps.joints.

    Each row shows the joint endpoints (wall_a -> wall_b), the joint
    type, and the resolved corner style at a glance. Unset wall_a /
    wall_b show as "?" so the user notices incomplete joints in the
    list view (validate_joints catches them properly at frame time).
    """

    def draw_item(self, context, layout, data, item, icon,
                  active_data, active_propname, index):
        if self.layout_type in {'DEFAULT', 'COMPACT'}:
            wall_a_name = item.wall_a.name if item.wall_a else "?"
            wall_b_name = item.wall_b.name if item.wall_b else "?"
            type_label = {
                'L_CORNER': "L corner",
                'T_JOINT':  "T joint",
            }.get(item.joint_type, item.joint_type)
            # v0.6.50: T joints carry a position along wall_a, not an
            # end. Show it inline so the user can distinguish T joints
            # at a glance without opening the detail panel. `g` format
            # strips trailing zeros (96.0 -> "96", 96.5 -> "96.5").
            if item.joint_type == 'T_JOINT':
                type_label = f"{type_label} @{item.wall_a_position_in:g}\""
            corner_label = (
                item.corner_style if item.corner_style != 'AUTO'
                else "(default)"
            )
            layout.label(
                text=(
                    f"{wall_a_name} -> {wall_b_name}   "
                    f"{type_label}   {corner_label}"
                ),
                icon='MOD_MIRROR',
            )
        elif self.layout_type == 'GRID':
            layout.alignment = 'CENTER'
            # Single-character indicator: T for T_JOINT, L for L_CORNER.
            layout.label(text="T" if item.joint_type == 'T_JOINT' else "L")


def _walls_in_level(level):
    """Return the list of wall Empties parented under `level`.

    Matches what frame_building uses — Empties with is_wall == True.
    Shared between the Building tab's read-only walls list and the
    joint validation preview below the UIList.
    """
    return [
        child for child in level.children
        if getattr(child, 'praxova_wall', None) is not None
        and child.praxova_wall.is_wall
    ]


class PRAXOVA_PT_building(bpy.types.Panel):
    """Building panel — v0.6 multi-wall coordination.

    Three sections, each visible only after the prior is satisfied:
      Building  active Building dropdown + default corner style
      Level     active Level dropdown + walls list + Frame Building
      Joints    UIList of joints + add/remove + active joint detail

    PointerProperty(Object) fields on PraxovaSceneProps drive the
    Building / Level dropdowns. They accept any Object — the user is
    expected to pick a real Building / Level Empty, and the operators'
    poll() guards prevent acting on the wrong thing if they don't.
    """

    bl_idname = "PRAXOVA_PT_building"
    bl_label = "Building"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Praxova"

    def draw(self, context):
        layout = self.layout
        sp = context.scene.praxova_framing

        # --- Building section ---
        box = layout.box()
        box.label(text="Building", icon='HOME')

        row = box.row(align=True)
        row.prop(sp, "active_building", text="")
        row.operator("praxova.add_building", text="", icon='ADD')

        building = sp.active_building
        is_building_valid = (
            building is not None
            and getattr(building, 'praxova_building', None) is not None
            and building.praxova_building.is_building
        )
        if not is_building_valid:
            box.label(
                text="No Building selected. Click + to create one.",
                icon='INFO',
            )
            return

        box.prop(building.praxova_building, "default_corner_style")

        # --- Level section ---
        box = layout.box()
        box.label(text="Level", icon='SEQ_STRIP_META')

        row = box.row(align=True)
        row.prop(sp, "active_level", text="")
        row.operator("praxova.add_level", text="", icon='ADD')

        level = sp.active_level
        is_level_valid = (
            level is not None
            and getattr(level, 'praxova_level', None) is not None
            and level.praxova_level.is_level
        )
        if not is_level_valid:
            box.label(
                text="No Level selected. Click + to add one.",
                icon='INFO',
            )
            return

        row = box.row(align=True)
        row.prop(level.praxova_level, "level_index")
        row.prop(level.praxova_level, "level_height_in")

        # Read-only walls list. Frame_building iterates exactly these.
        walls = _walls_in_level(level)
        box.label(text=f"Walls in this Level ({len(walls)}):")
        col = box.column(align=True)
        col.scale_y = 0.8
        if walls:
            for w in walls:
                col.label(text=f"  - {w.name}", icon='OBJECT_DATA')
        else:
            col.label(text="  (none yet)", icon='INFO')
            col.label(
                text="  Select this Level + click Frame Wall to add one",
                icon='BLANK1',
            )

        box.operator("praxova.frame_building", icon='MOD_BUILD')

        # --- Joints section ---
        box = layout.box()
        box.label(text="Joints", icon='MOD_MIRROR')

        row = box.row()
        row.template_list(
            "PRAXOVA_UL_joints", "",
            level.praxova_level, "joints",
            level.praxova_level, "joints_active",
            rows=3,
        )
        col = row.column(align=True)
        col.operator("praxova.add_joint", text="", icon='ADD')
        col.operator("praxova.remove_joint", text="", icon='REMOVE')

        joints = level.praxova_level.joints
        # v0.6.50: joint detail panel is joint_type-conditional. Fields
        # common to both joint types (joint_type, wall_a, wall_b,
        # wall_b_end, corner_style) appear unconditionally; per-type
        # fields (wall_a's end vs position, extending_wall, resolved-
        # MAIN readout) appear only for the type that uses them.
        # Future joint types (in-line splice, etc.) extend by adding
        # another elif branch below.
        if len(joints) > 0:
            j = joints[level.praxova_level.joints_active]
            detail = box.column(align=True)
            detail.prop(j, "joint_type")

            # v0.6.51: T joints have slot-fixed roles (wall_a = THROUGH,
            # wall_b = ABUTTING), so the labels can be informative. L
            # corners deliberately keep the softer "Wall A" / "Wall B"
            # labels per the v0.6.25 role-resolution change — role is
            # derived from extending_wall, not slot.
            if j.joint_type == 'T_JOINT':
                detail.prop(j, "wall_a", text="Through Wall (A)")
            else:
                detail.prop(j, "wall_a")

            # v0.6.50: wall_a's "end" only matters for L_CORNER (the
            # joint is AT one end of wall_a). T_JOINT joints connect
            # mid-wall on wall_a, so they expose a position along
            # wall_a's length instead.
            if j.joint_type == 'L_CORNER':
                detail.prop(j, "wall_a_end")
            else:  # 'T_JOINT'
                detail.prop(j, "wall_a_position_in")
                # Carpenter-format readout below the position field,
                # matching the pattern used for wall_length_ft /
                # fill_span_ft elsewhere. Position is stored in inches;
                # show feet+inches for the builder's eye. scale_y < 1
                # keeps the readout visually subordinate.
                pos_in = j.wall_a_position_in
                feet_whole = int(pos_in // 12)
                inches_rem = pos_in - feet_whole * 12
                sub = detail.column(align=True)
                sub.scale_y = 0.7
                sub.label(
                    text=f"  = {feet_whole}' {inches_rem:.1f}\"",
                    icon='INFO',
                )

            if j.joint_type == 'T_JOINT':
                detail.prop(j, "wall_b", text="Abutting Wall (B)")
            else:
                detail.prop(j, "wall_b")
            detail.prop(j, "wall_b_end")
            detail.prop(j, "corner_style")

            # v0.6.60: live "Resolves to" readout when corner_style is
            # AUTO. Mirrors the "Resolved MAIN" readout pattern below.
            # For L_CORNER joints, the resolved value tracks the
            # Building's default_corner_style and updates live as the
            # user changes that default — so the qualifier
            # "(Building default)" makes the live linkage explicit.
            # For T_JOINT joints, AUTO unconditionally resolves to
            # T_BACKING_STUDS in v0.6.5x/0.6.6x (a sibling
            # default_t_style field is deferred until a second T-joint
            # style ships), so no qualifier.
            if j.corner_style == 'AUTO':
                if j.joint_type == 'L_CORNER':
                    bd = (
                        building.praxova_building.default_corner_style
                        if building else 'THREE_STUD'
                    )
                    resolved_style = templates.resolve_corner_style(j, bd)
                    sub = box.column(align=True)
                    sub.scale_y = 0.7
                    sub.label(
                        text=(
                            f"  → Resolves to: {resolved_style}  "
                            f"(Building default)"
                        ),
                        icon='INFO',
                    )
                else:  # 'T_JOINT'
                    sub = box.column(align=True)
                    sub.scale_y = 0.7
                    sub.label(
                        text="  → Resolves to: T_BACKING_STUDS",
                        icon='INFO',
                    )

            # v0.6.50: extending_wall and the resolved-MAIN readout
            # only apply to L_CORNER. T joints have a fixed through/
            # abutting topology — wall_a is the through wall, wall_b
            # is the abutting wall, no resolution step.
            if j.joint_type == 'L_CORNER':
                detail.prop(j, "extending_wall")

                # v0.6.25: live resolved-MAIN readout. Skip gracefully
                # when wall_a / wall_b haven't been picked yet — a
                # half-filled joint is fine in the UI, validate_joints
                # surfaces it at frame time. resolve_extending_wall
                # accepts Object refs and reads
                # .praxova_wall.wall_length_in itself, so callers
                # just need to pass the two walls.
                if j.wall_a and j.wall_b:
                    resolved = templates.resolve_extending_wall(
                        j, j.wall_a, j.wall_b,
                    )
                    resolved_name = (
                        j.wall_a.name if resolved == 'A' else j.wall_b.name
                    )
                    sub = box.column(align=True)
                    sub.scale_y = 0.7
                    sub.label(
                        text=f"  → Resolved MAIN: {resolved_name}",
                        icon='INFO',
                    )

            # Live validation indicator — same validator the operator
            # uses, so the user sees the same first-failure message
            # they would get on clicking Frame Building. validate_joints
            # already understands T_JOINT (commit 2 added position-
            # bounds and joint_type/corner_style compatibility checks).
            # v0.6.60: thread the Building's default_corner_style so
            # the LADDER_BLOCKING wall-height pre-flight can resolve
            # corner_style='AUTO' joints. Closes the gap where
            # AUTO+LADDER_BLOCKING via Building default on a too-short
            # wall was silently accepted by the UI panel and only
            # surfaced at frame_building time. Defensive fallback to
            # validate_joints' default kwarg if `building` is None
            # (shouldn't happen given the early-return guard above,
            # but keeps the call total in case the panel structure
            # ever changes).
            bdcs = (
                building.praxova_building.default_corner_style
                if building else 'THREE_STUD'
            )
            ok, msg = templates.validate_joints(
                joints, walls,
                building_default_corner_style=bdcs,
            )
            if not ok:
                box.label(text=msg, icon='ERROR')


# ===========================================================================
# Roof Framing tab (v0.7)
# ===========================================================================

def _roof_in_level(level):
    """Return the single Roof Empty under `level`, or None.

    v0.7.0 allows one Roof per Level; frame_roof and add_roof both find
    it by this same walk (is_roof == True among the Level's children).
    Mirrors _walls_in_level's shape so the Roof Framing tab and the
    Building tab use the same parent → children-with-is_X discovery
    pattern.
    """
    if level is None:
        return None
    return next(
        (c for c in level.children
         if getattr(c, 'praxova_roof', None) is not None
         and c.praxova_roof.is_roof),
        None,
    )


class PRAXOVA_PT_roof_framing(bpy.types.Panel):
    """Roof Framing panel — v0.7 site-built Fink trusses.

    One Roof section, gated on the active Level (set in the Building
    tab):

      - No active Level → prompt to pick one in the Building tab.
      - Level, no Roof  → Add Roof button.
      - Level + Roof    → full Roof config: bearing-wall pickers,
        pitch, eave overhang, heel height, member nominals, OC
        spacing, a live preview (span / truss count / peak height /
        top chord length), a live validation indicator, and Frame
        Roof.

    The bearing-wall pickers are plain Object pickers (mirrors the
    joint tab's wall_a / wall_b — no PointerProperty `poll` filter,
    which would require a properties.py edit). validate_roof provides
    the live feedback in the panel, and frame_roof re-validates at
    frame time. The live preview calls the same Commit-1 helpers
    frame_roof uses, guarded so a half-set or invalid Roof never
    throws in draw().
    """

    bl_idname = "PRAXOVA_PT_roof_framing"
    bl_label = "Roof Framing"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Praxova"

    def draw(self, context):
        layout = self.layout
        sp = context.scene.praxova_framing

        # --- Roof section (gated on active Level) ---
        box = layout.box()
        box.label(text="Roof", icon='MOD_BUILD')

        level = sp.active_level
        is_level_valid = (
            level is not None
            and getattr(level, 'praxova_level', None) is not None
            and level.praxova_level.is_level
        )
        if not is_level_valid:
            box.label(
                text="No active Level. Set one in the Building tab.",
                icon='INFO',
            )
            return

        box.label(
            text=f"Active Level: {level.name}",
            icon='SEQ_STRIP_META',
        )

        roof = _roof_in_level(level)
        if roof is None:
            box.label(text="This Level has no Roof yet.", icon='INFO')
            box.operator("praxova.add_roof", icon='ADD')
            return

        rp = roof.praxova_roof

        # --- Truss type ---
        box.prop(rp, "truss_type")

        # --- Bearing walls ---
        col = box.column(align=True)
        col.label(text="Bearing Walls:")
        col.prop(rp, "bearing_wall_a", text="A")
        col.prop(rp, "bearing_wall_b", text="B")

        # --- Pitch (custom rise visible only for CUSTOM) ---
        box.prop(rp, "pitch")
        if rp.pitch == 'CUSTOM':
            box.prop(rp, "pitch_rise_in")

        # --- Eave / heel ---
        box.prop(rp, "eave_overhang_in")
        box.prop(rp, "heel_height_in")

        # --- Member nominals ---
        col = box.column(align=True)
        col.label(text="Members:")
        col.prop(rp, "top_chord_nominal", text="Top Chord")
        col.prop(rp, "bottom_chord_nominal", text="Bottom Chord")
        col.prop(rp, "web_nominal", text="Web")

        # --- OC spacing ---
        box.prop(rp, "oc_spacing_in")

        # --- Live preview + validation ---
        self._draw_preview(box, rp, level)

        # --- Frame Roof button ---
        # Stays visible even on validation failure (mirrors how the
        # Building tab keeps Frame Building visible below its
        # validation indicator). Clicking it re-runs validate_roof
        # and surfaces the same first-failure message.
        box.operator("praxova.frame_roof", icon='MOD_BUILD')

    def _draw_preview(self, box, rp, level):
        """Live span / count / peak / chord readout + validation line.

        Guarded so draw() never raises: validate_roof first, then a
        broad except around compute_truss_layout (which does matrix
        math and trig and can raise on degenerate input — defense in
        depth even though validate_roof is supposed to catch every
        such case upstream).
        """
        valid, msg = templates.validate_roof(rp, level)
        if not valid:
            sub = box.column(align=True)
            sub.label(text=msg, icon='ERROR')
            return

        try:
            truss_layout = templates.compute_truss_layout(rp)
        except Exception:
            sub = box.column(align=True)
            sub.scale_y = 0.7
            sub.label(text="  Preview unavailable", icon='INFO')
            return

        span_in = truss_layout['span_in']
        count = truss_layout['truss_count']
        peak_in = truss_layout['peak_height_in']

        # Top chord slope length — same formula Commit 1's
        # truss_member_lengths_and_angles uses; computed locally for
        # the readout to avoid building all 9 members per redraw.
        # (S/2 + e) / cos(theta).
        e = rp.eave_overhang_in
        theta_deg = truss_layout['pitch_angle_deg']
        top_len_in = (
            (span_in / 2.0 + e)
            / math.cos(math.radians(theta_deg))
        )

        col = box.column(align=True)
        col.scale_y = 0.8
        col.label(text=f"Span: {_fmt_ft_in(span_in)}", icon='INFO')
        col.label(
            text=f"Trusses: {count} @ {rp.oc_spacing_in}\" OC",
        )
        col.label(text=f"Peak height: {_fmt_ft_in(peak_in)}")
        col.label(text=f"Top chord: {_fmt_ft_in(top_len_in)}")


# ===========================================================================
# Post Frame tab
# ===========================================================================

_POST_FRAME_GROUPS = (
    ("Building", ("length_in", "depth_in", "front_height_in", "pitch_rise_in",
                  "eave_overhang_in", "rake_overhang_in")),
    ("Posts and Piers", ("posts_per_side", "post_nominal", "post_base_in",
                         "pier_diameter_in", "pier_depth_in")),
    ("Roof", ("beam_nominal", "rafter_nominal", "rafter_spacing_in",
              "purlin_spacing_in", "roof_panels")),
    ("Floor", ("floor", "floor_clearance_in", "joist_nominal",
               "joist_spacing_in")),
    ("Walls", ("wall_studs", "stud_nominal", "stud_spacing_in", "sheathing")),
    ("Door", ("door_wall", "door_offset_in", "door_ro_width_in",
              "door_ro_height_in", "door_header_nominal")),
    ("Solar Modules", ("solar_rows", "solar_columns", "solar_length_in",
                       "solar_width_in", "solar_thickness_in",
                       "solar_gap_in")),
)


class PRAXOVA_PT_post_frame(bpy.types.Panel):
    """Mono-slope (lean-to) post-frame building settings."""

    bl_idname = "PRAXOVA_PT_post_frame"
    bl_label = "Post Frame"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Praxova"
    bl_options = {'DEFAULT_CLOSED'}

    def draw(self, context):
        layout = self.layout
        empty = ops_post_frame.find_container(context.active_object)
        if empty is None:
            layout.operator("praxova.frame_post_building", icon='ADD',
                            text="Add Post-Frame Building")
            return
        layout.label(text=empty.name, icon='HOME')
        for title, keys in _POST_FRAME_GROUPS:
            col = layout.box().column(align=True)
            col.label(text=title)
            for key in keys:
                col.prop(empty.praxova_post_frame, key)
        try:
            info = post_frame.compute_plan(
                ops_post_frame.read_config(empty))["summary"]
        except post_frame.PostFrameError as e:
            layout.label(text=str(e), icon='ERROR')
        else:
            col = layout.column(align=True)
            col.label(text=f"Roof angle: {info['roof_angle_deg']}\u00b0")
            col.label(text="Roof slope: "
                      + _fmt_ft_in(info['roof_slope_length_in']))
        layout.operator("praxova.frame_post_building", icon='FILE_REFRESH',
                        text="Rebuild Post Frame")
        layout.operator("praxova.generate_cutlist", icon='FILE_TEXT')


# ===========================================================================
# MCP Bridge tab (extracted from Wall Framing in v0.6)
# ===========================================================================

class PRAXOVA_PT_mcp_bridge(bpy.types.Panel):
    """MCP Bridge panel — standalone N-panel tab for the v0.3 bridge.

    The bridge is a global add-on capability (it lets an external MCP
    server connect and drive any operator), not specific to wall
    framing. v0.6 moves the UI out of the Wall Framing tab into its
    own panel so it stays visible regardless of selection context.

    Port input + Start/Stop button + status indicator. Port is greyed
    out while the bridge is running so the user sees that changing
    it won't take effect until restart.
    """

    bl_idname = "PRAXOVA_PT_mcp_bridge"
    bl_label = "MCP Bridge"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Praxova"

    def draw(self, context):
        layout = self.layout
        scn = context.scene.praxova_framing
        box = layout.box()
        box.label(text="MCP Bridge", icon='URL')

        running = _server.bridge.is_running()

        row = box.row(align=True)
        row.enabled = not running
        row.prop(scn, "bridge_port", text="Port")

        if running:
            box.label(
                text=f"Listening on 127.0.0.1:{_server.bridge.get_port()}",
                icon='RADIOBUT_ON',
            )
            box.operator("praxova.stop_bridge", icon='PAUSE', text="Stop Bridge")
        else:
            box.label(text="Stopped", icon='RADIOBUT_OFF')
            box.operator("praxova.start_bridge", icon='PLAY', text="Start Bridge")
