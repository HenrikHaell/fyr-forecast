"""Forecast against measurement (Fyr, Henrik 2026-12-27): for one UTC day, pair every wind observation the world's
buoys, coastal stations and ships reported near 00, 06, 12 and 18 UTC with what each model said for that place and
hour 6 hours to 8 days earlier. One file per valid time; nothing here is shown in the app or stated as a result.

Observations: NOAA's Observing System Monitoring Center (OSMC, the GTS feed: moored buoys, coastal stations, tide
gauges with wind, voluntary observing ships), CC0. A platform's observation nearest the valid time, within 30
minutes. Wind as reported: a buoy's anemometer sits at 3 to 5 m and a ship's at 20 to 40 m, the models give 10 m;
that is left for the reading of the pairs (the platform's type is kept), never corrected here.

Models: the runs of 00 and 12 UTC that existed BEFORE the valid time (a lead of at least 6 hours), read from
Open-Meteo's open bucket, which keeps about eight days of runs. Never an analysis, never a newer run.

    verify.py pairs OUTDIR [YYYY-MM-DD]      the day's four files (yesterday when no day is given)
"""
import csv, gzip, io, json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
import numpy as np
import om_forecast as om

OSMC = 'https://osmc.noaa.gov/erddap/tabledap/OSMC_30day.csv'
UV = ['wind_u_component_10m', 'wind_v_component_10m']
SD = ['wind_speed_10m', 'wind_direction_10m']
# key, the bucket's name, its wind variables. ECMWF IFS is read on its regular quarter-degree product.
MODELS = [('ifs', 'ecmwf_ifs025', UV), ('gfs', 'ncep_gfs013', UV), ('aifs', 'ecmwf_aifs025_single', UV),
          ('gem', 'cmc_gem_gdps_15km', SD), ('arpege', 'meteofrance_arpege_world025', UV)]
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
        r = np.radians(b)
        return -a * np.sin(r), -a * np.cos(r)
    return a, b

def pairs(outdir, day):
    valids = [day + timedelta(hours=h) for h in (0, 6, 12, 18)]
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
        log(f'{key}: {got} of {sum(len(v) for v in wanted.values())} run and hour pairs read')
    written = []
    for t in valids:
        if not order[t] or not columns[t]:
            continue
        written.append(write(outdir, t, order[t], obs[t], columns[t]))
    print(f'wrote {len(written)} files: ' + ', '.join(written))
    if not written:
        raise SystemExit('nothing to write: no observations or no model run for the day')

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
            row = [code, kind, country, f'{lat:.3f}', f'{lon:.3f}', f'{off:.0f}', f'{speed:.1f}',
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
    e, n = east_north(SD, np.array([10.0, 10.0]), np.array([270.0, 0.0]))      # from west blows east; from north, south
    assert abs(e[0] - 10) < 1e-6 and abs(n[0]) < 1e-6 and abs(n[1] + 10) < 1e-6, (e, n)
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        obs = {'A': ('MOORED BUOYS', 'X', 57.5, 11.5, 10.0, 9.0, 280.0)}
        rel = write(d, t, ['A'], obs, {('gfs', 6): (np.array([3.04]), np.array([np.nan])), ('ifs', 18): (np.array([-1.26]), np.array([2.0]))})
        lines = gzip.open(f'{d}/{rel}', 'rt').read().splitlines()
        assert rel == '2026/12/2026-12-27T06.csv.gz', rel
        assert lines[0].endswith('ifs_018_e,ifs_018_n,gfs_006_e,gfs_006_n'), lines[0]
        assert lines[1] == 'A,MOORED BUOYS,X,57.500,11.500,10,9.0,280,-13,20,30,', lines[1]
    print('FYR_VERIFY_SELFTEST_OK')

if __name__ == '__main__':
    if sys.argv[1:2] == ['selftest']:
        selftest()
    elif sys.argv[1:2] == ['pairs'] and len(sys.argv) >= 3:
        if len(sys.argv) >= 4:
            day = datetime.strptime(sys.argv[3], '%Y-%m-%d').replace(tzinfo=timezone.utc)
        else:
            day = (datetime.now(timezone.utc) - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        pairs(sys.argv[2], day)
    else:
        sys.exit(__doc__)
