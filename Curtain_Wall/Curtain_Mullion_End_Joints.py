"""
CURTAIN SYSTEM MULLION JOIN FIXER  (v7)
Rhino.Inside.Revit | Grasshopper Python 3 component (Rhino 8) | Revit 2026

-------------------------------------------------------------------------------
WHAT IT DOES
-------------------------------------------------------------------------------
Finds Curtain Systems whose TYPE "Type Comments" match Filter_Text and sets
the join condition of each individual MULLION (instance level), like
"Toggle Mullion Join" in the Revit UI. Type parameters (including the type's
Join Condition) are NOT changed. Also reports grid line SEGMENTS that have
no mullion.

Revit API used: Mullion.JoinMullion() only. It makes the mullion continuous
at its ends and breaks the perpendicular mullions it meets there.
BreakMullion() is never used. Locked mullions are skipped and counted; lock
states are never changed.

-------------------------------------------------------------------------------
INPUTS  (all Item Access; type hints in brackets)
-------------------------------------------------------------------------------
Filter_Text      [str]  Text matched against the type's Type Comments.
                        Case and leading/trailing spaces are ignored.
Exact            [bool] True  = Type Comments must equal Filter_Text.
                        False = Type Comments only need to CONTAIN it.
Action           [int]  1 = Vertical mullions (interior and left/right
                            borders) run continuous through the interior
                            horizontals. Horizontal border mullions run
                            continuous and interrupt every vertical at the
                            top and bottom, including at the corners.
                        2 = Not yet defined. Returns an error, changes nothing.
Grid_Orientation [int]  Project-specific mapping of Grid 1 / Grid 2:
                        1 = Grid 1 is VERTICAL,   Grid 2 is HORIZONTAL.
                        2 = Grid 1 is HORIZONTAL, Grid 2 is VERTICAL.
                        Set it to match how the project's curtain system
                        types were modeled; it can differ between projects.
Run              [bool] True  = apply the joins to the model.
                        False = preview only: reports what WOULD be done.

-------------------------------------------------------------------------------
OUTPUTS
-------------------------------------------------------------------------------
Missing_Mullions [list of str] One line per matched curtain system: per grid,
                        the grid lines that have segments without a mullion,
                        as "LineID (empty segments / total segments)".
Message          [str]  Result, diagnostics and counts.

-------------------------------------------------------------------------------
HOW ACTION 1 WORKS
-------------------------------------------------------------------------------
Each mullion is classified per curtain grid:
  V  = vertical (interior or left/right border)
  HB = horizontal border (top/bottom: horizontal, not on any grid line)
  HI = horizontal interior (on a horizontal grid line) - never called
The two steps run in SEPARATE transactions inside one TransactionGroup, so
Revit fully resolves and commits the vertical joins before the horizontal
borders are joined. The group is assimilated: it is ONE undo in Revit.
  Transaction 1 (FIRST): JoinMullion() on every V   -> committed
  Transaction 2 (LAST):  JoinMullion() on every HB  -> committed
If either transaction fails, the whole group is rolled back.

-------------------------------------------------------------------------------
MESSAGE DIAGNOSTICS
-------------------------------------------------------------------------------
- Grids / grid lines / mullions found, and how many of each class.
- "Vertical mullions that are world-vertical": near 0 means GRID_1_IS_U is
  the wrong way round. Below MIN_VERTICAL_RATIO, Run is BLOCKED.
- "Corner vertical border segments": vertical borders with an end within
  CORNER_TOL of a horizontal border. "Shortened by transaction 2" compares
  their extents after T1 and after T2: proof the corners changed.
- Status of both transactions and the group, plus Revit errors/warnings.

-------------------------------------------------------------------------------
HOW THE CODE IS ORGANIZED
-------------------------------------------------------------------------------
1. Imports and document access
2. Settings
3. Helpers: filtering, geometry, failure handling, classification,
   empty grid segments, running one transaction
4. Main: validate inputs -> collect systems -> classify + report ->
   safety check -> TransactionGroup [T1 verticals, T2 horizontal borders]
   -> verify -> message
5. Assign outputs
"""

# =============================================================================
# 1. IMPORTS AND DOCUMENT ACCESS
# =============================================================================
import clr
clr.AddReference("RevitAPI")
from Autodesk.Revit import DB
from RhinoInside.Revit import Revit
import scriptcontext as sc

doc = Revit.ActiveDBDocument

# =============================================================================
# 2. SETTINGS
# =============================================================================
JOINT_TOL = 0.05          # ft, mullion end points closer than this = junction
SEG_TOL = 0.1             # ft, point-on-grid-line / segment midpoint match
CORNER_TOL = 0.5          # ft (6"), vertical border end to horizontal border
PARALLEL_COS = 0.98       # |cos| at or above this counts as parallel (~11 deg)
BBOX_TOL = 0.001          # ft, bounding box change that counts as "changed"
GRID_1_IS_U = False       # U lines = Grid 2, V lines = Grid 1 (verified on
                          # the Patient Tower model).
MIN_VERTICAL_RATIO = 0.5  # Run blocked if fewer verticals than this are
                          # world-vertical. Set 0 for sloped faces.

STICKY_CLASS = "MullionJoinFixer_FailureHandler_v3"
STICKY_LOG = "MullionJoinFixer_FailureLog_v3"


# =============================================================================
# 3. HELPERS
# =============================================================================
def _clean(s):
    return (s or "").strip().lower()


def type_comments(el_type):
    p = el_type.get_Parameter(DB.BuiltInParameter.ALL_MODEL_TYPE_COMMENTS)
    if p is None or not p.HasValue:
        return ""
    return p.AsString() or ""


def matches_filter(text, filt, exact):
    t, f = _clean(text), _clean(filt)
    if not t:
        return False
    return t == f if exact else f in t


# ---- Geometry ---------------------------------------------------------------
def unit_dir(curve):
    v = curve.GetEndPoint(1).Subtract(curve.GetEndPoint(0))
    return v.Normalize() if v.GetLength() > 1e-9 else None


def ends_of(c):
    return (c.GetEndPoint(0), c.GetEndPoint(1))


def min_dist(p, curves):
    best = float("inf")
    for c in curves:
        try:
            d = c.Distance(p)
        except Exception:
            continue
        if d < best:
            best = d
    return best


class PointHash(object):
    """Spatial hash for 'how many stored points are within tol of p'."""
    def __init__(self, tol):
        self.tol = tol
        self.cells = {}

    def _cell(self, p):
        t = self.tol
        return (int(p.X // t), int(p.Y // t), int(p.Z // t))

    def add(self, p):
        self.cells.setdefault(self._cell(p), []).append(p)

    def count_near(self, p):
        cx, cy, cz = self._cell(p)
        n = 0
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in (-1, 0, 1):
                    for q in self.cells.get((cx + dx, cy + dy, cz + dz), ()):
                        if p.DistanceTo(q) < self.tol:
                            n += 1
        return n


def grid_lines(line_ids):
    out = []
    for lid in line_ids:
        gl = doc.GetElement(lid)
        c = getattr(gl, "FullCurve", None) if gl else None
        if c is not None:
            out.append((lid, gl, c))
    return out


def first_dir(lines):
    for _, _, c in lines:
        d = unit_dir(c)
        if d is not None:
            return d
    return None


def is_vertical(d, vdir, hdir):
    if vdir is not None:
        return abs(d.DotProduct(vdir)) >= PARALLEL_COS
    if hdir is not None:
        return abs(d.DotProduct(hdir)) < PARALLEL_COS
    return abs(d.Z) >= 0.5          # fallback: world Z


def bbox_of(el):
    try:
        bb = el.get_BoundingBox(None)
    except Exception:
        bb = None
    return None if bb is None else (bb.Min, bb.Max)


def bbox_changed(a, b):
    if a is None or b is None:
        return False
    return a[0].DistanceTo(b[0]) > BBOX_TOL or a[1].DistanceTo(b[1]) > BBOX_TOL


# ---- Failure handling -------------------------------------------------------
def get_failure_handler():
    """IFailuresPreprocessor that dismisses warnings and logs everything.
    Cached in sticky so the .NET type is only defined once per Rhino session."""
    cls = sc.sticky.get(STICKY_CLASS)
    if cls is None:
        class _Handler(DB.IFailuresPreprocessor):
            __namespace__ = "MullionJoinFixerV3"

            def PreprocessFailures(self, fa):
                log = sc.sticky.setdefault(STICKY_LOG, [])
                for f in fa.GetFailureMessages():
                    sev = f.GetSeverity()
                    log.append((str(sev), f.GetDescriptionText()))
                    if sev == DB.FailureSeverity.Warning:
                        fa.DeleteWarning(f)
                return DB.FailureProcessingResult.Continue
        cls = _Handler
        sc.sticky[STICKY_CLASS] = cls
    return cls()


# ---- Classification ---------------------------------------------------------
def analyze_grid(grid, orientation):
    """Classify mullions of one CurtainGrid and find empty grid segments."""
    u = list(grid.GetUGridLineIds())
    v = list(grid.GetVGridLineIds())
    g1_ids, g2_ids = (u, v) if GRID_1_IS_U else (v, u)

    g1_lines, g2_lines = grid_lines(g1_ids), grid_lines(g2_ids)
    vert_lines = g1_lines if orientation == 1 else g2_lines
    horz_lines = g2_lines if orientation == 1 else g1_lines
    all_lines = g1_lines + g2_lines
    vdir, hdir = first_dir(vert_lines), first_dir(horz_lines)

    items = []      # (mullion, curve, kind, locked, direction)
    mid_hash = PointHash(SEG_TOL)
    end_hash = PointHash(JOINT_TOL)
    for mid in grid.GetMullionIds():
        m = doc.GetElement(mid)
        try:
            c = m.LocationCurve
        except Exception:
            c = None
        if c is None or not c.IsBound:
            continue
        d = unit_dir(c)
        if d is None:
            continue
        midpt = c.Evaluate(0.5, True)
        mid_hash.add(midpt)
        for p in ends_of(c):
            end_hash.add(p)
        on_line = any(fc.Distance(midpt) < SEG_TOL for _, _, fc in all_lines)
        if is_vertical(d, vdir, hdir):
            kind = "VI" if on_line else "VB"
        else:
            kind = "HI" if on_line else "HB"
        try:
            locked = bool(m.Lock)
        except Exception:
            locked = False
        items.append((m, c, kind, locked, d))

    def joint_ends(c):
        return sum(1 for p in ends_of(c) if end_hash.count_near(p) >= 2)

    def empty_segments(lines):
        out = []        # (line id, empty count, total count)
        for lid, gl, _ in lines:
            try:
                segs = list(gl.ExistingSegmentCurves)
            except Exception:
                segs = []
            empty = sum(1 for s in segs
                        if mid_hash.count_near(s.Evaluate(0.5, True)) == 0)
            if empty:
                out.append((lid.Value, empty, len(segs)))
        return out

    return {
        "items": items,
        "joint_ends": joint_ends,
        "empty_g1": empty_segments(g1_lines),
        "empty_g2": empty_segments(g2_lines),
        "n_lines": len(all_lines),
        "fallback": vdir is None and hdir is None,
    }


def grid_label(n, orientation):
    vertical = (n == 1) == (orientation == 1)
    return "Grid %d (%s)" % (n, "vertical" if vertical else "horizontal")


def fmt_empty(entries):
    lines = len(entries)
    segs = sum(e for _, e, _ in entries)
    ids = ", ".join("%d (%d/%d)" % (lid, e, t) for lid, e, t in entries)
    return "%d line(s), %d empty segment(s) [%s]" % (lines, segs, ids)


# ---- One transaction --------------------------------------------------------
def run_join_transaction(name, entries, done, failed, log):
    """JoinMullion() on every entry inside its own committed transaction.
    Returns the TransactionStatus."""
    sc.sticky[STICKY_LOG] = []
    t = DB.Transaction(doc, name)
    try:
        opts = t.GetFailureHandlingOptions()
        opts.SetFailuresPreprocessor(get_failure_handler())
        opts.SetClearAfterRollback(True)
        t.SetFailureHandlingOptions(opts)
    except Exception as ex:
        log.append(("Setup", "Failure handler not installed: %s" % ex))
    t.Start()
    status = None
    try:
        for m, ends in entries:
            try:
                m.JoinMullion()
                done.append(ends)
            except Exception:
                failed.append(m.Id.Value)
        status = t.Commit()
    finally:
        if t.HasStarted() and not t.HasEnded():
            t.RollBack()
            status = DB.TransactionStatus.RolledBack
    log.extend(sc.sticky.get(STICKY_LOG, []))
    return status


# =============================================================================
# 4. MAIN
# =============================================================================
def main():
    report = []

    # ---- Validate inputs ----------------------------------------------------
    if doc is None:
        return report, "ERROR: No active Revit document."
    filt = Filter_Text if "Filter_Text" in globals() else None
    if not _clean(filt):
        return report, "ERROR: Filter_Text is empty. Nothing was changed."
    exact = bool(Exact) if "Exact" in globals() and Exact is not None else True
    run = bool(Run) if "Run" in globals() and Run is not None else False

    try:
        action = int(Action)
    except Exception:
        return report, "ERROR: Action must be an integer (1 or 2)."
    if action == 2:
        return report, "ERROR: Action 2 is not yet defined. Nothing was changed."
    if action != 1:
        return report, "ERROR: Action %s is not valid. Use 1." % action

    try:
        orientation = int(Grid_Orientation)
    except Exception:
        return report, "ERROR: Grid_Orientation must be 1 or 2."
    if orientation not in (1, 2):
        return report, "ERROR: Grid_Orientation must be 1 or 2."

    # ---- Collect matching curtain systems -----------------------------------
    systems = []
    type_names = set()
    for cs in DB.FilteredElementCollector(doc).OfClass(DB.CurtainSystem):
        tp = doc.GetElement(cs.GetTypeId())
        if tp is None or not matches_filter(type_comments(tp), filt, exact):
            continue
        systems.append((cs, tp.Name))
        type_names.add(tp.Name)

    if not systems:
        return report, ("No curtain systems matched '%s' (%s match). "
                        "Nothing was changed."
                        % (filt, "exact" if exact else "contains"))

    # ---- Classify mullions + missing-mullion report (read-only) -------------
    verticals, h_borders = [], []      # (mullion, joint_end_count)
    vb_corner = []                     # unlocked vertical borders at a corner
    counts = {"VI": 0, "VB": 0, "HB": 0, "HI": 0}
    v_world_vertical = 0
    n_grids = n_lines = n_mullions = 0
    locked_count = 0
    fallback_grids = 0
    total_empty_segs = 0
    for cs, tname in systems:
        e1, e2 = [], []
        hb_curves = []
        vb_items = []
        grids = cs.CurtainGrids
        if grids is not None:
            for grid in grids:
                n_grids += 1
                info = analyze_grid(grid, orientation)
                n_lines += info["n_lines"]
                e1 += info["empty_g1"]
                e2 += info["empty_g2"]
                if info["fallback"]:
                    fallback_grids += 1
                for m, c, kind, locked, d in info["items"]:
                    n_mullions += 1
                    counts[kind] += 1
                    if kind in ("VI", "VB") and abs(d.Z) >= PARALLEL_COS:
                        v_world_vertical += 1
                    if kind == "HB":
                        hb_curves.append(c)
                    if kind == "HI":
                        continue
                    if locked:
                        locked_count += 1
                        continue
                    entry = (m, info["joint_ends"](c))
                    if kind in ("VI", "VB"):
                        verticals.append(entry)
                        if kind == "VB":
                            vb_items.append((m, c))
                    else:
                        h_borders.append(entry)
        for m, c in vb_items:
            if any(min_dist(p, hb_curves) < CORNER_TOL for p in ends_of(c)):
                vb_corner.append(m)

        total_empty_segs += sum(e for _, e, _ in e1) + sum(e for _, e, _ in e2)
        report.append(
            "CurtainSystem %d [%s] | %s: %s | %s: %s"
            % (cs.Id.Value, tname,
               grid_label(1, orientation), fmt_empty(e1),
               grid_label(2, orientation), fmt_empty(e2)))

    n_vertical = counts["VI"] + counts["VB"]

    # ---- Safety check -------------------------------------------------------
    ratio = (v_world_vertical / float(n_vertical)) if n_vertical else 1.0
    blocked = run and ratio < MIN_VERTICAL_RATIO
    if blocked:
        run = False

    # ---- Apply: TransactionGroup [T1 verticals FIRST, T2 h-borders LAST] ---
    done_v, done_h, failed, log = [], [], [], []
    s1 = s2 = group_ok = None
    changed_geom = corner_shortened = None
    corner_unchanged_ids = []
    if run:
        before = dict((m.Id.Value, bbox_of(m)) for m, _ in verticals + h_borders)
        tg = DB.TransactionGroup(doc, "Set curtain system mullion joins")
        tg.Start()
        group_ok = False
        try:
            s1 = run_join_transaction("Join vertical mullions",
                                      verticals, done_v, failed, log)
            if s1 == DB.TransactionStatus.Committed:
                after_t1 = dict((m.Id.Value, bbox_of(doc.GetElement(m.Id)))
                                for m in vb_corner)
                s2 = run_join_transaction("Join horizontal border mullions",
                                          h_borders, done_h, failed, log)
                if s2 == DB.TransactionStatus.Committed:
                    tg.Assimilate()
                    group_ok = True
        finally:
            if tg.HasStarted() and not tg.HasEnded():
                tg.RollBack()

        if group_ok:
            changed_geom = 0
            for m, _ in verticals + h_borders:
                el = doc.GetElement(m.Id)
                if el is not None and bbox_changed(before.get(m.Id.Value), bbox_of(el)):
                    changed_geom += 1
            corner_shortened = 0
            for m in vb_corner:
                el = doc.GetElement(m.Id)
                if el is not None and bbox_changed(after_t1.get(m.Id.Value), bbox_of(el)):
                    corner_shortened += 1
                else:
                    corner_unchanged_ids.append(m.Id.Value)
    else:
        done_v = [e for _, e in verticals]
        done_h = [e for _, e in h_borders]

    # ---- Build message ------------------------------------------------------
    lines = []
    if blocked:
        lines.append("BLOCKED: only %d of %d 'vertical' mullions are world-vertical, "
                     "so the classification is probably flipped. Nothing was "
                     "changed. Flip GRID_1_IS_U or check Grid_Orientation."
                     % (v_world_vertical, n_vertical))
    elif not run:
        lines.append("PREVIEW (Run = False): no changes made.")
    elif not group_ok:
        lines.append("FAILED: Revit did not commit (T1: %s, T2: %s). All changes "
                     "were rolled back." % (s1, s2))
    elif changed_geom == 0:
        lines.append("NO EFFECT: committed but no mullion geometry changed.")
    elif failed:
        lines.append("COMPLETED WITH ERRORS: some mullions failed.")
    else:
        lines.append("SUCCESS: mullion joins applied (one undo step).")

    lines.append("Matched %d curtain system(s) across %d type(s) [%s match on '%s']."
                 % (len(systems), len(type_names),
                    "exact" if exact else "contains", filt))
    lines.append("Found: %d grid(s), %d grid line(s), %d mullion(s)."
                 % (n_grids, n_lines, n_mullions))
    lines.append("Classified: vertical interior %d, vertical border %d, "
                 "horizontal border %d, horizontal interior %d."
                 % (counts["VI"], counts["VB"], counts["HB"], counts["HI"]))
    lines.append("Vertical mullions that are world-vertical: %d of %d."
                 % (v_world_vertical, n_vertical))
    lines.append("Corner vertical border segments: %d" % len(vb_corner))

    did = "called" if run else "would be called"
    lines.append("T1 (first) Join on vertical mullions:        %d %s"
                 % (len(done_v), did))
    lines.append("T2 (last)  Join on horizontal border mullions: %d %s"
                 % (len(done_h), did))
    verb = "set" if group_ok else "would be set"
    lines.append("Mullion end joints %s: %d" % (verb, sum(done_v) + sum(done_h)))
    lines.append("Locked mullions ignored: %d" % locked_count)
    if run:
        lines.append("Transaction status: T1 %s, T2 %s" % (s1, s2))
        if changed_geom is not None:
            lines.append("Mullions whose geometry changed: %d of %d"
                         % (changed_geom, len(verticals) + len(h_borders)))
        if corner_shortened is not None:
            lines.append("Corner vertical border segments shortened by T2: %d of %d"
                         % (corner_shortened, len(vb_corner)))
            if corner_unchanged_ids:
                lines.append("  Unchanged corner segment IDs (first 20): %s"
                             % corner_unchanged_ids[:20])
    if failed:
        lines.append("Mullions where Join raised an error: %d %s"
                     % (len(failed), failed[:20]))
    if log:
        errs = [d for s, d in log if "Warning" not in s]
        warns = [d for s, d in log if "Warning" in s]
        lines.append("Revit failures: %d error(s), %d warning(s) dismissed."
                     % (len(errs), len(warns)))
        for d in sorted(set(errs))[:5]:
            lines.append("  ERROR: %s" % d)
        for d in sorted(set(warns))[:3]:
            lines.append("  warning: %s" % d)
    if fallback_grids:
        lines.append("NOTE: %d curtain grid(s) had no grid lines; vertical was "
                     "judged against world Z." % fallback_grids)
    lines.append("Grid line segments without mullions: %d" % total_empty_segs)
    return report, "\n".join(lines)


# =============================================================================
# 5. OUTPUTS
# =============================================================================
try:
    Missing_Mullions, Message = main()
except Exception as ex:
    Missing_Mullions, Message = [], "ERROR: %s" % ex