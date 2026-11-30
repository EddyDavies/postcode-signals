"""Plot Meta bubble targeting for a few clusters, for visual QA before upload.

Reads TARGETS_DIR/bubbles.geojson and clusters.csv written by meta_targets.py.
Needs requirements-figures.txt. From the repository root:
    python examples/plot_bubbles.py --targets-dir output/meta --output reports/bubbles.png
Pass --cluster several times to choose clusters; otherwise a small, a medium and
a large targetable cluster are picked.
"""
import argparse
from pathlib import Path

import geopandas as gpd
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

TARGET, INCLUDE, EXCLUDE, INK = "#CE592A", "#14685B", "#8A4A47", "#18333D"


def pick_clusters(clusters, count=3):
    ok = clusters.loc[clusters.status.eq("ok")].sort_values("area_km2")
    if ok.empty:
        raise SystemExit("No targetable clusters to plot")
    positions = sorted({round(i * (len(ok) - 1) / max(count - 1, 1)) for i in range(count)})
    return ok.iloc[positions].cluster_id.tolist()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--targets-dir", type=Path, default=Path("output/meta"))
    parser.add_argument("--output", type=Path, default=Path("reports/bubbles.png"))
    parser.add_argument("--cluster", action="append", help="cluster_id to plot (repeatable)")
    parser.add_argument("--title", default="Meta radius targeting for contiguous premium sectors")
    args = parser.parse_args(argv)

    shapes = gpd.read_file(args.targets_dir / "bubbles.geojson").to_crs(27700)
    clusters = pd.read_csv(args.targets_dir / "clusters.csv").set_index("cluster_id")
    chosen = args.cluster or pick_clusters(clusters.reset_index())
    fig, axes = plt.subplots(1, len(chosen), figsize=(5.2 * len(chosen), 5.6), squeeze=False)
    for axis, cluster_id in zip(axes[0], chosen):
        part = shapes.loc[shapes.cluster_id.eq(cluster_id)]
        target = part.loc[part.kind.eq("cluster")]
        include = part.loc[part.kind.eq("inclusion")]
        exclude = part.loc[part.kind.eq("exclusion")]
        include.plot(ax=axis, color=INCLUDE, alpha=0.18, edgecolor=INCLUDE, linewidth=1)
        exclude.plot(ax=axis, facecolor="none", edgecolor=EXCLUDE, hatch="///", linewidth=1)
        target.plot(ax=axis, facecolor=TARGET, alpha=0.55, edgecolor=TARGET, linewidth=1.2)
        minx, miny, maxx, maxy = pd.concat([target, include]).total_bounds
        pad = 0.08 * max(maxx - minx, maxy - miny)
        axis.set_xlim(minx - pad, maxx + pad)
        axis.set_ylim(miny - pad, maxy + pad)
        axis.set_aspect("equal")
        axis.set_xticks([])
        axis.set_yticks([])
        row = clusters.loc[cluster_id]
        axis.set_title(f"{cluster_id}  ·  {row.area_km2:.2f} km²\n"
                       f"{int(row.inclusions)} in, {int(row.exclusions)} out  ·  "
                       f"coverage {row.coverage:.0%}, precision {row.precision:.0%}",
                       color=INK, fontsize=10.5)
    handles = [plt.Rectangle((0, 0), 1, 1, color=TARGET, alpha=0.55),
               plt.Rectangle((0, 0), 1, 1, color=INCLUDE, alpha=0.25),
               plt.Rectangle((0, 0), 1, 1, facecolor="none", edgecolor=EXCLUDE, hatch="///")]
    fig.legend(handles, ["Target sectors", "Inclusion circle", "Exclusion circle"],
               loc="lower center", ncol=3, frameon=False)
    fig.suptitle(args.title, color=INK, fontsize=13)
    fig.tight_layout(rect=(0, 0.06, 1, 0.95))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(args.output, dpi=150)
    print(f"Wrote {args.output}")


if __name__ == "__main__":
    main()
