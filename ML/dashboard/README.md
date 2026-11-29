# Dashboard (Garden Water Atlas)

Everything the local dashboard needs lives in this folder: the data builders, the server, the
inference engine behind the Controller tab, and the web app. It reuses the project packages in
`ML/src` (`connectors`, `garden`, `training`, `control`) but nothing in `ML/src` depends on it.

```
ML/dashboard/
  fetch_site_weather.py    Open-Meteo observed weather + forecasts as issued for a point (slow, cached)
  build_dashboard_data.py  writes data/dashboard/app/: forecast grid, terrain, parks, hourly series per site
  geo/                     dashboard-only sources: terrain.py (Terrarium tiles), osm.py (green spaces)
  serve.py                 static server for web/, /data/ from data/dashboard/app/, and the /api/ endpoints
  inference.py             runs the behavior tree for one bed and hour (Controller tab)
  web/                     the app: index.html, style.css, js/, vendor/ (d3, uPlot, Leaflet)
```

## Run it

From the repository root, with the project virtualenv:

```bash
.venv/bin/python ML/dashboard/fetch_site_weather.py bilbao 43.263 -2.935      # once; --refresh to redo
.venv/bin/python ML/dashboard/fetch_site_weather.py darrington 48.54 -121.45
.venv/bin/python ML/src/build_dataset.py                                     # Darrington hourly table
.venv/bin/python ML/src/build_training_set.py                                # optional: calibrated soil, q10 spread
.venv/bin/python ML/dashboard/build_dashboard_data.py                        # --grid-only, --parks
.venv/bin/python ML/dashboard/serve.py                                       # http://localhost:8765
```

The map and chart tabs need only the standard library on the server side. The Controller tab
runs Python per request, so start the server with `.venv/bin/python`; otherwise the tab
says which package is missing.

## Tabs

| Tab | Shows |
|---|---|
| Map | forecast grid over Bilbao on shaded terrain, RGB composites, isolines, wind, green spaces |
| Time series | zoom-linked hourly panels per site |
| Cross-analysis | scatter with lag, lag correlation, correlation matrix |
| Carpet | hour of day against date |
| Forecast skill | forecast as issued against observed, by lead |
| Controller | the irrigation behavior tree run for one bed and hour |

## Controller tab

Pick a site, a bed and an hour; the server builds the `Observation` the controller would have
had at that hour and runs `control.IrrigationController` on it, plus the threshold baseline for
comparison. The tab shows the decision (valve time, litres, cycle-and-soak pulses and the
≤ 15 min commands the device contract allows), the moisture chart with the forecast it acted on
and what θ actually did next, the path through the tree, and every input.

| Site | θ comes from | Bed |
|---|---|---|
| Darrington | USCRN probes after the training QC; soil limits calibrated from the record | the grassland itself, with a **hypothetical** 8 L/h drip valve (the station is unirrigated, so its summer θ often triggers the emergency rule) |
| Bilbao | ERA5-Land model soil moisture as three pseudo-probes (no probes installed yet) | the deployment beds in `ML/config/garden.toml` |

What-ifs: override θ, say when the valve last opened, or take the probes down for N hours
(exercises the failsafe and the blind dose). Every controller setting has a slider.

Predictions come from `control.BucketForecaster`, the same stand-in for the quantile forest the
season replay uses; its 10th-percentile spread is measured on the Darrington training set when
`data/training/darrington` exists. Hours near the end of the record lack 48 h of forecasts, so
"latest" is the last hour with complete forecasts.

API (JSON, used by the tab):

```
GET /api/options
GET /api/infer?site=darrington&bed=darrington&time=2025-07-20T12:00&theta=0.2&fault=1&outage_hours=72
               &hours_since_irrigation=2&refill_fraction=0.8&lookahead_h=24&...
```

Errors come back as `{"error": "..."}` with status 400 (bad request), 503 (server started without
the virtualenv) or 500.
