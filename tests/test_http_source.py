"""The HTTPS source (JAXA's temporary alternative to the FTP service), against a local server that behaves like the
notice says: no accounts, no directory listings (403), files that are not there yet answer 404."""
import datetime as dt
import gzip
import http.server
import json
import threading

import pytest

import gsmap
from test_summary import TODAY, SECRET_PW, SECRET_USER, Server, field, regions_file

DIR = "realtime_ver/v8/hourly"
_GZ = {}


def gz_hour(h):
    if h not in _GZ:
        _GZ[h] = gzip.compress(field((h + 1) / 10), 1)         # the rain of hour h, as in test_summary
    return _GZ[h]


class Site:
    """A local web server. files: {url path: bytes}. head_status: answer HEAD with this status (e.g. 405)."""

    def __init__(self, files, head_status=None, indexes=None):
        outer = self
        self.files, self.log, self.head_status, self.indexes = files, [], head_status, indexes or {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def respond(self, head):
                outer.log.append({"method": self.command, "path": self.path, "agent": self.headers.get("User-Agent"),
                                  "auth": self.headers.get("Authorization")})
                if head and outer.head_status:
                    return self.send_response(outer.head_status), self.end_headers()
                if self.path in outer.indexes:                   # an index page that does exist
                    body = outer.indexes[self.path]
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    return self.wfile.write(body)
                if self.path.endswith("/"):                      # no directory listing
                    return self.send_response(403), self.end_headers()
                body = outer.files.get(self.path)
                if body is None:
                    return self.send_response(404), self.end_headers()
                if self.headers.get("Range"):
                    self.send_response(206)
                    body = body[:1]
                else:
                    self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if not head:
                    self.wfile.write(body)

            def do_GET(self):
                self.respond(False)

            def do_HEAD(self):
                self.respond(True)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.root = f"http://127.0.0.1:{self.server.server_address[1]}/rainmap"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def downloads(self):
        return [r["path"] for r in self.log if r["method"] == "GET" and not r["path"].endswith("/")]


GAUGE_DIR = "realtime_ver/v8/hourly_G"


def put(files, day, hours, folder=DIR, prefix="gsmap_nrt"):
    for h in hours:
        files[f"/rainmap/{folder}/{day:%Y/%m/%d}/{prefix}.{day:%Y%m%d}.{h:02d}00.dat.gz"] = gz_hour(h)


def gauge_week(today_hours):
    """What JAXA's temporary service carries on 13 Dec 2026: only the gauge-adjusted hourly_G folder."""
    files = {}
    for d in (TODAY - dt.timedelta(days=2), YESTERDAY):
        put(files, d, range(24), folder=GAUGE_DIR, prefix="gsmap_gauge")
    put(files, TODAY, range(today_hours), folder=GAUGE_DIR, prefix="gsmap_gauge")
    return files


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for k in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(k, "127.0.0.1,localhost")
    monkeypatch.setattr(gsmap, "HTTP_INTERVAL", 0.0)               # the tests do not need the politeness delay
    sites = []
    yield sites
    for s in sites:
        s.close()


@pytest.fixture
def site(isolated):
    def make(files, **kw):
        s = Site(files, **kw)
        isolated.append(s)
        return s
    return make


YESTERDAY = TODAY - dt.timedelta(days=1)


def test_the_layout_is_found_among_the_candidate_folders(site):
    files = {}
    put(files, YESTERDAY, range(24), folder="realtime/hourly")       # the second guess is the right one
    s = site(files)
    layout, tried = gsmap.find_http_layout(s.root, ["realtime_ver/v8/hourly", "realtime/hourly"], "nrt", YESTERDAY)
    assert layout == ("realtime/hourly", "gsmap_nrt.{ymd}.{hh}00.dat.gz")
    assert any(code == 404 for _, code in tried) and tried[-1][1] in (200, 206)


def test_a_server_that_refuses_head_is_probed_with_a_one_byte_get(site):
    files = {}
    put(files, YESTERDAY, range(24))
    s = site(files, head_status=405)
    layout, _ = gsmap.find_http_layout(s.root, [DIR], "nrt", YESTERDAY)
    assert layout and layout[0] == DIR
    assert any(r["method"] == "GET" for r in s.log)


def test_no_layout_lists_every_url_that_was_tried(site):
    s = site({})
    layout, tried = gsmap.find_http_layout(s.root, [DIR, "realtime/hourly"], "nrt", YESTERDAY)
    assert layout is None
    assert all(code == 404 for _, code in tried) and len(tried) >= 4
    assert all(u.startswith(s.root) and f"{YESTERDAY:%Y/%m/%d}" in u for u, _ in tried)


def test_download_gives_bytes_for_a_file_and_none_for_a_404(site):
    files = {}
    put(files, YESTERDAY, [5])
    s = site(files)
    c = gsmap.Http(s.root, DIR, "gsmap_nrt.{ymd}.{hh}00.dat.gz")
    urls = c.day_files(YESTERDAY)
    assert sorted(urls) == list(range(24))                           # no listing: every hour is a candidate URL
    assert c.download(urls[5]) == gzip.decompress(gz_hour(5))                  # handed back decompressed
    assert c.download(urls[6]) is None
    assert {r["agent"] for r in s.log} == {gsmap.HTTP_USER_AGENT} and all(r["auth"] is None for r in s.log)


def test_the_requests_are_spaced_out(monkeypatch):
    t = {"now": 100.0, "slept": []}
    monkeypatch.setattr(gsmap.time, "monotonic", lambda: t["now"])
    monkeypatch.setattr(gsmap.time, "sleep", lambda s: (t["slept"].append(s), t.update(now=t["now"] + s)))
    gsmap._last_request[0] = 0.0
    for _ in range(4):
        gsmap._throttle(0.5)
    assert t["slept"][-3:] == [pytest.approx(0.5)] * 3                # a request at most every 0.5 s, whatever the threads


def run(monkeypatch, tmp_path, site_root, *extra, creds=False, name="a"):
    if creds:
        monkeypatch.setenv("GSMAP_USER", SECRET_USER)
        monkeypatch.setenv("GSMAP_PASSWORD", SECRET_PW)
    else:
        monkeypatch.delenv("GSMAP_USER", raising=False)
        monkeypatch.delenv("GSMAP_PASSWORD", raising=False)
    assets = regions_file(tmp_path / f"assets_{name}")
    args = ["--days", "2", "--end", str(YESTERDAY), "--today", str(TODAY), "--include-today", "--http-root", site_root,
            "--out", str(tmp_path / f"site_{name}"), "--cache-dir", str(tmp_path / "cache"), "--assets", str(assets),
            "--publish-dir", str(tmp_path / f"pub_{name}"), *extra]
    if "--source" not in extra:
        args += ["--source", "auto"]                       # the tests default to ftp (conftest.py)
    gsmap.main(args)
    return json.loads((tmp_path / f"pub_{name}" / "summary.json").read_text())


def week(today_hours):
    files = {}
    for d in (TODAY - dt.timedelta(days=2), YESTERDAY):
        put(files, d, range(24))
    put(files, TODAY, range(today_hours))
    return files


def test_the_whole_run_over_https_needs_no_account(site, monkeypatch, tmp_path):
    s = site(week(5))
    summary = run(monkeypatch, tmp_path, s.root, "--source", "https")           # no GSMAP_USER / GSMAP_PASSWORD
    assert [d["hours"] for d in summary["days"]] == [24, 24, 5]
    assert summary["days"][-1] == {"date": str(TODAY), "hours": 5, "partial": True}
    assert (tmp_path / "site_a" / "data" / "manifest.json").exists()
    assert {r["agent"] for r in s.log} == {gsmap.HTTP_USER_AGENT}
    assert all(r["auth"] is None for r in s.log)                                 # nothing secret is sent
    assert not [r for r in s.log if r["path"].endswith("/") and r["method"] == "GET"]    # nobody browses directories


def test_the_day_in_progress_stops_after_two_missing_hours(site, monkeypatch, tmp_path):
    s = site(week(3))                                                             # hours 0-2 of today exist
    run(monkeypatch, tmp_path, s.root, "--source", "https")
    today = [p for p in s.downloads() if f".{TODAY:%Y%m%d}." in p]
    hours = sorted(int(p.rsplit(".", 3)[1][:2]) for p in today)
    assert hours == [0, 1, 2, 3, 4]                                               # 3 and 4 answered 404, then it stopped


def test_a_second_run_only_asks_for_what_is_missing(site, monkeypatch, tmp_path):
    files = week(3)
    s = site(files)
    run(monkeypatch, tmp_path, s.root, "--source", "https")
    s.log.clear()
    put(files, TODAY, range(3, 6))                                                # three more hours appear
    summary = run(monkeypatch, tmp_path, s.root, "--source", "https", name="b")
    assert summary["days"][-1]["hours"] == 6
    asked = {p.rsplit("/", 1)[1] for p in s.downloads()}
    assert not [a for a in asked if f".{YESTERDAY:%Y%m%d}." in a or f".{TODAY - dt.timedelta(days=2):%Y%m%d}." in a]
    assert {f"gsmap_nrt.{TODAY:%Y%m%d}.{h:02d}00.dat.gz" for h in (3, 4, 5)} <= asked


def test_auto_uses_https_when_it_works_even_with_an_account(site, monkeypatch, tmp_path):
    s = site(week(2))
    monkeypatch.setattr(gsmap, "Ftp", lambda *a, **k: pytest.fail("FTP must not be used when HTTPS works"))
    summary = run(monkeypatch, tmp_path, s.root, creds=True)                      # --source defaults to auto
    assert summary["days"][-1]["hours"] == 2


def test_auto_falls_back_to_ftp_when_https_is_down(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(gsmap, "Ftp", Server())                                   # the FTP fake of test_summary
    summary = run(monkeypatch, tmp_path, "http://127.0.0.1:9/rainmap", creds=True)
    assert [d["hours"] for d in summary["days"]][0] == 24
    assert "HTTPS" in capsys.readouterr().err                                     # and it says why


def test_auto_without_https_or_an_account_explains_both(monkeypatch, tmp_path):
    with pytest.raises(SystemExit) as e:
        run(monkeypatch, tmp_path, "http://127.0.0.1:9/rainmap")
    msg = str(e.value)
    assert "HTTPS" in msg and "GSMAP_USER" in msg


def test_https_only_stops_with_the_urls_it_tried(site, monkeypatch, tmp_path):
    s = site({})
    with pytest.raises(SystemExit) as e:
        run(monkeypatch, tmp_path, s.root, "--source", "https", creds=True)
    assert s.root in str(e.value) and "404" in str(e.value)


def test_ftp_only_still_works(monkeypatch, tmp_path):
    monkeypatch.setattr(gsmap, "Ftp", Server())
    summary = run(monkeypatch, tmp_path, "http://127.0.0.1:9/rainmap", "--source", "ftp", creds=True)
    assert summary["days"][-1]["date"] == str(TODAY)


def test_probe_reports_which_urls_answer(site, monkeypatch, capsys):
    files = {}
    put(files, YESTERDAY, range(24))
    s = site(files)
    assert gsmap.main(["--probe", "--today", str(TODAY), "--http-root", s.root]) == 0
    out = capsys.readouterr().out
    assert "200" in out and s.root in out and "OK" in out
    s2 = site({})
    assert gsmap.main(["--probe", "--today", str(TODAY), "--http-root", s2.root]) == 1
    assert "404" in capsys.readouterr().out


def test_the_tests_cannot_reach_the_real_service():
    """conftest.py points every test away from JAXA unless it names a local server itself."""
    import os
    assert os.environ["GSMAP_SOURCE"] == "ftp" and "127.0.0.1" in os.environ["GSMAP_HTTP_ROOT"]


def test_probe_index_shows_the_links_of_the_index_pages(site, capsys):
    s = site({}, indexes={"/rainmap/": b'<html><a href="hourly/">hourly/</a> <a href="v8/">v8/</a><a href="?C=N">sort</a></html>',
                          "/rainmap/realtime_ver/": b"<html>nothing but text here</html>"})
    assert gsmap.main(["--probe", "--probe-index", "--today", str(TODAY), "--http-root", s.root]) == 1
    out = capsys.readouterr().out
    assert f"200 text/html {s.root}/ links: hourly/ v8/" in out                  # the sort link is left out
    assert "text: <html>nothing but text here</html>" in out
    assert "404" in out and "no connection" not in out


def test_probe_walk_follows_the_newest_folder_down_to_the_files(site):
    idx = {"/rainmap/hourly/": b'<a href="../">../</a><a href="2025/">2025/</a><a href="2026/">2026/</a>',
           "/rainmap/hourly/2026/": b'<a href="11/">11/</a><a href="12/">12/</a>',
           "/rainmap/hourly/2026/12/": b'<a href="/up">up</a><a href="12/">12/</a><a href="13/">13/</a>',
           "/rainmap/hourly/2026/12/13/": b'<a href="gsmap_nrt.20261213.0000.dat.gz">f</a><a href="gsmap_nrt.20261213.0100.dat.gz">f</a>'}
    s = site({}, indexes=idx)
    lines = gsmap.probe_walk(s.root, "hourly/")
    assert [l.split()[0] for l in lines] == ["200"] * 4
    assert lines[0].endswith("2025/ 2026/") and lines[2].endswith("12/ 13/")             # absolute and parent links are left out
    assert "gsmap_nrt.20261213.0100.dat.gz" in lines[3] and s.root + "/hourly/2026/12/13/" in lines[3]
    assert gsmap.probe_walk(s.root, "nothing/")[0].startswith("403")                  # the fake refuses unknown folders


def manifest(tmp_path, name="a"):
    return json.loads((tmp_path / f"site_{name}" / "data" / "manifest.json").read_text())


def test_auto_uses_the_gauge_product_when_that_is_all_the_service_carries(site, monkeypatch, tmp_path, capsys):
    s = site(gauge_week(3))
    summary = run(monkeypatch, tmp_path, s.root, "--source", "https")              # --product defaults to auto
    assert summary["product"] == "gauge" and "Gauge" in summary["source"]
    assert manifest(tmp_path)["source"] == "JAXA GSMaP Gauge NRT"                    # the page names what it shows
    assert [d["hours"] for d in summary["days"]] == [24, 24, 3]
    err = capsys.readouterr().err
    assert "GSMaP NRT is not on the HTTPS service" in err and "gauge-adjusted" in err
    assert s.downloads() and all("/realtime_ver/v8/hourly_G/" in p for p in s.downloads())


def test_auto_prefers_nrt_when_the_service_carries_both(site, monkeypatch, tmp_path, capsys):
    files = week(2)
    files.update(gauge_week(2))
    s = site(files)
    summary = run(monkeypatch, tmp_path, s.root, "--source", "https")
    assert summary["product"] == "nrt" and manifest(tmp_path)["source"] == "JAXA GSMaP NRT"
    assert "is not on the HTTPS service" not in capsys.readouterr().err
    assert not [p for p in s.downloads() if "hourly_G" in p]                          # the gauge files were never downloaded


def test_a_product_that_was_asked_for_does_not_silently_become_another(site, monkeypatch, tmp_path):
    s = site(gauge_week(2))
    with pytest.raises(SystemExit) as e:
        run(monkeypatch, tmp_path, s.root, "--source", "https", "--product", "nrt")
    assert "no hourly file found over HTTPS" in str(e.value)


def test_asking_for_gauge_works_and_probing_both_products_is_cheap(site, monkeypatch, tmp_path):
    s = site(gauge_week(2))
    summary = run(monkeypatch, tmp_path, s.root, "--source", "https", "--product", "gauge")
    assert summary["product"] == "gauge"
    s.log.clear()
    gsmap.main(["--probe", "--today", str(TODAY), "--http-root", s.root])
    assert len(s.log) <= 6                                                              # a handful of HEAD requests


def test_the_ftp_fallback_stays_nrt_under_auto(monkeypatch, tmp_path):
    monkeypatch.setattr(gsmap, "Ftp", Server())
    summary = run(monkeypatch, tmp_path, "http://127.0.0.1:9/rainmap", creds=True)
    assert summary["product"] == "nrt"


def test_a_day_is_never_cached_from_two_products(tmp_path):
    import numpy as np
    from test_gsmap import FakeClient
    day = dt.date(2026, 11, 9)
    gsmap.fetch_day(FakeClient(rate=1.0), day, tmp_path, product="gauge")
    again = FakeClient(rate=1.0)
    gsmap.fetch_day(again, day, tmp_path, product="gauge")
    assert again.downloads == []                                                        # same product: served from the cache
    other = FakeClient(rate=1.0)
    gsmap.fetch_day(other, day, tmp_path, product="nrt")
    assert len(other.downloads) == 24                                                   # another product: fetched again
    path = gsmap.day_cache(tmp_path, day)
    with np.load(path) as z:                                                            # a cache from before the product was
        old = {k: z[k] for k in z.files if k != "product"}                              # recorded counts as NRT
    np.savez_compressed(path, **old)
    legacy = FakeClient(rate=1.0)
    gsmap.fetch_day(legacy, day, tmp_path, product="nrt")
    assert legacy.downloads == []
    gsmap.fetch_day(legacy, day, tmp_path, product="gauge")
    assert len(legacy.downloads) == 24


def test_the_run_counts_what_it_asked_of_the_server(site, monkeypatch, tmp_path, capsys):
    files = week(3)
    s = site(files)
    run(monkeypatch, tmp_path, s.root, "--source", "https")
    assert gsmap.STATS["files"] == 2 * 24 + 3 and gsmap.STATS["cached_days"] == 0
    first = gsmap.STATS["requests"]
    put(files, TODAY, range(3, 5))
    run(monkeypatch, tmp_path, s.root, "--source", "https", name="b")
    assert gsmap.STATS["files"] == 2 and gsmap.STATS["cached_days"] == 2              # two complete days came from the cache
    assert gsmap.STATS["requests"] < first / 4                                         # and very few requests were needed
    assert "fetched 2 hourly files" in capsys.readouterr().out
