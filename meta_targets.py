"""Turn selected postcode sectors into Meta radius targeting ("bubbles").

Meta cannot target a UK postcode sector directly, and its radius targeting has a
1 km minimum. Many urban sectors are smaller than a 1 km circle, so a naive
"one pin per sector" approach spills heavily into the cheaper streets around it.

This module:

1. groups contiguous selected sectors into clusters using the committed
   shared-edge adjacency graph, so neighbouring premium sectors share bubbles;
2. covers each cluster with inclusion circles chosen greedily, rejecting any
   circle whose own area falls below a precision floor (share inside the cluster);
3. adds 1 km exclusion circles where they remove more spill than target area;
4. packs clusters into ad sets within Meta's 200-location limit and writes a
   bubbles CSV in the CampaignLab/boundary-coverage format, plus QA files.

Precision and coverage are measured on area, not population. They are geometric
screening numbers, not audience estimates.
"""

import argparse
import heapq
import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

META_MIN_RADIUS_KM = 1.0
META_MAX_RADIUS_KM = 80.0
META_LOCATION_LIMIT = 200  # custom_locations entries per ad set
# Work budgets: keep memory and time per cluster bounded whatever its size.
MAX_RADII = 10
MAX_OUTSIDE_SAMPLES = 40_000
MAX_CENTRES = 600
MAX_EXCLUSION_CENTRES = 1_500
AREA_LETTERS = re.compile(r"^[A-Z]+")


@dataclass(frozen=True)
class Circle:
    x: float  # EPSG:27700 easting, metres
    y: float  # EPSG:27700 northing, metres
    radius_km: float


@dataclass
class ClusterResult:
    cluster_id: str
    sectors: list
    area_km2: float
    inclusions: list = field(default_factory=list)
    exclusions: list = field(default_factory=list)
    coverage: float = 0.0
    precision: float = float("nan")
    spill_km2: float = 0.0
    status: str = "ok"


# ---------------------------------------------------------------- selection

def load_selected(output_dir, include_low_count=False):
    selected = pd.read_csv(Path(output_dir) / "selected.csv")
    if not include_low_count and "low_transaction_count" in selected:
        selected = selected.loc[~selected.low_transaction_count.astype(bool)]
    if "has_geometry" in selected:
        selected = selected.loc[selected.has_geometry.astype(bool)]
    return selected.reset_index(drop=True)


def build_clusters(sector_names, edges):
    """Connected components of selected sectors under shared-edge adjacency."""
    import networkx as nx

    chosen = set(sector_names)
    graph = nx.Graph()
    graph.add_nodes_from(chosen)
    keep = edges.sector_a.isin(chosen) & edges.sector_b.isin(chosen)
    graph.add_edges_from(zip(edges.sector_a[keep], edges.sector_b[keep]))
    clusters = [sorted(component) for component in nx.connected_components(graph)]
    return sorted(clusters, key=lambda members: members[0])


def cluster_label(members):
    return members[0] if len(members) == 1 else f"{members[0]} +{len(members) - 1}"


def postcode_area(sector):
    match = AREA_LETTERS.match(sector)
    return match[0] if match else sector


# ---------------------------------------------------------------- geometry

def _grid(bounds, spacing):
    minx, miny, maxx, maxy = bounds
    xs = np.arange(minx + spacing / 2, maxx, spacing)
    ys = np.arange(miny + spacing / 2, maxy, spacing)
    if len(xs) == 0:
        xs = np.array([(minx + maxx) / 2])
    if len(ys) == 0:
        ys = np.array([(miny + maxy) / 2])
    gx, gy = np.meshgrid(xs, ys)
    return np.column_stack([gx.ravel(), gy.ravel()])


def _covered(points, circle):
    dx = points[:, 0] - circle.x
    dy = points[:, 1] - circle.y
    return dx * dx + dy * dy <= (circle.radius_km * 1000) ** 2


def _hits(mask):
    return np.flatnonzero(mask).astype(np.int32)


def _lazy_greedy(candidates, gain, accept, budget):
    """Lazy greedy for monotone submodular gains; gain() reflects current state."""
    heap = [(-gain(i), i) for i in range(len(candidates))]
    heapq.heapify(heap)
    chosen = []
    while heap and len(chosen) < budget:
        stale, i = heapq.heappop(heap)
        current = gain(i)
        if heap and current < -heap[0][0]:
            heapq.heappush(heap, (-current, i))
            continue
        if not accept(i, current):
            break
        chosen.append(i)
    return chosen


def fill_cluster(geometry, min_precision=0.6, target_coverage=0.95, max_inclusions=META_LOCATION_LIMIT,
                 max_exclusions=META_LOCATION_LIMIT, radius_step_km=1.0, min_gain=0.01,
                 exclusion_ratio=3.0, spill_penalty=0.5, candidate_precision=0.05, min_coverage=0.6,
                 spacing=None):
    """Cover one EPSG:27700 polygon with inclusion and exclusion circles.

    Inclusion circles are chosen greedily by newly covered target area minus
    ``spill_penalty`` times newly covered outside area. Exclusion circles then
    carve spill back out where they remove ``exclusion_ratio`` times more spill
    than target. The cluster is "ok" only if final precision (target share of
    everything reached) meets ``min_precision`` and coverage meets
    ``min_coverage``; exclusions may never push coverage below that floor.

    Returns (inclusions, exclusions, stats). Area is estimated on a regular
    sample grid whose spacing adapts to the cluster size.
    """
    import shapely

    area = geometry.area
    if area <= 0:
        raise ValueError("Cluster geometry has no area")
    minx, miny, maxx, maxy = geometry.bounds
    span = max(maxx - minx, maxy - miny)
    max_radius = min(META_MAX_RADIUS_KM, max(META_MIN_RADIUS_KM, math.ceil(span / 2000)))
    radii = np.arange(META_MIN_RADIUS_KM, max_radius + 1e-9, radius_step_km)
    if len(radii) > MAX_RADII:
        radii = np.unique(np.maximum(META_MIN_RADIUS_KM, np.round(
            np.geomspace(META_MIN_RADIUS_KM, max_radius, MAX_RADII) / radius_step_km) * radius_step_km))
    rough_pad = radii.max() * 1000 + 1000
    outer_area = (maxx - minx + 2 * rough_pad) * (maxy - miny + 2 * rough_pad)
    spacing = spacing or float(max(np.clip(math.sqrt(area) / 40, 25, 500),
                                   math.sqrt(outer_area / MAX_OUTSIDE_SAMPLES)))
    cell = spacing ** 2
    near_distance = 500.0
    near = geometry.buffer(near_distance)
    centre_spacing = max(spacing * 2, 100.0, math.sqrt(near.area / MAX_CENTRES))
    pad = radii.max() * 1000 + near_distance + centre_spacing

    inside = _grid(geometry.bounds, spacing)
    inside = inside[shapely.contains_xy(geometry, inside[:, 0], inside[:, 1])]
    if len(inside) == 0:
        point = geometry.representative_point()
        inside = np.array([[point.x, point.y]])
    outside = _grid((minx - pad, miny - pad, maxx + pad, maxy + pad), spacing)
    outside = outside[~shapely.contains_xy(geometry, outside[:, 0], outside[:, 1])]

    centres = _grid(near.bounds, centre_spacing)
    centres = centres[shapely.contains_xy(near, centres[:, 0], centres[:, 1])]
    if len(centres) == 0:
        point = geometry.representative_point()
        centres = np.array([[point.x, point.y]])

    candidates, cand_in, cand_out = [], [], []
    for r in radii:
        for cx, cy in centres:
            circle = Circle(float(cx), float(cy), float(r))
            hit_in = _hits(_covered(inside, circle))
            if len(hit_in) == 0:
                continue
            circle_points = math.pi * (r * 1000) ** 2 / cell
            if len(hit_in) / circle_points < candidate_precision:
                continue
            candidates.append(circle)
            cand_in.append(hit_in)
            cand_out.append(_hits(_covered(outside, circle)))

    stats = {"area_km2": area / 1e6, "sample_spacing_m": spacing}
    if not candidates:
        stats.update(coverage=0.0, precision=float("nan"), spill_km2=0.0,
                     status="no_bubble_meets_precision")
        return [], [], stats

    def attempt(penalty):
        covered_in = np.zeros(len(inside), dtype=bool)
        min_points = max(1, int(min_gain * len(inside)))
        goal = target_coverage * len(inside)

        covered_out = np.zeros(len(outside), dtype=bool)

        def inclusion_gain(i):
            new_in = int((~covered_in[cand_in[i]]).sum())
            new_out = int((~covered_out[cand_out[i]]).sum())
            return new_in - penalty * new_out

        def accept_inclusion(i, value):
            if value < min_points or covered_in.sum() >= goal:
                return False
            covered_in[cand_in[i]] = True
            covered_out[cand_out[i]] = True
            return True

        chosen = _lazy_greedy(candidates, inclusion_gain, accept_inclusion, max_inclusions)
        inclusions = [candidates[i] for i in chosen]

        exclusions = []
        if max_exclusions and covered_out.any():
            spill = outside[covered_out]
            ex_radii = radii[radii <= max(c.radius_km for c in inclusions)]
            reach = ex_radii.max() * 1000
            ex_bounds = (spill[:, 0].min() - reach, spill[:, 1].min() - reach,
                         spill[:, 0].max() + reach, spill[:, 1].max() + reach)
            ex_area = (ex_bounds[2] - ex_bounds[0]) * (ex_bounds[3] - ex_bounds[1])
            ex_grid = _grid(ex_bounds, max(centre_spacing, 250.0,
                                           math.sqrt(ex_area / MAX_EXCLUSION_CENTRES)))
            # Exclusion centres sit outside the cluster; ones that miss all spill are skipped below.
            ex_grid = ex_grid[~shapely.contains_xy(geometry, ex_grid[:, 0], ex_grid[:, 1])]
            ex_candidates, ex_out, ex_in = [], [], []
            for r in ex_radii:
                for cx, cy in ex_grid:
                    circle = Circle(float(cx), float(cy), float(r))
                    hits_out = _hits(_covered(outside, circle) & covered_out)
                    if len(hits_out) == 0:
                        continue
                    ex_candidates.append(circle)
                    ex_out.append(hits_out)
                    ex_in.append(_hits(_covered(inside, circle) & covered_in))
            removed_out = np.zeros(len(outside), dtype=bool)
            removed_in = np.zeros(len(inside), dtype=bool)

            keep_floor = min_coverage * len(inside)

            def exclusion_gain(i):
                spill_removed = int((~removed_out[ex_out[i]]).sum())
                target_lost = int((~removed_in[ex_in[i]]).sum())
                if (covered_in & ~removed_in).sum() - target_lost < keep_floor:
                    return -math.inf
                return spill_removed - exclusion_ratio * target_lost

            def accept_exclusion(i, value):
                if value < min_points:
                    return False
                removed_out[ex_out[i]] = True
                removed_in[ex_in[i]] = True
                return True

            picked = _lazy_greedy(ex_candidates, exclusion_gain, accept_exclusion, max_exclusions)
            exclusions = [ex_candidates[i] for i in picked]
            covered_in &= ~removed_in
            covered_out &= ~removed_out

        reached_in = int(covered_in.sum())
        reached_out = int(covered_out.sum())
        precision = reached_in / (reached_in + reached_out) if reached_in + reached_out else float("nan")
        status = ("no_bubble_meets_precision" if not inclusions or reached_in == 0 else
                  "below_coverage" if reached_in < min_coverage * len(inside) else
                  "below_precision" if precision < min_precision else "ok")
        return inclusions, exclusions, dict(coverage=reached_in / len(inside), precision=precision,
                                            spill_km2=reached_out * cell / 1e6, status=status)

    # Small clusters cannot hold a 1 km circle without spill, so retry with a
    # weaker spill penalty and let exclusions and the final precision floor decide.
    best = None
    for penalty in dict.fromkeys([spill_penalty, spill_penalty / 5, 0.0]):
        inclusions, exclusions, result = attempt(penalty)
        rank = (result["status"] == "ok", -1 if math.isnan(result["precision"]) else result["precision"])
        if best is None or rank > best[0]:
            best = (rank, inclusions, exclusions, result)
        if result["status"] == "ok":
            break
    _, inclusions, exclusions, result = best
    stats.update(result)
    return inclusions, exclusions, stats


# ---------------------------------------------------------------- packing

def exclusion_conflicts(results, geometries):
    """Clusters whose exclusion circles would cut into each other's target area.

    Meta applies every exclusion in an ad set to every inclusion in it, so such
    clusters must not share an ad set.
    """
    import shapely
    from shapely.geometry import Point

    ids = [r.cluster_id for r in results]
    tree = shapely.STRtree([geometries[i] for i in ids])
    conflicts = {i: set() for i in ids}
    for result in results:
        for circle in result.exclusions:
            disc = Point(circle.x, circle.y).buffer(circle.radius_km * 1000, 32)
            for j in tree.query(disc, predicate="intersects"):
                other = ids[j]
                if other != result.cluster_id and disc.intersection(geometries[other]).area > 1:
                    conflicts[result.cluster_id].add(other)
                    conflicts[other].add(result.cluster_id)
    return conflicts


def pack_ad_sets(results, group_by="area", prefix="", limit=META_LOCATION_LIMIT, conflicts=None):
    """Assign each targetable cluster to an ad-set name within Meta's limits."""
    conflicts = conflicts or {}
    if group_by not in {"area", "cluster", "all"}:
        raise ValueError("group_by must be area, cluster or all")
    groups = {}
    for result in results:
        if result.status != "ok" or not result.inclusions:
            continue
        if len(result.inclusions) > limit or len(result.exclusions) > limit:
            raise ValueError(f"Cluster {result.cluster_id} exceeds {limit} locations")
        key = {"area": postcode_area(result.sectors[0]), "cluster": result.cluster_id,
               "all": "All sectors"}[group_by]
        groups.setdefault(key, []).append(result)
    assignment = {}
    for key, members in sorted(groups.items()):
        bins = []  # [inclusion_count, exclusion_count, [results]]
        for result in sorted(members, key=lambda r: -len(r.inclusions)):
            clashes = conflicts.get(result.cluster_id, set())
            for b in bins:
                if (b[0] + len(result.inclusions) <= limit and b[1] + len(result.exclusions) <= limit
                        and not any(r.cluster_id in clashes for r in b[2])):
                    b[0] += len(result.inclusions)
                    b[1] += len(result.exclusions)
                    b[2].append(result)
                    break
            else:
                bins.append([len(result.inclusions), len(result.exclusions), [result]])
        for index, b in enumerate(bins, start=1):
            name = f"{prefix}{key}" if len(bins) == 1 else f"{prefix}{key} ({index})"
            for result in b[2]:
                assignment[result.cluster_id] = name
    return assignment


def audit_ad_sets(results, geometries, assignment):
    """Exact coverage and precision per ad set, as Meta will apply it."""
    from shapely.geometry import Point
    from shapely.ops import unary_union

    rows = []
    for name in sorted(set(assignment.values())):
        members = [r for r in results if assignment.get(r.cluster_id) == name]
        target = unary_union([geometries[r.cluster_id] for r in members])
        reached = unary_union([Point(c.x, c.y).buffer(c.radius_km * 1000, 32)
                               for r in members for c in r.inclusions])
        excluded = [Point(c.x, c.y).buffer(c.radius_km * 1000, 32) for r in members for c in r.exclusions]
        if excluded:
            reached = reached.difference(unary_union(excluded))
        hit = reached.intersection(target).area
        rows.append({"ad_set": name, "clusters": len(members),
                     "sectors": sum(len(r.sectors) for r in members),
                     "inclusions": sum(len(r.inclusions) for r in members),
                     "exclusions": len(excluded),
                     "target_km2": round(target.area / 1e6, 4),
                     "reached_km2": round(reached.area / 1e6, 4),
                     "coverage": round(hit / target.area, 4),
                     "precision": round(hit / reached.area, 4) if reached.area else None})
    return pd.DataFrame(rows, columns=["ad_set", "clusters", "sectors", "inclusions", "exclusions",
                                       "target_km2", "reached_km2", "coverage", "precision"])


# ---------------------------------------------------------------- outputs

def _transformer():
    import pyproj

    return pyproj.Transformer.from_crs(27700, 4326, always_xy=True)


def format_bubble(lat, lng, radius_km):
    radius = int(radius_km) if float(radius_km).is_integer() else radius_km
    return f"({lat:.6f}, {lng:.6f}) +{radius}km"


def bubble_rows(results, assignment):
    to_wgs84 = _transformer()
    rows = []
    for result in results:
        name = assignment.get(result.cluster_id)
        if name is None:
            continue
        for kind, circles in (("inclusion", result.inclusions), ("exclusion", result.exclusions)):
            for circle in circles:
                lng, lat = to_wgs84.transform(circle.x, circle.y)
                rows.append({"name": name, "type": kind,
                             "bubble": format_bubble(lat, lng, circle.radius_km),
                             "radius_km": circle.radius_km, "cluster_id": result.cluster_id})
    return pd.DataFrame(rows, columns=["name", "type", "bubble", "radius_km", "cluster_id"])


def write_geojson(results, clusters_geo, path):
    import geopandas as gpd
    from shapely.geometry import Point

    records = []
    for result in results:
        records.append({"cluster_id": result.cluster_id, "kind": "cluster",
                        "radius_km": None, "geometry": clusters_geo[result.cluster_id]})
        for kind, circles in (("inclusion", result.inclusions), ("exclusion", result.exclusions)):
            for circle in circles:
                records.append({"cluster_id": result.cluster_id, "kind": kind,
                                "radius_km": circle.radius_km,
                                "geometry": Point(circle.x, circle.y).buffer(circle.radius_km * 1000, 32)})
    frame = gpd.GeoDataFrame(records, geometry="geometry", crs=27700).to_crs(4326)
    frame.to_file(path, driver="GeoJSON")


def bubbles_command(args):
    import geopandas as gpd

    selected = load_selected(args.output_dir, args.include_low_count)
    if selected.empty:
        raise ValueError("No selected sectors to target")
    geo_path = args.sectors_file or Path(args.output_dir) / "sectors.geojson"
    if not Path(geo_path).exists():
        raise ValueError(f"{geo_path} not found; run `python wealth.py geography` first")
    sectors = gpd.read_file(geo_path).to_crs(27700).set_index("sector")
    edges = pd.read_csv(Path(args.output_dir) / "adjacency.csv")
    names = [s for s in selected.sector if s in sectors.index]
    missing = sorted(set(selected.sector) - set(names))
    if missing:
        print(f"Skipping {len(missing)} selected sectors without polygons", flush=True)
    clusters = build_clusters(names, edges)
    print(f"Grouped {len(names):,} sectors into {len(clusters):,} contiguous clusters", flush=True)

    results, geoms = [], {}
    for members in clusters:
        geometry = sectors.loc[members].geometry.union_all()
        label = cluster_label(members)
        inclusions, exclusions, stats = fill_cluster(
            geometry, min_precision=args.min_precision, target_coverage=args.target_coverage,
            radius_step_km=args.radius_step, exclusion_ratio=args.exclusion_ratio,
            spill_penalty=args.spill_penalty, min_coverage=args.min_coverage,
            max_exclusions=0 if args.no_exclusions else META_LOCATION_LIMIT)
        geoms[label] = geometry
        results.append(ClusterResult(label, members, stats["area_km2"], inclusions, exclusions,
                                     stats["coverage"], stats["precision"], stats["spill_km2"],
                                     stats["status"]))

    targetable = [r for r in results if r.status == "ok"]
    conflicts = exclusion_conflicts(targetable, geoms) if targetable else {}
    assignment = pack_ad_sets(results, args.group_by, args.prefix, conflicts=conflicts)
    out = Path(args.targets_dir)
    out.mkdir(parents=True, exist_ok=True)
    bubbles = bubble_rows(results, assignment)
    bubbles.to_csv(out / "bubbles.csv", index=False)
    summary = pd.DataFrame([{
        "cluster_id": r.cluster_id, "ad_set": assignment.get(r.cluster_id, ""),
        "sector_count": len(r.sectors), "sectors": " ".join(r.sectors),
        "area_km2": round(r.area_km2, 4), "inclusions": len(r.inclusions),
        "exclusions": len(r.exclusions), "coverage": round(r.coverage, 4),
        "precision": round(r.precision, 4) if not math.isnan(r.precision) else None,
        "spill_km2": round(r.spill_km2, 4), "status": r.status,
    } for r in results])
    summary.to_csv(out / "clusters.csv", index=False)
    audit = audit_ad_sets(results, geoms, assignment)
    audit.to_csv(out / "adsets.csv", index=False)
    if not args.no_geojson:
        write_geojson(results, geoms, out / "bubbles.geojson")
    ok_mask = summary.status.eq("ok")
    run = {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "selected_sectors": len(selected), "sectors_with_polygons": len(names),
        "clusters": len(results), "targetable_clusters": int(ok_mask.sum()),
        "untargetable_sectors": int(summary.loc[~ok_mask, "sector_count"].sum()),
        "ad_sets": int(bubbles.name.nunique()) if len(bubbles) else 0,
        "inclusion_bubbles": int(bubbles.type.eq("inclusion").sum()),
        "exclusion_bubbles": int(bubbles.type.eq("exclusion").sum()),
        "area_weighted_coverage": float((summary.coverage * summary.area_km2).sum() / summary.area_km2.sum()),
        "ad_set_min_precision": float(audit.precision.min()) if len(audit) else None,
        "parameters": {k: (str(v) if isinstance(v, Path) else v) for k, v in vars(args).items()
                       if k != "function"},
    }
    (out / "targeting_run.json").write_text(json.dumps(run, indent=2), encoding="utf-8")
    print(f"{run['targetable_clusters']:,}/{run['clusters']:,} clusters targetable at "
          f"{args.min_precision:.0%} precision; {run['untargetable_sectors']:,} sectors left out", flush=True)
    print(f"Wrote {run['inclusion_bubbles']:,} inclusion and {run['exclusion_bubbles']:,} exclusion "
          f"bubbles across {run['ad_sets']:,} ad sets to {out / 'bubbles.csv'}", flush=True)
    return results


def fraction(value):
    number = float(value)
    if not 0 < number <= 1:
        raise argparse.ArgumentTypeError("must be in (0, 1]")
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output-dir", type=Path, default=Path("output"),
                        help="directory with selected.csv, adjacency.csv and sectors.geojson")
    parser.add_argument("--sectors-file", type=Path, help="sector polygons (default: OUTPUT_DIR/sectors.geojson)")
    parser.add_argument("--targets-dir", type=Path, default=Path("output/meta"))
    parser.add_argument("--include-low-count", action="store_true",
                        help="also target sectors flagged with too few sales")
    parser.add_argument("--min-precision", type=fraction, default=0.6,
                        help="minimum share of the reached area that lies inside the cluster, after exclusions (default 0.6)")
    parser.add_argument("--target-coverage", type=fraction, default=0.95,
                        help="stop adding inclusion circles at this coverage (default 0.95)")
    parser.add_argument("--min-coverage", type=fraction, default=0.6,
                        help="clusters reaching less of their area than this are left out (default 0.6)")
    parser.add_argument("--radius-step", type=float, default=1.0,
                        help="radius increment in km above Meta's 1 km minimum (default 1)")
    parser.add_argument("--exclusion-ratio", type=float, default=3.0,
                        help="spill area an exclusion must remove per unit of target area lost")
    parser.add_argument("--spill-penalty", type=float, default=0.5,
                        help="weight on outside area when choosing inclusion circles (default 0.5)")
    parser.add_argument("--no-exclusions", action="store_true")
    parser.add_argument("--group-by", choices=["area", "cluster", "all"], default="area",
                        help="ad set per postcode area (default), per cluster, or one pool")
    parser.add_argument("--prefix", default="", help="ad set name prefix")
    parser.add_argument("--no-geojson", action="store_true")
    args = parser.parse_args(argv)
    if args.radius_step <= 0:
        parser.error("--radius-step must be positive")
    try:
        bubbles_command(args)
    except (ValueError, OSError) as error:
        parser.exit(1, f"Error: {error}\n")


if __name__ == "__main__":
    main()
