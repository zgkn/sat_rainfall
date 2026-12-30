#!/usr/bin/env python3
"""Download JAXA GSMaP hourly rain for the past week, average it per UTC day and build a small website.

    python gsmap.py                                   # last 7 complete UTC days -> site/ (HTTPS, no account needed)
    python gsmap.py --source ftp                      # the registered FTP service (GSMAP_USER, GSMAP_PASSWORD), when it is back
    python gsmap.py --demo                            # synthetic data, no account needed (layout check only)
    python -m http.server -d site

GSMaP files are plain binary: 3600 x 1200 little-endian float32 (0.1 degree, 60N-60S, row 0 = north, column 0 = 0E),
rain rate in mm/h, negative = missing. The map shows the *daily mean rain rate x 24* in mm/day, cropped to the same
domain as the model_forecast site (84-156E, 12S-50N). The time-series window uses the same areas as model_forecast
(`--assets <model_forecast checkout>` supplies its regions.geojson).
"""
import argparse
import datetime as dt
import ftplib
import gzip
import io
import json
import os
import re
import shutil
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

import places as areas

HERE = Path(__file__).resolve().parent

# ---- grid ------------------------------------------------------------------------------------------------
G_NLON, G_NLAT, G_D = 3600, 1200, 0.1      # global GSMaP grid
G_LAT_N, G_LON_W = 60.0, 0.0               # north edge of row 0, west edge of column 0
REGION = {"west": 84.0, "east": 156.0, "south": -12.0, "north": 50.0}   # as in model_forecast
COL0 = int(round((REGION["west"] - G_LON_W) / G_D))
COL1 = int(round((REGION["east"] - G_LON_W) / G_D))
ROW0 = int(round((G_LAT_N - REGION["north"]) / G_D))
ROW1 = int(round((G_LAT_N - REGION["south"]) / G_D))
NX, NY = COL1 - COL0, ROW1 - ROW0
LAT_C0 = G_LAT_N - ROW0 * G_D - G_D / 2    # latitude of the centre of the first (northern) row
LON_C0 = G_LON_W + COL0 * G_D + G_D / 2
GRID = areas.Grid(lat_n=REGION["north"], lon_w=REGION["west"], d=G_D, ny=NY, nx=NX)

# ---- JAXA server -----------------------------------------------------------------------------------------
HOST = "hokusai.eorc.jaxa.jp"
# Candidate directories per product; the day folder is <dir>/YYYY/MM/DD/. The first one that lists files wins.
# Override with --remote-dir (or GSMAP_REMOTE_DIRS) if JAXA moves them: `python gsmap.py --list /` shows the tree.
REMOTE_DIRS = {
    "nrt": ["/realtime_ver/v8/hourly", "/realtime_ver/v7/hourly", "/realtime/hourly"],
    "gauge": ["/realtime_ver/v8/hourly_G", "/realtime_ver/v7/hourly_G", "/realtime/hourly_G"],
}
PRODUCT_NAME = {"nrt": "GSMaP NRT", "gauge": "GSMaP Gauge NRT"}

# ---- colour scale: daily rain in mm/day, one blue hue, light to dark ------------------------------------
BINS = [1, 2, 5, 10, 20, 30, 50, 75, 100, 150]       # lower edges; below BINS[0] is drawn transparent
COLORS = ["#cde2fb", "#b7d3f6", "#9ec5f4", "#86b6ef", "#5598e7", "#3987e5", "#2a78d6", "#1c5cab", "#184f95", "#0d366b"]
MISSING_U16 = 65535


def _annotation(kind, msg):
    """A GitHub Actions annotation: shown on the run page and readable through the API without the job log."""
    one_line = " ".join(str(msg).split()).replace("%", "%25")
    print(f"::{kind} title=gsmap::{one_line}", flush=True)


def warn(msg):
    print(f"WARNING: {msg}", file=sys.stderr, flush=True)
    if os.environ.get("GITHUB_ACTIONS"):
        _annotation("warning", msg)


def note(msg):
    print(msg, flush=True)
    if os.environ.get("GITHUB_ACTIONS"):
        _annotation("notice", msg)


def die(msg):
    """Stop with a message (also an error annotation in GitHub Actions)."""
    if os.environ.get("GITHUB_ACTIONS"):
        _annotation("error", msg)
    sys.exit(msg)


# ---- reading one hourly file -----------------------------------------------------------------------------
def parse_hourly(raw):
    """Bytes of one (already gunzipped) GSMaP hourly file -> float32 (NY, NX) rain rate in mm/h, NaN where missing."""
    if len(raw) != G_NLON * G_NLAT * 4:
        raise ValueError(f"unexpected file size {len(raw)} (want {G_NLON * G_NLAT * 4}: 3600 x 1200 float32)")
    a = np.frombuffer(raw, dtype="<f4").reshape(G_NLAT, G_NLON)[ROW0:ROW1, COL0:COL1].astype(np.float32)
    a[~np.isfinite(a) | (a < 0)] = np.nan
    nz = np.abs(a[np.isfinite(a) & (a != 0)])
    if nz.size and (nz.max() > 1000 or np.median(nz) < 1e-6):   # junk values: wrong byte order or layout
        raise ValueError("implausible rain rates: the file is not little-endian float32")
    return a


# ---- JAXA HTTPS (temporary alternative while the FTP / dissemination service is suspended) ---------------------
# No account is needed. It keeps about a week, has little capacity and asks users not to load it heavily: one request every
# HTTP_INTERVAL seconds in total, and only hours that are missing. On 13 Dec 2026 its index pages list `hourly/` and
# `hourly_G/` under realtime_ver/v8 and v9, but only the gauge-adjusted hourly_G folder holds files (hourly/ answers 404).
HTTP_ROOT = "https://ghrsst.jaxa.jp/nrt/gsmap/rainmap"
HTTP_USER_AGENT = "sat-rainfall-workflow/1.0 (GSMaP NRT hourly files, low request rate)"
HTTP_INTERVAL = 0.3
HTTP_DIRS = {"nrt": ["/realtime_ver/v8/hourly", "/realtime_ver/v9/hourly"],
             "gauge": ["/realtime_ver/v8/hourly_G", "/realtime_ver/v9/hourly_G"]}
HTTP_NAMES = {"nrt": ["gsmap_nrt.{ymd}.{hh}00.dat.gz"], "gauge": ["gsmap_gauge.{ymd}.{hh}00.dat.gz"]}
_last_request = [0.0]
_throttle_lock = threading.Lock()
STATS = {"requests": 0, "files": 0, "cached_days": 0}          # what a run asked of the server (reported at the end)
_stats_lock = threading.Lock()


def _throttle(interval=None):
    """Keep at least `interval` seconds between two requests, whatever the number of threads."""
    interval = HTTP_INTERVAL if interval is None else interval
    with _stats_lock:
        STATS["requests"] += 1
    with _throttle_lock:
        wait = _last_request[0] + interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request[0] = time.monotonic()


def http_url(root, folder, name, day, hour):
    return (f"{root.rstrip('/')}/{folder.strip('/')}/{day:%Y}/{day:%m}/{day:%d}/"
            f"{name.format(ymd=f'{day:%Y%m%d}', hh=f'{hour:02d}')}")


def _http_status(url, timeout=30):
    """Status of a URL (200/206: the file is there), None when the server cannot be reached. HEAD, or a one-byte GET for
    servers that refuse HEAD."""
    for method in ("HEAD", "GET"):
        _throttle()
        headers = {"User-Agent": HTTP_USER_AGENT}
        if method == "GET":
            headers["Range"] = "bytes=0-0"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method=method, headers=headers), timeout=timeout) as r:
                return r.status
        except urllib.error.HTTPError as e:
            if method == "HEAD" and e.code in (403, 405, 501):
                continue
            return e.code
        except (urllib.error.URLError, OSError, socket.timeout):
            return None
    return None


def find_http_layout(root, dirs, product, ref_day, hours=(12, 3), names=None):
    """Which folder and file name does the server use? Asks for an hourly file of `ref_day` (a day that must be there) in
    every candidate place. Returns ((folder, name template) or None, [(url, status)] of every request made)."""
    tried = []
    for h in hours:
        for d in dirs:
            for name in (names or HTTP_NAMES[product]):
                url = http_url(root, d, name, ref_day, h)
                code = _http_status(url)
                tried.append((url, code))
                if code in (200, 206):
                    return (d.strip("/"), name), tried
    return None, tried


def http_peek(url, limit=20000, timeout=30):
    """(status, content type, first `limit` bytes as text) of a GET; status None when the server cannot be reached."""
    _throttle()
    req = urllib.request.Request(url, headers={"User-Agent": HTTP_USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers.get("Content-Type", ""), r.read(limit).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, (e.headers.get("Content-Type", "") if e.headers else ""), ""
    except (urllib.error.URLError, OSError, socket.timeout) as e:
        return None, "", str(e)


def probe_index(root, relative=("", "realtime_ver/", "realtime_ver/v8/", "realtime/", "hourly/", "v8/hourly/")):
    """What do the index pages around the top folder show? One line each: status, type and the links on the page."""
    urls = [root.rstrip("/") + "/" + r for r in relative]
    urls += [root.rstrip("/").rsplit("/", 1)[0] + "/"]                         # the folder above it
    lines = []
    for url in urls:
        code, ctype, text = http_peek(url)
        links = re.findall(r'href="([^"?#]+)"', text)[:40]
        shown = ("links: " + " ".join(links)) if links else ("text: " + " ".join(text.split())[:200] if text else "")
        lines.append(f"{code or 'no connection'} {ctype.split(';')[0]} {url} {shown}".strip())
    return lines


def probe_walk(root, start, depth=6):
    """Follow the newest folder at each level of an index (they are sorted by name), from `start`, down to the files. One
    line per level: status, URL, number of links and the first and last few."""
    url, lines = root.rstrip("/") + "/" + start, []
    for _ in range(depth):
        code, _, text = http_peek(url, limit=300000)
        links = [l for l in re.findall(r'href="([^"?#]+)"', text) if not l.startswith(("/", "http", "."))]
        shown = links if len(links) <= 12 else links[:6] + ["..."] + links[-6:]
        lines.append(f"{code or 'no connection'} {url} ({len(links)} links) {' '.join(shown)}")
        folders = [l for l in links if l.endswith("/")]
        if code != 200 or not folders:
            break
        url += folders[-1]
    return lines


class Http:
    """Hourly files over HTTPS. There is no folder listing, so every hour of a day is a candidate URL; a file that is not
    there (yet) answers 404 and download() gives None."""

    def __init__(self, root, folder, name):
        self.root, self.folder, self.name = root, folder, name

    def day_files(self, day):
        return {h: http_url(self.root, self.folder, self.name, day, h) for h in range(24)}

    def download(self, url):
        last = None
        for i in range(3):
            _throttle()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": HTTP_USER_AGENT})
                with urllib.request.urlopen(req, timeout=120) as r:
                    raw = r.read()
                return gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw
            except urllib.error.HTTPError as e:
                if e.code in (403, 404):                        # not published (yet)
                    return None
                last = e
                time.sleep(15 if e.code == 429 else 2 * (i + 1))        # too many requests / server trouble: back off
            except (urllib.error.URLError, OSError, EOFError, socket.timeout) as e:
                last = e
                time.sleep(2 * (i + 1))
        raise last

    def close(self):
        pass


# ---- FTP -------------------------------------------------------------------------------------------------
class Ftp:
    """Small retrying wrapper: lists a day folder once and downloads the hourly files from it."""

    def __init__(self, host, user, password, dirs, timeout=60):
        self.host, self.user, self.password, self.dirs, self.timeout = host, user, password, dirs, timeout
        self.ftp = None

    def _connect(self):
        self.close()
        self.ftp = ftplib.FTP(self.host, timeout=self.timeout)
        self.ftp.login(self.user, self.password)
        self.ftp.set_pasv(True)

    def close(self):
        if self.ftp is not None:
            try:
                self.ftp.quit()
            except Exception:
                pass
            self.ftp = None

    def _retry(self, fn, tries=3):
        last = None
        for i in range(tries):
            try:
                if self.ftp is None:
                    self._connect()
                return fn(self.ftp)
            except ftplib.error_perm:                        # bad login, no permission: retrying cannot help
                raise
            except (ftplib.Error, OSError, EOFError, socket.timeout) as e:
                last = e
                self.close()
                time.sleep(2 * (i + 1))
        raise last

    def list_dir(self, path):
        def go(f):
            try:
                return [n.rsplit("/", 1)[-1] for n in f.nlst(path)]
            except (ftplib.error_perm, ftplib.error_temp) as e:
                msg = str(e)
                # A folder that does not exist (yet) is an empty listing: 550, or JAXA's 450 "No such file or directory", which
                # is what it answers for the folder of the current UTC day until the first file is written (~4 h after 00:00).
                if msg.startswith("550") or (msg.startswith("450") and "no such file" in msg.lower()):
                    return []
                raise
        return self._retry(go)

    def day_files(self, day):
        """{hour: remote path} for one UTC day."""
        ymd = day.strftime("%Y%m%d")
        for base in self.dirs:
            folder = f"{base.rstrip('/')}/{day:%Y}/{day:%m}/{day:%d}"
            found = {}
            for name in sorted(self.list_dir(folder)):
                m = re.fullmatch(rf"gsmap_[a-z_]*\.{ymd}\.(\d\d)00(?:\.[\w]+)*?\.dat(?:\.gz)?", name)
                if m and int(m.group(1)) not in found:
                    found[int(m.group(1))] = f"{folder}/{name}"
            if found:
                return found
        return {}

    def download(self, path):
        def go(f):
            buf = io.BytesIO()
            f.retrbinary(f"RETR {path}", buf.write)
            return buf.getvalue()
        raw = self._retry(go)
        return gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw


# ---- one day: hourly files -> running sum and count, plus the hourly series of every place -------------------
def day_cache(cache_dir, day):
    return Path(cache_dir) / f"day_{day:%Y%m%d}.npz"


def load_day(path, ids, product="nrt"):
    """Cached sums of a day, or an empty day. The hourly place series cannot be rebuilt from the sums, so a cache made for
    another set of places is dropped (its hours are downloaded again), and so is one made from another product (NRT and
    the gauge-adjusted product are never mixed in a day; a cache from before this was recorded is NRT)."""
    if path.exists():
        try:
            with np.load(path) as z:
                made_of = str(z["product"]) if "product" in z.files else "nrt"
                if z["sum"].shape == (NY, NX) and list(z["ids"]) == ids and made_of == product:
                    return z["sum"].copy(), z["cnt"].copy(), z["hours"].copy(), z["tsm"].copy(), z["tsx"].copy()
        except Exception as e:
            warn(f"ignoring unreadable cache {path.name}: {e}")
    nan = np.full((24, len(ids)), np.nan, np.float32)
    return np.zeros((NY, NX), np.float32), np.zeros((NY, NX), np.uint8), np.zeros(24, bool), nan, nan.copy()


def fetch_day(client, day, cache_dir, places=(), live=False, product="nrt"):
    """Add every hour of `day` that is not cached yet. Returns (sum, cnt, hours, mean series, max series) and writes the
    cache. The series are (24, n places) hourly rain rates in mm/h.

    A client may answer None for an hour that is not on the server. Then the server is not asked for every later hour:
    the day in progress (`live`) stops after 2 hours in a row that are missing (the newest hour has not been published),
    other days after 6 (a day the server no longer keeps would otherwise cost 24 requests on every run)."""
    path = day_cache(cache_dir, day)
    ids = [p.id for p in places]
    s, c, hours, tsm, tsx = load_day(path, ids, product)
    if hours.all():
        with _stats_lock:
            STATS["cached_days"] += 1
        return s, c, hours, tsm, tsx
    files = client.day_files(day)
    todo = [h for h in sorted(files) if not hours[h]]
    new = missing = run = 0
    for h in todo:
        try:
            raw = client.download(files[h])
            if raw is None:                                     # not on the server (yet)
                missing += 1
                run += 1
                if run >= (2 if live else 6):
                    break
                continue
            run = 0
            a = parse_hourly(raw)
        except Exception as e:
            warn(f"{day} {h:02d}Z: {files[h]}: {e}")
            continue
        ok = np.isfinite(a)
        s[ok] += a[ok]
        c += ok
        for k, p in enumerate(places):
            tsm[h, k], tsx[h, k] = p.stats(a)
        hours[h] = True
        new += 1
    with _stats_lock:
        STATS["files"] += new
    print(f"{day}: {hours.sum()}/24 hourly files ({new} new" + (f", {missing} not on the server yet" if missing else "") + ")",
          flush=True)
    Path(cache_dir).mkdir(parents=True, exist_ok=True)
    np.savez_compressed(path, sum=s, cnt=c, hours=hours, tsm=tsm, tsx=tsx, ids=np.array(ids), product=np.array(product))
    return s, c, hours, tsm, tsx


def daily_mm(s, c, min_hours):
    """Daily mean rain rate x 24 = mm/day; NaN where fewer than `min_hours` hourly values exist."""
    with np.errstate(invalid="ignore", divide="ignore"):
        mm = s / c * 24.0
    mm[c < min_hours] = np.nan
    return mm.astype(np.float32)


# ---- demo data (layout check only; never mistake it for observations) -----------------------------------
def demo_days(days, places=()):
    rng = np.random.default_rng(7)
    lat = LAT_C0 - np.arange(NY)[:, None] * G_D
    lon = LON_C0 + np.arange(NX)[None, :] * G_D
    diurnal = 1 + 0.8 * np.sin(2 * np.pi * (np.arange(24) - 9) / 24)        # peak in the afternoon (UTC+8)
    out = []
    for i, day in enumerate(days):
        mm = np.zeros((NY, NX), np.float32)
        for _ in range(14):
            la, lo = rng.uniform(-10, 30), rng.uniform(95, 150)
            r, amp = rng.uniform(2, 7), rng.uniform(15, 140)
            mm += amp * np.exp(-(((lat - la) ** 2) + ((lon - lo) * 0.9) ** 2) / (2 * r * r))
        itcz = 8 * np.exp(-((lat - 5 + 3 * np.sin(i)) ** 2) / 30)
        mm = (mm + itcz * rng.uniform(0.5, 1.5)).astype(np.float32)
        tsm = np.full((24, len(places)), np.nan, np.float32)
        tsx = tsm.copy()
        for h in range(24):
            hour = mm / 24 * diurnal[h] * rng.uniform(0.6, 1.4)
            for k, p in enumerate(places):
                tsm[h, k], tsx[h, k] = p.stats(hour)
        out.append({"date": day, "mm": mm, "hours": 24, "have": np.ones(24, bool), "partial": False, "tsm": tsm, "tsx": tsx})
    return out


def demo_partial(entry, hours):
    """Make a demo day look like a day in progress: only the first `hours` hours exist."""
    have = np.arange(24) < hours
    entry.update({"hours": hours, "have": have, "partial": True, "in_progress": True})
    entry["tsm"] = np.where(have[:, None], entry["tsm"], np.nan).astype(np.float32)
    entry["tsx"] = np.where(have[:, None], entry["tsx"], np.nan).astype(np.float32)
    return entry


# ---- output ----------------------------------------------------------------------------------------------
def encode(mm):
    """mm/day -> uint16 in tenths of a mm, 65535 = missing."""
    u = np.full(mm.shape, MISSING_U16, np.uint16)
    ok = np.isfinite(mm)
    u[ok] = np.clip(np.rint(mm[ok] * 10), 0, MISSING_U16 - 1).astype(np.uint16)
    return u


def domain_mean(mm):
    """Area-weighted (cos latitude) mean over the valid cells, mm/day."""
    lat = LAT_C0 - np.arange(NY) * G_D
    w = np.cos(np.radians(lat))[:, None] * np.ones((1, NX))
    ok = np.isfinite(mm)
    return float((mm[ok] * w[ok]).sum() / w[ok].sum()) if ok.any() else None


def clean(values, nd):
    """Numbers for the manifest: rounded, None (JSON null) where there is no value."""
    return [None if not np.isfinite(v) else round(float(v), nd) for v in values]


def write_site(out, days, places, product, demo, assets, columns=None):
    """days: [{date, mm (mm/day field), hours, tsm, tsx}] oldest first. `places` are the places of the page; `columns` are
    the places of the series in `tsm`/`tsx` (default: the same; the combined areas of summary.json are extra columns)."""
    col = {p.id: k for k, p in enumerate(columns or places)}
    out = Path(out)
    data = out / "data"
    if out.exists():
        shutil.rmtree(out)
    data.mkdir(parents=True)
    for f in ("index.html", "viewer.js", "viewer.css"):
        shutil.copy(HERE / "web" / f, out / f)
    stack = np.stack([encode(d["mm"]) for d in days])
    (data / "rain.bin.gz").write_bytes(gzip.compress(stack.astype("<u2").tobytes(), 9, mtime=0))
    coast = Path(assets) / "coastlines.geojson" if assets else None
    if coast and coast.exists():
        shutil.copy(coast, data / "coastlines.json")
    else:
        warn("coastlines.geojson not found (use --assets <model_forecast checkout>); the map is drawn without coastlines")
    regions = Path(assets) / "regions.geojson" if assets else None
    has_regions = bool(regions and regions.exists())
    if has_regions:
        gj = json.loads(regions.read_text())
        for f in gj["features"]:
            f["properties"] = {k: f["properties"][k] for k in ("id", "name", "group") if k in f["properties"]}
        (data / "regions.json").write_text(json.dumps(gj, separators=(",", ":")))
    elif len(places) > len(areas.BOXES):
        warn("regions.geojson not found: no region outlines")
    hours_t = [int(dt.datetime(d["date"].year, d["date"].month, d["date"].day, h, tzinfo=dt.timezone.utc).timestamp())
               for d in days for h in range(24)]
    series = {}
    for p in places:
        k = col[p.id]
        daily = [p.stats(d["mm"]) for d in days]
        series[p.id] = {
            "hourly": {"mean": clean(np.concatenate([d["tsm"][:, k] for d in days]), 2),
                       "max": clean(np.concatenate([d["tsx"][:, k] for d in days]), 2)},
            "daily": {"mean": clean([m for m, _ in daily], 1), "max": clean([x for _, x in daily], 1)}}
    manifest = {
        "title": "Weekly satellite rainfall, southeast Asia and Japan",
        "source": "JAXA GSMaP (demo data)" if demo else f"JAXA {PRODUCT_NAME[product]}",
        "demo": demo,
        "generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ"),
        "grid": {"nlat": NY, "nlon": NX, "d": G_D, "lat_n": REGION["north"], "lat_s": REGION["south"],
                 "lon_w": REGION["west"], "lon_e": REGION["east"]},
        "scale": {"unit": "mm/day", "bins": BINS, "colors": COLORS, "step": 0.1, "missing": MISSING_U16},
        "days": [{"date": str(d["date"]), "hours": int(d["hours"]), "mean": domain_mean(d["mm"])} for d in days],
        "hours": hours_t,
        "places": [p.describe() for p in places],
        "series": series,
        "files": {"rain": "data/rain.bin.gz", "coast": "data/coastlines.json" if coast and coast.exists() else None,
                  "regions": "data/regions.json" if has_regions else None},
    }
    (data / "manifest.json").write_text(json.dumps(manifest, separators=(",", ":")))
    (out / ".nojekyll").write_text("")
    print(f"wrote {out}: {len(days)} days, {len(places)} places, "
          f"{sum(p.stat().st_size for p in out.rglob('*') if p.is_file()) / 1e6:.1f} MB", flush=True)
    return manifest


# ---- summary.json and the files of the `data` branch -----------------------------------------------------
def iso(t):
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def build_summary(days, columns, product, demo=False, generated=None):
    """Machine-readable results of the week for every place of `columns` (the places of `tsm`/`tsx`).

    days: [{date, mm, hours, have (bool per hour), tsm, tsx, partial, in_progress?}] oldest first. The hourly values of an
    earlier day cover all 24 hours (null where the hourly file is missing); the day in progress only runs up to its last hour.
    """
    generated = generated or dt.datetime.now(dt.timezone.utc)
    out_days = [{"date": str(d["date"]), "hours": int(d["hours"]), "partial": bool(d["partial"])} for d in days]
    areas_out = {}
    for k, p in enumerate(columns):
        daily = [p.stats(d["mm"]) for d in days]
        hourly = {"mean": [], "max": []}
        for d in days:
            have = np.flatnonzero(d["have"])
            last = int(have.max()) if have.size else -1
            for h in range(last + 1 if d.get("in_progress") else 24):
                t = iso(dt.datetime(d["date"].year, d["date"].month, d["date"].day, h, tzinfo=dt.timezone.utc))
                for name, ts in (("mean", d["tsm"]), ("max", d["tsx"])):
                    hourly[name].append({"time": t, "value": clean([ts[h, k]], 2)[0]})
        a = {"name": p.name, "kind": p.kind, "group": p.group}
        if p.members:
            a["members"] = p.members
        a.update({"cells": round(p.cells, 1),
                  "daily_mean": clean([m for m, _ in daily], 1), "daily_max": clean([x for _, x in daily], 1),
                  "hourly_mean": hourly["mean"], "hourly_max": hourly["max"]})
        areas_out[p.id] = a
    return {
        "generated_at": iso(generated),
        "product": product,
        "source": "JAXA GSMaP (demo data)" if demo else f"JAXA {PRODUCT_NAME[product]} hourly, 0.1 degree",
        "units": {"daily": "mm/day", "hourly": "mm/h"},
        "statistics": {"mean": "mean of the cells, each weighted by the fraction of it inside the area",
                       "max": "largest cell among those at least half inside the area"},
        "days": out_days,
        "areas": areas_out,
    }


def write_publish(publish_dir, site_dir, summary, today=None):
    """The files of the `data` branch: summary.json, copies of the site's manifest.json and rain.bin.gz, a README.

    today: the day in progress (the entry --include-today builds). When it has at least one hourly file, its map (mean rate of
    the hours so far x 24, mm/day) is also written as today.bin.gz, one frame on the grid of rain.bin.gz, and summary.json gets
    a `today_map` entry. The page and rain.bin.gz are not touched: they still hold complete days only."""
    publish_dir = Path(publish_dir)
    publish_dir.mkdir(parents=True, exist_ok=True)
    if today is not None and int(today["hours"]) > 0 and np.isfinite(today["mm"]).any():
        (publish_dir / "today.bin.gz").write_bytes(gzip.compress(encode(today["mm"]).astype("<u2").tobytes(), 9, mtime=0))
        summary = dict(summary, today_map={"date": str(today["date"]), "hours": int(today["hours"]), "partial": True,
                                            "file": "today.bin.gz"})
    (publish_dir / "summary.json").write_text(json.dumps(summary, separators=(",", ":")))
    for name in ("manifest.json", "rain.bin.gz"):
        shutil.copy(Path(site_dir) / "data" / name, publish_dir / name)
    shutil.copy(HERE / "data_branch_README.md", publish_dir / "README.md")
    print(f"wrote {publish_dir}: summary.json {(publish_dir / 'summary.json').stat().st_size / 1e3:.0f} kB, "
          f"{len(summary['areas'])} areas, {len(summary['days'])} days", flush=True)


# ---- main ------------------------------------------------------------------------------------------------
def window(end, n):
    return [end - dt.timedelta(days=n - 1 - i) for i in range(n)]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=7, help="number of complete UTC days (default 7)")
    ap.add_argument("--end", type=dt.date.fromisoformat, help="last day, YYYY-MM-DD (default: yesterday, UTC)")
    ap.add_argument("--product", choices=["auto", "nrt", "gauge"], default=os.environ.get("GSMAP_PRODUCT", "auto"),
                    help="nrt = GSMaP_NRT; gauge = gauge-adjusted GSMaP_Gauge_NRT; auto (default) = NRT, or the gauge-adjusted "
                         "product when that is all the HTTPS service carries (the product used is named on the page and in "
                         "summary.json)")
    ap.add_argument("--source", choices=["auto", "https", "ftp"], default=os.environ.get("GSMAP_SOURCE", "auto"),
                    help="https = JAXA's HTTPS service, no account (temporary alternative); ftp = the registered FTP service "
                         "(GSMAP_USER, GSMAP_PASSWORD); auto (default) = https, and ftp when https does not answer")
    ap.add_argument("--http-root", default=os.environ.get("GSMAP_HTTP_ROOT", HTTP_ROOT),
                    help=f"top folder of the HTTPS service (default {HTTP_ROOT})")
    ap.add_argument("--http-name", default=os.environ.get("GSMAP_HTTP_NAME"),
                    help="file name of an hourly file over HTTPS, with {ymd} and {hh}, e.g. gsmap_nrt.{ymd}.{hh}00.dat.gz")
    ap.add_argument("--probe", action="store_true", help="only report which HTTPS URLs answer (to find the layout), then exit")
    ap.add_argument("--probe-index", action="store_true", help="with --probe: also show the index pages around the top folder")
    ap.add_argument("--host", default=os.environ.get("GSMAP_HOST", HOST), help="FTP server")
    ap.add_argument("--remote-dir", default=os.environ.get("GSMAP_REMOTE_DIRS"),
                    help="comma-separated hourly base folder(s) on the server, replacing the built-in guesses")
    ap.add_argument("--min-hours", type=int, default=18,
                    help="a day needs this many hourly files, and a cell this many valid hours (default 18)")
    ap.add_argument("--workers", type=int, default=None, help="days fetched in parallel (default 2 over HTTPS, 3 over FTP)")
    ap.add_argument("--cache-dir", type=Path, default=HERE / "cache")
    ap.add_argument("--assets", type=Path, help="folder holding coastlines.geojson (a model_forecast checkout)")
    ap.add_argument("--out", type=Path, default=HERE / "site")
    ap.add_argument("--include-today", action="store_true",
                    help="summary.json also gets the current UTC day, flagged partial, from the hourly files there are so far "
                         "(the site and the complete-days rules are not affected)")
    ap.add_argument("--today", type=dt.date.fromisoformat, help=argparse.SUPPRESS)     # tests: pretend this is the UTC date
    ap.add_argument("--publish-dir", type=Path,
                    help="also write the files of the `data` branch here: summary.json, manifest.json, rain.bin.gz, README.md")
    ap.add_argument("--demo", action="store_true", help="synthetic data instead of downloading (layout check only)")
    ap.add_argument("--list", metavar="PATH", help="print the server folder PATH and exit (to find the data layout)")
    a = ap.parse_args(argv)
    STATS.update(requests=0, files=0, cached_days=0)

    user = os.environ.get("GSMAP_USER", "").strip()          # pasted secrets often carry a trailing newline or space
    pw = os.environ.get("GSMAP_PASSWORD", "").strip()
    override = [d.strip() for d in a.remote_dir.split(",")] if a.remote_dir else None
    products = ["nrt", "gauge"] if a.product == "auto" else [a.product]           # in order of preference
    ftp_dirs = lambda prod: override or REMOTE_DIRS[prod]
    http_dirs = lambda prod: override or HTTP_DIRS[prod]
    product = products[0]                                                          # the one actually used, set below
    today = a.today or dt.datetime.now(dt.timezone.utc).date()
    end = a.end or (today - dt.timedelta(days=1))
    days = window(end, a.days)
    extra = []                              # the day in progress: only for summary.json
    if a.include_today:
        if today in days:
            warn(f"--include-today ignored: {today} is already one of the days")
        else:
            extra = [today]

    if a.list is not None:
        if not (user and pw):
            die("set GSMAP_USER and GSMAP_PASSWORD first")
        c = Ftp(a.host, user, pw, ftp_dirs(product))
        print("\n".join(c.list_dir(a.list)))
        return 0

    names = [a.http_name] if a.http_name else None
    if a.probe:
        found = None
        for prod in products:
            layout, tried = find_http_layout(a.http_root, http_dirs(prod), prod, today - dt.timedelta(days=1), names=names)
            for url, code in tried:
                print(f"{code or 'no connection':>13}  {url}")
            if layout:
                found = (prod, layout)
                break
        print(("OK (" + PRODUCT_NAME[found[0]] + "): " + a.http_root + "/" + found[1][0] + "/<yyyy>/<mm>/<dd>/" + found[1][1])
              if found else "no hourly file found: JAXA's HTTPS service did not answer for any of these URLs")
        if a.probe_index:
            for line in probe_index(a.http_root, relative=("", "realtime_ver/", "realtime_ver/v9/")):
                note("index: " + line)
            for start in ("realtime_ver/v8/hourly/", "realtime_ver/v9/hourly_G/", "realtime_ver/v8/hourly_G/"):
                note("walk: " + " || ".join(probe_walk(a.http_root, start)))
        return 0 if found else 1

    regions = a.assets / "regions.geojson" if a.assets else None
    if regions is not None and not regions.exists():
        warn(f"{regions} not found: only the Singapore box gets a time series")
    site_places = areas.load_places(GRID, regions)
    joined, missing = areas.combined_places(site_places)
    if missing and a.publish_dir:
        die(f"cannot publish the data branch files: areas {', '.join(missing)} are missing (use --assets "
                 f"<model_forecast checkout> for regions.geojson)")
    places = site_places + joined           # the cache and summary.json carry the combined areas, the site does not
    today_entry = None

    if a.demo:
        shown = demo_days(days + extra, places)
        if extra:
            today_entry = demo_partial(shown.pop(), 7)
        result = shown
    else:
        make_client, how, tried_all = None, "", []
        if a.source in ("auto", "https"):
            for prod in products:
                layout, tried = find_http_layout(a.http_root, http_dirs(prod), prod, today - dt.timedelta(days=1),
                                                 hours=(12,) if len(products) > 1 else (12, 3), names=names)
                tried_all += tried
                if layout:
                    folder, name = layout
                    product = prod
                    make_client, how = (lambda: Http(a.http_root, folder, name)), f"HTTPS {a.http_root}/{folder}"
                    if prod != products[0]:
                        warn(f"{PRODUCT_NAME[products[0]]} is not on the HTTPS service; using {PRODUCT_NAME[prod]} "
                             f"(gauge-adjusted), named as such on the page and in summary.json")
                    if (today - days[0]).days > 7:
                        warn("the HTTPS service keeps about a week: days older than that can only come from the cache")
                    break
            if make_client is None:
                why = "; ".join(f"{u} -> {c or 'no connection'}" for u, c in tried_all[:8])
                if a.source == "https":
                    die(f"no hourly file found over HTTPS. Tried: {why}. Check the layout with: python gsmap.py --probe "
                        f"--probe-index (--http-root, --remote-dir, --http-name and --product change where it looks)")
                warn(f"the HTTPS service did not answer ({why})" + ("; trying FTP" if user and pw else ""))
        if make_client is None:
            if not (user and pw):
                die("no data source: the HTTPS service did not answer, and there is no FTP account (GSMAP_USER and "
                    "GSMAP_PASSWORD, free registration at https://sharaku.eorc.jaxa.jp/GSMaP/registration.html). "
                    "Check the HTTPS layout with: python gsmap.py --probe --probe-index")
            product = products[0]
            make_client, how = (lambda: Ftp(a.host, user, pw, ftp_dirs(product))), f"FTP {a.host}"
        note(f"source: {how} | product: {PRODUCT_NAME[product]}")
        workers = a.workers or (2 if how.startswith("HTTPS") else 3)

        def one(day):
            c = make_client()
            try:
                return fetch_day(c, day, a.cache_dir, places, live=day >= today, product=product)
            finally:
                c.close()

        try:
            with ThreadPoolExecutor(max(1, workers)) as pool:
                fetched = list(pool.map(one, days))
        except ftplib.error_perm as e:
            if str(e).startswith("530"):
                die(f"JAXA rejected the login ({e}). Check GSMAP_USER / GSMAP_PASSWORD: use exactly the user name and "
                         f"password from JAXA's registration email, with no quotes or spaces. "
                         f"Test: curl -u 'USER:PASSWORD' ftp://{a.host}/")
            raise
        result = []
        for day, (s, c, hours, tsm, tsx) in zip(days, fetched):
            n = int(hours.sum())
            if n < a.min_hours:
                warn(f"{day}: only {n} hourly files (need {a.min_hours}); the day is left out")
                continue
            result.append({"date": day, "mm": daily_mm(s, c, a.min_hours), "hours": n, "have": hours, "partial": n < 24,
                           "tsm": tsm, "tsx": tsx})
        for day in extra:                   # the day in progress is an extra for summary.json: if it cannot be read, skip it
            try:
                s, c, hours, tsm, tsx = one(day)
            except (ftplib.Error, OSError, EOFError) as e:
                warn(f"{day}: the day in progress could not be read ({e}); summary.json is built without it")
                continue
            # no minimum of hours: the cells need one valid hour, the day is flagged partial
            today_entry = {"date": day, "mm": daily_mm(s, c, 1), "hours": int(hours.sum()), "have": hours, "partial": True,
                           "in_progress": True, "tsm": tsm, "tsx": tsx}
        note(f"fetched {STATS['files']} hourly files with {STATS['requests']} HTTPS requests; "
             f"{STATS['cached_days']} of {len(days) + len(extra)} days came complete from the cache")
        keep = {day_cache(a.cache_dir, d).name for d in days + extra}
        for old in Path(a.cache_dir).glob("day_*.npz"):          # the cache only ever holds the current window
            if old.name not in keep:
                old.unlink()
        if not result:
            die(f"no usable days from {how}. Check the layout (python gsmap.py --probe, or --list / for FTP; tried "
                     f"{', '.join(http_dirs(product) if how.startswith('HTTPS') else ftp_dirs(product))})")
    write_site(a.out, result, site_places, product, a.demo, a.assets, columns=places)
    if a.publish_dir:
        summary = build_summary(result + ([today_entry] if today_entry else []), places, product, a.demo)
        write_publish(a.publish_dir, a.out, summary, today_entry)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:                  # an unexpected error is an annotation too, not only a traceback in the log
        if os.environ.get("GITHUB_ACTIONS"):
            _annotation("error", f"{type(e).__name__}: {e}")
        raise
