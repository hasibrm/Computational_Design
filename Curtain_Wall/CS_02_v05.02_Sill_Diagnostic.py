"""
CS_02_Assign_Mullions - Revision 05.02 SILL DIAGNOSTIC
PREVIEW ONLY: Apply is ignored. Inspect the SILL TRACE in Message.
Independent top and bottom border rules for parapets, heads and sills.
Grasshopper Python 3 / Rhino.Inside.Revit

INPUTS
    Filter_Text              Item / str
    Exact                    Item / bool
    Top_Floor                Item / str / Optional
    TF_Exact                 Item / bool / Optional
    Ground_Floor             Item / str / Optional
    GF_Exact                 Item / bool / Optional
    V_Rules                  List / str / Optional
    H_Rules                  List / str / Optional
    Left_Border              List / str / Optional
    Right_Border             List / str / Optional
    Top_Border               List / str / Optional
    Bottom_Border            List / str / Optional
    Parapet_Top_Rules         List / str / Optional
    Ground_Floor_Head_Rules   List / str / Optional
    Ground_Floor_Sill_Rules   List / str / Optional
    Tolerance_mm             Item / float
    Run                      Item / bool
    Apply                    Item / bool

OUTPUTS
    Mullions
    Target_Types
    Report
    Changed
    Created
    Issues
    Panel_Catalog
    Mullion_Catalog
    Orientation
    Message

RULE FORMATS
    Vertical:
        Left Family : Type | Right Family : Type | Mullion Family : Type

    Horizontal:
        Above Family : Type | Below Family : Type | Mullion Family : Type

    Border / parapet / ground-floor head or sill:
        Panel or Door Family : Type | Mullion Family : Type

    Intentional omission:
        Replace the target mullion name with NONE.

BEHAVIOR
    Filter Curtain Systems by TYPE Comments.
    Top_Floor and Ground_Floor independently match INSTANCE Comments.
    TF_Exact and GF_Exact control exact versus substring matching.
    Matching ignores capitalization and leading/trailing whitespace.
    Blank text disables its respective override.
    Validate only the horizontal border lists selected by at least one system.
    Match the panel or parent door below a head and above a sill.

    Instance matches         Top rule                    Bottom rule
    Neither                  Top_Border                  Bottom_Border
    Top only                 Parapet_Top_Rules           Bottom_Border
    Ground only              Ground_Floor_Head_Rules     Ground_Floor_Sill_Rules
    Both                     Parapet_Top_Rules           Ground_Floor_Sill_Rules

    Missing pairings are reported and skipped without a fallback.
    Run=True analyzes only. This diagnostic cannot apply edits.

    Catalog Curtain Panel and parent Door types belonging to selected grids.
    Process each curtain grid independently.
    Use parent door geometry when reference grid lines are unavailable.
    Do not process nested family members as neighboring panels.
    NONE prevents creation and reports existing mullion conflicts.
    Never delete a mullion to satisfy NONE.
    No Revit transactions are started.
    Preserve parent panel/door type assignments.

LIMITATIONS
    Planar facades with straight vertical/horizontal segments.
    Door geometry must resolve uniquely to a cell in its owning grid.
    Missing borders without an accessible grid line cannot be created.
    A continuous mullion must resolve to one target along its full length.
    Does not modify schedules, family nesting, or shared-family settings.
"""

import math
import clr

clr.AddReference("RevitAPI")
clr.AddReference("RhinoInside.Revit")

from System import Int32, Int64
from Autodesk.Revit import DB
from RhinoInside.Revit import Revit
from Grasshopper.Kernel import GH_RuntimeMessageLevel


# Initialize outputs.
Mullions = []
Target_Types = []
Report = []
Changed = []
Created = []
Issues = []
Panel_Catalog = []
Mullion_Catalog = []
Orientation = []
Message = ""

doc = Revit.ActiveDBDocument

RULE_INPUTS = (
    ("V_Rules", 2),
    ("H_Rules", 2),
    ("Left_Border", 1),
    ("Right_Border", 1),
    ("Top_Border", 1),
    ("Bottom_Border", 1),
    ("Parapet_Top_Rules", 1),
    ("Ground_Floor_Head_Rules", 1),
    # 05.02: One panel or parent door above the bottom border.
    ("Ground_Floor_Sill_Rules", 1),
)

# All one-member rules participate in the missing-border audit.
BORDER_RULES = {name for name, count in RULE_INPUTS if count == 1}
HORIZONTAL_BORDER_RULES = BORDER_RULES - {"Left_Border", "Right_Border"}


# ------------------------------------------------------------
# General helpers
# ------------------------------------------------------------

def value(name, default=None):
    result = globals().get(name)
    return default if result is None else result


def number(eid):
    try:
        return int(eid.Value)
    except AttributeError:
        return int(eid.IntegerValue)


def element_id(n):
    try:
        return DB.ElementId(Int64(n))
    except TypeError:
        return DB.ElementId(Int32(n))


def element(n):
    return doc.GetElement(element_id(n))


def issue(context, error):
    Issues.append("{}: {}".format(context, error))


def label(item):
    parameter = item.get_Parameter(
        DB.BuiltInParameter.SYMBOL_NAME_PARAM
    )
    name = parameter.AsString() if parameter else None

    if not name:
        name = DB.Element.Name.GetValue(item)

    return "{} : {}".format(item.FamilyName, name)


def type_name(n):
    # None is the internal representation of the NONE mullion target.
    if n is None:
        return "NONE"

    item = element(n)
    return label(item) if item else "<missing type {}>".format(n)


def collect(cls, types=False):
    collector = DB.FilteredElementCollector(doc).OfClass(cls)

    try:
        if types:
            return list(collector.WhereElementIsElementType())
        return list(collector.WhereElementIsNotElementType())
    finally:
        collector.Dispose()


def xyz_text(point):
    return "({:.6f}, {:.6f}, {:.6f})".format(
        point.X, point.Y, point.Z
    )


def grid_label(data):
    return "System {} / grid {}".format(
        data["system"], data["index"]
    )


def segment_label(curve):
    return "{} -> {} ft".format(
        xyz_text(curve.GetEndPoint(0)),
        xyz_text(curve.GetEndPoint(1)),
    )


def category_ids():
    result = {}

    for name, built_in in (
        ("panel", DB.BuiltInCategory.OST_CurtainWallPanels),
        ("door", DB.BuiltInCategory.OST_Doors),
    ):
        category = DB.Category.GetCategory(doc, built_in)

        if category is None:
            raise ValueError(
                "Required category '{}' is unavailable.".format(name)
            )

        result[name] = number(category.Id)

    return result


def member_kind(item, categories):
    # Only top-level grid members participate in pairing.
    if isinstance(item, DB.FamilyInstance):
        if item.SuperComponent is not None:
            return None

    if item.Category is None:
        return None

    cid = number(item.Category.Id)

    if cid == categories["panel"]:
        return "panel"

    if cid == categories["door"]:
        return "door"

    return None


# ------------------------------------------------------------
# System filtering and horizontal border rule selection
# ------------------------------------------------------------

def matching_systems(text, exact):
    cache = {}
    result = []
    needle = text.strip().casefold()

    for system in collect(DB.CurtainSystem):
        tid = number(system.GetTypeId())

        if tid not in cache:
            system_type = element(tid)

            if system_type is None:
                raise ValueError(
                    "Cannot resolve Curtain System type {}.".format(tid)
                )

            parameter = system_type.get_Parameter(
                DB.BuiltInParameter.ALL_MODEL_TYPE_COMMENTS
            )

            comments = (
                (parameter.AsString() or "")
                if parameter else ""
            ).strip().casefold()

            cache[tid] = (
                comments == needle
                if exact else needle in comments
            )

        if cache[tid]:
            result.append(system)

    return result


def text_matches(comments, text, exact):
    # NEW: Shared matching for top-floor and ground-floor overrides.
    needle = text.strip().casefold()

    # Blank input disables this override, including substring matching.
    if not needle:
        return False

    haystack = (comments or "").strip().casefold()
    return haystack == needle if exact else needle in haystack


def horizontal_border_rules(system, top_text, tf_exact, ground_text, gf_exact):
    # MODIFIED: Read instance Comments once for both independent filters.
    parameter = system.get_Parameter(
        DB.BuiltInParameter.ALL_MODEL_INSTANCE_COMMENTS
    )
    comments = (parameter.AsString() or "") if parameter else ""

    top_match = text_matches(comments, top_text, tf_exact)
    ground_match = text_matches(comments, ground_text, gf_exact)

    # 05.02: A parapet takes priority over a ground-floor head only at the top.
    if top_match:
        top = "Parapet_Top_Rules"
    elif ground_match:
        top = "Ground_Floor_Head_Rules"
    else:
        top = "Top_Border"

    # Ground-floor sills still apply when the same system has a parapet.
    bottom = "Ground_Floor_Sill_Rules" if ground_match else "Bottom_Border"
    return top, bottom


def filter_description(text, exact):
    # NEW: Report each filter independently; another override may still apply.
    if not text:
        return "disabled (blank input)"

    return "{!r} ({}, instance Comments)".format(
        text, "exact" if exact else "contains"
    )


# ------------------------------------------------------------
# Grid inventory and catalogs
# ------------------------------------------------------------

def inventory(systems, categories):
    # Collect members through grid ownership; never scan all project doors.
    records = []
    used_types = {}
    door_ids = set()

    for system in systems:
        for index, grid in enumerate(system.CurtainGrids):
            context = "System {} / grid {}".format(
                number(system.Id), index
            )
            members = {}

            for pid in grid.GetPanelIds():
                item = doc.GetElement(pid)

                if item is None:
                    issue(
                        context,
                        "Cannot read member {}.".format(number(pid))
                    )
                    continue

                kind = member_kind(item, categories)

                if kind is None:
                    category_name = (
                        item.Category.Name if item.Category else "<none>"
                    )
                    issue(
                        context,
                        "Member {} is unsupported or nested "
                        "(category: {}). Its cell will remain unresolved."
                        .format(number(pid), category_name)
                    )
                    continue

                item_type = doc.GetElement(item.GetTypeId())

                if not isinstance(item_type, DB.ElementType):
                    issue(
                        context,
                        "Cannot resolve member {} type.".format(number(pid))
                    )
                    continue

                members[number(pid)] = {
                    "element": item,
                    "kind": kind,
                }

                used_types[number(item_type.Id)] = item_type

                if kind == "door":
                    door_ids.add(number(pid))

            records.append({
                "system_element": system,
                "system": number(system.Id),
                "index": index,
                "grid": grid,
                "members": members,
            })

    return records, list(used_types.values()), door_ids


def name_index(items):
    result = {}

    for item in items:
        result.setdefault(
            label(item).strip(), []
        ).append(number(item.Id))

    return result


def catalog(index):
    result = []

    for name in sorted(index, key=lambda x: (x.casefold(), x)):
        ids = index[name]

        if len(ids) == 1:
            result.append(name)
        else:
            result.append(
                "{} [AMBIGUOUS: IDs {}]".format(
                    name, ", ".join(str(n) for n in ids)
                )
            )

    return result


def resolve(name, index):
    matches = index.get(name.strip(), [])

    if not matches:
        raise ValueError("Type not found: '{}'.".format(name))

    if len(matches) != 1:
        raise ValueError("Ambiguous type name: '{}'.".format(name))

    return matches[0]


# ------------------------------------------------------------
# Pairing rules, including NONE
# ------------------------------------------------------------

def input_lines(name):
    raw = value(name, [])
    items = [raw] if isinstance(raw, str) else list(raw)
    result = []

    for item in items:
        if item is None:
            continue

        for line in str(item).splitlines():
            line = line.strip()

            if line and not line.startswith("#"):
                result.append(line)

    return result


# Trace the exact data delivered in this solution, without changing its structure.
SILL = "Ground_Floor_Sill_Rules"
trace_status = []
trace_rows = []
trace_hits = {}
trace_ids = {}


def trace_input():
    raw = globals().get(SILL)
    trace_status.append("Python input: {} | value type: {}".format(
        "present" if SILL in globals() else "MISSING", type(raw).__name__))
    try:
        ports = list(ghenv.Component.Params.Input)
        port = next((p for p in ports if SILL in (p.NickName, p.Name)), None)
        if port is None:
            trace_status.append("Check port spelling. Available inputs: " +
                                ", ".join(str(p.NickName) for p in ports))
        else:
            trace_status.append("Port: {} | access: {} | branches: {} | items: {}".format(
                port.NickName, port.Access, port.VolatileData.PathCount,
                port.VolatileData.DataCount))
            if str(port.Access).lower().endswith("item") or port.VolatileData.PathCount > 1:
                trace_status.append("Check List Access and branch separation; compare received rows below.")
    except Exception as error:
        trace_status.append("Port metadata unavailable: {}".format(error))


def trace_lookup(key, rule, context, lo, hi):
    # Count interval checks, not distinct physical mullions.
    tid = key[0]
    if rule is None:
        status = "MISS"
    elif rule["error"]:
        status = "TARGET ERROR"
    else:
        status = "MATCH"
    signature = (status, tid)
    if signature not in trace_hits:
        trace_hits[signature] = [0, "{} | local interval {:.4f} to {:.4f} ft".format(
            context, lo, hi)]
    trace_hits[signature][0] += 1


def trace_text():
    result = ["=== SILL TRACE | v05.02 | PREVIEW ONLY ==="] + list(trace_status)
    if not trace_hits:
        result.append("No ground-floor sill lookup reached. Check activation, grids and validation.")
    for (status, tid), (count, sample) in sorted(trace_hits.items(),
            key=lambda pair: (pair[0][0] == "MATCH", pair[0][1])):
        result.append("{} | panel/door type ID {} | {!r} | row {} | {} checks".format(
            status, tid, type_name(tid), trace_ids.get(tid, "absent"), count))
        if status != "MATCH":
            result.append("  Example: " + sample)
    result.extend(trace_rows)
    result.append("=== END SILL TRACE ===")
    return "\n".join(result)


def parse_rules(panel_index, mullion_index, active_borders):
    result = {}
    fatal_errors = []

    for rule_name, panel_count in RULE_INPUTS:
        # 05.02: Ignore unused head, parapet, sill and ordinary border lists.
        if rule_name in HORIZONTAL_BORDER_RULES and rule_name not in active_borders:
            result[rule_name] = {}
            continue

        entries = {}
        seen = set()

        received = input_lines(rule_name)
        if rule_name == SILL:
            trace_status.append("Nonblank, non-comment rows received this run: {}".format(len(received)))
        for row, line in enumerate(received, 1):
            if rule_name == SILL:
                trace_rows.append("Row {}: {!r}".format(row, line))
            context = "{} row {}".format(rule_name, row)
            parts = [part.strip() for part in line.split("|")]

            if (
                len(parts) != panel_count + 1
                or any(not part for part in parts)
            ):
                fatal_errors.append(
                    "{}: expected {} nonempty columns separated by |."
                    .format(context, panel_count + 1)
                )
                continue

            try:
                key = tuple(
                    resolve(part, panel_index)
                    for part in parts[:-1]
                )
            except Exception as error:
                fatal_errors.append("{}: {}".format(context, error))
                continue

            if key in seen:
                fatal_errors.append(
                    "{}: duplicate panel/door combination.".format(context)
                )
                continue

            seen.add(key)
            if rule_name == SILL:
                trace_ids[key[0]] = row
                trace_rows.append("  Panel/door type ID: {}".format(key[0]))

            # NONE is a valid target, not a missing type.
            if parts[-1].casefold() == "none":
                entries[key] = {
                    "target": None,
                    "error": None,
                }
                continue

            try:
                entries[key] = {
                    "target": resolve(parts[-1], mullion_index),
                    "error": None,
                }
            except Exception as error:
                entries[key] = {
                    "target": None,
                    "error": str(error),
                }
                issue(context, error)

        if rule_name == SILL:
            for key, entry in entries.items():
                target = entry["target"]
                status = entry["error"] or ("NONE" if target is None else "mullion type ID {}".format(target))
                trace_rows.append("  Row {} resolved target: {}".format(trace_ids[key[0]], status))
            trace_status.append("Parsed keys: {} | usable (including NONE): {}".format(
                len(entries), sum(not entry["error"] for entry in entries.values())))
        result[rule_name] = entries

    if fatal_errors:
        Issues.extend(fatal_errors)
        raise ValueError("Invalid pairing rules. See Issues.")

    return result


# ------------------------------------------------------------
# Geometry helpers
# ------------------------------------------------------------

def point_key(point):
    return (
        round(point.X, 6),
        round(point.Y, 6),
        round(point.Z, 6),
    )


def curve_key(curve):
    return tuple(sorted((
        point_key(curve.GetEndPoint(0)),
        point_key(curve.GetEndPoint(1)),
    )))


def cell_key(loops):
    edges = []

    for loop in loops:
        for i, point in enumerate(loop):
            other = loop[(i + 1) % len(loop)]
            edges.append(tuple(sorted((
                point_key(point), point_key(other)
            ))))

    return tuple(sorted(edges))


def loops_of(cell):
    result = []

    for array in cell.CurveLoops:
        curves = list(array)

        if len(curves) < 3:
            raise ValueError("Invalid curtain-cell boundary.")

        points = []

        for i, curve in enumerate(curves):
            if not isinstance(curve, DB.Line):
                raise ValueError("Curved cell edges are unsupported.")

            following = curves[(i + 1) % len(curves)]

            if curve.GetEndPoint(1).DistanceTo(
                following.GetEndPoint(0)
            ) > 1e-6:
                raise ValueError("Cell boundary is not ordered/closed.")

            points.append(curve.GetEndPoint(0))

        result.append(points)

    if not result:
        raise ValueError("Cell has no boundary loops.")

    return result


def inside(point, loops):
    x, y = point
    result = False

    for loop in loops:
        previous = len(loop) - 1

        for i in range(len(loop)):
            ax, ay = loop[i]
            bx, by = loop[previous]

            if (ay > y) != (by > y):
                crossing = (bx - ax) * (y - ay) / (by - ay) + ax

                if x < crossing:
                    result = not result

            previous = i

    return result


def on_boundary(point, loops, tolerance):
    # Accept points on a cell edge within the geometric tolerance.
    for loop in loops:
        for i, a in enumerate(loop):
            b = loop[(i + 1) % len(loop)]
            dx = b[0] - a[0]
            dy = b[1] - a[1]
            length2 = dx * dx + dy * dy

            t = 0.0 if length2 == 0 else max(
                0.0,
                min(
                    1.0,
                    (
                        (point[0] - a[0]) * dx
                        + (point[1] - a[1]) * dy
                    ) / length2
                )
            )

            distance = math.hypot(
                point[0] - a[0] - t * dx,
                point[1] - a[1] - t * dy,
            )

            if distance <= tolerance:
                return True

    return False


def axis(a, b, tolerance):
    dx = abs(b[0] - a[0])
    dy = abs(b[1] - a[1])

    if dx <= tolerance and dy > tolerance:
        return (
            "V", (a[0] + b[0]) / 2,
            min(a[1], b[1]), max(a[1], b[1])
        )

    if dy <= tolerance and dx > tolerance:
        return (
            "H", (a[1] + b[1]) / 2,
            min(a[0], b[0]), max(a[0], b[0])
        )

    raise ValueError("Diagonal or shorter-than-tolerance segment.")


def solid_samples(item):
    # Read physical geometry, including nested geometry in the parent.
    # Nested elements do not become separate pairing participants.
    options = DB.Options()
    options.DetailLevel = DB.ViewDetailLevel.Fine
    options.IncludeNonVisibleObjects = False
    options.ComputeReferences = False

    geometry = item.get_Geometry(options)

    if geometry is None:
        raise ValueError("Parent assembly has no readable geometry.")

    points = []

    def walk(objects, transform):
        for obj in objects:
            if isinstance(obj, DB.GeometryInstance):
                walk(
                    obj.GetSymbolGeometry(),
                    transform.Multiply(obj.Transform)
                )

            elif isinstance(obj, DB.Solid):
                if obj.Faces.Size == 0 or obj.Volume <= 1e-9:
                    continue

                for edge in obj.Edges:
                    vertices = list(edge.Tessellate())

                    for point in vertices:
                        points.append(transform.OfPoint(point))

                    # Include edge midpoints in the containment check.
                    for a, b in zip(vertices[:-1], vertices[1:]):
                        points.append(
                            transform.OfPoint(
                                a.Add(b).Multiply(0.5)
                            )
                        )

    walk(geometry, DB.Transform.Identity)

    if not points:
        raise ValueError("Parent assembly has no usable solid geometry.")

    return points


# ------------------------------------------------------------
# Parent door to curtain-cell association
# ------------------------------------------------------------

def geometry_cell(item, cells, project, tolerance):
    # Find a unique containing cell in this grid only.
    # No nearest-cell or list-order assumptions are used.
    points = {
        (
            round(project(point)[0], 7),
            round(project(point)[1], 7),
        )
        for point in solid_samples(item)
    }

    xs = [point[0] for point in points]
    ys = [point[1] for point in points]

    if (
        max(xs) - min(xs) <= tolerance
        or max(ys) - min(ys) <= tolerance
    ):
        raise ValueError("Parent geometry has a degenerate facade footprint.")

    candidates = []

    for key, cell in cells.items():
        loops = cell["loops"]

        if all(
            inside(point, loops)
            or on_boundary(point, loops, tolerance)
            for point in points
        ):
            candidates.append(key)

    if len(candidates) == 0:
        raise ValueError(
            "Parent geometry does not fit wholly within one curtain cell. "
            "It may extend beyond its cell or require another mapping method."
        )

    if len(candidates) > 1:
        raise ValueError(
            "Parent geometry fits multiple curtain cells; association is ambiguous."
        )

    return candidates[0]


# ------------------------------------------------------------
# Read each grid independently
# ------------------------------------------------------------

def read_grid(record, tolerance, snapshots, border_rules):
    # 05.02: Every grid of this system uses the same head and sill selections.
    top_rule, bottom_rule = border_rules
    grid = record["grid"]
    context = grid_label(record)
    cells = {}

    for cell in grid.GetCurtainCells():
        loops = loops_of(cell)
        key = cell_key(loops)

        if key in cells:
            issue(
                context,
                "Repeated identical cell boundary; using one geometric record."
            )
            continue

        cells[key] = {
            "world": loops,
            "type": None,
            "members": set(),
            "ambiguous": False,
        }

    if not cells:
        raise ValueError("No curtain cells.")

    # Prefer regular panel orientation; door swing flips must not reverse it.
    panel_normals = []
    door_normals = []

    for pid, member in record["members"].items():
        item = member["element"]
        snapshots[pid] = number(item.GetTypeId())

        try:
            normal = item.FacingOrientation

            if normal.GetLength() < 1e-9:
                raise ValueError("Facing direction is zero.")

            if member["kind"] == "panel":
                panel_normals.append(normal.Normalize())
            else:
                door_normals.append(normal.Normalize())

        except Exception as error:
            issue("{} / member {}".format(context, pid), error)

    normals = panel_normals if panel_normals else door_normals

    if not normals:
        raise ValueError("No readable exterior orientation.")

    normal = normals[0]

    if any(normal.DotProduct(n) < 0.999999 for n in normals):
        raise ValueError(
            "Reference exterior directions disagree within this grid."
        )

    origin = next(iter(cells.values()))["world"][0][0]

    for cell in cells.values():
        for loop in cell["world"]:
            for point in loop:
                if abs(
                    point.Subtract(origin).DotProduct(normal)
                ) > tolerance:
                    raise ValueError(
                        "Grid is not planar in the reference facing plane."
                    )

    right = DB.XYZ.BasisZ.CrossProduct(normal)

    if right.GetLength() < 1e-6:
        raise ValueError("Cannot define facade up on a horizontal face.")

    right = right.Normalize()
    up = normal.CrossProduct(right).Normalize()

    def project(point):
        delta = point.Subtract(origin)
        return delta.DotProduct(right), delta.DotProduct(up)

    for cell in cells.values():
        cell["loops"] = [
            [project(point) for point in loop]
            for loop in cell["world"]
        ]

    def assign(key, pid, tid):
        cell = cells[key]

        if cell["members"] and pid not in cell["members"]:
            issue(
                context,
                "Multiple parent members resolve to one cell: {}."
                .format(", ".join(
                    str(n) for n in sorted(cell["members"] | {pid})
                ))
            )
            cell["ambiguous"] = True

        cell["members"].add(pid)

        if cell["type"] is not None and cell["type"] != tid:
            cell["ambiguous"] = True

        if not cell["ambiguous"]:
            cell["type"] = tid

    geometry_mapped_doors = []

    for pid, member in record["members"].items():
        item = member["element"]
        tid = number(item.GetTypeId())

        try:
            if isinstance(item, DB.Panel):
                # Standard panels retain their direct API cell relationship.
                invalid = DB.ElementId.InvalidElementId
                refs = item.GetRefGridLines(invalid, invalid)

                if refs is None or len(refs) < 2:
                    raise ValueError("Cannot read panel reference grid lines.")

                cell = grid.GetCell(refs[-2], refs[-1])

                if cell is None:
                    raise ValueError("Panel reference cell was not found.")

                key = cell_key(loops_of(cell))

                if key not in cells:
                    raise ValueError("Panel cell is outside this grid.")

            else:
                # Parent door assemblies use their geometry, not nested IDs.
                key = geometry_cell(
                    item, cells, project, tolerance
                )

                if member["kind"] == "door":
                    geometry_mapped_doors.append(pid)

            assign(key, pid, tid)

        except Exception as error:
            issue(
                "{} / {} {}".format(context, member["kind"], pid),
                "Cell association failed: {}".format(error)
            )

    mullions = {}

    for mid in grid.GetMullionIds():
        item = doc.GetElement(mid)

        if not isinstance(item, DB.Mullion):
            raise ValueError(
                "Cannot read mullion {}.".format(number(mid))
            )

        mullions[number(mid)] = item

    segments = {}
    line_ids = set()

    ids = (
        list(grid.GetUGridLineIds())
        + list(grid.GetVGridLineIds())
    )

    for gid in ids:
        line_id = number(gid)
        line_ids.add(line_id)
        line = doc.GetElement(gid)

        if not isinstance(line, DB.CurtainGridLine):
            raise ValueError(
                "Cannot read grid line {}.".format(line_id)
            )

        for curve in line.ExistingSegmentCurves:
            if not isinstance(curve, DB.Line):
                raise ValueError(
                    "Curved grid segment on line {} is unsupported."
                    .format(line_id)
                )

            key = (line_id, curve_key(curve))
            segments[key] = {
                "line": line_id,
                "curve": curve.Clone(),
            }

    return {
        "system": record["system"],
        "index": record["index"],
        "normal": normal,
        "origin": origin,
        "right": right,
        "up": up,
        "cells": cells,
        "mullions": mullions,
        "segments": segments,
        "line_ids": sorted(line_ids),
        "top_rule": top_rule,
        "bottom_rule": bottom_rule,
        "mapped_doors": geometry_mapped_doors,
    }


# ------------------------------------------------------------
# Duplicate-grid diagnostics
# ------------------------------------------------------------

def report_duplicate_grids(grids):
    signatures = {}

    for data in grids:
        signature = (
            tuple(sorted(data["cells"].keys())),
            tuple(sorted(
                curve_key(segment["curve"])
                for segment in data["segments"].values()
            )),
        )
        signatures.setdefault(signature, []).append(data)

    count = 0

    for matches in signatures.values():
        if len(matches) < 2:
            continue

        count += 1

        descriptions = [
            "{} [grid-line IDs: {}]".format(
                grid_label(data),
                ", ".join(str(n) for n in data["line_ids"]) or "none",
            )
            for data in matches
        ]

        issue(
            "Matching complete curtain grids",
            "{}. Diagnostic only; processing is not blocked."
            .format(" | ".join(descriptions))
        )

    return count


# ------------------------------------------------------------
# Analyze assignments within one grid
# ------------------------------------------------------------

def analyze(data, rules, tolerance):
    context = grid_label(data)
    origin = data["origin"]
    right = data["right"]
    up = data["up"]

    # 05.02: Show the actual rule lists selected for both horizontal borders.
    Orientation.append(
        "{} | exterior {} | right {} | up {} | Top rule: {} | Bottom rule: {}"
        .format(context, xyz_text(data["normal"]), xyz_text(right),
                xyz_text(up), data["top_rule"], data["bottom_rule"])
    )

    def project(point):
        delta = point.Subtract(origin)
        return delta.DotProduct(right), delta.DotProduct(up)

    def curve_axis(curve):
        if not isinstance(curve, DB.Line):
            raise ValueError("Curved mullion is unsupported.")

        return axis(
            project(curve.GetEndPoint(0)),
            project(curve.GetEndPoint(1)), tolerance
        )

    cells = list(data["cells"].values())
    edge_index = {}
    raw_edges = []

    for ci, cell in enumerate(cells):
        for loop in cell["loops"]:
            for i, a in enumerate(loop):
                b = loop[(i + 1) % len(loop)]

                try:
                    location = axis(a, b, tolerance)
                except ValueError:
                    issue(context, "Non-axis-aligned cell edge skipped.")
                    continue

                direction, coordinate, lo, hi = location
                bucket = int(round(coordinate / tolerance))

                edge_index.setdefault((direction, bucket), []).append(
                    (ci, coordinate, lo, hi)
                )
                raw_edges.append(location)

    def conditions(location):
        direction, coordinate, start, end = location
        bucket = int(round(coordinate / tolerance))
        candidates = []

        for offset in (-1, 0, 1):
            for edge in edge_index.get((direction, bucket + offset), []):
                ci, c, lo, hi = edge

                if (
                    abs(c - coordinate) <= tolerance
                    and min(end, hi) > max(start, lo)
                ):
                    candidates.append(edge)

        if not candidates:
            raise ValueError(
                "Location does not match this grid's cell boundaries."
            )

        cuts = {start, end}

        for _, _, lo, hi in candidates:
            cuts.update((max(start, lo), min(end, hi)))

        cuts = sorted(cuts)
        epsilon = max(tolerance * 0.01, 1e-8)

        for lo, hi in zip(cuts[:-1], cuts[1:]):
            if hi - lo <= tolerance:
                continue

            sample = (lo + hi) / 2
            owners = {
                ci: c for ci, c, a, b in candidates if a <= sample <= b
            }

            if not owners or len(owners) > 2:
                raise ValueError(
                    "Unresolved or overlapping cells within this grid."
                )

            sides = {}

            for ci, c in owners.items():
                if direction == "V":
                    minus = (c - epsilon, sample)
                    plus = (c + epsilon, sample)
                else:
                    minus = (sample, c - epsilon)
                    plus = (sample, c + epsilon)

                negative = inside(minus, cells[ci]["loops"])
                positive = inside(plus, cells[ci]["loops"])

                if negative == positive:
                    raise ValueError("Cannot determine adjacent member side.")

                side = -1 if negative else 1

                if side in sides:
                    raise ValueError("Overlapping cells on one side.")

                if cells[ci]["ambiguous"]:
                    raise ValueError(
                        "Adjacent cell has ambiguous parent membership."
                    )

                tid = cells[ci]["type"]

                if tid is None:
                    raise ValueError("Adjacent panel/door type is unresolved.")

                sides[side] = tid

            if len(sides) == 2:
                if direction == "V":
                    name = "V_Rules"
                    key = (sides[-1], sides[1])
                else:
                    name = "H_Rules"
                    key = (sides[1], sides[-1])

            else:
                side = next(iter(sides))
                key = (sides[side],)

                if direction == "V":
                    name = "Left_Border" if side == 1 else "Right_Border"
                else:
                    # A cell above the edge identifies a sill; below identifies a head.
                    name = data["bottom_rule"] if side == 1 else data["top_rule"]

            yield lo, hi, name, key

    def target_for(location, lookup_context):
        targets = set()
        descriptions = set()

        for lo, hi, name, key in conditions(location):
            # 05.02: Look up only the selected rule list; never fall back.
            description = "{}: {}".format(
                name, " | ".join(type_name(n) for n in key)
            )
            rule = rules[name].get(key)
            if name == SILL:
                trace_lookup(key, rule, lookup_context, lo, hi)

            if rule is None:
                raise ValueError("Missing rule: " + description)

            if rule["error"]:
                raise ValueError("{}; {}".format(description, rule["error"]))

            targets.add(rule["target"])
            descriptions.add(description)

        # A continuous mullion cannot satisfy NONE and a type simultaneously.
        if len(targets) != 1:
            raise ValueError(
                "No unique assignment: location spans conflicting rules "
                "(including NONE) or has no resolvable interval."
            )

        return next(iter(targets)), sorted(descriptions)

    def overlaps(a, b):
        # Used for preview and omission conflicts, not creation blocking.
        return (
            a[0] == b[0] and abs(a[1] - b[1]) <= tolerance
            and min(a[3], b[3]) - max(a[2], b[2]) > tolerance
        )

    plans = []
    unresolved = set()
    existing_locations = []
    none_conflict_ids = set()

    for mid, mullion in sorted(data["mullions"].items()):
        key = ("existing", mid)

        try:
            location = curve_axis(mullion.LocationCurve)
            existing_locations.append((mid, location))
            target, relations = target_for(location, "{} / mullion {}".format(context, mid))
            old = number(mullion.GetTypeId())

            if target is None:
                status = "NONE CONFLICT - EXISTING MULLION RETAINED"
                none_conflict_ids.add(mid)
                issue(
                    "{} / mullion {}".format(context, mid),
                    "Rule requires NONE. Existing mullion retained; "
                    "no deletion or unpinning performed."
                )
            else:
                status = "UNCHANGED" if old == target else "PROPOSED CHANGE"

            plans.append({
                "key": key, "kind": "existing", "id": mid,
                "old": old, "target": target,
                "context": "{} / mullion {}".format(context, mid),
                "relations": relations, "status": status,
            })

        except Exception as error:
            unresolved.add(key)
            issue("{} / mullion {}".format(context, mid), error)

    segment_locations = []

    for segment_key, segment in data["segments"].items():
        key = ("segment",) + segment_key
        segment_context = "{} / grid line {} / segment {}".format(
            context, segment["line"], segment_label(segment["curve"])
        )

        try:
            location = curve_axis(segment["curve"])
            segment_locations.append(location)
            target, relations = target_for(location, segment_context)

            estimated_ids = [
                mid for mid, other in existing_locations
                if overlaps(location, other)
            ]

            if target is None:
                status = "NONE - CREATION DISABLED"

                # Report NONE conflicts even for unresolved continuous mullions.
                for mid in estimated_ids:
                    if mid not in none_conflict_ids:
                        none_conflict_ids.add(mid)
                        issue(
                            segment_context,
                            "NONE location overlaps existing mullion {} "
                            "in this grid. Mullion retained.".format(mid)
                        )
            else:
                status = (
                    "CHECK SEGMENT - CREATE ONLY IF EMPTY" if estimated_ids
                    else "PROPOSED CREATE - REVIT WILL CHECK OCCUPANCY"
                )

            plans.append({
                "key": key, "kind": "segment", "id": None,
                "old": None, "target": target, "context": segment_context,
                "line": segment["line"], "curve": segment["curve"],
                "system": data["system"], "relations": relations,
                "estimated_ids": estimated_ids, "status": status,
            })

        except Exception as error:
            unresolved.add(key)
            issue(segment_context, error)

    # Audit borders without requiring full-length mullion coverage.
    checked = set()

    for location in raw_edges:
        try:
            for lo, hi, name, _ in conditions(location):
                if name not in BORDER_RULES:
                    continue

                part = (location[0], location[1], lo, hi)
                signature = (
                    part[0], round(part[1], 6), round(lo, 6), round(hi, 6)
                )

                if signature in checked:
                    continue
                checked.add(signature)

                if any(overlaps(part, other) for _, other in existing_locations):
                    continue

                if any(overlaps(part, other) for other in segment_locations):
                    continue

                border_context = "{} / {} / {}".format(context, name, signature)

                try:
                    target, relations = target_for(part, border_context)

                    if target is None:
                        plans.append({
                            "key": (
                                "omission", data["system"], data["index"], signature
                            ),
                            "kind": "omission", "id": None, "old": None,
                            "target": None, "context": border_context,
                            "relations": relations,
                            "status": "NONE - INTENTIONAL BORDER OMISSION",
                        })
                    else:
                        issue(
                            border_context,
                            "Missing border requires '{}', but no accessible "
                            "CurtainGridLine covers this boundary."
                            .format(type_name(target))
                        )

                except Exception as error:
                    issue(border_context, error)

        except Exception as error:
            issue(context + " / boundary audit", error)

    return plans, unresolved


# Diagnostic only: no transaction code or Apply toggle state.
try:
    if not bool(value("Run", False)):
        Message = "Set Run to True to analyze."

    else:
        if (
            doc is None
            or not doc.IsValidObject
            or doc.IsFamilyDocument
        ):
            raise ValueError("Open an active Revit project.")

        trace_input()
        filter_text = str(value("Filter_Text", "")).strip()

        if not filter_text:
            raise ValueError("Filter_Text must not be blank.")

        top_floor_text = str(value("Top_Floor", "")).strip()
        tf_exact = bool(value("TF_Exact", False))

        # NEW: Blank/unconnected Ground_Floor disables the ground-floor override.
        ground_floor_text = str(value("Ground_Floor", "")).strip()
        gf_exact = bool(value("GF_Exact", False))

        tolerance_mm = float(value("Tolerance_mm", 1.0))

        if not math.isfinite(tolerance_mm) or tolerance_mm <= 0:
            raise ValueError("Tolerance_mm must be positive and finite.")

        tolerance = tolerance_mm / 304.8

        systems = matching_systems(
            filter_text, bool(value("Exact", True))
        )

        categories = category_ids()

        records, member_types, door_ids = inventory(
            systems, categories
        )

        panel_index = name_index(member_types)
        mullion_index = name_index(collect(DB.MullionType, True))

        Panel_Catalog = catalog(panel_index)
        Mullion_Catalog = catalog(mullion_index)

        if not systems:
            Message = "No matching Curtain Systems. No model changes."

        else:
            # 05.02: Resolve the two lists once per system, before reading grids.
            borders_by_system = {
                number(system.Id): horizontal_border_rules(
                    system, top_floor_text, tf_exact, ground_floor_text, gf_exact
                )
                for system in systems
            }
            active_borders = {
                name for pair in borders_by_system.values() for name in pair
            }
            trace_status.append("Sill list: {} | systems selecting it: {} of {}".format(
                "active" if SILL in active_borders else "inactive",
                sum(pair[1] == SILL for pair in borders_by_system.values()), len(systems)))
            rules = parse_rules(panel_index, mullion_index, active_borders)
            snapshots = {}
            grids = []

            for record in records:
                try:
                    grids.append(
                        read_grid(
                            record,
                            tolerance,
                            snapshots,
                            borders_by_system[record["system"]],
                        )
                    )
                except Exception as error:
                    issue(grid_label(record) + " skipped", error)

            duplicate_sets = report_duplicate_grids(grids)
            all_plans = []
            blocked = set()

            for data in grids:
                try:
                    grid_plans, unresolved = analyze(
                        data, rules, tolerance
                    )
                    all_plans.extend(grid_plans)
                    blocked.update(unresolved)

                except Exception as error:
                    blocked.update(
                        ("existing", mid)
                        for mid in data["mullions"]
                    )
                    blocked.update(
                        ("segment",) + key
                        for key in data["segments"]
                    )
                    issue(grid_label(data) + " skipped", error)

            # Deduplicate element references, never geometric locations.
            unique = {}

            for plan in all_plans:
                key = plan["key"]

                if key in blocked:
                    continue

                previous = unique.get(key)

                if previous is None:
                    unique[key] = plan

                elif previous["target"] != plan["target"]:
                    unique.pop(key)
                    blocked.add(key)
                    issue(
                        plan["context"],
                        "Conflicting assignments reference the same Revit element."
                    )

                else:
                    previous["relations"] = sorted(
                        set(previous["relations"])
                        | set(plan["relations"])
                    )

            plans = [
                plan for key, plan in unique.items()
                if key not in blocked
            ]

            # Keep Mullions and Target_Types aligned for named targets only.
            # NONE conflicts and omissions are reported through Report/Issues.
            output_ids = set()

            for plan in plans:
                ids = (
                    [plan["id"]]
                    if plan["kind"] == "existing"
                    else plan.get("created_ids", [])
                )

                if plan["target"] is not None:
                    for mid in ids:
                        if mid in output_ids:
                            continue

                        item = element(mid)

                        if item is not None:
                            output_ids.add(mid)
                            Mullions.append(item)
                            Target_Types.append(element(plan["target"]))

                lines = [
                    "{} | {}".format(plan["context"], plan["status"]),
                    "  Rule target: {}".format(type_name(plan["target"])),
                    "  Rules: {}".format("; ".join(plan["relations"])),
                ]

                if plan["kind"] == "existing":
                    lines.insert(
                        1,
                        "  Type at analysis: {}".format(
                            type_name(plan["old"])
                        )
                    )

                elif plan["kind"] == "segment":
                    lines.append(
                        "  Preview nearby mullion IDs in this grid: {}".format(
                            ", ".join(
                                str(n) for n in plan["estimated_ids"]
                            ) or "none"
                        )
                    )

                if plan.get("created_ids"):
                    lines.append(
                        "  Created IDs: {}".format(
                            ", ".join(
                                str(n) for n in plan["created_ids"]
                            )
                        )
                    )

                Report.append("\n".join(lines))

            # Deduplicate identical diagnostic text without hiding conditions.
            Issues = list(dict.fromkeys(Issues))

            mapped_doors = {
                pid
                for data in grids
                for pid in data["mapped_doors"]
            }

            # 05.02: Count systems once, even if they contain several grids.
            selections = list(borders_by_system.values())
            top_lists, bottom_lists = zip(*selections)

            mode = "Sill diagnostic only. Apply disabled. No model changes."

            Message = "\n".join([
                "Document: {}".format(doc.Title),
                "Matching Curtain Systems: {}".format(len(systems)),
                "Top-floor filter: {}".format(
                    filter_description(top_floor_text, tf_exact)
                ),
                "Ground-floor filter: {}".format(
                    filter_description(ground_floor_text, gf_exact)
                ),
                "Parapet systems (including dual matches): {}".format(
                    top_lists.count("Parapet_Top_Rules")
                ),
                "Ground-floor head systems: {}".format(
                    top_lists.count("Ground_Floor_Head_Rules")
                ),
                "Ordinary top-border systems: {}".format(
                    top_lists.count("Top_Border")
                ),
                "Ground-floor sill systems (including dual matches): {}".format(
                    bottom_lists.count("Ground_Floor_Sill_Rules")
                ),
                "Ordinary bottom-border systems: {}".format(
                    bottom_lists.count("Bottom_Border")
                ),
                "Dual matches (parapet + ground-floor sill): {}".format(
                    selections.count(("Parapet_Top_Rules", "Ground_Floor_Sill_Rules"))
                ),
                "Grids found / readable: {} / {}".format(
                    len(records), len(grids)
                ),
                "Matching complete grid sets reported: {}".format(
                    duplicate_sets
                ),
                "Used parent panel/door types: {}".format(len(member_types)),
                "Parent door instances in selected grids: {}".format(
                    len(door_ids)
                ),
                "Parent doors mapped by geometry: {}".format(
                    len(mapped_doors)
                ),
                "Existing mullions already correct: {}".format(sum(
                    plan["kind"] == "existing"
                    and plan["target"] is not None
                    and plan["old"] == plan["target"]
                    for plan in plans
                )),
                "Existing mullion changes planned: {}".format(sum(
                    plan["kind"] == "existing"
                    and plan["target"] is not None
                    and plan["old"] != plan["target"]
                    for plan in plans
                )),
                "Segments eligible for Revit occupancy check: {}".format(sum(
                    plan["kind"] == "segment"
                    and plan["target"] is not None
                    for plan in plans
                )),
                "Locations assigned NONE: {}".format(sum(
                    plan["target"] is None
                    for plan in plans
                )),
                "Existing mullions changed: {}".format(len(Changed)),
                "New mullions created: {}".format(len(Created)),
                "Issues: {}".format(len(Issues)),
                mode,
            ])

        if Issues:
            ghenv.Component.AddRuntimeMessage(
                GH_RuntimeMessageLevel.Warning,
                "Diagnostics or unresolved conditions were reported. See Issues."
            )

except Exception as error:
    # MODIFIED: Include detailed diagnostics directly in the error bubble,
    # so they remain readable even when output parameters show no data.
    error_text = str(error)

    diagnostic_lines = list(dict.fromkeys(
        str(item).strip()
        for item in Issues
        if item is not None and str(item).strip()
    ))

    if not diagnostic_lines:
        diagnostic_lines = [error_text]

    Issues = diagnostic_lines

    Message = "ERROR: {}".format(error_text)

    if diagnostic_lines != [error_text]:
        Message += "\n\nDETAILS:\n" + "\n".join(diagnostic_lines)

    ghenv.Component.AddRuntimeMessage(
        GH_RuntimeMessageLevel.Warning,
        Message
    )

finally:
    # Keep the trace visible even if a malformed input stops validation.
    if bool(value("Run", False)):
        try:
            Message = trace_text() + "\n\n" + Message
        except Exception as trace_error:
            Message += "\nSill trace unavailable: {}".format(trace_error)
