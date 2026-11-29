#!/usr/bin/env python3
"""Build index.html from template.html + runs_data.json.

Also freezes a year-end snapshot at archive/<year>.html for every completed
year from ARCHIVE_FIRST_YEAR on, once the year is over (on or after Jan 2 of
the following year, so late Dec 31 uploads are captured). Snapshots are
written once and never overwritten by later builds.

    python3 build_dashboard.py                 # normal build (+ auto-freeze)
    python3 build_dashboard.py --freeze 2026   # freeze a year by hand (refuses
                                               # if the snapshot already exists)
"""
import argparse
import json
import os
import sys
from datetime import date

ARCHIVE_DIR = 'archive'
ARCHIVE_FIRST_YEAR = 2026
DATA_PLACEHOLDER = 'const RUNS_DATA_PLACEHOLDER = null;'
FROZEN_PLACEHOLDER = 'const FROZEN_YEAR = null;'


def render(template, data, frozen_year=None):
    for marker in (DATA_PLACEHOLDER, FROZEN_PLACEHOLDER):
        if template.count(marker) != 1:
            sys.exit(f'template.html must contain exactly one "{marker}"')
    out = template.replace(DATA_PLACEHOLDER, f'const RUNS = {json.dumps(data)};')
    if frozen_year:
        out = out.replace(FROZEN_PLACEHOLDER, f'const FROZEN_YEAR = {int(frozen_year)};')
    return out


def freeze(template, data, year):
    """Write archive/<year>.html exactly once. Returns True if written."""
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    path = os.path.join(ARCHIVE_DIR, f'{year}.html')
    try:
        # 'x' mode fails if the file exists — a snapshot is never overwritten.
        with open(path, 'x') as f:
            f.write(render(template, data, frozen_year=year))
    except FileExistsError:
        return False
    print(f'Froze {year} snapshot → {path}')
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--freeze', type=int, metavar='YEAR',
                        help='write archive/YEAR.html now (never overwrites)')
    args = parser.parse_args()

    with open('runs_data.json') as f:
        data = json.load(f)
    with open('template.html') as f:
        template = f.read()

    with open('index.html', 'w') as f:
        f.write(render(template, data))

    today = date.today()
    for year in range(ARCHIVE_FIRST_YEAR, today.year):
        if today >= date(year + 1, 1, 2):
            freeze(template, data, year)

    if args.freeze:
        if not freeze(template, data, args.freeze):
            sys.exit(f'{ARCHIVE_DIR}/{args.freeze}.html already exists — not overwriting')

    years = sorted((y for y in data if y.isdigit()), reverse=True)
    run_total = sum(len(data[y]) for y in years)
    print(
        f'Built index.html — '
        f'{run_total} runs ({", ".join(f"{y}: {len(data[y])}" for y in years)}), '
        f'{len(data.get("vo2max", []))} VO2max, '
        f'{len(data.get("rhr", []))} RHR, '
        f'{len(data.get("bodyBattery", []))} BB readings'
    )


if __name__ == '__main__':
    main()
