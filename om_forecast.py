"""Forecast cells (FYRF) from Open-Meteo's open data on AWS (s3://openmeteo, CC BY 4.0).

Reads the latest completed run of each model straight from the bucket's data_spatial layout with
range requests (only the variables we use) and writes one deflated FYRF file per unit (ADR-098):
coastal 1-degree cells (the chart's coast cells) and 5-degree ocean tiles for passages:

  metno_nordic_pp  MET Nordic, 1 km, hourly, ~58 h      -> section 1, cells only, 0.01 x 0.02 degree grid
  ecmwf_ifs        ECMWF IFS HRES, O1280 (~9 km), 10 d  -> section 2, 0.1 degree (cells) / 0.25 (tiles)
  ecmwf_wam        ECMWF WAM waves, O1280, 10 d         -> section 3, as IFS
  ncep_gfs013      NOAA GFS, 0.117 degree, 15 d (3-hourly) -> section 4, wind only at 0.25 degree: a second
                   opinion beside ECMWF (where the two agree the forecast is firmer; ADR-114)
  ncep_hgefs025_ensemble_mean  NOAA HGEFS, 0.25 degree, 10 d (6-hourly) -> section 5, the wind's spread (optional)
  ecmwf_aifs025_single         ECMWF AIFS, 0.25 degree, 15 d (6-hourly) -> section 6, wind only (optional)

Output: OUTDIR/<run id>/c_<lat>_<lon>.fyrf.z (cells), OUTDIR/<run id>/o_<lat>_<lon>.fyrf.z (tiles, named by
their south-west corner, multiples of 5), OUTDIR/<run id>/r_<lat>_<lon>.fyrf.z (routing tiles, see below) and
OUTDIR/index.json (written last: run id, model runs, units).

Routing tiles (ADR-116): 20 degrees at 1 degree, every third hour: wind, current, rain and CAPE (IFS), the sea (WAM)
and the second model's wind (GFS). Rain is a total, so a kept step holds what fell since the kept step before (the
hourly steps between are summed). The index's "routingFields" names the fields the routing tiles carry. What a search for a way across an ocean reads: a crossing is a handful of files of about 100 kB instead of a
hundred ocean tiles.

FYRF v2 (little-endian; the whole file is raw DEFLATE, like the other .z kinds):
  "FYRF" | u8 version=2 | i16 lat | i16 lon | u8 size (degrees: 1 cell, 5 tile) | u8 nSections
  per section: u8 model | u32 reference time (unix s) | u16 nSteps | u16 rows | u16 cols
               | f64 lat0, lon0, dlat, dlon | u8 nFields | u8 field[nFields] | u16 hour[nSteps]
  then per section, per field: rows x cols x nSteps bytes, row 0 = south, point-major, each point's
  steps stored as differences from the step before (mod 256; the first from 0).
Grids include both cell edges (rows = 1/dlat + 1), so a point inside the cell interpolates from one file.
Bytes (255 = no value, e.g. waves on land or outside a regional model):
  1 wind speed 0.5 m/s   2 wind direction (from) 360/255 deg   3 gust 0.5 m/s   4 msl hPa - 900
  5 precipitation since the step before (a 3- or 6-hourly step holds the 3 or 6 h total): 0.1 mm to 10 mm,
    then 100 + 15 * sqrt(mm - 10)
  6 CAPE 20 J/kg   7 wave height 0.1 m   8 wave direction (from) 360/255 deg   9 wave period 0.1 s
  10 temperature 2 m 0.5 C from -40 C   11 current speed 0.02 m/s   12 current direction (towards) 360/255 deg
  13 visibility: 100 m to 10 km, then 100 + km - 10 (to 164 km)
  14 wind spread 0.25 m/s: how far NOAA's ensemble members differ on the wind (the forecast's own uncertainty)

Usage:
  om_forecast.py build OUTDIR [--cells FILE | --box LAT0 LAT1 LON0 LON1] [--tiles all | --tiles-box LAT0 LAT1 LON0 LON1]
  om_forecast.py check OUTDIR [N]      # re-reads N random values per section from the bucket
  om_forecast.py latest                # the run id a build would make now (newest complete IFS run)
  om_forecast.py dump FILE             # header and the first point's series
"""
import argparse, asyncio, json, math, os, random, struct, sys, time, urllib.request, zlib
from datetime import datetime, timedelta, timezone
import numpy as np, fsspec, omfiles
import s3fs

HTTP = 'https://openmeteo.s3.amazonaws.com'
FS = fsspec.filesystem('s3', anon=True)          # listings; data reads use an async client per step
MAGIC, VERSION = b'FYRF', 2
TILE, TILE_D = 5, 0.25                          # ocean tiles: 5 degrees at 0.25 degree
ROUTE, ROUTE_D, ROUTE_EVERY = 20, 1.0, 3        # routing tiles: 20 degrees at 1 degree, every third hour
# By model id: IFS wind, pressure, rain, CAPE and current; WAM; GFS wind. Rain and CAPE since 2026-11-29 (Fyr
# ADR-125: the Weather layer zoomed out over an ocean reads these tiles, and had no rain or thunder to show); pressure
# since 2026-12-17 (Fyr ADR-143: the isobars over the wind, which matter most zoomed out over an ocean); gusts the
# same evening (Fyr ADR-144: the gusts as a colour under the wind, zoomed out too).
# GEM (7) and ARPEGE (8) since 2026-12-28: a chart zoomed out reads these tiles, and their wind was missing there.
# GFS, GEM and ARPEGE with their own gusts (3): a passage planned on one is sailed on its own gusts (Henrik 2026-12-29); and each model's own pressure (4), so the isobars zoomed out are the same model's as zoomed in.
ROUTE_FIELDS = {2: [1, 2, 3, 4, 5, 6, 11, 12], 3: [7, 8, 9], 4: [1, 2, 3, 4, 7, 8, 9], 5: [14], 6: [1, 2, 4], 7: [1, 2, 3, 4], 8: [1, 2, 3, 4]}
NONE = 255
KN = 1.943844

# MARK: models

class Nordic:
    id, name, dlat, dlon, horizon, reach = 1, 'metno_nordic_pp', 0.01, 0.02, 72, 48
    fields = [1, 2, 3, 4, 5, 10]
    nx, ny, R = 1796, 2321, 6371229.0
    _p1, _l0 = math.radians(63.0), math.radians(15.0)
    _n = math.sin(_p1)
    _F = math.cos(_p1) * math.tan(math.pi / 4 + _p1 / 2) ** _n / _n
    _rho0 = R * _F / math.tan(math.pi / 4 + _p1 / 2) ** _n

    @classmethod
    def _xy(cls, lat, lon):
        rho = cls.R * cls._F / np.tan(np.pi / 4 + np.radians(lat) / 2) ** cls._n
        t = cls._n * (np.radians(lon) - cls._l0)
        return rho * np.sin(t), cls._rho0 - rho * np.cos(t)

    @classmethod
    def index(cls, lat, lon):
        """(row, col) into the (ny, nx) arrays, row 0 = south; -1 outside the grid."""
        x0, y0 = cls._xy(52.302723, 1.918457)        # first grid point (south-west corner)
        x, y = cls._xy(lat, lon)
        j, i = np.round((y - y0) / 1000).astype(int), np.round((x - x0) / 1000).astype(int)
        out = (j < 0) | (j >= cls.ny) | (i < 0) | (i >= cls.nx)
        return np.where(out, -1, j), np.where(out, -1, i)

    variables = ['wind_speed_10m', 'wind_direction_10m', 'wind_gusts_10m', 'pressure_msl', 'precipitation',
                 'temperature_2m']

    @staticmethod
    def values(v):
        return {1: v['wind_speed_10m'], 2: v['wind_direction_10m'], 3: v['wind_gusts_10m'],
                4: v['pressure_msl'], 5: v['precipitation'], 10: v['temperature_2m']}

class O1280:
    """ECMWF's octahedral reduced Gaussian grid: 2560 rows, 4i + 16 points on row i from each pole."""
    _nl = np.array([4 * (k + 1) + 16 if k < 1280 else 4 * (2560 - k) + 16 for k in range(2560)])
    _off = np.concatenate([[0], np.cumsum(_nl)[:-1]])
    _lat = np.degrees(np.arcsin(np.sort(np.polynomial.legendre.leggauss(2560)[0])[::-1]))  # north first

    @classmethod
    def index(cls, lat, lon):
        k = np.abs(cls._lat[None, :] - np.asarray(lat).reshape(-1, 1)).argmin(axis=1).reshape(np.shape(lat))
        nl = cls._nl[k]
        c = np.round((np.asarray(lon) % 360) / (360 / nl)).astype(int) % nl
        return cls._off[k] + c

class IFS(O1280):
    id, name, dlat, dlon, horizon, reach = 2, 'ecmwf_ifs', 0.1, 0.1, 360, 360
    fields = [1, 2, 3, 4, 5, 6, 10, 11, 12, 13]

    variables = ['wind_u_component_10m', 'wind_v_component_10m', 'wind_gusts_10m', 'pressure_msl',
                 'precipitation', 'cape', 'temperature_2m', 'ocean_u_current', 'ocean_v_current', 'visibility']

    @staticmethod
    def values(v):
        u, w = v['wind_u_component_10m'], v['wind_v_component_10m']
        cu, cv = v['ocean_u_current'], v['ocean_v_current']
        return {1: np.hypot(u, w), 2: (np.degrees(np.arctan2(-u, -w)) + 360) % 360, 3: v['wind_gusts_10m'],
                4: v['pressure_msl'] / 100, 5: v['precipitation'], 6: v['cape'], 10: v['temperature_2m'],   # Pa -> hPa
                11: np.hypot(cu, cv), 12: (np.degrees(np.arctan2(cu, cv)) + 360) % 360, 13: v['visibility']}

class WAM(O1280):
    id, name, dlat, dlon, horizon, reach = 3, 'ecmwf_wam', 0.1, 0.1, 360, 360
    fields = [7, 8, 9]

    variables = ['wave_height', 'wave_direction', 'wave_period']

    @staticmethod
    def values(v):
        # Under sea ice WAM gives waves of 0-0.16 m with a period of 25-40 s, onto or past the top byte (25.4 s): a ghost of
        # swell, not weather. The period is "no value" wherever the height rounds to 0 m, and wherever it runs off the
        # scale under waves lower than 0.5 m (better no data than wrong data; 2026111900 had 100 % of some Ross Sea
        # tiles pinned at heights up to 0.16 m). Off the scale under real waves it still clips and trips the gate: that
        # is a unit error. The direction stays: the app draws a height with its direction, and 0 m in a calm fjord
        # must still read as 0 m, not as a hole.
        h = np.asarray(v['wave_height'], np.float64)
        t = np.asarray(v['wave_period'], np.float64)
        ghost = np.isfinite(h) & ((h < 0.05) | ((h < 0.5) & (t >= 25.35)))
        return {7: v['wave_height'], 8: v['wave_direction'], 9: np.where(ghost, np.nan, v['wave_period'])}

class GFS:
    """NOAA GFS on its 3072 x 1536 grid (row 0 = south, column 0 = 180 W), wind only, every third hour: the
    second model beside ECMWF. Public domain (U.S. Government work), read from Open-Meteo's bucket."""
    id, name, dlat, dlon, horizon, reach, every = 4, 'ncep_gfs013', 0.25, 0.25, 360, 360, 3
    fields = [1, 2, 3, 4, 6, 7, 8, 9]            # 3, 4, 6 and the sea (7-9) from the same run's other files (GFS.more)
    nx, ny = 3072, 1536
    lat0, lat1 = -89.912125, 89.912125

    @classmethod
    def index(cls, lat, lon):
        j = np.round((np.asarray(lat) - cls.lat0) / (cls.lat1 - cls.lat0) * (cls.ny - 1)).astype(int)
        i = np.round(((np.asarray(lon) + 180) % 360) / (360 / cls.nx)).astype(int) % cls.nx
        return np.clip(j, 0, cls.ny - 1), i

    variables = ['wind_u_component_10m', 'wind_v_component_10m']

    @staticmethod
    def values(v):
        u, w = v['wind_u_component_10m'], v['wind_v_component_10m']
        return {1: np.hypot(u, w), 2: (np.degrees(np.arctan2(-u, -w)) + 360) % 360}

class Spread:
    """NOAA's hybrid ensemble (HGEFS: 31 GEFS members and 31 from its AI twin), mean and spread on a quarter-degree
    grid (row 0 = 90 S, column 0 = 180 W), every sixth hour to 10 days, four runs a day. Only the wind's spread is
    kept: the standard deviation of the members' east and north wind, as one length. It says how sure the forecast
    is, hour by hour and place by place (Fyr ADR-168: measured over three start days in December 2026, the wind
    ECMWF gave was within one spread of what came 80-82 % of the time at every lead from 1 to 7 days, and it tells
    where ECMWF goes wrong better than the gap to GFS does). Public domain (U.S. Government work), read from
    Open-Meteo's bucket.

    Optional: a run that is missing or unreadable leaves the forecast without the spread, never without the forecast
    (Henrik 2026-12-22: the forecast must be stable). Its runs finish about nine and a half hours after their time, so
    a build reads the run six hours older than ECMWF's."""
    id, name, dlat, dlon, horizon, reach = 5, 'ncep_hgefs025_ensemble_mean', 0.25, 0.25, 240, 240
    fields = [14]
    nx, ny = 1440, 721
    optional, max_age = True, 36                 # hours: normally 13 at the morning build, 19 at a late rebuild

    @classmethod
    def index(cls, lat, lon):
        j = np.round((np.asarray(lat) + 90) * 4).astype(int)
        i = np.round((np.asarray(lon) + 180) * 4).astype(int) % cls.nx
        return np.clip(j, 0, cls.ny - 1), i

    variables = ['wind_u_component_10m_spread', 'wind_v_component_10m_spread']

    @staticmethod
    def values(v):
        return {14: np.hypot(v['wind_u_component_10m_spread'], v['wind_v_component_10m_spread'])}

class GFSQuarter:
    """The same GFS run's quarter-degree file (row 0 = 90 S, column 0 = 180 W): its gusts, pressure and CAPE, which
    the 13 km file does not carry (Henrik 2026-12-29). Read into GFS's own section as `GFS.more`: a step or a whole
    run that cannot be read leaves those fields without a value, never the section without its wind."""
    name, nx, ny = 'ncep_gfs025', 1440, 721
    fields = [3, 4, 6]
    variables = ['wind_gusts_10m', 'pressure_msl', 'cape']

    @classmethod
    def index(cls, lat, lon):
        j = np.round((np.asarray(lat) + 90) * 4).astype(int)
        i = np.round((np.asarray(lon) + 180) * 4).astype(int) % cls.nx
        return np.clip(j, 0, cls.ny - 1), i

    @staticmethod
    def values(v):
        return {3: v['wind_gusts_10m'], 4: v['pressure_msl'], 6: v['cape']}     # hPa in the file (read 2026-12-29)

class GFSWave:
    """NOAA's wave model of the same GFS run (GFS-Wave, a quarter degree; row 0 = 90 S, column 0 = 180 W): the sea
    that GFS's own wind raises, so a passage planned on GFS meets GFS's sea (Henrik 2026-12-29: wind, gusts and sea
    from the same model). Public domain (U.S. Government work), read from Open-Meteo's bucket. Read into GFS's own
    section; land and ice are no value, and a period under waves too low to have one is none, as for WAM."""
    name, nx, ny = 'ncep_gfswave025', 1440, 721
    fields = [7, 8, 9]
    variables = ['wave_height', 'wave_direction', 'wave_period']
    index = GFSQuarter.index
    values = staticmethod(lambda v: WAM.values(v))

GFS.more = [GFSQuarter, GFSWave]

class AIFS:
    """ECMWF's AIFS (its machine-learned model, the single run) on a quarter-degree grid (row 0 = 90 S, column 0 =
    180 W), wind only, every sixth hour to 15 days, four runs a day: one more opinion beside IFS and GFS, for the
    comparison of models at a place (Fyr ADR-168; it is shown as one model among the others, never as the answer).
    ECMWF open data (CC BY 4.0), read from Open-Meteo's bucket.

    Optional, as the spread is: a run that is missing, unreadable or too old leaves the forecast without this
    section, never without the forecast."""
    id, name, dlat, dlon, horizon, reach = 6, 'ecmwf_aifs025_single', 0.25, 0.25, 360, 240
    fields = [1, 2, 4]                           # its own pressure for the isobars (Henrik 2026-12-29); it has no gusts
    nx, ny = 1440, 721
    optional, max_age = True, 30                 # hours

    @classmethod
    def index(cls, lat, lon):
        j = np.round((np.asarray(lat) + 90) * 4).astype(int)
        i = np.round((np.asarray(lon) + 180) * 4).astype(int) % cls.nx
        return np.clip(j, 0, cls.ny - 1), i

    variables = ['wind_u_component_10m', 'wind_v_component_10m', 'pressure_msl']

    @staticmethod
    def values(v):
        return {**GFS.values(v), 4: v['pressure_msl']}                       # hPa in the file (read 2026-12-29)

class GEM:
    """Canada's global model (CMC GEM, the GDPS) on its 2400 x 1201 grid of 0.15 degree (row 0 = 90 S, column 0 =
    180 W), wind only, every third hour to 10 days, two runs a day: one more opinion for the comparison of models
    at a place (Fyr ADR-168). Environment and Climate Change Canada's open data (its Data Servers End-use Licence:
    the source is named), read from Open-Meteo's bucket. The file gives speed and direction, not east and north.

    Optional, as the spread is. NOT PUBLISHED: a local trial until the licence text is read at its source."""
    id, name, dlat, dlon, horizon, reach, every = 7, 'cmc_gem_gdps_15km', 0.25, 0.25, 240, 200, 3
    fields = [1, 2, 3, 4]                        # gusts and pressure of its own (Henrik 2026-12-29)
    nx, ny = 2400, 1201
    optional, max_age = True, 30                 # hours

    @classmethod
    def index(cls, lat, lon):
        j = np.round((np.asarray(lat) + 90) / 0.15).astype(int)
        i = np.round((np.asarray(lon) + 180) / 0.15).astype(int) % cls.nx
        return np.clip(j, 0, cls.ny - 1), i

    variables = ['wind_speed_10m', 'wind_direction_10m', 'wind_gusts_10m', 'pressure_msl']

    @staticmethod
    def values(v):
        return {1: v['wind_speed_10m'], 2: np.asarray(v['wind_direction_10m']) % 360, 3: v['wind_gusts_10m'],
                4: v['pressure_msl']}                                        # hPa in the file (read 2026-12-29)

class ARPEGE:
    """Meteo-France's global model (ARPEGE, the world product at a quarter degree; row 0 = 90 S, column 0 = 180 W),
    wind only, every third hour to 4 days: one more opinion for the comparison of models at a place (Fyr ADR-168).
    Meteo-France's open data (Etalab Open Licence 2.0: the source is named), read from Open-Meteo's bucket.

    Optional, as the spread is. NOT PUBLISHED: a local trial until the licence text is read at its source."""
    id, name, dlat, dlon, horizon, reach, every = 8, 'meteofrance_arpege_world025', 0.25, 0.25, 102, 90, 3
    fields = [1, 2, 3, 4, 6]                     # gusts, pressure and CAPE of its own (Henrik 2026-12-29)
    nx, ny = 1440, 721
    optional, max_age = True, 30                 # hours
    variables = ['wind_u_component_10m', 'wind_v_component_10m', 'wind_gusts_10m', 'pressure_msl', 'cape']

    @staticmethod
    def values(v):
        return {**GFS.values(v), 3: v['wind_gusts_10m'], 4: v['pressure_msl'], 6: v['cape']}   # hPa in the file

    @classmethod
    def index(cls, lat, lon):
        j = np.round((np.asarray(lat) + 90) * 4).astype(int)
        i = np.round((np.asarray(lon) + 180) * 4).astype(int) % cls.nx
        return np.clip(j, 0, cls.ny - 1), i

# GEM and ARPEGE only with FYR_TRIAL_MODELS=1: a local trial, never in a published build until their licences are read.
# The catalogue the index carries (Fyr ADR-176): what the app needs to show a model it was not built knowing: a name,
# who runs it, its kind, grid, step and the credit its licence asks for. kind: 'global', 'regional', 'ai' (a
# machine-learned model), 'range' (an ensemble's spread, never a line of its own) or 'sea' (waves, no wind).
# The area is measured in the build: the box of the units that carry the model. A model is listed only when this
# run carries it.
CATALOG = {
    'metno_nordic_pp': dict(title='MET Nordic', by='MET Norway', kind='regional', gridKm=1, stepHours=1, credit='MET Norway'),
    'ecmwf_ifs': dict(title='ECMWF IFS', by='ECMWF', kind='global', gridKm=9, stepHours=6, credit='ECMWF'),
    'ecmwf_wam': dict(title='ECMWF WAM', by='ECMWF', kind='sea', gridKm=9, stepHours=6, credit='ECMWF'),
    'ncep_gfs013': dict(title='GFS', by='NOAA', kind='global', gridKm=13, stepHours=3, credit=None),
    'ncep_hgefs025_ensemble_mean': dict(title='HGEFS', by='NOAA', kind='range', gridKm=28, stepHours=6, credit=None),
    'ecmwf_aifs025_single': dict(title='ECMWF AIFS', by='ECMWF', kind='ai', gridKm=28, stepHours=6, credit='ECMWF'),
    'cmc_gem_gdps_15km': dict(title='GEM', by='ECCC', kind='global', gridKm=15, stepHours=3,
                              credit='Data Source: Environment and Climate Change Canada'),
    'meteofrance_arpege_world025': dict(title='ARPEGE', by='M\u00e9t\u00e9o-France', kind='global', gridKm=25, stepHours=3,
                                        credit='M\u00e9t\u00e9o-France', creditWithRun=True),
}

# Fields a model's section carries without a single value in this run (a second file that could not be read): the
# section keeps its layout, the catalogue does not say the field is there (Codex D14: the app showed a gust scale
# for gusts that were all empty).
EMPTY = {}

def catalog(runs, sections):
    """The models this run carries, in the order of their ids, each with the box of its units and its reach."""
    box = {}
    for (lat, lon, size), secs in sections.items():
        for model, _ref, steps, *_ in secs:
            s, w, n, e, last = box.get(model.name, (90, 180, -90, -180, 0))
            box[model.name] = (min(s, lat), min(w, lon), max(n, lat + size), max(e, lon + size), max(last, steps[-1][0]))
    out = []
    for model in sorted(MODELS, key=lambda m: m.id):
        if model.name not in runs or model.name not in box:
            continue
        s, w, n, e, last = box[model.name]
        whole = (e - w) >= 355
        fields = [f for f in model.fields if f not in EMPTY.get(model.name, ())]
        out.append({'id': model.id, 'key': model.name, **CATALOG[model.name], 'fields': fields, 'hours': int(last),
                    'area': None if whole else [int(s), int(w), int(n), int(e)]})
    return out

MODELS = [Nordic, IFS, WAM, GFS, Spread, AIFS] + ([GEM, ARPEGE] if os.environ.get('FYR_TRIAL_MODELS') == '1' else [])

# MARK: quantisation

def quantise(field, a):
    a = np.asarray(a, np.float64)
    bad = ~np.isfinite(a)
    a = np.nan_to_num(a)
    if field in (1, 3):
        q = np.clip(np.round(a / 0.5), 0, 254)
    elif field in (2, 8, 12):
        q = np.round(a * 255 / 360) % 255                 # 0..254; 255 is reserved, 360 folds onto 0
    elif field == 4:
        q = np.clip(np.round(a - 900), 0, 254)
    elif field == 5:
        mm = np.maximum(a, 0)
        q = np.where(mm <= 10, np.round(mm * 10), np.round(100 + 15 * np.sqrt(np.maximum(mm - 10, 0)))).clip(0, 254)
    elif field == 6:
        q = np.clip(np.round(a / 20), 0, 254)
    elif field in (7, 9):
        q = np.clip(np.round(a * 10), 0, 254)
    elif field == 10:
        # Below -40 C is real weather (2026120506: the Lena delta coast, c_72_119..121, a quarter of each cell, stopped
        # the build at the bottom-of-scale gate). The byte cannot hold it, and -40 would be a wrong number: no value.
        bad = bad | (a < -40.25)
        q = np.clip(np.round((a + 40) * 2), 0, 254)
    elif field == 11:
        q = np.clip(np.round(a / 0.02), 0, 254)
    elif field == 13:
        m = np.maximum(a, 0)
        q = np.where(m <= 10000, np.round(m / 100), np.round(100 + (m - 10000) / 1000)).clip(0, 254)
    elif field == 14:
        q = np.clip(np.round(a / 0.25), 0, 254)
    else:
        raise ValueError(field)
    return np.where(bad, NONE, q).astype(np.uint8)

def summed_rain(q, keep):
    """Rain bytes (points x steps, each the total since the step before) at the kept steps: each the total since the
    kept step before, from the stored bytes (so a check can make the same sum from the source). No value where any
    step of the stretch has none: the sum of the steps that are there is part of the rain, and would read as all of
    it (Codex's audit, seaqio-marketing issue 36; in the published run 2026122300 no stretch was partly missing)."""
    q = np.asarray(q)
    mm = np.where(q == NONE, np.nan, dequantise(5, q))
    out = np.empty((q.shape[0], len(keep)), np.uint8)
    first = 0
    for n, last in enumerate(keep):
        stretch = mm[:, first:last + 1]
        none = np.isnan(stretch).any(axis=1)
        out[:, n] = np.where(none, NONE, quantise(5, np.nansum(stretch, axis=1)))
        first = last + 1
    return out

def dequantise(field, q):
    q = np.asarray(q, np.float64)
    if field in (1, 3):
        v = q * 0.5
    elif field in (2, 8, 12):
        v = q * 360 / 255
    elif field == 4:
        v = q + 900
    elif field == 5:
        v = np.where(q <= 100, q / 10, 10 + ((q - 100) / 15) ** 2)
    elif field == 6:
        v = q * 20
    elif field == 10:
        v = q / 2 - 40
    elif field == 11:
        v = q * 0.02
    elif field == 13:
        v = np.where(q <= 100, q * 100, 10000 + (q - 100) * 1000)
    elif field == 14:
        v = q * 0.25
    else:
        v = q / 10
    return np.where(q == NONE, np.nan, v)

# MARK: runs

def latest_run(model):
    """The newest completed run in data_spatial that reaches model.reach hours:
    (prefix, reference datetime, [valid time strings])."""
    now = datetime.now(timezone.utc)
    for back in range(3):
        day = now - timedelta(days=back)
        prefix = f'openmeteo/data_spatial/{model.name}/{day:%Y/%m/%d}/'
        try:
            runs = sorted(p for p in FS.ls(prefix, refresh=True) if p.endswith('Z'))
        except FileNotFoundError:
            continue
        for run in reversed(runs):
            try:
                meta = json.load(urllib.request.urlopen(f'{HTTP}/{run.split("/", 1)[1]}/meta.json', timeout=30))
            except Exception:
                continue
            if meta.get('completed'):
                ref = datetime.strptime(meta['reference_time'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
                last = datetime.strptime(meta['valid_times'][-1], '%Y-%m-%dT%H:%MZ').replace(tzinfo=timezone.utc)
                if (last - ref).total_seconds() / 3600 < model.reach:
                    continue        # ECMWF's 06/18 UTC runs stop at 144 h, the 00/12 UTC runs reach 360 h (15 days, ADR-112): take the last 00/12 run
                return run, ref, meta['valid_times']
    raise SystemExit(f'{model.name}: no completed run in the last 3 days')

def run_at(model, ref_ts):
    """The run whose reference time is ref_ts (Unix seconds): (prefix, reference datetime, [valid time strings]).
    check() compares against the run a file was built from, so a newer run published meanwhile does not matter."""
    ref = datetime.fromtimestamp(ref_ts, timezone.utc)
    prefix = f'openmeteo/data_spatial/{model.name}/{ref:%Y/%m/%d}/'
    for run in sorted(p for p in FS.ls(prefix, refresh=True) if p.endswith('Z')):
        meta = json.load(urllib.request.urlopen(f'{HTTP}/{run.split("/", 1)[1]}/meta.json', timeout=30))
        if meta.get('reference_time') == f'{ref:%Y-%m-%dT%H:%M:%SZ}':
            return run, ref, meta['valid_times']
    raise SystemExit(f'{model.name}: run {ref:%Y-%m-%d %H}Z is gone from the bucket')

def pick_steps(ref, valid, horizon, every=1):
    """Every step the run has, up to the horizon: ECMWF is hourly to 90 h, 3-hourly to 144 h, then 6-hourly.
    `every`: only hours that are its multiples (GFS: every third)."""
    out = []
    for t in valid:
        h = round((datetime.strptime(t, '%Y-%m-%dT%H:%MZ').replace(tzinfo=timezone.utc) - ref).total_seconds() / 3600)
        if h > horizon:
            break
        if h % every:
            continue
        out.append((h, t.replace(':', '').replace('Z', '')))
    return out

async def _read_step(fs, path, names, sel, shape):
    r = await omfiles.OmFileReaderAsync.from_fsspec(fs, path)

    async def one(name):
        try:
            child = r.get_child_by_name(name)
            if asyncio.iscoroutine(child):
                child = await child
        except ValueError:                           # the step lacks it (gusts at +0 h): byte 255
            return name, np.full(shape, np.nan, np.float32)
        return name, np.asarray(await child.read_array(sel)).reshape(shape)
    return dict(await asyncio.gather(*(one(n) for n in names)))

async def _read_steps(run, stamps, names, sel, shape, reduce, parallel, tries):
    fs = s3fs.S3FileSystem(anon=True, asynchronous=True, skip_instance_cache=True)
    client = await fs.set_session()
    gate = asyncio.Semaphore(parallel)

    async def step(i, stamp):
        async with gate:
            for k in range(tries):
                try:
                    return reduce(await _read_step(fs, f'{run}/{stamp}.om', names, sel, shape), i)
                except (Exception, asyncio.CancelledError) as e:  # omfiles surfaces dropped requests as cancellations
                    if k == tries - 1:
                        raise RuntimeError(f'{run}/{stamp}.om: {e!r}') from e
                    await asyncio.sleep(2 ** k)
    try:
        return await asyncio.gather(*(step(i, t) for i, t in enumerate(stamps)))
    finally:
        await client.close()

def fetch_steps(run, stamps, names, sel, shape, reduce=lambda v, i: v, parallel=8, tries=5):
    """reduce(variables of a step over sel, step index) for every step, in order; read concurrently on one loop."""
    return asyncio.run(_read_steps(run, stamps, names, sel, shape, reduce, parallel, tries))

def fetch_steps_local(run, stamps, names, sel, shape, reduce, parallel=8, tries=5):
    """As fetch_steps, but each step file is downloaded whole and read from local disk (ADR-098: range reads cost
    one round trip each to us-west-2, so a run of ~125 steps x 10 variables is latency-bound; whole files are a few
    large transfers). Files are deleted as soon as they are read; at most `parallel` are on disk at once."""
    import shutil, subprocess, tempfile
    from concurrent.futures import ThreadPoolExecutor
    scratch = tempfile.mkdtemp(prefix='om-')

    def one(item):
        i, stamp = item
        path = f'{scratch}/{i}.om'
        url = f"{HTTP}/{run.split('/', 1)[1]}/{stamp}.om"
        for k in range(tries):
            try:
                subprocess.run(['curl', '-fsS', '--retry', '3', '-o', path, url], check=True, timeout=900)
                reader = omfiles.OmFileReader.from_path(path)
                values = {}
                for name in names:
                    try:
                        child = reader.get_child_by_name(name)
                    except ValueError:                   # the step lacks it (gusts at +0 h): byte 255
                        values[name] = np.full(shape, np.nan, np.float32)
                        continue
                    values[name] = np.asarray(child.read_array(sel)).reshape(shape)
                reader.close()
                return reduce(values, i)
            except Exception as e:
                if k == tries - 1:
                    raise RuntimeError(f'{url}: {e!r}') from e
                time.sleep(2 ** k)
            finally:
                if os.path.exists(path):
                    os.remove(path)
    try:
        with ThreadPoolExecutor(parallel) as pool:
            return list(pool.map(one, enumerate(stamps)))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

def fetch(run, stamp, names, sel, shape):
    return fetch_steps(run, [stamp], names, sel, shape, parallel=1)[0]

# MARK: build

def unit_name(unit):
    lat, lon, size = unit
    return f"{'c' if size == 1 else 'r' if size == ROUTE else 'o'}_{lat}_{lon}"

def unit_grid(model, unit):
    """rows, cols and the point coordinates (row 0 = south, both edges included) of a unit for a model."""
    lat, lon, size = unit
    dlat, dlon = (model.dlat, model.dlon) if size == 1 else (ROUTE_D, ROUTE_D) if size == ROUTE else (TILE_D, TILE_D)
    rows, cols = int(round(size / dlat)) + 1, int(round(size / dlon)) + 1
    la = lat + dlat * np.arange(rows)
    lo = lon + dlon * np.arange(cols)
    return rows, cols, dlat, dlon, np.repeat(la, cols), np.tile(lo, rows)

def add_model(model, units, sections):
    """One model's section for every unit that takes it, appended to sections[unit]. Returns the run's reference
    time, or None where no unit lies inside the model. Nothing is appended before every step is read, so a model
    that fails leaves the units as they were."""
    run, ref, valid = latest_run(model)
    age = (datetime.now(timezone.utc) - ref).total_seconds() / 3600
    if age > getattr(model, 'max_age', math.inf):
        raise RuntimeError(f'the newest run is {age:.0f} h old')              # an old spread reads as surer than it is
    steps = pick_steps(ref, valid, model.horizon, getattr(model, 'every', 1))
    t0 = time.time()
    used = [u for u in units if (model is not Nordic or u[2] == 1) and (u[2] != ROUTE or model.id in ROUTE_FIELDS)]
    grids = {u: unit_grid(model, u) for u in used}
    if hasattr(model, 'nx'):                                             # a 2-D grid: MET Nordic, GFS
        idx = {u: model.index(g[4], g[5]) for u, g in grids.items()}
        used = [u for u in used if (idx[u][0] >= 0).mean() >= 0.5]       # cells mostly inside the domain
        if not used:
            print(f'{model.name}: no cell inside the domain'); return None
        J = np.concatenate([idx[u][0] for u in used]); I = np.concatenate([idx[u][1] for u in used])
        inside = J >= 0
        j0, j1, i0, i1 = J[inside].min(), J[inside].max() + 1, I[inside].min(), I[inside].max() + 1
        names, sel, shape = model.variables, (slice(j0, j1), slice(i0, i1)), (j1 - j0, i1 - i0)
        jj, ii = np.maximum(J, 0) - j0, np.maximum(I, 0) - i0

        def pick(w, f):
            return np.where(inside, quantise(f, w[f][jj, ii]), NONE)
    else:
        K = np.concatenate([model.index(grids[u][4], grids[u][5]) for u in used])
        a0, a1 = int(K.min()), int(K.max()) + 1
        names, sel, shape = model.variables, (slice(0, 1), slice(a0, a1)), (a1 - a0,)
        kk = K - a0

        def pick(w, f):
            return quantise(f, w[f][kk])
    npts = sum(grids[u][0] * grids[u][1] for u in used)
    out = {f: np.empty((npts, len(steps)), np.uint8) for f in model.fields}   # all points x steps, per field

    done = [0]

    more = getattr(model, 'more', [])
    own = [f for f in model.fields if not any(f in m.fields for m in more)]

    def reduce(v, i):
        w = model.values(v)
        for f in own:
            out[f][:, i] = pick(w, f)
        done[0] += 1
        if done[0] % 12 == 0 or done[0] == len(steps):
            print(f'  {model.name}: {done[0]}/{len(steps)} steps, {time.time() - t0:.0f} s', flush=True)

    fetch_steps_local(run, [t for _, t in steps], names, sel, shape, reduce)
    for second in more:
        add_more(model, second, ref, steps, [grids[u] for u in used], out)
    at = 0
    for u in used:
        rows, cols, dlat, dlon = grids[u][:4]
        n = rows * cols
        fields = [(f, out[f][at:at + n]) for f in model.fields]
        at += n
        if model is WAM and all((q == NONE).all() for _, q in fields):
            continue                                                     # all land
        if u[2] == ROUTE:                                                # fewer fields, every third hour
            keep = [i for i, (h, _) in enumerate(steps) if h % ROUTE_EVERY == 0]
            fields = [(f, summed_rain(q, keep) if f == 5 else q[:, keep]) for f, q in fields if f in ROUTE_FIELDS[model.id]]
            sections[u].append((model, ref, [steps[i] for i in keep], rows, cols, dlat, dlon, fields))
            continue
        sections[u].append((model, ref, steps, rows, cols, dlat, dlon, fields))
    print(f'{model.name}: run {ref:%Y-%m-%d %H}Z, {len(steps)} steps (to +{steps[-1][0]} h), {len(used)} units, '
          f'{npts} points, {time.time() - t0:.0f} s', flush=True)
    return ref

def add_more(model, more, ref, steps, grids, out):
    """The fields a model takes from a second file of the same run (GFS's gusts, pressure and CAPE): into `out` at the
    model's own points and steps. Whatever cannot be read stays without a value (byte 255)."""
    for f in more.fields:
        out[f][:] = NONE
    t0 = time.time()
    try:
        run, _, valid = run_at(more, int(ref.timestamp()))
        stamp = dict(pick_steps(ref, valid, model.horizon, getattr(model, 'every', 1)))
        cols = [i for i, (h, _) in enumerate(steps) if h in stamp]
        J, I = more.index(np.concatenate([g[4] for g in grids]), np.concatenate([g[5] for g in grids]))
        j0, j1, i0, i1 = J.min(), J.max() + 1, I.min(), I.max() + 1
        jj, ii = J - j0, I - i0

        def reduce(v, k):
            w = more.values(v)
            for f in more.fields:
                out[f][:, cols[k]] = quantise(f, w[f][jj, ii])

        fetch_steps_local(run, [stamp[steps[i][0]] for i in cols], more.variables, (slice(j0, j1), slice(i0, i1)),
                          (j1 - j0, i1 - i0), reduce)
        if not cols:
            EMPTY.setdefault(model.name, set()).update(more.fields)
        print(f'  {more.name}: {len(cols)} of {len(steps)} steps for fields {more.fields}, {time.time() - t0:.0f} s', flush=True)
    except (SystemExit, Exception) as e:
        for f in more.fields:
            out[f][:] = NONE
        EMPTY.setdefault(model.name, set()).update(more.fields)
        print(f'SKIPPED {more.name} (fields {more.fields} of {model.name} left empty): {e!r}', flush=True)

def build(outdir, units):
    """One FYRF per unit into OUTDIR/<run id>/, then OUTDIR/index.json. Returns the run id."""
    sections = {u: [] for u in units}
    runs = {}
    for model in MODELS:
        if getattr(model, 'optional', False):
            try:
                ref = add_model(model, units, sections)
            except (SystemExit, Exception) as e:                             # an optional layer never stops the forecast
                print(f'SKIPPED {model.name}: {e!r}', flush=True)
                continue
        else:
            ref = add_model(model, units, sections)
        if ref is not None:
            runs[model.name] = ref
    run_id = runs['ecmwf_ifs'].strftime('%Y%m%d%H')
    folder = f'{outdir}/{run_id}'
    os.makedirs(folder, exist_ok=True)
    sizes, written = [], {'cells': [], 'tiles': [], 'routing': []}
    for u, secs in sections.items():
        # A 5-degree tile with no sea is left out; a routing tile never: the isobars run over land too (Fyr, 2026-12-19:
        # 40_-120 over the USA and three in Asia were missing, a square hole in the pressure chart).
        if not secs or (u[2] == TILE and not any(m is WAM for m, *_ in secs)):
            continue
        z = deflate(encode(u, secs))
        path = f'{folder}/{unit_name(u)}.fyrf.z'
        with open(path + '.tmp', 'wb') as fh:
            fh.write(z)
        os.replace(path + '.tmp', path)
        sizes.append(len(z))
        written['cells' if u[2] == 1 else 'routing' if u[2] == ROUTE else 'tiles'].append(f'{u[0]}_{u[1]}')
    index = {'format': 'FYRF', 'version': VERSION, 'run': run_id,
             'generatedAt': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
             'models': {k: v.strftime('%Y-%m-%dT%H:%M:%SZ') for k, v in runs.items()},
             'tileSize': TILE, 'cells': sorted(written['cells']), 'tiles': sorted(written['tiles']),
             'routingSize': ROUTE, 'routing': sorted(written['routing']),
             'routingFields': sorted({f for fields in ROUTE_FIELDS.values() for f in fields}),
             'catalog': catalog(runs, sections),
             'bytes': int(sum(sizes)),
             'attribution': 'Open-Meteo.com (CC BY 4.0): ECMWF IFS and WAM, MET Norway MET Nordic, NOAA GFS and HGEFS, ECMWF AIFS'
                            + (', ECCC GEM, M\u00e9t\u00e9o-France ARPEGE' if os.environ.get('FYR_TRIAL_MODELS') == '1' else '')}
    with open(f'{outdir}/index.json.tmp', 'w') as fh:
        json.dump(index, fh, separators=(',', ':'))
    os.replace(f'{outdir}/index.json.tmp', f'{outdir}/index.json')
    print(f"{len(written['cells'])} cells + {len(written['tiles'])} tiles + {len(written['routing'])} routing tiles, {sum(sizes) / 1e6:.1f} MB, "
          f'median {np.median(sizes) / 1e3:.0f} kB, max {max(sizes) / 1e3:.0f} kB, run {run_id}')
    return run_id

HEAD, SECTION = '<4sBhhBB', '<BIHHHddddB'

def deflate(raw):
    """Raw DEFLATE (wbits -15), like every other .z pack (fyr_formats.py, ChartCore Deflate.swift)."""
    c = zlib.compressobj(9, zlib.DEFLATED, -15)
    return c.compress(raw) + c.flush()

def inflate(z):
    return zlib.decompressobj(-15).decompress(z)

def encode(unit, secs):
    lat, lon, size = unit
    out = [struct.pack(HEAD, MAGIC, VERSION, lat, lon, size, len(secs))]
    body = []
    for model, ref, steps, rows, cols, dlat, dlon, fields in secs:
        out.append(struct.pack(SECTION, model.id, int(ref.timestamp()), len(steps), rows, cols,
                               float(lat), float(lon), dlat, dlon, len(fields)))
        out.append(bytes(f for f, _ in fields))
        out.append(struct.pack(f'<{len(steps)}H', *(h for h, _ in steps)))
        for _, q in fields:
            body.append((np.diff(q.astype(np.int16), axis=1, prepend=0) % 256).astype(np.uint8).tobytes())
    return b''.join(out) + b''.join(body)

def decode(data):
    magic, version, lat, lon, size, n = struct.unpack_from(HEAD, data, 0)
    assert magic == MAGIC and version == VERSION, (magic, version)
    pos, heads = struct.calcsize(HEAD), []
    for _ in range(n):
        mid, ref, ns, rows, cols, la0, lo0, dla, dlo, nf = struct.unpack_from(SECTION, data, pos)
        pos += struct.calcsize(SECTION)
        fields = list(data[pos:pos + nf]); pos += nf
        hours = list(struct.unpack_from(f'<{ns}H', data, pos)); pos += 2 * ns
        heads.append(dict(model=mid, ref=ref, rows=rows, cols=cols, lat0=la0, lon0=lo0, dlat=dla, dlon=dlo,
                          fields=fields, hours=hours))
    for h in heads:
        npts, ns = h['rows'] * h['cols'], len(h['hours'])
        h['data'] = {}
        for f in h['fields']:
            d = np.frombuffer(data, np.uint8, npts * ns, pos).reshape(npts, ns); pos += npts * ns
            h['data'][f] = (np.cumsum(d.astype(np.int64), axis=1) % 256).astype(np.uint8)
    assert pos == len(data), (pos, len(data))
    return (lat, lon, size), heads

# MARK: check

UNIT_ERROR_SHARE = 0.05

def unit_errors(pinned, carried):
    """Which (model, field, edge) are pinned in so many units that it is a unit error and not weather: more than
    UNIT_ERROR_SHARE of the units that carry the field, and more than three. As (key, units pinned, units carrying)."""
    out = []
    for (model, f, edge), count in sorted(pinned.items()):
        of = carried.get((model, f), 0)
        if count > 3 and count > UNIT_ERROR_SHARE * of:
            out.append(((model, f, edge), count, of))
    return out

OPTIONAL_CHECKS = 10

def check(outdir, n):
    """Re-read random values from the bucket by point and compare with the decoded cells."""
    run_id = json.load(open(f'{outdir}/index.json'))['run']
    outdir = f'{outdir}/{run_id}'
    files = sorted(f for f in os.listdir(outdir) if f.endswith('.fyrf.z'))
    by_model = {m.id: m for m in MODELS}
    runs, checked = {}, {}
    bad = total = 0
    rng = random.Random(7)
    for name in rng.sample(files, min(n, len(files))):
        (_, _, size), heads = decode(inflate(open(f'{outdir}/{name}', 'rb').read()))
        for h in heads:
            model = by_model[h['model']]
            # An optional section is re-read in the first OPTIONAL_CHECKS sampled units only: each point costs a read of
            # a large chunk, and four optional models in all sixty units took the gate from 10 to 45 minutes (2026-12-27).
            if getattr(model, 'optional', False):
                checked[model.id] = checked.get(model.id, 0) + 1
                if checked[model.id] > OPTIONAL_CHECKS:
                    continue
            if (model.id, h['ref']) not in runs:
                runs[model.id, h['ref']] = run_at(model, h['ref'])
            run, ref, valid = runs[model.id, h['ref']]
            stamp = dict(pick_steps(ref, valid, model.horizon, getattr(model, 'every', 1)))
            steps = [(hour, stamp[hour]) for hour in h['hours']]          # the unit's own steps (routing tiles keep every third hour)
            p = rng.randrange(h['rows'] * h['cols']); s = rng.randrange(len(steps))
            plat, plon = h['lat0'] + (p // h['cols']) * h['dlat'], h['lon0'] + (p % h['cols']) * h['dlon']
            if hasattr(model, 'nx'):
                j, i = model.index(np.array([plat]), np.array([plon]))
                if j[0] < 0:
                    continue
                sel = (slice(int(j[0]), int(j[0]) + 1), slice(int(i[0]), int(i[0]) + 1))
                vals = model.values(fetch(run, steps[s][1], model.variables, sel, (1,)))
            else:
                k = int(model.index(np.array([plat]), np.array([plon]))[0])
                vals = model.values(fetch(run, steps[s][1], model.variables, (slice(0, 1), slice(k, k + 1)), (1,)))
            seconds = {}
            for f in h['fields']:
                more = next((m for m in getattr(model, 'more', []) if f in m.fields), None)
                if more is not None:
                    # As an optional section: re-read in the first OPTIONAL_CHECKS sampled units only (each point is a
                    # read of a large chunk of a file far away).
                    if more.name not in seconds:
                        checked[more.name] = checked.get(more.name, 0) + 1
                    if checked[more.name] > OPTIONAL_CHECKS:
                        seconds[more.name] = None
                        continue
                    second_vals = seconds.get(more.name)
                    # From the same run's second file; a step it lacks is no value, as the build leaves it.
                    if (more.name, h['ref']) not in runs:
                        try:
                            run2, _, valid2 = run_at(more, h['ref'])
                            runs[more.name, h['ref']] = (run2, dict(pick_steps(ref, valid2, model.horizon, getattr(model, 'every', 1))))
                        except (SystemExit, Exception):
                            runs[more.name, h['ref']] = None
                    second = runs[more.name, h['ref']]
                    got = int(h['data'][f][p, s])
                    if second is None or steps[s][0] not in second[1]:
                        want = NONE
                    else:
                        j2, i2 = more.index(np.array([plat]), np.array([plon]))
                        sel2 = (slice(int(j2[0]), int(j2[0]) + 1), slice(int(i2[0]), int(i2[0]) + 1))
                        if second_vals is None:                                  # one read for the head's fields
                            second_vals = seconds[more.name] = more.values(fetch(second[0], second[1][steps[s][0]], more.variables, sel2, (1,)))
                        want = int(quantise(f, np.atleast_1d(second_vals[f]))[0])
                    total += 1
                    if want != got:
                        bad += 1
                        print(f'MISMATCH {name} {more.name} field {f} at {plat:.3f},{plon:.3f} +{steps[s][0]} h: {got} != {want}')
                    continue
                want = int(quantise(f, np.atleast_1d(vals[f]))[0])
                if f == 5 and size == ROUTE:
                    # A routing tile's rain: the source's steps since the unit's step before, summed as the build sums.
                    after = h['hours'][s - 1] if s > 0 else -1
                    stretch = sorted(hour for hour in stamp if after < hour <= steps[s][0])
                    one = []
                    for hour in stretch:
                        if hasattr(model, 'nx'):
                            v = model.values(fetch(run, stamp[hour], model.variables, sel, (1,)))
                        else:
                            v = model.values(fetch(run, stamp[hour], model.variables, (slice(0, 1), slice(k, k + 1)), (1,)))
                        one.append(int(quantise(5, np.atleast_1d(v[5]))[0]))
                    want = int(summed_rain(np.array([one], np.uint8), [len(one) - 1])[0, 0])
                got = int(h['data'][f][p, s])
                total += 1
                if want != got:
                    bad += 1
                    print(f'MISMATCH {name} {model.name} field {f} at {plat:.3f},{plon:.3f} +{steps[s][0]} h: {got} != {want}')
    # Units: a field pinned at the edge of its byte range is a unit error (IFS pressure came in Pa), not weather. A unit
    # error shows in every unit of the model; weather shows in a few. Three times a single place stopped the whole
    # world's forecast (CAPE off northern Australia, -40 C on the Lena delta coast, a sea from the north off Sarawak),
    # so the build stops only when the field is pinned in many units (unit_errors). The rest is printed and published.
    pinned, carried = {}, {}
    for name in files:
        _, heads = decode(inflate(open(f'{outdir}/{name}', 'rb').read()))
        for h in heads:
            for f, q in h['data'].items():
                valid = q[q != NONE]
                if not valid.size:
                    continue
                carried[h['model'], f] = carried.get((h['model'], f), 0) + 1
                # CAPE reaches the top byte (5080 J/kg) in real weather: the IFS gave a median of 4440 and a peak of 6580
                # J/kg off northern Australia in the build-up to the wet season (2026112100, 2026112200: c_-15_128 at
                # 20-22 %). Above 5000 the thunder risk reads the same, so only CAPE pinned almost everywhere counts.
                # A direction (wind 2, sea 8, current 12) has no top of the scale: byte 254 is 358-359 degrees, a sea
                # from just west of north (2026122200: c_2_112 off Sarawak at 23 %). Its unit is checked value by value.
                if f not in (2, 8, 12) and (valid == 254).mean() > (0.9 if f == 6 else 0.2):
                    pinned.setdefault((h['model'], f, 'top'), []).append(name)
                    print(f'EDGE {name} model {h["model"]} field {f}: {100 * (valid == 254).mean():.0f}% at the top of the scale')
                if f in (4, 10) and (valid == 0).mean() > 0.2:
                    pinned.setdefault((h['model'], f, 'bottom'), []).append(name)
                    print(f'EDGE {name} model {h["model"]} field {f}: {100 * (valid == 0).mean():.0f}% at the bottom of the scale')
    for (model, f, edge), count, of in unit_errors({k: len(v) for k, v in pinned.items()}, carried):
        bad += 1
        print(f'CLIPPED model {model} field {f}: {count} of {of} units at the {edge} of the scale')
    print(f'checked {total} values, {bad} mismatches')
    if bad == 0 and total > 0:
        print('FYR_GATE_FORECAST_CELLS_OK')

def dump(path):
    (lat, lon, size), heads = decode(inflate(open(path, 'rb').read()))
    print(f'unit {lat}_{lon} size {size}')
    for h in heads:
        name = next(m.name for m in MODELS if m.id == h['model'])
        ref = datetime.fromtimestamp(h['ref'], timezone.utc)
        print(f'  {name}: run {ref:%Y-%m-%d %H}Z, {len(h["hours"])} steps +{h["hours"][0]}..+{h["hours"][-1]} h, '
              f'{h["rows"]} x {h["cols"]} at {h["dlat"]} x {h["dlon"]}, fields {h["fields"]}')

def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    b = sub.add_parser('build'); b.add_argument('outdir'); b.add_argument('--cells'); b.add_argument('--box', nargs=4, type=int)
    b.add_argument('--tiles', choices=['all']); b.add_argument('--tiles-box', nargs=4, type=int)
    c = sub.add_parser('check'); c.add_argument('outdir'); c.add_argument('n', nargs='?', type=int, default=40)
    d = sub.add_parser('dump'); d.add_argument('file')
    sub.add_parser('latest')
    a = ap.parse_args()
    if a.cmd == 'build':
        units = []
        if a.cells:
            units += [tuple(int(x) for x in line.split('_')) + (1,) for line in open(a.cells) if line.strip()]
        elif a.box:
            la0, la1, lo0, lo1 = a.box
            units += [(la, lo, 1) for la in range(la0, la1) for lo in range(lo0, lo1)]
        if a.tiles or a.tiles_box:
            la0, la1, lo0, lo1 = a.tiles_box or (-80, 85, -180, 180)     # WindGrid.latitudeLimit is 85
            units += [(la, lo, TILE) for la in range(la0 - la0 % TILE, la1, TILE) for lo in range(lo0 - lo0 % TILE, lo1, TILE)]
            units += [(la, lo, ROUTE) for la in range(la0 - la0 % ROUTE, la1, ROUTE) for lo in range(lo0 - lo0 % ROUTE, lo1, ROUTE)]
        if not units:
            sys.exit('--cells/--box and/or --tiles/--tiles-box')
        build(a.outdir, units)
    elif a.cmd == 'check':
        check(a.outdir, a.n)
    elif a.cmd == 'latest':
        print(latest_run(IFS)[1].strftime('%Y%m%d%H'))
    else:
        dump(a.file)

if __name__ == '__main__':
    main()
