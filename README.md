# fyr-forecast

Builds the weather forecast for the [Fyr](https://seaqio.com/fyr/) boating app twice a day from Open-Meteo's open
data, and uploads it for the app.

- `om_forecast.py` reads the newest complete ECMWF IFS / WAM and MET Nordic runs from `s3://openmeteo`
  (range reads, only the variables used) and writes one FYRF v2 file per unit: the chart's coastal 1° cells
  (`cells.txt`) and 5° ocean tiles, then `index.json`. The format is described at the top of the script.
- `.github/workflows/forecast.yml` runs every three hours, builds only when a newer IFS run exists than the one
  published, checks random values against the source (`check`), uploads the run folder, then `index.json`, then
  deletes every older run (only the newest forecast is hosted).
- `upload.sh` talks to the storage over the S3 API. Credentials live in repository secrets, never in the code.

Code: GPL-2.0 (see `LICENSE`; `omfiles` is GPL-2.0). Data: see `NOTICE-DATA.md`.

## Triggers

GitHub starts only a few of a schedule's firings (10 December 2026: two of eight a day, and the 12 UTC run was
never built; a sailor told us the forecast was old). So:

- `forecast.yml` is scheduled twice an hour and builds only when a newer run is complete, so an idle firing costs a minute.
- A hand start (`gh workflow run forecast.yml`) builds only when there is a newer run, so a second trigger outside
  GitHub's scheduler can start it every hour; `-f force=true` builds again regardless.
- `watch.yml` runs twice an hour and fails when the published run is 24 h old (a 00/12 UTC run is replaced some
  20 h after its own time at the latest) or its file is 30 h old.
