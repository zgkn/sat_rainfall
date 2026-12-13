# sat_rainfall

Weekly satellite rainfall for **southeast Asia and Japan** (84-156E, 12S-50N, the same domain and basemap as
[model_forecast](https://github.com/zgkn/model_forecast)). A GitHub Actions workflow downloads the last 7 days of
**JAXA GSMaP** hourly rain, averages it per UTC day, and publishes an interactive map on GitHub Pages.

```
pip install -r requirements.txt
python gsmap.py --assets ../model_forecast        # -> site/   (--assets: coastlines and the areas of the time series)
python -m http.server -d site                      # open http://localhost:8000
python gsmap.py --demo                             # synthetic data: checks the layout only
python gsmap.py --probe                            # which JAXA HTTPS URLs answer (no download)
python gsmap.py --source ftp                       # the registered FTP service instead (GSMAP_USER, GSMAP_PASSWORD)
python gsmap.py --include-today --publish-dir publish --assets ../model_forecast   # + the files of the `data` branch
```

## The site

* Map of the **daily rain in mm/day** (mean hourly rate x 24, one colour hue, light to dark; under 1 mm/day is left clear).
* The bars show the **area-mean** of the whole map for each day; click a bar (or use the arrow keys, or play) to switch
  day. **7-day mean** averages the daily maps. A table with the hourly-file counts sits under the chart.
* Hover for the value under the cursor. Light and dark mode follow the system, like model_forecast.
* **Time series for areas**: click an outlined area (or pick it in the menu) to open a window with the **hourly rain
  rate (mm/h)** and the **daily rain (mm/day)** of the week. **Mean** is the area mean, **Max** the largest cell
  (of the cells at least half inside the area). Hover a chart for the value; click a day to show it on the map. The
  areas are the ones of model_forecast (`regions.geojson` there): Singapore, six Indonesian provinces, five mainland
  countries, two Johor districts and Kyushu. Each cell counts by the fraction of it inside the outline (`places.py`).
* A day is a **UTC** day (07:00-07:00 local in western Indonesia). The window is the 7 complete days ending yesterday.

## The workflow (`.github/workflows/gsmap.yml`)

| Trigger | What runs |
|---|---|
| **Run workflow** (Actions tab) | tests, download, build. Inputs: number of days, `product` (`auto`, `nrt`, `gauge`), `source` (`auto`, `https`, `ftp`), `demo` |
| Daily at 05:17 UTC | the same, so the page always shows the last full week |
| Every 3 hours (minute 47) | the same, so the `data` branch follows the day in progress |
| Push to any branch | tests only |

The default branch also **deploys GitHub Pages** and **updates the `data` branch** (see below); other branches (and `demo`
runs) only attach the built `site` as a run artifact. The cropped daily sums are kept in the Actions cache, so a run only
downloads the hours that are new. Scheduled and manual runs share one concurrency group and queue behind each other,
because they all write the `data` branch. Because of the 3-hourly schedule the page is also redeployed every 3 hours
(same content, new build time).

### One-time setup

1. **Nothing to register** while JAXA's HTTPS service is used (see *Data*). The FTP service needs a free JAXA account
   (<https://sharaku.eorc.jaxa.jp/GSMaP/registration.html>, user name and password for `hokusai.eorc.jaxa.jp`): add them as
   the repository secrets `GSMAP_USER` and `GSMAP_PASSWORD` (**Settings -> Secrets and variables -> Actions**) to keep
   the FTP fallback working. Follow JAXA's data policy and keep the credit on the page.
2. **Settings -> Pages -> Source: GitHub Actions**.
3. Actions tab -> *Weekly GSMaP rainfall* -> **Run workflow**.

## The `data` branch: results as files

After every build on the default branch the workflow force-pushes the branch **`data`** as a single commit, so other
tools can read the latest rainfall without parsing the page. Read it raw, for example
`https://raw.githubusercontent.com/zgkn/sat_rainfall/data/summary.json`.

| File | What it is |
|---|---|
| `summary.json` | per area (the 15 areas of the page plus `sumatra`, `kalimantan`, `mainland_north`): daily mean and max in mm/day for each UTC day, and hourly mean and max in mm/h with a UTC time stamp per hour |
| `manifest.json`, `rain.bin.gz` | copies of the page's `data/` files: the daily maps of the complete days (layout in the README of the branch) |
| `README.md` | the layout of the files (`data_branch_README.md` in this repository) |

* `summary.json` also has **today** (UTC), flagged `partial: true`, from the hourly files that exist so far (its `hours`
  says how many). `--include-today` (on in the workflow) adds it; it needs no minimum of hours, its daily values are the
  mean rain *rate* of those hours times 24, and it never reaches the page or the complete-days rules.
* The combined areas add the cell weights of their members (Jambi + South Sumatra; West + Central + South Kalimantan;
  Cambodia, Lao PDR, Myanmar, Thailand, Vietnam). **Max** is always the largest cell among those at least half inside,
  so in small areas it can sit slightly below the mean (the mean also counts the edge cells that are less than half inside).
* Only the default branch writes it, never a `demo` run, and nothing is written when a build did not finish. The step
  runs with the repository token only; the JAXA credentials are used by the download step alone and appear in no file.
* The workflow needs `contents: write` (set on the build job).

## Data

### Where the files come from

JAXA suspended public access to its dissemination system after an unauthorized-access incident (the FTP server now
refuses connections) and serves GSMaP through a **temporary HTTPS copy**: `https://ghrsst.jaxa.jp/nrt/gsmap/rainmap/` (no
account, about one week kept, little capacity, "please do not put a heavy load on it"). It may be withdrawn when the old
service is restored. `--source` chooses:

* `auto` (default): HTTPS when it answers, otherwise FTP when `GSMAP_USER` and `GSMAP_PASSWORD` are set.
* `https`, `ftp`: only that one. The workflow has the same choice as an input.

**Which product.** The index pages of the HTTPS service list `realtime_ver/v8/hourly/` (plain GSMaP_NRT) and `hourly_G/`
(gauge-adjusted GSMaP_Gauge_NRT), but on 13 Dec 2026 only `hourly_G/YYYY/MM/DD/gsmap_gauge.YYYYMMDD.HH00.dat.gz` holds
files; `hourly/` answers 404. `--product auto` (default) therefore uses NRT when it is served and the gauge-adjusted
product otherwise, and says which one it used: the page header, `manifest.json` and `product` in `summary.json` name it
(`nrt` or `gauge`). The two are never mixed in a cached day (a cache made from the other product is fetched again). The
gauge-adjusted product is not identical to NRT (it is corrected with rain-gauge analyses), so the numbers can shift a little
when the product changes.

Over HTTPS the script is deliberately gentle: it asks for a file only when the hour is missing from the cache (a run
usually fetches nothing or a few hours), at most one request every 0.3 s over 2 workers, never lists folders (the service
only answers complete URLs), and stops asking for later hours of the day in progress after two that are not there yet.
The first run, or a run after the cache was lost, fetches the whole week once (about 170 files). Because only about a week is kept, a day
older than that can only come from the cache. The folders below the top one are tried in a few places
(`HTTP_DIRS`: `realtime_ver/v8` and `v9`, file names `gsmap_<product>.<yyyymmdd>.<hh>00.dat.gz`); **`python gsmap.py --probe
--probe-index` shows which URLs answer and what the index pages list**, the small workflow *Probe JAXA HTTPS* runs that on
GitHub and shows the answers as annotations, and a failed run lists every URL it tried. `--http-root`, `--remote-dir` and `--http-name` change where it
looks (also as `GSMAP_HTTP_ROOT`, `GSMAP_REMOTE_DIRS`, `GSMAP_HTTP_NAME`).

### The files

`gsmap.py` reads the hourly binary files: 3600 x 1200 little-endian float32, 0.1 degree, 60N-60S, row 0 = north,
rain rate in mm/h, negative = missing. A file with the wrong size or implausible values is rejected rather than plotted.

* `--product nrt` is GSMaP_NRT, `--product gauge` the gauge-adjusted GSMaP_Gauge_NRT, `auto` (default) as above.
* A day needs at least `--min-hours` (18) hourly files and a cell at least that many valid hours, otherwise it is left
  out; the header of each day shows the file count. Missing hours are retried on the next run.
* Hours are labelled with the time stamp of the JAXA file (`HH00`, UTC). The cache of a day holds the sums and the hourly
  series of every area (also the combined ones), so changing the list of areas makes the next run download the week again.
* Over FTP the hourly files are found as `<dir>/YYYY/MM/DD/gsmap_*.YYYYMMDD.HH00*.dat[.gz]` in a few candidate folders
  (`REMOTE_DIRS` in `gsmap.py`); the first of them worked on JAXA's FTP server. If it moves and a run says *no usable
  days*, look at the real tree and point the script at it:

  ```
  python gsmap.py --list /                        # then --list /realtime, ...
  python gsmap.py --remote-dir /realtime/hourly   # or set the GSMAP_REMOTE_DIRS variable / edit REMOTE_DIRS
  ```

## Tests

`python -m pytest -q` covers the binary parsing and cropping (a marked cell lands where it should), the daily mean,
the cache and partial-day logic, file-name matching, the HTTPS source against a local server (layout discovery, 404 = not
published yet, no directory listing, one request at a time at a limited rate, no credentials sent, fallback to FTP; the
tests never contact JAXA), the area weights (exact fractions, holes, missing data, combined
areas), the whole build with a fake server, `summary.json` and the files of the `data` branch (values, today as a partial
day, nulls, the page left unchanged, no credentials in any file or message), and the build output. None of them needs network access; the region test reads
`$MODEL_FORECAST_DIR/regions.geojson` (default `../model_forecast`) and is skipped without it.

Data: GSMaP (c) JAXA. Basemap: Esri. Coastlines and areas: model_forecast (boundaries: Natural Earth; Johor districts (c) geoBoundaries, CC BY 4.0).
