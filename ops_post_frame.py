"""Build mono-slope post-frame buildings from post_frame.compute_plan()."""

import re

import bpy
from mathutils import Matrix, Vector

from . import post_frame, templates
from .templates import INCH

_NAME_PATTERN = re.compile(r'^PostFrame_(\d+)$')


def find_container(obj):
    """Return the post-frame Empty for obj (itself or its parent), or None."""
    for candidate in (obj, obj.parent if obj else None):
        if candidate is not None and candidate.praxova_post_frame.is_post_frame:
            return candidate
    return None


def read_config(empty) -> dict:
    """Read the stored settings, rounding off single-precision noise."""
    props = empty.praxova_post_frame
    return {
        key: round(value, 4) if isinstance(value, float) else value
        for key, value in ((k, getattr(props, k)) for k in post_frame.FIELDS)
    }


def _member_mesh(piece):
    """Centered member mesh; the far end is angled when skew is non-zero."""
    thick, width = templates.LUMBER_TYPES[piece["nominal"]]
    length, skew = piece["length_in"], piece["skew"]
    name = f"PF_{piece['nominal']}_{length:.3f}_{skew:.4f}"
    mesh = bpy.data.meshes.get(name)
    if mesh is not None:
        return mesh
    mesh = templates.make_truss_member_mesh(name, length, width, thick)
    if skew:
        half = thick / 2
        for vert in mesh.vertices:
            if vert.co.x > 0:
                side = half if vert.co.y > 0 else -half
                vert.co.x = (length - abs(skew) * half + skew * side) * INCH
        mesh.update()
    return mesh


def _prism_mesh(piece):
    """Mesh of one or more convex polygons extruded along local +Z."""
    verts, faces, depth = [], [], piece["thickness"] * INCH
    for poly in piece["polys"]:
        base, count = len(verts), len(poly)
        for z in (0.0, depth):
            verts.extend((x * INCH, y * INCH, z) for x, y in poly)
        faces.append([base + i for i in reversed(range(count))])
        faces.append([base + count + i for i in range(count)])
        for i in range(count):
            j = (i + 1) % count
            faces.append([base + i, base + j, base + count + j,
                          base + count + i])
    mesh = bpy.data.meshes.new(piece["name"])
    mesh.from_pydata(verts, [], faces)
    mesh.update()
    return mesh


def _matrix(origin, x, y, z):
    mat = Matrix((x, y, z)).transposed().to_4x4()
    mat.translation = Vector(origin) * INCH
    return mat


def _make_piece(context, empty, piece):
    if piece["kind"] == "LUMBER":
        axis, width = Vector(piece["axis"]), Vector(piece["width_dir"])
        mesh = _member_mesh(piece)
        mat = _matrix(piece["start"], axis, width.cross(axis), width)
    else:
        mesh = _prism_mesh(piece)
        mat = _matrix(piece["origin"], piece["u"], piece["v"], piece["n"])
    obj = bpy.data.objects.new(f"{empty.name}_{piece['name']}", mesh)
    context.collection.objects.link(obj)
    obj.parent = empty
    obj.matrix_basis = mat

    tag = obj.praxova_lumber
    if piece["kind"] == "LUMBER":
        tag.is_lumber = True
        tag.category = 'LUMBER'
        tag.nominal_size = piece["nominal"]
        tag.length_in = piece["length_in"]
        tag.stock_length_in = piece["stock_in"]
        tag.orientation = piece["orientation"]
        tag.cut_angle_end_deg = piece["cut_end_deg"]
        tag.treated = piece["treated"]
        tag.cutlist_label = templates.lumber_cutlist_label(
            piece["nominal"], int(round(piece["stock_in"] / 12)),
            piece["orientation"])
    elif piece["kind"] == "SHEET":
        # Pieces cut from another sheet's offcut stay untagged, so the cut
        # list counts sheets to buy rather than pieces on the wall.
        tag.is_lumber = piece["new_sheet"]
        tag.category = 'SHEET'
        tag.sheet_material = piece["material"]
        tag.sheet_thickness_callout = piece["callout"]
        tag.sheet_size_key = "4x8"
        tag.orientation = piece["orientation"]
        tag.treated = piece["treated"]
        tag.cutlist_label = templates.sheet_cutlist_label(
            piece["material"], piece["callout"], "4x8", piece["orientation"])
    elif piece["kind"] == "PANEL":
        tag.is_lumber = True
        tag.category = 'PANEL'
        tag.panel_material = 'METAL'
        tag.panel_size_key = piece["size_key"]
        tag.orientation = 'VERTICAL'
        tag.cutlist_label = templates.panel_cutlist_label(
            'METAL', piece["size_key"], 'VERTICAL')
    return obj


def build(context, cfg: dict, *, target=None, name=None):
    """Create a building, or rebuild target in place.

    Returns (empty, summary). Raises PostFrameError before touching the
    scene when cfg can't be laid out.
    """
    plan = post_frame.compute_plan(cfg)

    if target is None:
        if name is None:
            used = [int(m.group(1)) for m in
                    map(_NAME_PATTERN.match, bpy.data.objects.keys()) if m]
            name = f"PostFrame_{max(used, default=0) + 1:02d}"
        target = bpy.data.objects.new(name, None)
        target.empty_display_type = 'ARROWS'
        target.empty_display_size = 0.5
        target.praxova_post_frame.is_post_frame = True
        context.collection.objects.link(target)
    else:
        # Only generated pieces carry the marker; the user's own objects
        # parented to the building survive a rebuild.
        for child in [c for c in target.children
                      if c.praxova_post_frame.is_piece]:
            mesh = child.data
            bpy.data.objects.remove(child, do_unlink=True)
            if mesh is not None and mesh.users == 0:
                bpy.data.meshes.remove(mesh)

    for key, value in cfg.items():
        setattr(target.praxova_post_frame, key, value)
    for piece in plan["pieces"]:
        obj = _make_piece(context, target, piece)
        obj.praxova_post_frame.is_piece = True
    return target, plan["summary"]


class PRAXOVA_OT_frame_post_building(bpy.types.Operator):
    """Add a mono-slope post-frame building, or rebuild the selected one"""

    bl_idname = "praxova.frame_post_building"
    bl_label = "Frame Post Building"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        target = find_container(context.active_object)
        cfg = read_config(target) if target else dict(post_frame.DEFAULTS)
        try:
            empty, summary = build(context, cfg, target=target)
        except post_frame.PostFrameError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        for obj in context.selected_objects:
            obj.select_set(False)
        empty.select_set(True)
        context.view_layer.objects.active = empty
        self.report({'INFO'}, f"{empty.name}: {summary['post_count']} posts, "
                              f"{len(empty.children)} pieces")
        return {'FINISHED'}
