"""Replay issued scores against display positions on frozen visible menus."""

import argparse
from collections import defaultdict
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from statistics import mean
from zoneinfo import ZoneInfo

from .recommendation_audit import ranking_baseline


MANIFEST = 'b3528dd30b6e48d4903747a8793f78e248364e309789b1c526e622793e159f0d'


def checked(path, digest):
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != digest:
        raise ValueError(f'Unexpected input digest for {path.name}')
    return json.loads(raw)


def compare(rows, offers, zone):
    """Keep missing forecasts out of both rankings. Display order breaks score ties."""
    paired, seen = [], set()
    for row in rows:
        shown, forecast = row['displayed'], row['forecast']
        selected = row['selected']
        if row['menu'] in seen or len(set(shown)) != len(shown) or selected not in shown or len(shown) < 2:
            raise ValueError('Invalid or repeated visible menu')
        seen.add(row['menu'])
        if forecast is None:
            continue
        options = {str(o['id']): o for o in offers[row['menu']]['options']}
        if (sorted(shown, key=lambda x: options[x]['position']) != shown
                or sorted(shown, key=lambda x: -options[x]['score']) != forecast):
            raise ValueError('Frozen order differs from recorded alternatives or scores')
        paired.append(dict(menu=row['menu'], at=row['at'], position=shown.index(selected) + 1,
                           rank=forecast.index(selected) + 1,
                           forecast_by_display_position=[shown.index(x) + 1 for x in forecast]))

    result = dict(comparable=len(rows), missing_forecast=len(rows) - len(paired),
                  ranking=ranking_baseline(paired, zone), retrieval_misses=None, pairs=paired)
    if not paired:
        return result
    daily = defaultdict(list)
    for pair in paired:
        daily[datetime.fromtimestamp(pair['at'], zone).date()].append(pair)
    ranking = result['ranking']
    for field in ('rank', 'position'):
        ranking[field + '_daily_mrr'] = mean(mean(1 / p[field] for p in day) for day in daily.values())
    differences = ranking['daily_reciprocal_rank_difference']
    ranking['omit_one_day'] = {day: mean(v for d, v in differences.items() if d != day)
                               for day in differences} if len(differences) > 1 else None
    ranking['higher_by_score'] = sum(p['rank'] < p['position'] for p in paired)
    ranking['lower_by_score'] = sum(p['rank'] > p['position'] for p in paired)
    return result


def replay(observations, cases):
    manifest = checked(cases / 'manifest.json', MANIFEST)
    data = checked(observations, manifest['observations_sha256'])
    offers = {m['id']: m for m in data['menus']}
    zone = ZoneInfo(manifest['timezone'])
    result = {}
    for split, metadata in manifest['splits'].items():
        name = split + '-menu.json'
        rows = checked(cases / name, metadata['files'][name]['sha256'])
        groups = defaultdict(list)
        for row in rows:
            key = row['intent'] if row['surface'] == 'radio' else row['surface']
            groups[key].append(row)
        result[split] = {key: compare(groups[key], offers, zone)
                         for key in ('seed', 'direction', 'mixes', 'albums')}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('observations', type=Path)
    parser.add_argument('cases', type=Path)
    parser.add_argument('--pairs', action='store_true', help='Include private menu IDs and orderings')
    args = parser.parse_args()
    result = replay(args.observations, args.cases)
    if not args.pairs:
        for split in result.values():
            for group in split.values():
                del group['pairs']
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
