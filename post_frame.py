"""Mono-slope (lean-to) post-frame building layout math.

Plain arithmetic: nothing here touches the scene, so a bad configuration is
rejected before any object is created or deleted. ops_post_frame.py turns the plan returned by compute_plan() into tagged
Blender objects.

Coordinate system (inches; z = 0 is grade):
    +X  building length, x=0 at the LEFT end wall's exterior post face
    +Y  building depth, y=0 at the FRONT (low) wall's exterior post face
    +Z  up
The roof rises from FRONT to BACK. For a solar roof in the northern
hemisphere, point FRONT due south (+Y is then north, RIGHT is east).

Structure: posts on concrete piers; built-up beams bearing on the post
tops; sloped rafters over the beams; flat purlins; metal panels. Studs
infill between posts to carry sheathing. The optional raised floor hangs
between the posts.

NOT engineering. Member sizes are caller choices: this module checks that
pieces fit together and fit purchasable stock, never that they are strong
enough for a given snow, wind or floor load. Connectors (post bases, post
caps, hangers, rafter ties), birdsmouth cuts and blocking are not modeled.
"""

import math

from .templates import (
    LENGTHS_BY_TYPE, LUMBER_TYPES, PANEL_SIZES, SHEET_THICKNESS_ACTUAL,
    max_stock_length_in, select_stock_length_in, stud_positions,
)


class PostFrameError(ValueError):
    """The requested configuration can't be laid out. User-facing text."""


_NOMINALS = tuple(LUMBER_TYPES)
_POSTS = ("4x4", "4x6", "6x6")
_TWO_BY = ("2x4", "2x6", "2x8", "2x10", "2x12")
_SHEATHING = ("NONE", "OSB", "PLYWOOD")
_DOOR_WALLS = ("NONE", "FRONT", "BACK", "LEFT", "RIGHT")

# Single source of truth for the config: name -> (default, min, max) for
# numbers, (default, choices) for enums, (default,) for booleans. The
# PropertyGroup, bridge validation and CREATE defaults all read this.
FIELDS = {
    "length_in":            (240.0, 48.0, 1200.0),
    "depth_in":             (120.0, 48.0, 360.0),
    "front_height_in":      (72.0, 24.0, 240.0),
    "pitch_rise_in":        (4.0, 0.25, 24.0),
    "eave_overhang_in":     (6.0, 0.0, 48.0),
    "rake_overhang_in":     (12.0, 0.0, 24.0),
    "posts_per_side":       (4, 2, 20),
    "post_nominal":         ("6x6", _POSTS),
    "post_base_in":         (6.0, 0.0, 48.0),
    "pier_diameter_in":     (16.0, 0.0, 48.0),
    "pier_depth_in":        (48.0, 0.0, 120.0),
    "beam_nominal":         ("2x8", _TWO_BY),
    "rafter_nominal":       ("2x6", _TWO_BY),
    "rafter_spacing_in":    (16.0, 8.0, 48.0),
    "purlin_spacing_in":    (24.0, 8.0, 48.0),
    "roof_panels":          (True,),
    "floor":                (True,),
    "floor_clearance_in":   (6.0, 0.0, 48.0),
    "joist_nominal":        ("2x8", _TWO_BY),
    "joist_spacing_in":     (16.0, 8.0, 24.0),
    "wall_studs":           (True,),
    "stud_nominal":         ("2x6", ("2x4", "2x6")),
    "stud_spacing_in":      (24.0, 12.0, 24.0),
    "sheathing":            ("NONE", _SHEATHING),
    "door_wall":            ("NONE", _DOOR_WALLS),
    "door_offset_in":       (72.0, 0.0, 1200.0),
    "door_ro_width_in":     (38.0, 12.0, 240.0),
    "door_ro_height_in":    (85.0, 24.0, 240.0),
    "door_header_nominal":  ("2x6", _TWO_BY),
    "solar_rows":           (0, 0, 20),
    "solar_columns":        (0, 0, 60),
    "solar_length_in":      (68.8, 12.0, 120.0),
    "solar_width_in":       (41.5, 12.0, 80.0),
    "solar_thickness_in":   (1.6, 0.5, 4.0),
    "solar_gap_in":         (0.75, 0.0, 12.0),
}
DEFAULTS = {k: v[0] for k, v in FIELDS.items()}

_PLY = 1.5                 # every 2x is 1.5" thick
_METAL = 0.75              # matches PANEL_MATERIAL_PROFILE["METAL"]
_SOLAR_STANDOFF = 3.5      # metal to module underside, typical rail height
_MIN_PIECE = 1.5
_EPS = 1e-6


def normalize_config(raw: dict, base: dict | None = None) -> dict:
    """Merge raw over base (or DEFAULTS), validating every supplied key."""
    cfg = dict(DEFAULTS if base is None else base)
    for key, val in raw.items():
        spec = FIELDS.get(key)
        if spec is None:
            raise PostFrameError(f'Post frame: unknown setting "{key}"')
        default = spec[0]
        if isinstance(default, bool):
            if not isinstance(val, bool):
                raise PostFrameError(f'Post frame: "{key}" must be true or false')
        elif isinstance(default, str):
            if val not in spec[1]:
                raise PostFrameError(
                    f'Post frame: "{key}" must be one of {list(spec[1])}, '
                    f'got {val!r}')
        else:
            ok = isinstance(val, int if isinstance(default, int) else (int, float))
            if not ok or isinstance(val, bool) or not math.isfinite(val):
                raise PostFrameError(
                    f'Post frame: "{key}" must be '
                    f'{"an integer" if isinstance(default, int) else "a number"}')
            if not spec[1] <= val <= spec[2]:
                raise PostFrameError(
                    f'Post frame: "{key}" must be between {spec[1]} and '
                    f'{spec[2]}, got {val}')
            val = type(default)(val)
        cfg[key] = val
    return cfg


# ---------------------------------------------------------------------------
# Small geometry helpers
# ---------------------------------------------------------------------------

def _overlaps(a0, a1, b0, b1):
    return a0 < b1 - _EPS and b0 < a1 - _EPS


def subtract_rects(rect, holes):
    """Split rect (x0, y0, x1, y1) into rectangles that avoid the holes."""
    parts = [rect]
    for hx0, hy0, hx1, hy1 in holes:
        out = []
        for x0, y0, x1, y1 in parts:
            if not (_overlaps(x0, x1, hx0, hx1) and _overlaps(y0, y1, hy0, hy1)):
                out.append((x0, y0, x1, y1))
                continue
            cx0, cx1 = max(x0, hx0), min(x1, hx1)
            for r in ((x0, y0, cx0, y1), (cx1, y0, x1, y1),
                      (cx0, y0, cx1, hy0), (cx0, hy1, cx1, y1)):
                if r[2] - r[0] > _EPS and r[3] - r[1] > _EPS:
                    out.append(r)
        parts = out
    return parts


def clip_below(rect, top):
    """Clip a rectangle to the region below the sloped line top(s).

    Returns a CCW polygon, or [] when nothing is left.
    """
    x0, y0, x1, y1 = rect
    poly = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    out = []
    for i, p in enumerate(poly):
        q = poly[(i + 1) % 4]
        dp, dq = top(p[0]) - p[1], top(q[0]) - q[1]
        if dp >= 0:
            out.append(p)
        if dp * dq < 0:
            t = dp / (dp - dq)
            out.append((p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1])))
    clean = [p for i, p in enumerate(out)
             if math.dist(p, out[i - 1]) > 1e-4]
    if len(clean) < 3:
        return []
    area = sum(clean[i - 1][0] * p[1] - p[0] * clean[i - 1][1]
               for i, p in enumerate(clean)) / 2
    return clean if area > 0.01 else []


def splice(start, end, supports, max_len):
    """Split [start, end] at supports so no piece exceeds max_len."""
    cuts, pos = [start], start
    while end - pos > max_len + _EPS:
        ok = [s for s in supports
              if pos + _EPS < s <= pos + max_len + _EPS and s < end - _EPS]
        if not ok:
            raise PostFrameError(
                f'Post frame: no support within {max_len:g}" to splice a '
                f'{end - start:g}" run; add posts or reduce spacing')
        pos = max(ok)
        cuts.append(pos)
    return list(zip(cuts, cuts[1:] + [end]))


class SheetStock:
    """Assign pieces to 4x8 sheets, reusing offcuts. Never rotates a piece."""

    def __init__(self, width=96.0, height=48.0):
        self.size = (width, height)
        self.free = []

    def take(self, w, h) -> bool:
        """Return True when the piece starts a new sheet, False if offcut."""
        fits = [f for f in self.free if f[0] >= w - _EPS and f[1] >= h - _EPS]
        new = not fits
        if new:
            fw, fh = self.size
        else:
            best = min(fits, key=lambda f: f[0] * f[1])
            self.free.remove(best)
            fw, fh = best
        for r in ((fw - w, h), (fw, fh - h)):
            if min(r) > _MIN_PIECE:
                self.free.append(r)
        return new


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------

class _Plan:
    def __init__(self):
        self.pieces = []
        self.counts = {}

    def _name(self, role):
        self.counts[role] = self.counts.get(role, 0) + 1
        return f"{role}_{self.counts[role]:02d}"

    def lumber(self, role, nominal, start, axis, length, width_dir, *,
               orientation, treated=False, rise_per_in=0.0, rise_dir=None):
        """Add one member.

        start: centerline point at the member's start end.
        axis / width_dir: unit vectors for the long axis and wide face.
        rise_per_in / rise_dir: slope of an angled far-end cut across the
            member's thickness; `length` is then the long-point length.
        """
        if length < _MIN_PIECE:
            return
        try:
            stock = select_stock_length_in(nominal, length - 0.001)
        except ValueError:
            raise PostFrameError(
                f'Post frame: {role} needs a {length:.1f}" {nominal}, longer '
                f'than the {max(LENGTHS_BY_TYPE[nominal])} ft maximum stock',
            ) from None
        skew = 0.0
        if rise_per_in:
            # Local +Y is width_dir x axis (right-handed local frame).
            w, a = width_dir, axis
            t = (w[1]*a[2] - w[2]*a[1], w[2]*a[0] - w[0]*a[2],
                 w[0]*a[1] - w[1]*a[0])
            skew = rise_per_in * sum(x * y for x, y in zip(t, rise_dir))
        self.pieces.append({
            "kind": "LUMBER", "role": role, "name": self._name(role),
            "nominal": nominal, "start": start, "axis": axis,
            "width_dir": width_dir, "length_in": length, "stock_in": stock,
            "orientation": orientation, "treated": treated, "skew": skew,
            "cut_end_deg": math.degrees(math.atan(rise_per_in)),
        })

    def prisms(self, kind, role, polys, origin, u, v, n, thickness, **extra):
        """Add flat stock: polygons in (u, v) extruded along n."""
        if polys:
            self.pieces.append({
                "kind": kind, "role": role, "name": self._name(role),
                "polys": polys, "origin": origin, "u": u, "v": v, "n": n,
                "thickness": thickness, **extra})


def _rect_poly(r):
    return [(r[0], r[1]), (r[2], r[1]), (r[2], r[3]), (r[0], r[3])]


def compute_plan(cfg: dict) -> dict:
    """Return {'pieces': [...], 'summary': {...}} for a normalized config.

    Raises PostFrameError when the configuration can't be built.
    """
    L, D = cfg["length_in"], cfg["depth_in"]
    slope = cfg["pitch_rise_in"] / 12.0
    theta = math.atan(slope)
    cos, sin = math.cos(theta), math.sin(theta)
    plan = _Plan()
    X, Y, Z = (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)
    U, N = (0.0, cos, sin), (0.0, -sin, cos)      # up-slope, roof normal

    pt, pw = LUMBER_TYPES[cfg["post_nominal"]]    # pw runs along depth
    beam_h = LUMBER_TYPES[cfg["beam_nominal"]][1]
    raft_h = LUMBER_TYPES[cfg["rafter_nominal"]][1]
    beam_w = 2 * _PLY
    joist_h = LUMBER_TYPES[cfg["joist_nominal"]][1]
    deck = SHEET_THICKNESS_ACTUAL[("PLYWOOD", "3/4")]
    floor = cfg["floor"]
    if D < 2 * pw + 12 or L < 2 * pt + 12:
        raise PostFrameError("Post frame: building is too small for its posts")

    rim_z = cfg["floor_clearance_in"]
    floor_top = rim_z + joist_h + deck if floor else 0.0
    base = cfg["post_base_in"]

    def under(y):
        """Height of the rafter underside at depth y."""
        return floor_top + cfg["front_height_in"] + slope * y

    # Each beam's top is set by its low (front) edge, where the rafter bears.
    beams = (("FRONT", 0.0, under(0.0)), ("BACK", D - beam_w, under(D - beam_w)))
    if beams[0][2] - beam_h - max(base, floor_top) < 12:
        raise PostFrameError(
            "Post frame: front wall is too low to fit the beam above the floor")

    # --- Posts and piers ---
    n = cfg["posts_per_side"]
    step = (L - pt) / (n - 1)
    if step < pt + 12:
        raise PostFrameError("Post frame: too many posts for this length")
    post_x = [i * step for i in range(n)]
    post_cx = [x + pt / 2 for x in post_x]
    post_rects = []
    for (side, by, top), y0 in zip(beams, (0.0, D - pw)):
        for x in post_x:
            post_rects.append((x, y0, x + pt, y0 + pw))
            plan.lumber("Post", cfg["post_nominal"],
                        (x + pt / 2, y0 + pw / 2, base), Z,
                        top - beam_h - base, Y,
                        orientation='VERTICAL', treated=True)
    pier_r = cfg["pier_diameter_in"] / 2
    pier_h = cfg["pier_depth_in"] + base
    piers = pier_r > 0 and cfg["pier_depth_in"] > 0
    if piers:
        ring = [(pier_r * math.cos(a * math.pi / 12),
                 pier_r * math.sin(a * math.pi / 12)) for a in range(24)]
        for x0, y0, x1, y1 in post_rects:
            plan.prisms("REFERENCE", "Pier", [ring],
                        ((x0 + x1) / 2, (y0 + y1) / 2, -cfg["pier_depth_in"]),
                        X, Y, Z, pier_h)

    # --- Beams: two plies, splices over posts and staggered between plies ---
    rake, eave = cfg["rake_overhang_in"], cfg["eave_overhang_in"]
    bx0, bx1 = -rake, L + rake
    beam_max = max_stock_length_in(cfg["beam_nominal"])
    runs = splice(bx0, bx1, post_cx, beam_max)
    mirrored = [(L - b, L - a) for a, b in reversed(runs)]
    for _side, by, top in beams:
        for ply, ply_runs in enumerate((runs, mirrored)):
            for a, b in ply_runs:
                plan.lumber("Beam", cfg["beam_nominal"],
                            (a, by + _PLY * (ply + 0.5), top - beam_h / 2),
                            X, b - a, Z, orientation='HORIZONTAL')

    # --- Roof, laid out in the plane of the rafter underside ---
    roof_o = (0.0, -eave, under(-eave))
    roof_len = (D + 2 * eave) / cos

    def on_roof(x, u, v):
        return (x, roof_o[1] + u * cos - v * sin, roof_o[2] + u * sin + v * cos)

    raft_x = stud_positions(L, cfg["rafter_spacing_in"], _PLY)
    if rake >= 2 * _PLY:
        raft_x = [-rake] + list(raft_x) + [L + rake - _PLY]
    for x in raft_x:
        plan.lumber("Rafter", cfg["rafter_nominal"],
                    on_roof(x + _PLY / 2, 0.0, raft_h / 2), U, roof_len, N,
                    orientation='ANGLED')
    raft_cx = [x + _PLY / 2 for x in raft_x]
    purlin_w = LUMBER_TYPES["2x4"][1]
    runs = splice(bx0, bx1, raft_cx, max_stock_length_in("2x4"))
    mirrored = [(L - b, L - a) for a, b in reversed(runs)]
    for i, u in enumerate(stud_positions(roof_len, cfg["purlin_spacing_in"],
                                         purlin_w)):
        for a, b in (runs if i % 2 == 0 else mirrored):
            plan.lumber("Purlin", "2x4",
                        on_roof(a, u + purlin_w / 2, raft_h + _PLY / 2), X,
                        b - a, U, orientation='HORIZONTAL')
    top_v = raft_h + _PLY
    if cfg["roof_panels"]:
        fits = [(ln, key) for key, (_w, ln) in PANEL_SIZES.items()
                if ln >= roof_len - 0.001]
        if not fits:
            raise PostFrameError(
                f'Post frame: roof slope is {roof_len:.1f}", longer than the '
                f'longest metal panel')
        size_key = min(fits)[1]
        cover = PANEL_SIZES[size_key][0]
        x = bx0
        while x < bx1 - _EPS:
            x1 = min(x + cover, bx1)
            plan.prisms("PANEL", "RoofPanel", [_rect_poly((0, 0, x1 - x, roof_len))],
                        on_roof(x, 0.0, top_v), X, U, N, _METAL,
                        size_key=size_key)
            x = x1
        top_v += _METAL

    # --- Solar modules: portrait, centered, for fit checking only ---
    rows, cols = cfg["solar_rows"], cfg["solar_columns"]
    solar = None
    if rows and cols:
        sl, sw, gap = (cfg["solar_length_in"], cfg["solar_width_in"],
                       cfg["solar_gap_in"])
        aw, al = cols * sw + (cols - 1) * gap, rows * sl + (rows - 1) * gap
        if aw > bx1 - bx0 + _EPS or al > roof_len + _EPS:
            raise PostFrameError(
                f'Post frame: solar array is {aw:.1f}" wide x {al:.1f}" up the '
                f'slope, but the roof is {bx1 - bx0:.1f}" x {roof_len:.1f}"')
        mx, mu = (bx1 - bx0 - aw) / 2, (roof_len - al) / 2
        for r in range(rows):
            for c in range(cols):
                plan.prisms(
                    "REFERENCE", "SolarModule", [_rect_poly((0, 0, sw, sl))],
                    on_roof(bx0 + mx + c * (sw + gap), mu + r * (sl + gap),
                            top_v + _SOLAR_STANDOFF),
                    X, U, N, cfg["solar_thickness_in"])
        solar = {"modules": rows * cols, "array_width_in": round(aw, 2),
                 "array_slope_in": round(al, 2),
                 "side_margin_in": round(mx, 2), "eave_margin_in": round(mu, 2)}

    # --- Floor: doubled rims and joists hung between the posts, then decking ---
    if floor:
        jz = rim_z + joist_h / 2
        jn = cfg["joist_nominal"]
        for a, b in zip(post_x, post_x[1:]):
            for y in (0.5 * _PLY, 1.5 * _PLY, D - 1.5 * _PLY, D - 0.5 * _PLY):
                plan.lumber("FloorRim", jn, (a + pt, y, jz), X, b - a - pt, Z,
                            orientation='HORIZONTAL', treated=True)
        for x in stud_positions(L, cfg["joist_spacing_in"], _PLY):
            at_post = any(_overlaps(x, x + _PLY, p, p + pt) for p in post_x)
            inset = pw if at_post else beam_w
            plan.lumber("FloorJoist", jn, (x + _PLY / 2, inset, jz), Y,
                        D - 2 * inset, Z, orientation='HORIZONTAL',
                        treated=True)
        stock = SheetStock()
        y, row = 0.0, 0
        while y < D - _EPS:
            y1 = min(y + 48.0, D)
            x = 0.0
            x1 = min(48.0 if row % 2 else 96.0, L)    # stagger end joints
            while x < L - _EPS:
                parts = subtract_rects((x, y, x1, y1), post_rects)
                plan.prisms("SHEET", "FloorSheet", [_rect_poly(p) for p in parts],
                            (0.0, 0.0, rim_z + joist_h), X, Y, Z, deck,
                            material="PLYWOOD", callout="3/4", treated=True,
                            orientation='HORIZONTAL',
                            new_sheet=stock.take(x1 - x, y1 - y))
                x, x1 = x1, min(x1 + 96.0, L)
            y, row = y1, row + 1

    # --- Walls ---
    _walls(plan, cfg, L, D, slope, sin, cos, under, beams, beam_h, beam_w,
           post_x, pt, pw, floor_top, bx0, bx1)

    volume = len(post_rects) * math.pi * pier_r ** 2 * pier_h / 1728 if piers else 0.0
    return {"pieces": plan.pieces, "summary": {
        "roof_angle_deg": round(math.degrees(theta), 2),
        "roof_width_in": round(bx1 - bx0, 2),
        "roof_slope_length_in": round(roof_len, 2),
        "front_rafter_underside_above_floor_in": round(under(0) - floor_top, 2),
        "back_rafter_underside_above_floor_in": round(under(D) - floor_top, 2),
        "floor_top_above_grade_in": round(floor_top, 2),
        "highest_point_above_grade_in": round(
            on_roof(0, roof_len, top_v + (_SOLAR_STANDOFF
                    + cfg["solar_thickness_in"] if solar else 0))[2], 2),
        "post_spacing_in": round(step, 2),
        "post_count": len(post_rects),
        "concrete_cubic_ft": round(volume, 1),
        "solar": solar,
        "piece_counts": dict(plan.counts),
    }}


def _walls(plan, cfg, L, D, slope, sin, cos, under, beams, beam_h, beam_w,
           post_x, pt, pw, floor_top, bx0, bx1):
    """Stud infill, door framing and sheathing for all four walls."""
    X, Y, Z = (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)
    studs_on, sheath = cfg["wall_studs"], cfg["sheathing"]
    door_wall = cfg["door_wall"]
    if not studs_on and (sheath != "NONE" or door_wall != "NONE"):
        raise PostFrameError(
            "Post frame: sheathing and doors need wall_studs turned on")
    if not studs_on:
        return
    sn = cfg["stud_nominal"]
    depth = LUMBER_TYPES[sn][1]
    plate_drop = _PLY / cos          # raked plate, measured vertically
    header_h = LUMBER_TYPES[cfg["door_header_nominal"]][1]
    sheath_t = 0.0
    if sheath != "NONE":
        sheath_t = SHEET_THICKNESS_ACTUAL[(sheath, "1/2")]
        sheets = SheetStock(48.0, 96.0)
    sheet_bottom = cfg["floor_clearance_in"] if cfg["floor"] else floor_top

    long_posts = [(x, x + pt) for x in post_x]
    end_posts = [(0.0, pw), (D - pw, D)]
    front_under, back_under = (b[2] - beam_h for b in beams)
    walls = {
        # name: (length, posts, stud-top height, slope, to_world(s, inward, z))
        "FRONT": (L, long_posts, lambda s: front_under, 0.0,
                  lambda s, d, z: (s, d, z)),
        "BACK":  (L, long_posts, lambda s: back_under, 0.0,
                  lambda s, d, z: (s, D - d, z)),
        "LEFT":  (D, end_posts, lambda s: under(s) - plate_drop, slope,
                  lambda s, d, z: (d, s, z)),
        "RIGHT": (D, end_posts, lambda s: under(s) - plate_drop, slope,
                  lambda s, d, z: (L - d, s, z)),
    }
    for wall, (length, posts, top, rise, world) in walls.items():
        ends = wall in ("LEFT", "RIGHT")
        along, inward = (Y, X) if ends else (X, Y)
        door = None
        blocked = list(posts)
        if door_wall == wall:
            d0 = cfg["door_offset_in"]
            d1 = d0 + cfg["door_ro_width_in"]
            bay = (d0 - 2 * _PLY, d1 + 2 * _PLY)
            if bay[0] < 0 or bay[1] > length or any(
                    _overlaps(*bay, *p) for p in posts):
                raise PostFrameError(
                    f'Post frame: door and its studs ({bay[0]:g}" to '
                    f'{bay[1]:g}" along {wall}) hit a post or run off the wall')
            head = floor_top + cfg["door_ro_height_in"]
            limit = min(top(bay[0]), top(bay[1]))
            if head + header_h > limit + _EPS:
                raise PostFrameError(
                    f'Post frame: door and header need '
                    f'{head + header_h - floor_top:.1f}" above the floor, but '
                    f'{wall} has {limit - floor_top:.1f}" there')
            door = (d0, d1, head)
            blocked.append(bay)

        # Bottom plates between posts, broken at the door.
        for (_, a), (b, _) in zip(posts, posts[1:]):
            spans = [(a, b)]
            if door and a < door[0] < b:
                spans = [(a, door[0]), (door[1], b)]
            for p, q in spans:
                for r, t in splice(p, q, [s / 2 for s in range(
                        int(p * 2), int(q * 2))], max_stock_length_in(sn)):
                    plan.lumber("BottomPlate", sn,
                                world(r, depth / 2, floor_top + _PLY / 2),
                                along, t - r, inward, orientation='HORIZONTAL',
                                treated=True)

        def stud(role, s, z0, z1_at, cut=True):
            """Stud with left edge s; top follows the slope to long point."""
            angled = rise if cut else 0.0
            z1 = z1_at(s + _PLY) if angled else z1_at(s)
            plan.lumber(role, sn, world(s + _PLY / 2, depth / 2, z0), Z,
                        z1 - z0, inward, orientation='VERTICAL',
                        rise_per_in=angled, rise_dir=along)

        layout = stud_positions(length, cfg["stud_spacing_in"], _PLY)
        for s in layout:
            if not any(_overlaps(s, s + _PLY, *b) for b in blocked):
                stud("Stud", s, floor_top + _PLY, top)
        if door:
            d0, d1, head = door
            for s in (d0 - 2 * _PLY, d1 + _PLY):
                stud("KingStud", s, floor_top + _PLY, top)
            for s in (d0 - _PLY, d1):
                stud("JackStud", s, floor_top + _PLY, lambda _s: head, cut=False)
            for ply in (0, 1):
                plan.lumber("DoorHeader", cfg["door_header_nominal"],
                            world(d0 - _PLY, _PLY * (ply + 0.5),
                                  head + header_h / 2),
                            along, d1 - d0 + 2 * _PLY, Z,
                            orientation='HORIZONTAL')
            for s in layout:
                if s > d0 - _PLY + _EPS and s + _PLY < d1 + _PLY - _EPS:
                    stud("CrippleStud", s, head + header_h, top)
        if ends:
            # Raked top plate under the end rafter, from beam to beam.
            u_len = (D - 2 * beam_w - _PLY * sin) / cos
            y0 = beam_w + _PLY / 2 * sin
            z0 = under(beam_w) - _PLY / 2 * cos
            a, b = (0.0, cos, sin), X
            parts = splice(0.0, u_len,
                           [(s + _PLY / 2 - beam_w) / cos for s in layout],
                           max_stock_length_in(sn))
            for p, q in parts:
                cx = depth / 2 if wall == "LEFT" else L - depth / 2
                plan.lumber("RakePlate", sn,
                            (cx, y0 + p * cos, z0 + p * sin), a, q - p, b,
                            orientation='ANGLED')

        if sheath == "NONE":
            continue
        if ends:
            limit = under
            holes = [(by, bt - beam_h, by + beam_w, bt) for _, by, bt in beams]
            if bx0 > -_EPS:
                holes = []
        else:
            # Stay under the rafters, which descend past the front face.
            flat = under(-sheath_t) if wall == "FRONT" else beams[1][2]
            limit = (lambda s, f=flat: f)
            holes = []
        if door:
            holes.append((door[0], floor_top, door[1], door[2]))
        s = 0.0
        while s < length - _EPS:
            s1 = min(s + 48.0, length)
            z = sheet_bottom
            zmax = max(limit(s), limit(s1))
            while z < zmax - _EPS:
                z1 = min(z + 96.0, zmax)
                polys = [p for p in (clip_below(r, limit) for r in
                                     subtract_rects((s, z, s1, z1), holes)) if p]
                # Extrude outward from the post face, keeping n = u x v.
                flip = wall in ("BACK", "LEFT")
                u = tuple(-c for c in along) if flip else along
                if flip:
                    polys = [[(-a, b) for a, b in reversed(p)] for p in polys]
                if polys:
                    plan.prisms("SHEET", "Sheathing", polys, world(0.0, 0.0, 0.0),
                                u, Z, tuple(-c for c in inward) if wall in
                                ("FRONT", "LEFT") else inward, sheath_t,
                                material=sheath, callout="1/2", treated=False,
                                orientation='VERTICAL',
                                new_sheet=sheets.take(s1 - s, z1 - z))
                z = z1
            s = s1
