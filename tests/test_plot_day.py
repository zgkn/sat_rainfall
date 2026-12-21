"""plot_day.py: can the rain of a day in progress be drawn? Against the local fake JAXA server of test_http_source."""
import json

import pytest

pytest.importorskip("matplotlib")

import plot_day                                                                    # noqa: E402
from test_http_source import (DIR, GAUGE_DIR, TODAY, YESTERDAY, isolated, put, site)   # noqa: E402,F401


def run(tmp_path, root, *extra):
    out = tmp_path / "out"
    code = plot_day.main(["--http-root", root, "--out", str(out), "--cache-dir", str(tmp_path / "cache"),
                          "--today", str(TODAY), *extra])
    return code, out, json.loads((out / "report.json").read_text())


def test_lines_are_found_in_every_kind_of_geojson():
    ring = [[0, 0], [1, 0], [1, 1], [0, 0]]
    coll = {"type": "GeometryCollection", "geometries": [
        {"type": "LineString", "coordinates": [[0, 0], [1, 1]]},
        {"type": "MultiLineString", "coordinates": [[[0, 0], [1, 1]], [[2, 2], [3, 3]]]},
        {"type": "Polygon", "coordinates": [ring]},
        {"type": "MultiPolygon", "coordinates": [[ring], [ring, ring]]}]}
    assert len(plot_day.lines_of(coll)) == 1 + 2 + 1 + 3
    fc = {"type": "FeatureCollection", "features": [{"type": "Feature", "geometry": coll}, {"type": "Feature", "geometry": None}]}
    assert len(plot_day.lines_of(fc)) == 7
    assert plot_day.lines_of({"type": "Point", "coordinates": [0, 0]}) == [] and plot_day.lines_of([]) == []


def test_the_drawing_works_on_synthetic_data(tmp_path):
    assert plot_day.main(["--demo", "--out", str(tmp_path)]) == 0
    assert (tmp_path / "today.png").stat().st_size > 20000
    r = json.loads((tmp_path / "report.json").read_text())
    assert r["status"] == "ok" and r["demo"] is True and r["n_hours"] == 9


def test_a_day_in_progress_is_plotted_and_the_numbers_are_right(site, tmp_path):
    files = {}
    put(files, YESTERDAY, range(24))                                               # the probe asks for yesterday
    put(files, TODAY, range(4))                                                    # hours 00-03 of today exist
    s = site(files)
    code, out, r = run(tmp_path, s.root, "--product", "nrt")
    assert code == 0 and r["status"] == "ok" and r["product"] == "nrt"
    assert r["hours_available"] == [0, 1, 2, 3] and r["newest_hour_utc"] == f"{TODAY} 03:00"
    assert (out / "today.png").stat().st_size > 20000
    st = r["statistics"]
    # the rain of hour h is (h + 1) / 10 times the field; the wettest square is 6 mm/h: 6 * (0.1 + 0.2 + 0.3 + 0.4) = 6 mm
    assert st["accumulated_mm"]["max"] == pytest.approx(6.0, abs=0.1)
    assert st["daily_equivalent_mm_per_day"]["max"] == pytest.approx(6.0 / 4 * 24, abs=0.2)       # mean of 4 hours x 24
    assert st["cells_with_data_share"] == 1.0


def test_the_gauge_product_is_used_when_that_is_all_there_is(site, tmp_path):
    files = {}
    put(files, YESTERDAY, range(24), folder=GAUGE_DIR, prefix="gsmap_gauge")
    put(files, TODAY, range(2), folder=GAUGE_DIR, prefix="gsmap_gauge")
    code, _, r = run(tmp_path, site(files).root)
    assert code == 0 and r["product"] == "gauge" and r["n_hours"] == 2


def test_before_the_first_file_of_the_day_it_says_so_and_draws_nothing(site, tmp_path):
    files = {}
    put(files, YESTERDAY, range(24))
    code, out, r = run(tmp_path, site(files).root, "--product", "nrt")
    assert code == 2 and r["status"] == "no-files-yet" and r["n_hours"] == 0
    assert not (out / "today.png").exists()


def test_when_the_service_does_not_answer_it_lists_what_it_tried(site, tmp_path):
    code, out, r = run(tmp_path, site({}).root)
    assert code == 3 and r["status"] == "no-layout" and "404" in r["message"]
    assert not (out / "today.png").exists()
