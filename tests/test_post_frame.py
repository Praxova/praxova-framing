"""Headless tests for the post-frame builder.

    blender --background --factory-startup --python-exit-code 1 \
        --python tests/test_post_frame.py

Also runs under plain Python when the `bpy` module is installed.
"""

import importlib.util
import itertools
import math
import pathlib
import sys
import unittest

import bpy
from mathutils import Vector

ROOT = pathlib.Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "praxova_framing_test", ROOT / "__init__.py",
    submodule_search_locations=[str(ROOT)])
addon = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = addon
spec.loader.exec_module(addon)
post_frame = sys.modules[spec.name + ".post_frame"]
handlers = sys.modules[spec.name + ".server.handlers"]
RPCError = sys.modules[spec.name + ".server.bridge"].RPCError

INCH = 0.0254
SHED = dict(pitch_rise_in=8, sheathing="OSB", door_wall="RIGHT",
            door_offset_in=66, solar_rows=2, solar_columns=6)


def call(method, **params):
    return handlers.METHODS[method](params)


def convex_parts(obj):
    """World-space (verts, face normals, edge dirs) per connected part."""
    mesh, mat = obj.data, obj.matrix_world
    group = list(range(len(mesh.vertices)))

    def find(i):
        while group[i] != i:
            i = group[i]
        return i
    for e in mesh.edges:
        group[find(e.vertices[0])] = find(e.vertices[1])
    pts = [mat @ v.co / INCH for v in mesh.vertices]
    parts = {}
    for i, p in enumerate(pts):
        parts.setdefault(find(i), ([], [], []))[0].append(p)
    for poly in mesh.polygons:
        a, b, c = (pts[i] for i in poly.vertices[:3])
        parts[find(poly.vertices[0])][1].append((b - a).cross(c - a).normalized())
    for e in mesh.edges:
        d = (pts[e.vertices[1]] - pts[e.vertices[0]]).normalized()
        parts[find(e.vertices[0])][2].append(d)

    def unique(dirs):
        out = []
        for d in dirs:
            if not any(abs(d.dot(o)) > 0.99999 for o in out):
                out.append(d)
        return out
    return [(v, unique(n), unique(e)) for v, n, e in parts.values()]


def penetration(a, b):
    """Separating-axis overlap depth of two convex parts (<= 0: clear)."""
    axes = a[1] + b[1] + [x.cross(y) for x in a[2] for y in b[2]]
    depth = math.inf
    for axis in axes:
        if axis.length < 1e-4:
            continue
        axis = axis.normalized()
        pa, pb = [v.dot(axis) for v in a[0]], [v.dot(axis) for v in b[0]]
        depth = min(depth, max(pa) - min(pb), max(pb) - min(pa))
        if depth <= 0:
            break
    return depth


def collisions(empty, limit=0.05):
    bpy.context.view_layer.update()
    items = [(o.name, part) for o in empty.children for part in convex_parts(o)]
    boxes = [([min(v[i] for v in p[0]) for i in range(3)],
              [max(v[i] for v in p[0]) for i in range(3)]) for _, p in items]
    hits = []
    for i, j in itertools.combinations(range(len(items)), 2):
        if items[i][0] == items[j][0]:
            continue
        (alo, ahi), (blo, bhi) = boxes[i], boxes[j]
        if all(alo[k] + limit < bhi[k] and blo[k] + limit < ahi[k]
               for k in range(3)):
            d = penetration(items[i][1], items[j][1])
            if d > limit:
                hits.append((items[i][0], items[j][0], round(d, 2)))
    return hits


class PostFrameTests(unittest.TestCase):
    def setUp(self):
        for obj in list(bpy.data.objects):
            bpy.data.objects.remove(obj, do_unlink=True)

    def test_pieces_do_not_intersect(self):
        for extra in ({}, {"posts_per_side": 3, "stud_nominal": "2x4"},
                      {"floor": False, "post_base_in": 0, "door_wall": "LEFT"},
                      {"length_in": 222, "depth_in": 142, "pitch_rise_in": 3,
                       "sheathing": "PLYWOOD", "solar_rows": 0,
                       "door_offset_in": 92},
                      {"rake_overhang_in": 0, "eave_overhang_in": 0,
                       "solar_rows": 0}):
            with self.subTest(extra):
                r = call("frame_post_building", **{**SHED, **extra})
                self.assertEqual(collisions(bpy.data.objects[r["name"]]), [])

    def test_collision_check_detects_overlap(self):
        r = call("frame_post_building")
        empty = bpy.data.objects[r["name"]]
        empty.children[0].matrix_basis = empty.children[1].matrix_basis
        self.assertTrue(collisions(empty))

    def test_dimensions(self):
        r = call("frame_post_building", **SHED)
        s = r["summary"]
        self.assertAlmostEqual(s["roof_angle_deg"], 33.69, places=2)
        self.assertEqual(s["roof_width_in"], 264)
        self.assertAlmostEqual(s["roof_slope_length_in"],
                               132 * math.hypot(8, 12) / 12, places=2)
        self.assertEqual(s["back_rafter_underside_above_floor_in"], 152)
        self.assertEqual(s["solar"]["modules"], 12)
        bpy.context.view_layer.update()
        rafter = next(o for o in bpy.data.objects if "_Rafter_" in o.name)
        up = (rafter.matrix_world.to_3x3() @ Vector((1, 0, 0))).normalized()
        self.assertAlmostEqual(math.degrees(math.asin(up.z)), 33.69, places=2)

    def test_meshes_are_closed_with_outward_normals(self):
        r = call("frame_post_building", **SHED)
        bpy.context.view_layer.update()
        for obj in bpy.data.objects[r["name"]].children:
            self.assertGreater(obj.matrix_world.determinant(), 0, obj.name)
            volume = sum(p.center.dot(p.normal) * p.area
                         for p in obj.data.polygons) / 3
            self.assertGreater(volume, 0, obj.name)

    def test_sheathing_area(self):
        r = call("frame_post_building", **SHED)
        cfg, s = r["config"], r["summary"]
        area = 0.0
        for o in bpy.data.objects:
            if "_Sheathing_" in o.name:
                volume = sum(p.center.dot(p.normal) * p.area
                             for p in o.data.polygons) / 3
                area += volume / (0.4375 * INCH) / INCH ** 2
        z0, floor = cfg["floor_clearance_in"], s["floor_top_above_grade_in"]
        front = floor + 72 - 0.4375 * 8 / 12 - z0
        back = floor + 72 + 117 * 8 / 12 - z0
        end = floor + 72 + 40 - z0
        expected = 240 * (front + back) + 2 * 120 * end
        expected -= 4 * 3 * 7.25 + 38 * 85       # beam notches, door
        # Above each beam's flat top the notch leaves the sliver under slope.
        self.assertAlmostEqual(area, expected, delta=5)

    def test_rebuild_keeps_settings_and_user_objects(self):
        r = call("frame_post_building", name="Shed", **SHED)
        mine = bpy.data.objects.new("My Shelf", None)
        bpy.context.collection.objects.link(mine)
        mine.parent = bpy.data.objects["Shed"]
        before = len(bpy.data.objects)
        r2 = call("frame_post_building", target="Shed")
        self.assertFalse(r2["created"])
        self.assertEqual(r["config"], r2["config"])
        self.assertEqual(before, len(bpy.data.objects))
        self.assertIn("My Shelf", bpy.data.objects)

    def test_rejections_leave_scene_unchanged(self):
        call("frame_post_building", name="Shed", **SHED)
        names = sorted(o.name for o in bpy.data.objects)
        bad = [dict(solar_columns=7), dict(door_offset_in=0),
               dict(door_wall="FRONT"), dict(pitch_rise_in=True),
               dict(pitch_rise_in=99), dict(bogus=1), dict(post_nominal="2x4"),
               dict(front_height_in=240), dict(wall_studs=False),
               dict(pitch_rise_in=float("nan")), dict(posts_per_side=3.5)]
        for params in bad:
            with self.subTest(params), self.assertRaises(RPCError):
                call("frame_post_building", target="Shed", **params)
        with self.assertRaises(RPCError):
            call("frame_post_building", name="Shed")
        with self.assertRaises(RPCError):
            call("frame_post_building", target="Nope")
        self.assertEqual(names, sorted(o.name for o in bpy.data.objects))

    def test_cutlist_treated_and_sheet_offcuts(self):
        call("frame_post_building", **SHED)
        text = call("generate_cutlist")["text"]
        self.assertIn("6x6x14 PT", text)
        # 200 sq ft of deck in 24"-wide offcut rows needs 7 sheets, not 9 pieces.
        self.assertRegex(text, r'7  x  3/4" PLY 4x8 H PT')
        self.assertNotIn("2x6x14 A PT", text)     # rafters are untreated
        self.assertIn("Total 1188 ft", text)

    def test_operator(self):
        bpy.context.view_layer.objects.active = None
        self.assertEqual(bpy.ops.praxova.frame_post_building(), {'FINISHED'})
        empty = bpy.context.view_layer.objects.active
        empty.praxova_post_frame.posts_per_side = 5
        self.assertEqual(bpy.ops.praxova.frame_post_building(), {'FINISHED'})
        self.assertEqual(sum("_Post_" in o.name for o in empty.children), 10)


if __name__ == "__main__":
    addon.register()
    try:
        result = unittest.main(argv=["test_post_frame"], exit=False).result
    finally:
        addon.unregister()
    if not result.wasSuccessful():
        raise SystemExit(1)
