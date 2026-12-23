#!/usr/bin/env python3
import argparse
import os
import sys
import json
import base64
import time
from datetime import date, datetime, timedelta
from dotenv import load_dotenv
import garth
from garth.auth_tokens import OAuth1Token, OAuth2Token

import routes

load_dotenv()

TOKEN_DIR = os.path.expanduser('~/.garth')
ACTIVITIES_URL = '/activitylist-service/activities/search/activities'
DATA_FILE = 'runs_data.json'
FIRST_YEAR = 2025                      # earliest year to sync; later years are picked up automatically
DEFAULT_START = date(FIRST_YEAR, 1, 1)
OVERLAP_DAYS = 5
# Garmin's intraday body-battery endpoint only retains roughly the last 4-5
# calendar months (older months come back with empty value arrays), so only
# ask for recent months and never let a fetch erase days we already stored.
BB_INTRADAY_MONTHS = 6


def sync_years(today=None):
    """Every calendar year from FIRST_YEAR through the current year, as strings."""
    today = today or date.today()
    return [str(y) for y in range(FIRST_YEAR, today.year + 1)]


def first_monday_on_or_after(d):
    return d + timedelta(days=(7 - d.weekday()) % 7)

# Garmin "Cardio" workouts (functional workouts, indoor soccer, ...) — logged with
# no distance. Stored separately so the dashboard can show cardio days.
CARDIO_TYPE_KEYS = {'cardio', 'indoor_cardio', 'hiit'}

RUNNING_TYPE_KEYS = {
    'running', 'indoor_running', 'trail_running',
    'treadmill_running', 'virtual_running', 'ultra_run',
    'track_running', 'road_running',
}


def _check_and_arm_oauth2():
    """Verify OAuth2 token expiry and block mid-run refresh attempts.

    Must be called immediately after loading tokens.  Exits with a clear
    message if the token is already expired; prints a warning if it expires
    within 7 days; patches refresh_oauth2() so any accidental call from
    garth internals aborts the run rather than hitting the rate-limited
    exchange endpoint.
    """
    oauth2 = garth.client.oauth2_token
    if not oauth2:
        sys.exit(
            'No OAuth2 token — run export_tokens.py locally and update '
            'GARMIN_TOKENSTORE secret'
        )

    now = time.time()
    expires_str = datetime.fromtimestamp(oauth2.expires_at).strftime('%Y-%m-%d')

    if oauth2.expires_at < now:
        sys.exit(
            f'Token expired on {expires_str} — run export_tokens.py locally '
            'and update GARMIN_TOKENSTORE secret'
        )

    days_left = (oauth2.expires_at - now) / 86400
    # Garmin's access token only lasts ~1 day and refresh_token.py renews it before
    # every sync, so a freshly refreshed token always has well over 6 hours left.
    # Warn only when that did not happen (refresh failed or was skipped).
    if days_left < 0.25:
        print(
            f'WARNING: Garmin token expires {expires_str} ({days_left:.2f} days) and was not '
            'refreshed — check refresh_token.py output above; if it keeps failing, run '
            'export_tokens.py (does a fresh login)'
        )
    else:
        print(f'Token valid until {expires_str} ({days_left:.1f} days remaining)')

    # Block any path that would call sso.exchange() from GitHub Actions IPs.
    def _refresh_blocked():
        sys.exit(
            'Token refresh attempted mid-run — run export_tokens.py locally '
            'and update GARMIN_TOKENSTORE secret'
        )

    garth.client.refresh_oauth2 = _refresh_blocked


def authenticate():
    email = os.getenv('GARMIN_EMAIL')
    password = os.getenv('GARMIN_PASSWORD')
    tokenstore_b64 = os.getenv('GARMIN_TOKENSTORE', '').strip()

    if tokenstore_b64:
        try:
            decoded = json.loads(base64.b64decode(tokenstore_b64))
            if isinstance(decoded, list):
                # Old format exported by garth.client.dumps(): [oauth1, oauth2]
                print('NOTE: Old token format — re-run export_tokens.py to export only OAuth2')
                oauth2_dict = decoded[1]
            else:
                # New format: just the OAuth2 dict
                oauth2_dict = decoded

            oauth2 = OAuth2Token(**oauth2_dict)
            # A dummy OAuth1 satisfies garth's internal assertion without
            # enabling the real exchange/refresh path (which we block below).
            dummy_oauth1 = OAuth1Token(oauth_token='disabled', oauth_token_secret='disabled')
            garth.client.configure(oauth1_token=dummy_oauth1, oauth2_token=oauth2)
            _check_and_arm_oauth2()
            print('Authenticated via GARMIN_TOKENSTORE (no token exchange)')
            return
        except SystemExit:
            raise
        except Exception as exc:
            print(f'GARMIN_TOKENSTORE load failed: {exc}')

    if os.path.isdir(TOKEN_DIR):
        try:
            garth.resume(TOKEN_DIR)
            _check_and_arm_oauth2()
            print(f'Authenticated via cached tokens at {TOKEN_DIR}')
            return
        except SystemExit:
            raise
        except Exception as exc:
            print(f'Cached token load failed: {exc}')

    for attempt in range(1, 5):
        try:
            print(f'Logging in as {email} (attempt {attempt})...')
            garth.login(email, password)
            garth.save(TOKEN_DIR)
            _check_and_arm_oauth2()
            print(f'Login successful; tokens saved to {TOKEN_DIR}')
            return
        except SystemExit:
            raise
        except Exception as exc:
            if '429' in str(exc) and attempt < 4:
                wait = 30 * attempt
                print(f'Rate-limited, waiting {wait}s...')
                time.sleep(wait)
            else:
                raise


# ── Activities ────────────────────────────────────────────────────────────────

def get_activities_by_date(start_date, end_date):
    activities = []
    start = 0
    limit = 20
    while True:
        page = garth.connectapi(ACTIVITIES_URL, params={
            'startDate': start_date,
            'endDate': end_date,
            'start': str(start),
            'limit': str(limit),
        })
        if not page:
            break
        activities.extend(page)
        start += limit
    return activities


def pace_spm_to_decimal(seconds_per_meter):
    if not seconds_per_meter or seconds_per_meter <= 0:
        return None
    return round(seconds_per_meter * 1609.344 / 60, 2)


def speed_to_pace(speed_ms):
    if not speed_ms or speed_ms <= 0:
        return None
    return round((1609.344 / speed_ms) / 60, 2)


def parse_activity(act):
    type_key = (act.get('activityType') or {}).get('typeKey', '').lower()
    if type_key not in RUNNING_TYPE_KEYS:
        return None

    start_time = act.get('startTimeLocal', '')
    date_str = start_time[:10] if start_time else None

    dist_m = act.get('distance') or 0
    miles = round(dist_m / 1609.344, 2)

    avg_pace_raw = act.get('avgPace')
    if avg_pace_raw and avg_pace_raw > 0:
        pace = pace_spm_to_decimal(avg_pace_raw)
    else:
        pace = speed_to_pace(act.get('averageSpeed') or 0)

    hr_raw = act.get('averageHR')
    hr = int(hr_raw) if hr_raw else None

    title = act.get('activityName', '')
    soccer = bool(pace and pace > 14.0)

    return {
        'id': act.get('activityId'),
        'date': date_str,
        'miles': miles,
        'pace': pace,
        'hr': hr,
        'title': title,
        'soccer': soccer,
    }


def is_indoor_soccer(start_time):
    """Indoor soccer is logged as Garmin Cardio. It is played on weekday nights
    (6pm or later) or Sunday mornings; every other cardio session is a workout."""
    t = datetime.fromisoformat(start_time[:19])
    if t.weekday() == 6:
        return t.hour < 12
    return t.weekday() < 5 and t.hour >= 18


def parse_cardio(act):
    type_key = (act.get('activityType') or {}).get('typeKey', '').lower()
    if type_key not in CARDIO_TYPE_KEYS:
        return None
    start_time = act.get('startTimeLocal', '')
    if not start_time:
        return None
    hr_raw = act.get('averageHR')
    return {
        'id': act.get('activityId'),
        'date': start_time[:10],
        'minutes': round((act.get('duration') or 0) / 60.0, 1),
        'hr': int(hr_raw) if hr_raw else None,
        'title': act.get('activityName', ''),
        'indoorSoccer': is_indoor_soccer(start_time),
    }


# ── VO2 Max ───────────────────────────────────────────────────────────────────

def fetch_vo2max():
    """Always fetches the full FIRST_YEAR-01-01 → today range.

    The weekly maxmet endpoint resamples its bucket boundaries based on the
    queried date range — a short window returns different (and fewer)
    calendarDates than the full range does, not a subset of the same dates.
    So this can't be fetched incrementally; it's cheap (one HTTP call) and
    always fully replaces the existing vo2max list rather than being merged.
    """
    today = date.today().isoformat()
    data = garth.connectapi(
        f'/metrics-service/metrics/maxmet/weekly/{DEFAULT_START.isoformat()}/{today}'
    )
    result = []
    for entry in (data or []):
        g = entry.get('generic') or {}
        d = g.get('calendarDate')
        v = g.get('vo2MaxPreciseValue')
        if d and v is not None:
            result.append({'date': d, 'vo2max': v, 'fitnessAge': g.get('fitnessAge')})
    if result:
        print(f'  vo2max: {len(result)} weekly readings ({result[0]["date"]} → {result[-1]["date"]})')
    else:
        print('  vo2max: 0 readings')
    return result


# ── Resting HR ────────────────────────────────────────────────────────────────

def _year_ranges(start_date, end_date):
    """Split [start_date, end_date] into per-calendar-year (start, end) pairs."""
    ranges = []
    d = start_date
    while d <= end_date:
        year_end = min(date(d.year, 12, 31), end_date)
        ranges.append((d.isoformat(), year_end.isoformat()))
        d = date(d.year + 1, 1, 1)
    return ranges


def fetch_rhr(start_date=None):
    """Bulk-fetch daily RHR via userstats endpoint (1 call per calendar year touched)."""
    username = garth.client.username
    today = date.today()
    result = []

    for start, end in _year_ranges(start_date or DEFAULT_START, today):
        try:
            r = garth.connectapi(f'/userstats-service/wellness/daily/{username}',
                                 params={'fromDate': start, 'untilDate': end})
            entries = (r.get('allMetrics', {}).get('metricsMap', {})
                       .get('WELLNESS_RESTING_HEART_RATE', []))
            for e in entries:
                if e.get('value') is not None:
                    result.append({'date': e['calendarDate'], 'rhr': int(e['value'])})
        except Exception as exc:
            print(f'  RHR fetch error ({start}): {exc}')

    result.sort(key=lambda x: x['date'])
    if result:
        print(f'  rhr: {len(result)} daily readings ({result[0]["date"]} → {result[-1]["date"]})')
    else:
        print('  rhr: 0 readings')
    return result


# ── Body Battery ──────────────────────────────────────────────────────────────

def _month_ranges(start_d, end_d):
    """Split [start_d, end_d] into per-calendar-month (start, end) ISO pairs."""
    import calendar
    ranges = []
    d = date(start_d.year, start_d.month, 1)
    while d <= end_d:
        last = date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
        ranges.append((max(d, start_d).isoformat(), min(last, end_d).isoformat()))
        d = last + timedelta(days=1)
    return ranges


def fetch_body_battery(start_date=None):
    """Fetch daily body-battery data for every year from start_date → today.

    - charged + drained: userstats bulk endpoint, one call per calendar year.
      This endpoint keeps full history, so every year gets charged data.
    - peak + drawdown: intraday reports/daily endpoint, month by month
      (~31-day range limit). Garmin only retains about the last 4-5 months
      here; older months return days with empty value arrays, which are
      skipped. Those days are NOT deleted from runs_data.json — the caller
      merges field by field (see merge_by_date), so peak/drawdown captured
      while Garmin still had it are kept permanently.
    """
    username = garth.client.username
    today_d  = date.today()
    start    = start_date or DEFAULT_START
    by_date  = {}

    def entry(ds):
        return by_date.setdefault(ds, {'date': ds, 'peak': None, 'drawdown': None,
                                       'charged': None, 'drained': None})

    # 1) charged / drained — full history, every year
    for y_start, y_end in _year_ranges(start, today_d):
        try:
            r = garth.connectapi(
                f'/userstats-service/wellness/daily/{username}',
                params={'fromDate': y_start, 'untilDate': y_end},
            )
            metrics = (r or {}).get('allMetrics', {}).get('metricsMap', {})
            n = 0
            for e in metrics.get('WELLNESS_BODYBATTERY_CHARGED', []):
                if e.get('value') is not None:
                    entry(e['calendarDate'])['charged'] = int(round(e['value'])); n += 1
            for e in metrics.get('WELLNESS_BODYBATTERY_DRAINED', []):
                if e.get('value') is not None:
                    entry(e['calendarDate'])['drained'] = int(round(e['value']))
            print(f'  bodyBattery {y_start[:4]}: {n} days charged from userstats')
        except Exception as exc:
            print(f'  BB userstats fetch error ({y_start}): {exc}')

    # 2) peak / drawdown — intraday, recent months only (Garmin retention)
    window_start = (today_d.replace(day=1) - timedelta(days=31 * (BB_INTRADAY_MONTHS - 1))).replace(day=1)
    intraday_start = max(start, window_start)
    got = skipped = 0
    for m_start, m_end in _month_ranges(intraday_start, today_d):
        try:
            data = garth.connectapi(
                '/wellness-service/wellness/bodyBattery/reports/daily',
                params={'startDate': m_start, 'endDate': m_end},
            )
        except Exception as exc:
            print(f'  BB intraday fetch error ({m_start}): {exc}')
            continue
        for day in (data or []):
            vals   = day.get('bodyBatteryValuesArray') or []
            levels = [v[1] for v in vals if v and v[1] is not None]
            if len(levels) < 2:
                skipped += 1
                continue
            peak       = max(levels)
            after_peak = levels[levels.index(peak):]
            e = entry(day['date'])
            e['peak']     = peak
            e['drawdown'] = peak - min(after_peak)
            if day.get('charged') is not None:
                e['charged'] = day.get('charged')
            got += 1
    print(f'  bodyBattery intraday ({intraday_start} → {today_d}): {got} days'
          + (f' ({skipped} skipped — no intraday levels retained by Garmin)' if skipped else ''))

    start_iso = start.isoformat()
    result = sorted((e for e in by_date.values() if e['date'] >= start_iso),
                    key=lambda x: x['date'])
    print(f'  bodyBattery total: {len(result)} days')
    return result


# ── Training load / status ───────────────────────────────────────────────────

_STATUS_MAP = {
    0: 'Unknown', 1: 'Peaking', 2: 'Productive',
    3: 'Maintaining', 4: 'Maintaining', 5: 'Recovery',
    6: 'Unproductive', 7: 'Overreaching',
}
_TREND_MAP = {1: 'Improving', 2: 'Stable', 3: 'Declining'}


def fetch_training_load(start_monday=None):
    """Poll trainingstatus/aggregated for every Monday from start_monday
    (default: first Monday of FIRST_YEAR) → today.
    start_monday must already be Monday-aligned (see main()).
    """
    today   = date.today()
    result  = []
    errors  = []

    d = start_monday or first_monday_on_or_after(DEFAULT_START)
    while d <= today:
        ds = d.isoformat()
        try:
            r = garth.connectapi(
                f'/metrics-service/metrics/trainingstatus/aggregated/{ds}'
            )
            load_data = (
                (r.get('mostRecentTrainingStatus') or {})
                .get('latestTrainingStatusData') or {}
            )
            if not load_data:
                errors.append(ds)
                d += timedelta(weeks=1)
                continue
            entry = list(load_data.values())[0]
            result.append({
                'date':        entry.get('calendarDate', ds),
                'load':        entry.get('weeklyTrainingLoad'),
                'tunnelMin':   entry.get('loadTunnelMin'),
                'tunnelMax':   entry.get('loadTunnelMax'),
                'status':      _STATUS_MAP.get(entry.get('trainingStatus'), 'Unknown'),
                'fitnessTrend': _TREND_MAP.get(entry.get('fitnessTrend'), 'Stable'),
            })
        except Exception as exc:
            errors.append(ds)
        d += timedelta(weeks=1)

    print(f'  trainingLoad: {len(result)} weekly records'
          + (f', {len(errors)} errors ({errors[:3]})' if errors else ''))
    return result


# ── Race predictions ──────────────────────────────────────────────────────────

def _secs_to_time(total_seconds):
    if not total_seconds:
        return None
    s = int(total_seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f'{h}:{m:02d}:{sec:02d}' if h else f'{m}:{sec:02d}'


def fetch_race_predictions():
    username = garth.client.username
    data = garth.connectapi(
        f'/metrics-service/metrics/racepredictions/latest/{username}'
    )
    if not data:
        return {}
    preds = {
        '5k':       _secs_to_time(data.get('time5K')),
        '10k':      _secs_to_time(data.get('time10K')),
        'half':     _secs_to_time(data.get('timeHalfMarathon')),
        'marathon': _secs_to_time(data.get('timeMarathon')),
    }
    print(f'  racePredictions: {preds}')
    return preds


RACE_KEYS = ('time5K', 'time10K', 'timeHalfMarathon', 'timeMarathon')


def fetch_race_prediction_history(start_date=None):
    """Daily race-prediction history (finish times in seconds) from start_date → today.

    The daily endpoint rejects ranges over a year, so this makes one call
    per calendar year touched.
    """
    username = garth.client.username
    result = []
    for start, end in _year_ranges(start_date or DEFAULT_START, date.today()):
        try:
            data = garth.connectapi(
                f'/metrics-service/metrics/racepredictions/daily/{username}',
                params={'fromCalendarDate': start, 'toCalendarDate': end},
            )
        except Exception as exc:
            print(f'  race prediction history fetch error ({start}): {exc}')
            continue
        for e in (data or []):
            d = e.get('calendarDate')
            if d and any(e.get(k) for k in RACE_KEYS):
                result.append({'date': d, **{k: e.get(k) for k in RACE_KEYS}})
    result.sort(key=lambda x: x['date'])
    if result:
        print(f'  racePredictionHistory: {len(result)} daily readings ({result[0]["date"]} → {result[-1]["date"]})')
    else:
        print('  racePredictionHistory: 0 readings')
    return result


# ── Incremental sync helpers ──────────────────────────────────────────────────

def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        '--full', action='store_true',
        help=f'Full historical re-fetch ({DEFAULT_START} → today). Runs and VO2 are '
             'replaced; health metrics are merged so history Garmin no longer '
             'serves (e.g. old intraday body battery) is kept. Default: incremental sync, fetching only from 5 days before '
             'the most recent existing data point forward to today.',
    )
    return parser.parse_args()


def load_existing_data():
    if not os.path.exists(DATA_FILE):
        return None
    with open(DATA_FILE) as f:
        return json.load(f)


def most_recent_start(entries):
    """Most recent date in entries, minus an overlap window, for incremental fetch."""
    if not entries:
        return DEFAULT_START
    most_recent = date.fromisoformat(max(e['date'] for e in entries))
    return most_recent - timedelta(days=OVERLAP_DAYS)


def merge_by_date(existing_list, new_list):
    """Field-level merge keyed by date.

    Freshly fetched non-null values win; a null or missing value never erases
    what is already stored, and dates absent from the new fetch are kept.
    This is what stops the daily full sync from wiping body-battery
    peak/drawdown days once Garmin's intraday retention window moves past them.
    """
    merged = {e['date']: dict(e) for e in existing_list if e.get('date')}
    for e in new_list:
        cur = merged.setdefault(e['date'], {'date': e['date']})
        for k, v in e.items():
            if v is not None or k not in cur:
                cur[k] = v
    return sorted(merged.values(), key=lambda e: e['date'])


def run_years(data):
    return sorted((k for k in data if k.isdigit()), reverse=True)


def merge_runs(existing_by_year, new_by_year, cutoff_date):
    """Drop existing runs >= cutoff_date (in every year), add new ones, re-sort descending."""
    cutoff = cutoff_date.isoformat()
    merged = {}
    years = set(run_years(existing_by_year)) | set(new_by_year) | set(sync_years())
    for year in sorted(years, reverse=True):
        kept = [r for r in existing_by_year.get(year, []) if r['date'] < cutoff]
        combined = kept + new_by_year.get(year, [])
        combined.sort(key=lambda r: r['date'], reverse=True)
        merged[year] = combined
    return merged


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    args = parse_args()
    started = time.time()
    authenticate()

    # Loaded even for --full: health metrics are merged into what we already
    # have so history Garmin no longer serves is never lost.
    previous = load_existing_data() or {}
    existing = None if args.full else (previous or None)
    full_mode = args.full or existing is None
    today = date.today()
    years = sync_years(today)

    if full_mode:
        print('FULL sync' + (' (--full)' if args.full else ' (no existing runs_data.json)')
              + f' — years {years[0]}–{years[-1]}')
        runs_start = rhr_start = bb_start = rp_start = DEFAULT_START
        tl_start = first_monday_on_or_after(DEFAULT_START)
    else:
        print('INCREMENTAL sync')
        all_runs = [r for y in run_years(existing) for r in existing[y]]
        most_recent_run_date = max((e['date'] for e in all_runs), default=None)
        runs_start = most_recent_start(all_runs)
        print(f'  most recent stored run: {most_recent_run_date or "(none)"} — '
              f'fetching runs from {runs_start} (= most recent - {OVERLAP_DAYS}d overlap) '
              f'through {today}')
        rhr_start  = most_recent_start(existing.get('rhr', []))
        bb_start   = most_recent_start(existing.get('bodyBattery', []))
        rp_start   = most_recent_start(existing.get('racePredictionHistory', []))
        tl_recent  = most_recent_start(existing.get('trainingLoad', []))
        tl_start   = max(tl_recent - timedelta(days=tl_recent.weekday()),
                         first_monday_on_or_after(DEFAULT_START))

    # ── Activities ──
    new_runs_by_year = {y: [] for y in years}
    seen_ids = set()
    new_cardio = []
    type_tally = {}
    router = routes.Router(previous, lambda aid: garth.connectapi(
        f'/activity-service/activity/{aid}/details',
        params={'maxChartSize': 1, 'maxPolylineSize': routes.MAX_POINTS}) or {})

    def add_activities(activities):
        for act in activities:
            tk = (act.get('activityType') or {}).get('typeKey', '?').lower()
            type_tally[tk] = type_tally.get(tk, 0) + 1
            cardio = parse_cardio(act)
            if cardio is not None:
                cid = cardio.pop('id')
                if ('c', cid) not in seen_ids:
                    seen_ids.add(('c', cid))
                    new_cardio.append(cardio)
                continue
            parsed = parse_activity(act)
            if parsed is None or not parsed['date']:
                continue
            act_id = parsed.pop('id')
            if act_id in seen_ids:
                continue
            seen_ids.add(act_id)
            router.label(act, parsed)
            new_runs_by_year.setdefault(parsed['date'][:4], []).append(parsed)

    if full_mode:
        for year in years:
            activities = get_activities_by_date(f'{year}-01-01', f'{year}-12-31')
            print(f'  {year}: fetched {len(activities)} activities from Garmin')
            add_activities(activities)
            print(f'  {year}: {len(new_runs_by_year[year])} running activities kept')
        result = {}
        for year in sorted(new_runs_by_year, reverse=True):
            result[year] = sorted(new_runs_by_year[year], key=lambda r: r['date'], reverse=True)
    else:
        activities = get_activities_by_date(runs_start.isoformat(), today.isoformat())
        print(f'  fetched {len(activities)} activities from Garmin ({runs_start} → {today})')
        add_activities(activities)
        result = merge_runs(existing, new_runs_by_year, runs_start)
    router.save()

    # Cardio days: full sync replaces the list (unless Garmin returned none, in
    # which case keep what we had); incremental drops the overlap window and re-adds.
    print('  activity types seen: ' + ', '.join(f'{k}={v}' for k, v in sorted(type_tally.items())))
    prev_cardio = previous.get('cardio', [])
    if full_mode:
        if new_cardio or not prev_cardio:
            result['cardio'] = sorted(new_cardio, key=lambda c: c['date'])
        else:
            print('  WARNING: no cardio activities found (type keys: '
                  + ', '.join(sorted(CARDIO_TYPE_KEYS)) + ') — keeping previously stored cardio')
            result['cardio'] = prev_cardio
    else:
        kept = [c for c in prev_cardio if c['date'] < runs_start.isoformat()]
        result['cardio'] = sorted(kept + new_cardio, key=lambda c: c['date'])

    # ── Other metrics ──
    # vo2max is always fully replaced (see fetch_vo2max docstring for why).
    new_vo2max       = fetch_vo2max()
    new_rhr          = fetch_rhr(None if full_mode else rhr_start)
    new_bodyBattery  = fetch_body_battery(None if full_mode else bb_start)
    new_trainingLoad = fetch_training_load(None if full_mode else tl_start)

    result['vo2max']       = new_vo2max or previous.get('vo2max', [])
    result['rhr']          = merge_by_date(previous.get('rhr', []), new_rhr)
    result['bodyBattery']  = merge_by_date(previous.get('bodyBattery', []), new_bodyBattery)
    result['trainingLoad'] = merge_by_date(previous.get('trainingLoad', []), new_trainingLoad)

    result['racePredictions'] = fetch_race_predictions() or previous.get('racePredictions', {})
    result['racePredictionHistory'] = merge_by_date(
        previous.get('racePredictionHistory', []),
        fetch_race_prediction_history(None if full_mode else rp_start))
    result['syncedAt'] = datetime.now().astimezone().isoformat(timespec='seconds')

    tmp = DATA_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(result, f, indent=2)
    os.replace(tmp, DATA_FILE)

    ry = run_years(result)
    run_total = sum(len(result[y]) for y in ry)
    elapsed = time.time() - started
    print(f'\nSaved to {DATA_FILE} ({elapsed:.1f}s):')
    print(f'  runs:        {run_total}  (' + ', '.join(f'{len(result[y])} in {y}' for y in ry) + ')')
    print(f'  cardio:      {len(result["cardio"])} activities')
    print(f'  vo2max:      {len(result["vo2max"])} weekly readings')
    print(f'  rhr:         {len(result["rhr"])} daily readings')
    print(f'  bodyBattery:  {len(result["bodyBattery"])} daily readings')
    print(f'  trainingLoad: {len(result["trainingLoad"])} weekly readings')
    print(f'  racePreds:    {result["racePredictions"]}')
    print(f'  racePredHist: {len(result["racePredictionHistory"])} daily readings')


if __name__ == '__main__':
    main()
