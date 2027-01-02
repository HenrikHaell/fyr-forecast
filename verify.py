"""Forecast against measurement (Fyr, Henrik 2026-12-27): for one UTC day, pair every wind observation the world's
buoys, coastal stations and ships reported near 00, 06, 12 and 18 UTC with what each model said for that place and
hour 6 hours to 8 days earlier. One file per valid time; nothing here is shown in the app or stated as a result.

Observations: NOAA's Observing System Monitoring Center (OSMC, the GTS feed: moored buoys, coastal stations, tide
gauges with wind, voluntary observing ships), CC0. A platform's observation nearest the valid time, within 30
minutes. Wind as reported: a buoy's anemometer sits at 3 to 5 m and a ship's at 20 to 40 m, the models give 10 m;
that is left for the reading of the pairs (the platform's type is kept), never corrected here.

Models: the runs of 00 and 12 UTC that existed BEFORE the valid time (a lead of at least 6 hours), read from
Open-Meteo's open bucket, which keeps about eight days of runs. Never an analysis, never a newer run.

Past eight days the bucket has no run left, so the far end is kept by us (Henrik 2026-12-27: show how the forecast
did at 10, 12 and 15 days too): every day `far` saves yesterday's 00 and 12 UTC runs from +204 h to their end, every
twelfth hour, on a one-degree grid, and `pairs` reads those files for the leads the bucket no longer has.

The ensemble's spread rides along as `spread` (NOAA HGEFS: the standard deviation of its members' east and north
wind), so the pairs can later be read by how unsure the forecast itself was, not only by how old it was.

    verify.py pairs OUTDIR [YYYY-MM-DD] [FARDIR]   the day's four files (yesterday when no day is given)
    verify.py far FARDIR [YYYY-MM-DD]              the far end of that day's two runs (yesterday when no day is given)
    verify.py recent OUTDIR [FARDIR]               the two latest hours of 00, 06, 12, 18 UTC that are two hours old
    verify.py points PAIRSDIR OUT.json             what the app may read, from the pairs kept so far

`points` is the one thing made for the app (Henrik 2026-12-27: buoys and ships on the chart, with how the models
did): the latest hour's platforms with what was measured and what each model said at its shortest lead, and for a
fixed platform how far each model's day-old forecast was from it over the last week, with the count. The pairs
themselves stay private; a ship carries no name.
"""
import csv, gzip, io, json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
import numpy as np
import om_forecast as om

OSMC = 'https://osmc.noaa.gov/erddap/tabledap/OSMC_30day.csv'
UV = ['wind_u_component_10m', 'wind_v_component_10m']
SD = ['wind_speed_10m', 'wind_direction_10m']
# key, the bucket's name, its wind variables. ECMWF IFS is read on its regular quarter-degree product.
SPREAD = ['wind_u_component_10m_spread', 'wind_v_component_10m_spread']
MODELS = [('ifs', 'ecmwf_ifs025', UV), ('gfs', 'ncep_gfs013', UV), ('aifs', 'ecmwf_aifs025_single', UV),
          ('gem', 'cmc_gem_gdps_15km', SD), ('arpege', 'meteofrance_arpege_world025', UV),
          ('spread', 'ncep_hgefs025_ensemble_mean', SPREAD)]
FAR_FROM, FAR_EVERY, FAR_TO = 204, 12, 360                          # hours: the leads kept by `far`
FAR_MODELS = ('ifs', 'gfs', 'aifs', 'gem')                          # the ones that reach past eight days
MAX_LEAD = int(os.environ.get('VERIFY_MAX_LEAD', '192'))            # hours
WHOLE_FILES = os.environ.get('VERIFY_WHOLE_FILES') == '1'           # on a runner near the bucket
T0 = time.time()

def log(*a):
    print(f'{time.time() - T0:5.0f} s', *a, flush=True)

def stamp(t):
    return t.strftime('%Y-%m-%dT%H%M')

def observations(valid):
    """{platform: (type, country, lat, lon, minutes from the valid time, m/s, degrees or None)}: each platform's
    observation nearest the valid time. Values that cannot be wind are left out."""
    query = ('platform_code,platform_type,country,time,latitude,longitude,windspd,winddir'
             + urllib.parse.quote(f'&time>={valid - timedelta(minutes=30):%Y-%m-%dT%H:%M:%SZ}'
                                  f'&time<={valid + timedelta(minutes=30):%Y-%m-%dT%H:%M:%SZ}&windspd>=0', safe='&='))
    for k in range(4):
        try:
            req = urllib.request.Request(f'{OSMC}?{query}', headers={'User-Agent': 'curl'})
            text = urllib.request.urlopen(req, timeout=240).read().decode('utf-8', 'replace')
            break
        except Exception as e:
            if k == 3:
                raise SystemExit(f'observations {valid:%Y-%m-%d %H}Z: {e!r}')
            time.sleep(20 * (k + 1))
    return nearest(list(csv.reader(io.StringIO(text)))[2:], valid)

def nearest(rows, valid):
    best = {}
    for row in rows:
        if len(row) < 8:
            continue
        code, kind, country, when, lat, lon, speed, direction = row[:8]
        try:
            at = datetime.strptime(when, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
            lat, lon, speed = float(lat), float(lon), float(speed)
            direction = float(direction) if direction not in ('', 'NaN') else None
        except ValueError:
            continue
        if not code or not (-90 <= lat <= 90 and -180 <= lon <= 360 and 0 <= speed <= 75) or (lat == 0 and lon == 0):
            continue
        if direction is not None and not 0 <= direction <= 360:
            direction = None
        lon = (lon + 180) % 360 - 180
        off = (at - valid).total_seconds() / 60
        if abs(off) <= 30 and (code not in best or abs(off) < abs(best[code][4])):
            best[code] = (kind, country, lat, lon, off, speed, direction)
    return best

def runs_before(valid):
    """The 00 and 12 UTC runs with a lead of 6 hours to MAX_LEAD at the valid time: [(reference, lead hours)]."""
    out, ref = [], valid.replace(hour=valid.hour - valid.hour % 12)
    while (valid - ref).total_seconds() / 3600 <= MAX_LEAD:
        lead = round((valid - ref).total_seconds() / 3600)
        if lead >= 6:
            out.append((ref, lead))
        ref -= timedelta(hours=12)
    return out

def regular(ny, nx):
    """Row and column of a point on a regular grid of the whole world (row 0 south, column 0 at 180 W)."""
    dlat = 180 / (ny - 1) if ny % 2 else 180 / ny
    lat0 = -90 if ny % 2 else -90 + dlat / 2
    return lambda a, b: (np.clip(np.round((a - lat0) / dlat).astype(int), 0, ny - 1),
                         np.round((b + 180) / (360 / nx)).astype(int) % nx)

def shape_of(run, step, name):
    import asyncio, omfiles, s3fs
    async def read():
        fs = s3fs.S3FileSystem(anon=True, asynchronous=True, skip_instance_cache=True)
        client = await fs.set_session()
        try:
            reader = await omfiles.OmFileReaderAsync.from_fsspec(fs, f'{run}/{step}.om')
            child = reader.get_child_by_name(name)
            if asyncio.iscoroutine(child):
                child = await child
            return tuple(child.shape)
        finally:
            await client.close()
    return asyncio.run(read())

def east_north(names, a, b):
    """The wind as east and north parts, m/s, from u and v or from speed and the direction it comes from."""
    if names is SD:
        # A speed or direction outside what a wind can be is no wind: without this a negative speed came out as a
        # wind from the other side and 999 degrees as some direction (Codex's review 2027-01-02, E).
        a, b = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
        ok = np.isfinite(a) & np.isfinite(b) & (a >= 0) & (a <= 100) & (b >= 0) & (b <= 360)
        r = np.radians(np.where(ok, b, 0.0))
        return np.where(ok, -a * np.sin(r), np.nan), np.where(ok, -a * np.cos(r), np.nan)
    return a, b

def pairs(outdir, day, fardir=None, valids=None):
    valids = valids or [day + timedelta(hours=h) for h in (0, 6, 12, 18)]
    obs = {t: observations(t) for t in valids}
    for t in valids:
        log(f'{t:%Y-%m-%d %H}Z: {len(obs[t])} platforms with wind')
    order = {t: sorted(obs[t]) for t in valids}
    place = {t: (np.array([obs[t][c][2] for c in order[t]]), np.array([obs[t][c][3] for c in order[t]])) for t in valids}
    columns = {t: {} for t in valids}                 # valid -> {(model, lead): (east, north)}
    wanted = {}                                       # reference -> [(valid, lead)]
    for t in valids:
        for ref, lead in runs_before(t):
            wanted.setdefault(ref, []).append((t, lead))
    for key, name, names in MODELS:
        class M: pass
        M.name = name
        index, shape, got = None, None, 0
        for ref in sorted(wanted):
            try:
                run, _, steps = om.run_at(M, ref.timestamp())
            except (SystemExit, Exception) as e:
                log('no run', key, f'{ref:%m-%d %H}Z', repr(e)[:80])
                continue
            have = {v.replace(':', '').replace('Z', '') for v in steps}
            times = [(t, lead) for t, lead in wanted[ref] if stamp(t) in have and len(order[t])]
            if not times:
                continue
            try:
                if shape is None:
                    if name == 'ncep_gfs013':
                        shape, index = (om.GFS.ny, om.GFS.nx), om.GFS.index
                    else:
                        shape = shape_of(run, stamp(times[0][0]), names[0])
                        index = regular(*shape)
                def at_places(values, i):
                    rows, cols = index(*place[times[i][0]])
                    return [values[n][rows, cols].astype(np.float32) for n in names]
                read = om.fetch_steps_local if WHOLE_FILES else om.fetch_steps
                parts = read(run, [stamp(t) for t, _ in times], names, (slice(0, shape[0]), slice(0, shape[1])), shape,
                             at_places, parallel=4 if WHOLE_FILES else 2)
            except BaseException as e:
                if isinstance(e, KeyboardInterrupt):
                    raise
                log('skipped', key, f'{ref:%m-%d %H}Z', repr(e)[:120])
                continue
            for (t, lead), (a, b) in zip(times, parts):
                columns[t][key, lead] = east_north(names, a, b)
                got += 1
        if fardir and key in FAR_MODELS:
            for t in valids:
                if t.hour % 12 or not order[t]:
                    continue
                for lead in range(FAR_FROM, FAR_TO + 1, FAR_EVERY):
                    kept = far_read(fardir, key, t - timedelta(hours=lead), lead)
                    if kept is not None:
                        columns[t][key, lead] = far_at(kept, *place[t])
                        got += 1
        log(f'{key}: {got} run and hour pairs read')
    written = []
    for t in valids:
        if not order[t] or not columns[t]:
            continue
        written.append(write(outdir, t, order[t], obs[t], columns[t]))
    print(f'wrote {len(written)} files: ' + ', '.join(written))
    if not written:
        raise SystemExit('nothing to write: no observations or no model run for the day')

def recent(now):
    """The two latest hours of 00, 06, 12 and 18 UTC that are at least two hours old (the feed is about that late)."""
    t = (now - timedelta(hours=2)).replace(minute=0, second=0, microsecond=0)
    t = t.replace(hour=t.hour - t.hour % 6)
    return [t - timedelta(hours=6), t]

KINDS = {'MOORED BUOYS': 'buoy', 'MOORED BUOYS (GENERIC)': 'buoy', 'TROPICAL MOORED BUOYS': 'buoy', 'WEATHER BUOYS': 'buoy',
         'C-MAN WEATHER STATIONS': 'station', 'TIDE GAUGE STATIONS (GENERIC)': 'station',
         'SHORE AND BOTTOM STATIONS (GENERIC)': 'station',
         'VOLUNTEER OBSERVING SHIPS': 'ship', 'VOLUNTEER OBSERVING SHIPS (GENERIC)': 'ship', 'SHIPS (GENERIC)': 'ship',
         'SHIPS': 'ship'}                             # drifting buoys and the odd types are left out (ADR-177)
WEEK_LEADS = (18, 24, 30)                             # "a day before": the 00 and 12 UTC runs give one of these

def read_pairs(path):
    """A pairs file as [(platform, type, lat, lon, minutes, m/s, from or None, {(model, lead): (east, north)})]."""
    with gzip.open(path, 'rt', encoding='utf-8', newline='') as f:
        rows = list(csv.reader(f))
    head, out = rows[0], []
    cols = {}
    for i, name in enumerate(head):
        if name.endswith('_e'):
            model, lead = name[:-2].rsplit('_', 1)
            cols[model, int(lead)] = i
    for r in rows[1:]:
        try:
            values = {k: (int(r[i]) / 10, int(r[i + 1]) / 10) for k, i in cols.items() if r[i] != '' and r[i + 1] != ''}
            out.append((r[0], r[1], float(r[3]), float(r[4]), int(round(float(r[5]))), float(r[6]),
                        int(float(r[7])) if r[7] != '' else None, values))
        except (ValueError, IndexError):
            continue
    return out

def speed_from(east, north):
    """m/s to one decimal and the whole degree the wind comes from."""
    speed = (east * east + north * north) ** 0.5
    return round(speed, 1), round(np.degrees(np.arctan2(-east, -north)) % 360) % 360

def points(pairsdir, out, now=None, days=7):
    """Write the app's file from the pairs kept in `pairsdir` (YYYY/MM/<valid>.csv.gz)."""
    import glob
    files = sorted(glob.glob(f'{pairsdir}/*/*/*.csv.gz'))
    if not files:
        raise SystemExit('points: no pairs to read')
    stamp_of = lambda path: datetime.strptime(os.path.basename(path)[:13], '%Y-%m-%dT%H').replace(tzinfo=timezone.utc)
    latest = stamp_of(files[-1])
    week = {}                                         # platform -> model -> [n, sum |speed error|, sum error]
    first = latest
    for path in files:
        if not timedelta(0) <= latest - stamp_of(path) <= timedelta(days=days):
            continue
        first = min(first, stamp_of(path))
        for code, kind, _, _, _, speed, _, values in read_pairs(path):
            if KINDS.get(kind) in (None, 'ship'):
                continue
            for model in {m for m, _ in values}:
                lead = next((h for h in WEEK_LEADS if (model, h) in values), None)
                if lead is None or model == 'spread':
                    continue
                e, n = values[model, lead]
                acc = week.setdefault(code, {}).setdefault(model, [0, 0.0, 0.0])
                d = (e * e + n * n) ** 0.5 - speed
                acc[0] += 1; acc[1] += abs(d); acc[2] += d
    rows, models = [], []
    for code, kind, lat, lon, minutes, speed, direction, values in read_pairs(files[-1]):
        k = KINDS.get(kind)
        if k is None:
            continue
        said = {}
        for model in sorted({m for m, _ in values} - {'spread'}):
            lead = min(h for m, h in values if m == model)
            ms, deg = speed_from(*values[model, lead])
            said[model] = [lead, ms, int(deg)]
            if model not in models:
                models.append(model)
        if not said:
            continue
        row = {'k': k, 't': kind, 'lat': round(lat, 3), 'lon': round(lon, 3), 'min': minutes, 'ms': round(speed, 1), 'm': said}
        if direction is not None:
            row['from'] = direction
        if k != 'ship':
            row['id'] = code
            w = {m: [a[0], round(a[1] / a[0], 1), round(a[2] / a[0], 1)] for m, a in week.get(code, {}).items() if a[0] >= 8}
            if w:
                row['w'] = w
        rows.append(row)
    order = [m for m, _, _ in MODELS if m in models]
    doc = {'version': 1, 'valid': f'{latest:%Y-%m-%dT%H:%M:%SZ}',
           'generatedAt': f'{(now or datetime.now(timezone.utc)):%Y-%m-%dT%H:%M:%SZ}',
           'source': 'Observations: NOAA OSMC (WMO GTS)', 'models': order, 'weekDays': days,
           'weekFrom': f'{first:%Y-%m-%dT%H:%M:%SZ}', 'weekTo': f'{latest:%Y-%m-%dT%H:%M:%SZ}',
           'weekLeadHours': [WEEK_LEADS[0], WEEK_LEADS[-1]], 'heights': None, 'points': rows}
    os.makedirs(os.path.dirname(out) or '.', exist_ok=True)
    with open(out + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(doc, f, separators=(',', ':'))
    os.replace(out + '.tmp', out)
    kinds = {}
    for r in rows:
        kinds[r['k']] = kinds.get(r['k'], 0) + 1
    print(f'points: {len(rows)} at {latest:%Y-%m-%d %H}Z {kinds}, {sum("w" in r for r in rows)} with a week behind, '
          f'{os.path.getsize(out) / 1e3:.0f} kB')

def far_path(fardir, key, ref):
    return f'{fardir}/{key}/{ref:%Y%m%d%H}.npz'

def far_grid(east, north):
    """A whole-world field on the one-degree grid `far` keeps: rows 90 S to 90 N, columns 180 W to 179 E, half m/s
    as int8 (-128 where the model has no value)."""
    def pack(a):
        q = np.round(np.clip(a, -63, 63) * 2)
        return np.where(np.isfinite(a), q, -128).astype(np.int8)
    return pack(east), pack(north)

def far_at(kept, lats, lons):
    """The kept field's east and north wind at places: the nearest whole degree, NaN where nothing was kept."""
    east, north = kept
    rows = np.clip(np.round(lats + 90).astype(int), 0, 180)
    cols = np.round(lons + 180).astype(int) % 360
    def unpack(a):
        v = a[rows, cols].astype(np.float32)
        return np.where(v == -128, np.nan, v / 2)
    return unpack(east), unpack(north)

def far_read(fardir, key, ref, lead):
    path = far_path(fardir, key, ref)
    if not os.path.exists(path):
        return None
    with np.load(path) as z:
        leads = list(z['leads'])
        if lead not in leads:
            return None
        i = leads.index(lead)
        return z['east'][i], z['north'][i]

def far(fardir, day):
    """Save the far end of the day's 00 and 12 UTC runs: FARDIR/<model>/<run>.npz with `leads`, `east`, `north`."""
    lats, lons = np.meshgrid(np.arange(-90.0, 91.0), np.arange(-180.0, 180.0), indexing='ij')
    saved = 0
    for key, name, names in MODELS:
        if key not in FAR_MODELS:
            continue
        class M: pass
        M.name = name
        for ref in (day, day + timedelta(hours=12)):
            path = far_path(fardir, key, ref)
            if os.path.exists(path):
                continue
            try:
                run, _, steps = om.run_at(M, ref.timestamp())
                have = {v.replace(':', '').replace('Z', '') for v in steps}
                leads = [h for h in range(FAR_FROM, FAR_TO + 1, FAR_EVERY) if stamp(ref + timedelta(hours=h)) in have]
                if not leads:
                    log('far: no step past', FAR_FROM, 'h in', key, f'{ref:%m-%d %H}Z')
                    continue
                first = stamp(ref + timedelta(hours=leads[0]))
                if name == 'ncep_gfs013':
                    shape, index = (om.GFS.ny, om.GFS.nx), om.GFS.index
                else:
                    shape = shape_of(run, first, names[0])
                    index = regular(*shape)
                rows, cols = index(lats.ravel(), lons.ravel())
                def coarse(values, i):
                    a, b = (values[n][rows, cols].astype(np.float32).reshape(lats.shape) for n in names)
                    return far_grid(*east_north(names, a, b))
                read = om.fetch_steps_local if WHOLE_FILES else om.fetch_steps
                parts = read(run, [stamp(ref + timedelta(hours=h)) for h in leads], names,
                             (slice(0, shape[0]), slice(0, shape[1])), shape, coarse, parallel=4 if WHOLE_FILES else 2)
            except BaseException as e:
                if isinstance(e, KeyboardInterrupt):
                    raise
                log('far: skipped', key, f'{ref:%m-%d %H}Z', repr(e)[:120])
                continue
            os.makedirs(os.path.dirname(path), exist_ok=True)
            np.savez_compressed(path + '.tmp.npz', leads=np.array(leads, np.int16),
                                east=np.stack([p[0] for p in parts]), north=np.stack([p[1] for p in parts]))
            os.replace(path + '.tmp.npz', path)
            saved += 1
            log(f'far: {key} {ref:%m-%d %H}Z, {len(leads)} leads to +{leads[-1]} h, {os.path.getsize(path) / 1e6:.1f} MB')
    print(f'far: saved {saved} runs')

def write(outdir, valid, order, obs, columns):
    """OUTDIR/YYYY/MM/<valid>.csv.gz: a row a platform. Model winds as east and north parts in tenths of m/s, empty
    where the model has no value; observed speed in m/s and direction in degrees (empty when not reported)."""
    keys = sorted(columns, key=lambda k: ([m[0] for m in MODELS].index(k[0]), k[1]))
    folder = f'{outdir}/{valid:%Y/%m}'
    os.makedirs(folder, exist_ok=True)
    path = f'{folder}/{valid:%Y-%m-%dT%H}.csv.gz'
    def tenth(x):
        return '' if not np.isfinite(x) or abs(x) > 100 else str(int(round(float(x) * 10)))
    with gzip.open(path + '.tmp', 'wt', newline='', compresslevel=9) as fh:
        out = csv.writer(fh)
        out.writerow(['platform', 'type', 'country', 'lat', 'lon', 'minutes', 'obs_ms', 'obs_from']
                     + [f'{m}_{lead:03d}_{part}' for m, lead in keys for part in ('e', 'n')])
        for i, code in enumerate(order):
            kind, country, lat, lon, off, speed, direction = obs[code]
            # Position to the metre and the offset to the second, as they were sampled with: at three decimals and
            # whole minutes a platform on a grid line could not be sampled again to the same value (review, D).
            # Files before 2027-01-02 have three decimals and whole minutes.
            row = [code, kind, country, f'{lat:.5f}', f'{lon:.5f}', f'{off:.2f}', f'{speed:.1f}',
                   '' if direction is None else f'{direction:.0f}']
            for k in keys:
                east, north = columns[k]
                row += [tenth(east[i]), tenth(north[i])]
            out.writerow(row)
    os.replace(path + '.tmp', path)
    return os.path.relpath(path, outdir)

def selftest():
    t = datetime(2026, 12, 27, 6, tzinfo=timezone.utc)
    rows = [['A', 'MOORED BUOYS', 'X', '2026-12-27T05:40:00Z', '57.5', '11.5', '8.0', '270'],
            ['A', 'MOORED BUOYS', 'X', '2026-12-27T06:10:00Z', '57.5', '11.5', '9.0', '280'],     # nearer: kept
            ['B', 'SHIPS', 'Y', '2026-12-27T06:00:00Z', '10', '190', '5', 'NaN'],                  # 190 E is 170 W
            ['C', 'SHIPS', 'Y', '2026-12-27T06:00:00Z', '0', '0', '5', '10'],                      # null island
            ['D', 'SHIPS', 'Y', '2026-12-27T06:00:00Z', '10', '10', '120', '10'],                  # no wind is 120 m/s
            ['E', 'SHIPS', 'Y', '2026-12-27T07:00:00Z', '10', '10', '5', '10'],                    # an hour off
            ['F', 'SHIPS', 'Y', 'when', '10', '10', '5', '10'], ['short']]
    got = nearest(rows, t)
    assert sorted(got) == ['A', 'B'], got
    assert got['A'][5] == 9.0 and got['A'][4] == 10 and got['B'][3] == -170 and got['B'][6] is None, got
    leads = runs_before(t)
    assert leads[0] == (datetime(2026, 12, 27, 0, tzinfo=timezone.utc), 6) and leads[-1][1] == 186 and len(leads) == 16, leads
    noon = runs_before(datetime(2026, 12, 27, 12, tzinfo=timezone.utc))
    assert noon[0][1] == 12 and noon[-1][1] == 192, noon            # the 12Z run itself is no forecast of 12Z
    rows_, cols_ = regular(721, 1440)(np.array([-90.0, 0.0, 90.0, 57.6]), np.array([-180.0, 0.0, 179.9, 11.9]))
    assert list(rows_) == [0, 360, 720, 590] and list(cols_) == [0, 720, 0, 768], (rows_, cols_)
    bad = east_north(SD, np.array([-5.0, 10.0, 10.0, 10.0, 10.0]), np.array([0.0, 999.0, np.nan, 360.0, 0.0]))
    assert np.isnan(bad[0][:3]).all() and np.isnan(bad[1][:3]).all(), bad       # no wind from a value that is none
    assert abs(bad[0][3]) < 1e-9 and abs(bad[1][3] + 10) < 1e-9 and abs(bad[1][4] + 10) < 1e-9, bad   # 360 is north, as 0
    e, n = east_north(SD, np.array([10.0, 10.0]), np.array([270.0, 0.0]))      # from west blows east; from north, south
    assert abs(e[0] - 10) < 1e-6 and abs(n[0]) < 1e-6 and abs(n[1] + 10) < 1e-6, (e, n)
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        obs = {'A': ('MOORED BUOYS', 'X', 57.5, 11.5, 10.0, 9.0, 280.0)}
        rel = write(d, t, ['A'], obs, {('gfs', 6): (np.array([3.04]), np.array([np.nan])), ('ifs', 18): (np.array([-1.26]), np.array([2.0]))})
        lines = gzip.open(f'{d}/{rel}', 'rt').read().splitlines()
        assert rel == '2026/12/2026-12-27T06.csv.gz', rel
        assert lines[0].endswith('ifs_018_e,ifs_018_n,gfs_006_e,gfs_006_n'), lines[0]
        assert lines[1] == 'A,MOORED BUOYS,X,57.50000,11.50000,10.00,9.0,280,-13,20,30,', lines[1]
        # What the app reads: the latest file's platforms, a ship without a name, a drifter left out, the week
        # behind a fixed platform only with eight pairs or more.
        t0 = datetime(2026, 12, 20, 0, tzinfo=timezone.utc)
        for i in range(9):
            tv = t0 + timedelta(hours=12 * i)
            ob = {'B1': ('MOORED BUOYS', 'X', 57.5, 11.5, 0.0, 10.0, 270.0), 'S1': ('SHIPS (GENERIC)', 'X', 40.0, -30.0, 5.0, 8.0, None),
                  'D1': ('DRIFTING BUOYS', 'X', 1.0, 1.0, 0.0, 3.0, 10.0)}
            cols = {('ifs', 12): (np.array([12.0, 6.0, 1.0]), np.array([0.0, 0.0, 0.0])),
                    ('ifs', 24): (np.array([13.0, 6.0, 1.0]), np.array([0.0, 0.0, 0.0])),
                    ('spread', 12): (np.array([1.0, 1.0, 1.0]), np.array([1.0, 1.0, 1.0]))}
            write(f'{d}/pp', tv, sorted(ob), ob, cols)
        points(f'{d}/pp', f'{d}/points.json', now=t0, days=7)
        doc = json.load(open(f'{d}/points.json'))
        assert doc['valid'] == '2026-12-24T00:00:00Z' and doc['models'] == ['ifs'], doc['valid']
        assert doc['weekFrom'] == '2026-12-20T00:00:00Z' and doc['weekTo'] == doc['valid'] and doc['weekLeadHours'] == [18, 30]
        by = {r.get('id', r['k']): r for r in doc['points']}
        assert set(by) == {'B1', 'ship'}, set(by)
        assert by['B1']['t'] == 'MOORED BUOYS' and by['B1']['m']['ifs'] == [12, 12.0, 270] and by['B1']['w']['ifs'] == [9, 3.0, 3.0], by['B1']
        assert 'w' not in by['ship'] and 'from' not in by['ship'] and by['ship']['min'] == 5, by['ship']
        now = datetime(2026, 12, 27, 13, 12, tzinfo=timezone.utc)
        assert recent(now) == [datetime(2026, 12, 27, 0, tzinfo=timezone.utc), datetime(2026, 12, 27, 6, tzinfo=timezone.utc)]
        assert recent(now.replace(hour=14, minute=0))[1].hour == 12 and recent(now.replace(hour=1))[1].day == 26
        # The far end: kept on whole degrees in half m/s, read back at the nearest degree, a hole stays a hole.
        east = np.full((181, 360), 3.3, np.float32); north = np.full((181, 360), -70.0, np.float32)
        east[147, 192] = np.nan                                                     # 57 N, 12 E
        ref = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
        os.makedirs(f'{d}/far/gfs')
        qe, qn = far_grid(east, north)
        np.savez_compressed(far_path(f'{d}/far', 'gfs', ref) + '.tmp.npz', leads=np.array([204, 300], np.int16),
                            east=np.stack([qe, qe]), north=np.stack([qn, qn]))
        os.replace(far_path(f'{d}/far', 'gfs', ref) + '.tmp.npz', far_path(f'{d}/far', 'gfs', ref))
        kept = far_read(f'{d}/far', 'gfs', ref, 300)
        e2, n2 = far_at(kept, np.array([57.4, -33.6]), np.array([11.6, 179.6]))
        assert np.isnan(e2[0]) and abs(e2[1] - 3.5) < 1e-6 and abs(n2[1] + 63) < 1e-6, (e2, n2)   # clipped at 63 m/s
        assert far_read(f'{d}/far', 'gfs', ref, 216) is None and far_read(f'{d}/far', 'ifs', ref, 300) is None
    print('FYR_VERIFY_SELFTEST_OK')

if __name__ == '__main__':
    if sys.argv[1:2] == ['selftest']:
        selftest()
    elif sys.argv[1:2] == ['pairs'] and len(sys.argv) >= 3:
        if len(sys.argv) >= 4:
            day = datetime.strptime(sys.argv[3], '%Y-%m-%d').replace(tzinfo=timezone.utc)
        else:
            day = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        pairs(sys.argv[2], day, sys.argv[4] if len(sys.argv) >= 5 else None)
    elif sys.argv[1:2] == ['recent'] and len(sys.argv) >= 3:
        valids = recent(datetime.now(timezone.utc))
        pairs(sys.argv[2], valids[0], sys.argv[3] if len(sys.argv) >= 4 else None, valids=valids)
    elif sys.argv[1:2] == ['points'] and len(sys.argv) >= 4:
        points(sys.argv[2], sys.argv[3])
    elif sys.argv[1:2] == ['far'] and len(sys.argv) >= 3:
        if len(sys.argv) >= 4:
            day = datetime.strptime(sys.argv[3], '%Y-%m-%d').replace(tzinfo=timezone.utc)
        else:
            day = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        far(sys.argv[2], day)
    else:
        sys.exit(__doc__)
