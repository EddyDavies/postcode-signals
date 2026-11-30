"""Bubble targeting on synthetic EPSG:27700 geometry; no downloads."""
import json
import math

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import Point, box
from shapely.ops import unary_union

import meta_targets as mt


def exact_metrics(geometry, inclusions, exclusions):
    reached = unary_union([Point(c.x, c.y).buffer(c.radius_km * 1000, 64) for c in inclusions])
    if exclusions:
        reached = reached.difference(
            unary_union([Point(c.x, c.y).buffer(c.radius_km * 1000, 64) for c in exclusions]))
    hit = reached.intersection(geometry).area
    return hit / geometry.area, hit / reached.area


@pytest.mark.parametrize("geometry", [
    box(0, 0, 1000, 1000),                                   # urban sector smaller than a 1 km circle
    box(0, 0, 3000, 1000),                                   # strip
    box(0, 0, 4000, 1000).union(box(0, 0, 1000, 4000)),      # L-shaped cluster
    Point(0, 0).buffer(2500),                                # compact suburb
    box(0, 0, 20000, 12000),                                 # rural
])
def test_fill_meets_floor_and_sampled_metrics_match_exact_geometry(geometry):
    inclusions, exclusions, stats = mt.fill_cluster(geometry, min_precision=0.6)
    assert stats["status"] == "ok"
    assert 1 <= len(inclusions) <= mt.META_LOCATION_LIMIT
    assert len(exclusions) <= mt.META_LOCATION_LIMIT
    assert all(mt.META_MIN_RADIUS_KM <= c.radius_km <= mt.META_MAX_RADIUS_KM
               for c in inclusions + exclusions)
    coverage, precision = exact_metrics(geometry, inclusions, exclusions)
    assert stats["precision"] >= 0.6 and precision >= 0.58
    assert coverage >= 0.85
    assert abs(coverage - stats["coverage"]) < 0.03
    assert abs(precision - stats["precision"]) < 0.03


def test_exclusions_recover_precision_for_small_sectors():
    square = box(0, 0, 1000, 1000)
    inclusions, exclusions, stats = mt.fill_cluster(square)
    assert exclusions, "a single 1 km circle over a 1 km2 sector needs exclusions"
    no_excl = mt.fill_cluster(square, max_exclusions=0)[2]
    assert no_excl["status"] == "below_precision"
    assert stats["precision"] > no_excl["precision"] + 0.3


def test_tiny_or_thin_areas_are_reported_not_forced():
    _, _, stats = mt.fill_cluster(box(0, 0, 60, 3000), min_precision=0.9)
    assert stats["status"] in {"below_precision", "no_bubble_meets_precision"}


def test_clusters_follow_selected_adjacency_only():
    edges = pd.DataFrame({"sector_a": ["A1 1", "A1 2", "B1 1"],
                          "sector_b": ["A1 2", "A1 3", "B1 2"]})
    # A1 2 is not selected, so A1 1 and A1 3 must not join through it.
    clusters = mt.build_clusters(["A1 1", "A1 3", "B1 1", "B1 2"], edges)
    assert clusters == [["A1 1"], ["A1 3"], ["B1 1", "B1 2"]]
    assert mt.cluster_label(["B1 1", "B1 2"]) == "B1 1 +1"


def result(cluster_id, sector, n_in, n_out=0, status="ok"):
    circle = mt.Circle(0, 0, 1)
    return mt.ClusterResult(cluster_id, [sector], 1.0, [circle] * n_in, [circle] * n_out, status=status)


def test_packing_respects_meta_location_limit_and_skips_failed_clusters():
    results = [result("SW1", "SW1A 1", 150), result("SW2", "SW3 5", 60), result("SW3", "SW7 2", 40, 30),
               result("N1", "N1 1", 5), result("bad", "N2 2", 3, status="below_precision")]
    assignment = mt.pack_ad_sets(results, "area", prefix="T: ")
    assert "bad" not in assignment
    sw_sets = {assignment[c] for c in ["SW1", "SW2", "SW3"]}
    assert sw_sets == {"T: SW (1)", "T: SW (2)"}
    for name in sw_sets:
        members = [r for r in results if assignment.get(r.cluster_id) == name]
        assert sum(len(r.inclusions) for r in members) <= mt.META_LOCATION_LIMIT
    assert assignment["N1"] == "T: N"
    per_cluster = mt.pack_ad_sets(results, "cluster")
    assert per_cluster["SW1"] == "SW1"


def test_exclusion_conflicts_keep_clusters_apart():
    a, b = box(0, 0, 1000, 1000), box(1300, 0, 2300, 1000)  # 300 m gap, not adjacent
    results = []
    for cid, geometry in (("A", a), ("B", b)):
        inclusions, exclusions, stats = mt.fill_cluster(geometry)
        results.append(mt.ClusterResult(cid, [f"{cid}1 1"], 1, inclusions, exclusions, status=stats["status"]))
    geoms = {"A": a, "B": b}
    conflicts = mt.exclusion_conflicts(results, geoms)
    assert conflicts["A"] == {"B"} and conflicts["B"] == {"A"}
    naive = mt.pack_ad_sets(results, "all")
    safe = mt.pack_ad_sets(results, "all", conflicts=conflicts)
    assert len(set(naive.values())) == 1 and len(set(safe.values())) == 2
    audit = mt.audit_ad_sets(results, geoms, safe)
    assert (audit.precision >= 0.6).all() and (audit.coverage >= 0.6).all()
    # Sharing an ad set would let each cluster's exclusions eat the other's target.
    assert mt.audit_ad_sets(results, geoms, naive).coverage.iloc[0] < audit.coverage.min()


def test_bubble_rows_use_boundary_coverage_format():
    circle = mt.Circle(530000, 180000, 2.0)  # central London
    rows = mt.bubble_rows([mt.ClusterResult("X", ["SW1A 1"], 1, [circle], [mt.Circle(531000, 180000, 1)])],
                          {"X": "Set"})
    assert rows.type.tolist() == ["inclusion", "exclusion"]
    lat, lng = map(float, rows.bubble[0][1:].split(")")[0].split(","))
    assert 51.4 < lat < 51.6 and -0.2 < lng < 0
    assert rows.bubble[0].endswith("+2km")


def test_command_end_to_end(tmp_path):
    cells = {f"AB1 {i}": box(500000 + i * 1200, 200000, 501200 + i * 1200, 201200) for i in range(4)}
    cells["CD9 1"] = box(520000, 200000, 524000, 203000)
    sectors = gpd.GeoDataFrame({"sector": list(cells)}, geometry=list(cells.values()), crs=27700)
    sectors.to_crs(4326).to_file(tmp_path / "sectors.geojson", driver="GeoJSON")
    pd.DataFrame({"sector_a": ["AB1 0", "AB1 1", "AB1 2"], "sector_b": ["AB1 1", "AB1 2", "AB1 3"],
                  "shared_boundary_m": [1200] * 3}).to_csv(tmp_path / "adjacency.csv", index=False)
    pd.DataFrame({"sector": ["AB1 0", "AB1 1", "AB1 3", "CD9 1"],
                  "low_transaction_count": [False, False, False, True],
                  "has_geometry": [True] * 4}).to_csv(tmp_path / "selected.csv", index=False)
    targets = tmp_path / "meta"
    mt.main(["--output-dir", str(tmp_path), "--targets-dir", str(targets), "--prefix", "T: "])
    clusters = pd.read_csv(targets / "clusters.csv")
    assert clusters.cluster_id.tolist() == ["AB1 0 +1", "AB1 3"]  # CD9 1 dropped: low sales
    run = json.loads((targets / "targeting_run.json").read_text())
    assert run["selected_sectors"] == 3 and run["clusters"] == 2
    bubbles = pd.read_csv(targets / "bubbles.csv")
    # The two AB clusters are one unselected sector apart, so their exclusions conflict.
    assert set(bubbles.name) == {"T: AB (1)", "T: AB (2)"}
    assert (targets / "bubbles.geojson").exists()
    audit = pd.read_csv(targets / "adsets.csv")
    assert len(audit) == 2 and (audit.precision >= 0.6).all()
    assert not math.isnan(run["area_weighted_coverage"])
