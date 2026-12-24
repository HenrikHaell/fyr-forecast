"""Is what the Fyr app reads there and fresh? Run by .github/workflows/watch.yml; a failed run is the alarm.

The forecast is built from the 00 and 12 UTC runs and is out 7.5 to 8 h after each (65 builds, November and December
2026). Two early signals, so a late forecast is known the same morning and not a day later (22 December 2026: the
gate stopped every build from 07 UTC and the first alarm came at 12 UTC):
  - late: a run is not out 9.5 h after its own time (one failed hourly try on top of the usual 8 h);
  - the build: the two newest finished builds both failed, with the step that failed.
The older limits stay under them: the file 30 h old, the run 24 h old (a build started by hand writes a new
generatedAt on an old run, and it is the run's age the sailor sees). An address that does not answer is asked once
more after a pause before it is a fault (24 December 2026: one TLS handshake to the website timed out at 02:14 UTC,
the alarm went, and the next run an hour later was fine). Standard library only.

  python watch.py            checks the live addresses, exit 1 with one line per fault
"""
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

STALE_HOURS = 30
RUN_STALE_HOURS = 24      # a 00/12 UTC run is replaced some 20 h after its own time at the latest
PUBLISH_HOURS = 9.5       # a run is out 7.5-8 h after its own time; later than this is late
BUILDS = 'https://api.github.com/repos/HenrikHaell/fyr-forecast/actions/workflows/forecast.yml/runs?status=completed&per_page=8'
INDEX = 'https://data.seaqio.com/forecast/v1/index.json'
REACHABLE = [
    'https://data.seaqio.com/v1/manifest.json',
    'https://data.seaqio.com/v1/manifest.json.sig',
    'https://seaqio.com/fyr/',
    'https://seaqio.com/fyr/privacy.html',
]


def due_run(now):
    """The newest 00 or 12 UTC run that should be published by now."""
    at = (now - timedelta(hours=PUBLISH_HOURS)).replace(minute=0, second=0, microsecond=0)
    return at.replace(hour=12 if at.hour >= 12 else 0)


def build_fault(builds):
    """None unless the two newest finished builds both failed: then since when, and at which step. One failure alone
    is left to the next hourly try. `builds`: newest first, each {'conclusion', 'updated_at', 'step'}."""
    done = [b for b in builds if b.get('conclusion') in ('success', 'failure')]
    streak = 0
    while streak < len(done) and done[streak]['conclusion'] == 'failure':
        streak += 1
    if streak < 2:
        return None
    more = '' if streak < len(done) else ' or more'
    return (f"the forecast build has failed {streak}{more} times in a row since {done[streak - 1]['updated_at']}"
            f" at the step '{done[0].get('step') or 'unknown'}'")


def forecast_fault(index, now):
    """None when the published forecast is fresh, otherwise what is wrong with it."""
    try:
        made = datetime.fromisoformat(index['generatedAt'].replace('Z', '+00:00'))
    except (KeyError, TypeError, ValueError, AttributeError):
        return 'forecast index has no readable generatedAt'
    age = (now - made).total_seconds() / 3600
    if age >= STALE_HOURS:
        return f"forecast is {age:.0f} h old (run {index.get('run')}, published {index['generatedAt']})"
    try:
        run = datetime.strptime(str(index.get('run')), '%Y%m%d%H').replace(tzinfo=timezone.utc)
    except ValueError:
        run = None
    due = due_run(now)
    if run and run < due and (now - run).total_seconds() / 3600 < RUN_STALE_HOURS:
        out_by = due + timedelta(hours=PUBLISH_HOURS)
        return (f"forecast run {due:%Y%m%d%H} is late: it should have been out by {out_by:%H:%M} UTC"
                f" (published: run {index['run']}, {(now - run).total_seconds() / 3600:.0f} h old)")
    if run and (now - run).total_seconds() / 3600 >= RUN_STALE_HOURS:
        return f"forecast run {index['run']} is {(now - run).total_seconds() / 3600:.0f} h old: a newer run was missed"
    if not index.get('cells'):
        return f"forecast run {index.get('run')} lists no cells"
    return None


def fetch(url, limit=None):
    headers = {'User-Agent': 'fyr-watch'}
    if url.startswith('https://api.github.com/') and os.environ.get('GITHUB_TOKEN'):
        headers['Authorization'] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read(limit) if limit else response.read()


def patient(url, limit=None, tries=2, pause=20, read=fetch, sleep=time.sleep):
    """`fetch`, asked again after a pause when it does not answer: one timeout is not an address that is down."""
    for left in range(tries - 1, -1, -1):
        try:
            return read(url, limit)
        except Exception as error:  # noqa: BLE001 - whatever it was, the last try's error is the fault
            if not left:
                raise
            print(f'FYR_WATCH_NOTE {url}: {error}; asked again in {pause} s')
            sleep(pause)


def builds():
    """The newest finished forecast builds, newest first, the newest with the step it failed at."""
    runs = json.loads(fetch(BUILDS))['workflow_runs']
    out = [{'conclusion': r['conclusion'], 'updated_at': r['updated_at'], 'jobs': r['jobs_url']} for r in runs]
    if out and out[0]['conclusion'] == 'failure':
        steps = [s for j in json.loads(fetch(out[0]['jobs']))['jobs'] for s in j.get('steps', [])]
        out[0]['step'] = next((s['name'] for s in steps if s.get('conclusion') == 'failure'), None)
    return out


def main():
    faults = []
    try:
        fault = forecast_fault(json.loads(patient(INDEX)), datetime.now(timezone.utc))
        if fault:
            faults.append(fault)
    except Exception as error:  # noqa: BLE001 - any failure to read it is the fault
        faults.append(f'{INDEX}: {error}')
    try:
        fault = build_fault(builds())
        if fault:
            faults.append(fault)
    except Exception as error:  # noqa: BLE001 - GitHub's own API not answering is no fault of the forecast
        print(f'FYR_WATCH_NOTE builds not read: {error}')
    for url in REACHABLE:
        try:
            if not patient(url, 64):
                faults.append(f'{url}: empty')
        except Exception as error:  # noqa: BLE001
            faults.append(f'{url}: {error}')
    for fault in faults:
        print(f'FYR_WATCH_FAULT {fault}')
    if faults:
        return 1
    print('FYR_WATCH_OK')
    return 0


def selftest():
    now = datetime(2026, 11, 23, 0, 0, tzinfo=timezone.utc)
    assert forecast_fault({'run': 'r', 'generatedAt': '2026-11-22T19:46:08Z', 'cells': ['a']}, now) is None
    assert 'h old' in forecast_fault({'run': 'r', 'generatedAt': '2026-11-21T17:59:00Z', 'cells': ['a']}, now)
    assert forecast_fault({'run': 'r', 'generatedAt': '2026-11-21T18:01:00Z', 'cells': ['a']}, now) is None
    assert 'no cells' in forecast_fault({'run': 'r', 'generatedAt': '2026-11-22T19:46:08Z', 'cells': []}, now)
    assert forecast_fault({'run': '2026112212', 'generatedAt': '2026-11-22T20:10:00Z', 'cells': ['a']}, now) is None
    assert 'missed' in forecast_fault({'run': '2026112100', 'generatedAt': '2026-11-22T19:46:08Z', 'cells': ['a']}, now)
    assert 'generatedAt' in forecast_fault({}, now)
    assert 'generatedAt' in forecast_fault({'generatedAt': 7}, now)
    # Late: the 00 UTC run is out 7.5-8 h after midnight; at 09:29 it is not late yet, at 09:31 it is.
    old = {'run': '2026122112', 'generatedAt': '2026-12-21T19:32:11Z', 'cells': ['a']}
    at = lambda h, m: datetime(2026, 12, 22, h, m, tzinfo=timezone.utc)  # noqa: E731
    assert forecast_fault(old, at(9, 29)) is None
    assert '2026122200 is late' in forecast_fault(old, at(9, 31)) and 'by 09:30 UTC' in forecast_fault(old, at(9, 31))
    assert 'missed' in forecast_fault(old, at(12, 13))
    assert forecast_fault({'run': '2026122200', 'generatedAt': '2026-12-22T07:50:00Z', 'cells': ['a']}, at(21, 29)) is None
    assert '2026122212 is late' in forecast_fault({'run': '2026122200', 'generatedAt': '2026-12-22T07:50:00Z', 'cells': ['a']}, at(21, 31))
    assert due_run(at(9, 30)) == at(0, 0) and due_run(at(9, 29)) == datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
    # The build: one failure is left to the next try, two in a row is the alarm, with since when and the step.
    ok, bad = {'conclusion': 'success', 'updated_at': 'a'}, {'conclusion': 'failure', 'updated_at': 'b'}
    assert build_fault([]) is None and build_fault([ok, bad, bad]) is None and build_fault([bad, ok, bad]) is None
    two = build_fault([{**bad, 'step': 'Check against the source'}, {**bad, 'updated_at': '2026-12-22T07:23:28Z'}, ok])
    assert 'failed 2 times in a row since 2026-12-22T07:23:28Z' in two and "'Check against the source'" in two
    assert build_fault([bad, {'conclusion': 'cancelled', 'updated_at': 'c'}, bad, ok]).startswith('the forecast build has failed 2 times')
    assert '2 or more times' in build_fault([bad, bad])
    # An address that does not answer is asked once more: one timeout is no fault, two are, and the second error is the one told.
    def failing(times, calls):
        def read(url, limit):
            calls.append(url)
            if len(calls) <= times:
                raise OSError(f'timed out {len(calls)}')
            return b'x'
        return read
    calls, waits = [], []
    assert patient('u', 64, read=failing(1, calls), sleep=waits.append) == b'x' and len(calls) == 2 and waits == [20]
    calls, waits = [], []
    try:
        patient('u', 64, read=failing(2, calls), sleep=waits.append)
        raise AssertionError('two timeouts are a fault')
    except OSError as error:
        assert str(error) == 'timed out 2' and len(calls) == 2 and waits == [20]
    calls, waits = [], []
    assert patient('u', read=failing(0, calls), sleep=waits.append) == b'x' and len(calls) == 1 and waits == []
    print('FYR_WATCH_SELFTEST_OK')


if __name__ == '__main__':
    if sys.argv[1:] == ['selftest']:
        selftest()
    else:
        sys.exit(main())
