#!/usr/bin/env python3
"""Plot the rain of one UTC day, also a day in progress, from JAXA's hourly files (a test of what the page could show).

    python plot_day.py --assets ../model_forecast --out plot_out            # today, from JAXA's HTTPS service
    python plot_day.py --demo --out plot_out                                # synthetic data, to check the drawing

Writes <out>/today.png (two maps) and <out>/report.json (status, which hours exist, statistics). Needs matplotlib, which the
page itself does not. The two maps use the colours of the page (mm/day classes):
  left   rain accumulated so far (the sum of the hourly rates, mm)
  right  the daily value the page shows for a complete day: mean rate of the hours so far x 24 (mm/day)
"""
import argparse
import datetime as dt
import json
import sys
from pathlib import Path

import numpy as np

import gsmap


def lines_of(gj):
    """All lines (N x 2 arrays of lon, lat) of a GeoJSON object: LineStrings, polygon rings, in any collection."""
    out = []

    def walk(o):
        if not isinstance(o, dict):
            return
        t = o.get("type")
        if t == "FeatureCollection":
            for f in o.get("features", []):
                walk(f)
        elif t == "Feature":
            walk(o.get("geometry"))
        elif t == "GeometryCollection":
            for g in o.get("geometries", []):
                walk(g)
        elif t == "LineString":
            out.append(np.asarray(o["coordinates"], float))
        elif t in ("MultiLineString", "Polygon"):
            out.extend(np.asarray(c, float) for c in o["coordinates"])
        elif t == "MultiPolygon":
            out.extend(np.asarray(r, float) for poly in o["coordinates"] for r in poly)

    walk(gj)
    return [l for l in out if l.ndim == 2 and len(l) > 1]


def statistics(s, c, hours):
    """Numbers that say whether the maps are sensible. s: summed mm/h (mm), c: valid hours per cell."""
    acc = np.where(c > 0, s, np.nan)
    daily = gsmap.daily_mm(s, c, 1)
    ok = np.isfinite(acc)
    j, i = np.unravel_index(np.nanargmax(acc), acc.shape) if ok.any() else (0, 0)
    return acc, daily, {
        "cells_with_data_share": round(float(ok.mean()), 4),
        "accumulated_mm": {"max": round(float(np.nanmax(acc)), 1), "mean": round(float(np.nanmean(acc)), 2),
                           "max_at": {"lat": round(gsmap.LAT_C0 - j * gsmap.G_D, 2), "lon": round(gsmap.LON_C0 + i * gsmap.G_D, 2)}},
        "daily_equivalent_mm_per_day": {"max": round(float(np.nanmax(daily)), 1), "mean": round(float(np.nanmean(daily)), 2)},
        "cells_over_1mm_accumulated_share": round(float(np.nanmean(acc >= 1)), 4)}


def draw(acc, daily, title, subtitle, coast_lines, out_png):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import BoundaryNorm, ListedColormap

    cmap = ListedColormap(["#ffffff00"] + gsmap.COLORS)                       # under the first class: left clear, like the page
    cmap.set_bad("#ffffff00")
    norm = BoundaryNorm([0] + gsmap.BINS + [1e9], cmap.N)
    extent = [gsmap.REGION["west"], gsmap.REGION["east"], gsmap.REGION["south"], gsmap.REGION["north"]]
    fig, axes = plt.subplots(1, 2, figsize=(15, 5.6), constrained_layout=True)
    for ax, field, label in ((axes[0], acc, "accumulated so far (mm)"), (axes[1], daily, "daily value: mean rate x 24 (mm/day)")):
        ax.set_facecolor("#e8e8e6")
        im = ax.imshow(field, extent=extent, origin="upper", cmap=cmap, norm=norm, interpolation="nearest", aspect="auto")
        for line in coast_lines:
            ax.plot(line[:, 0], line[:, 1], color="#1a1a19", lw=0.5, alpha=0.8)
        ax.set_xlim(extent[0], extent[1])
        ax.set_ylim(extent[2], extent[3])
        ax.set_aspect(1 / np.cos(np.radians(20)))
        ax.set_title(label, fontsize=11)
        ax.set_xlabel("longitude (E)")
        ax.set_ylabel("latitude (N)")
        ax.grid(color="white", lw=0.4, alpha=0.6)
        cb = fig.colorbar(im, ax=ax, shrink=0.8, pad=0.01, ticks=gsmap.BINS)
        cb.ax.set_title("mm", fontsize=8)
    fig.suptitle(f"{title}\n{subtitle}", fontsize=12)
    fig.savefig(out_png, dpi=110)
    plt.close(fig)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--day", type=dt.date.fromisoformat, help="UTC day to plot (default: today)")
    ap.add_argument("--out", type=Path, default=Path("plot_out"))
    ap.add_argument("--assets", type=Path, help="folder holding coastlines.geojson (a model_forecast checkout)")
    ap.add_argument("--http-root", default=gsmap.HTTP_ROOT)
    ap.add_argument("--product", choices=["auto", "nrt", "gauge"], default="auto")
    ap.add_argument("--cache-dir", type=Path, default=Path("plot_cache"))
    ap.add_argument("--demo", action="store_true", help="synthetic data (checks the drawing only)")
    ap.add_argument("--today", type=dt.date.fromisoformat, help=argparse.SUPPRESS)     # tests: pretend this is the UTC date
    a = ap.parse_args(argv)

    now = dt.datetime.now(dt.timezone.utc)
    today = a.today or now.date()
    day = a.day or today
    a.out.mkdir(parents=True, exist_ok=True)
    report = {"day": str(day), "generated_at": gsmap.iso(now), "status": None, "demo": a.demo}

    def finish(status, code, message):
        report.update(status=status, message=message, requests=gsmap.STATS["requests"], files_fetched=gsmap.STATS["files"])
        (a.out / "report.json").write_text(json.dumps(report, indent=1))
        gsmap.note(f"plot test: {status}: {message}")
        return code

    if a.demo:
        entry = gsmap.demo_partial(gsmap.demo_days([day], ())[0], 9)
        hours = entry["have"]
        s = np.nan_to_num(entry["mm"]) / 24 * hours.sum()                      # a sum over the hours of the partial day
        c = np.where(np.isfinite(entry["mm"]), hours.sum(), 0).astype(np.uint8)
        product = "nrt"
    else:
        product, layout = None, None
        for prod in (["nrt", "gauge"] if a.product == "auto" else [a.product]):
            layout, tried = gsmap.find_http_layout(a.http_root, gsmap.HTTP_DIRS[prod], prod, today - dt.timedelta(days=1),
                                                   hours=(12,))
            if layout:
                product = prod
                break
        if not layout:
            return finish("no-layout", 3, "JAXA's HTTPS service did not answer for: " +
                          "; ".join(f"{u} -> {c or 'no connection'}" for u, c in tried[:6]))
        client = gsmap.Http(a.http_root, *layout)
        s, c, hours, _, _ = gsmap.fetch_day(client, day, a.cache_dir, (), live=day >= today, product=product)
    have = np.flatnonzero(hours)
    report.update(product=product, hours_available=[int(h) for h in have], n_hours=int(have.size))
    if not have.size:
        return finish("no-files-yet", 2, f"no hourly file of {day} is on the server yet (JAXA publishes about 4-5 h after the hour)")
    report["newest_hour_utc"] = f"{day} {int(have.max()):02d}:00"
    acc, daily, stats = statistics(s, c, hours)
    report["statistics"] = stats
    coast = []
    if a.assets and (a.assets / "coastlines.geojson").exists():
        coast = lines_of(json.loads((a.assets / "coastlines.geojson").read_text()))
    report["coastline_lines"] = len(coast)
    first, last = int(have.min()), int(have.max())
    draw(acc, daily, f"{gsmap.PRODUCT_NAME[product]}: rain on {day} (UTC) so far" + (" - DEMO DATA" if a.demo else ""),
         f"{have.size} hourly files, {first:02d}:00 to {last:02d}:00 UTC; day in progress (not complete)", coast, a.out / "today.png")
    return finish("ok", 0, f"{have.size} hours of {day} plotted (to {last:02d}:00 UTC), max accumulated {stats['accumulated_mm']['max']} mm")


if __name__ == "__main__":
    sys.exit(main())
