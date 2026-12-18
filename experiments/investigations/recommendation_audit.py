"""Audit recorded menu choices. Only read the library during capture."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, time
import hashlib
import json
from pathlib import Path
import sqlite3
from statistics import mean
from zoneinfo import ZoneInfo

from yt_playlist.core import album_choice_capture
from yt_playlist.core.history_policy import EXACT_TOLERANCE_S
from yt_playlist.library.listen_derive import classify_exit
from yt_playlist.rec import choice_attribution as attribution
from yt_playlist.rec.parameter_specs import SETTING_PREFIX, parameter_value
from .recurring_choice_live import audit as recurring_audit, frozen_ledger


def capture(database, since, until, timezone):
    """Freeze selected SQL facts and receipt-verified ledger observations in one read view."""
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        ledger = frozen_ledger(db, database)
        setting = db.execute('SELECT value FROM settings WHERE key=?',
                             (SETTING_PREFIX + 'choice_attribution_h',)).fetchone()
        hours = parameter_value('choice_attribution_h', setting[0] if setting else None)
        menus, events = [], []
        for kind, identity in sorted(ledger.references):
            if kind not in ('opportunity', 'response'):
                continue
            row = ledger.get(kind, identity)
            if row is None or row['id'] != identity:
                raise ValueError(f'Incomplete {kind} inventory. Retry with a consistent library.')
            if max(row['at'], row['observed_at']) >= until:
                continue
            if kind == 'response':
                events.append(row)
                continue
            if row['format'] not in ('radio', 'mixes', 'albums') or row['at'] < since:
                continue
            if row.get('album_pool'):
                pool = ledger.get('artifact', row['album_pool'])
                row['options'] = album_choice_capture.expand(row['options'], pool)
                row['pool_size'] = len(pool)
            fields = ('id', 'at', 'observed_at', 'episode_id', 'format', 'prediction', 'recurring',
                      'prediction_status', 'context_at', 'pool_size')
            options = [{k: option[k] for k in ('id', 'position', 'active', 'intent', 'score',
                                                'group_id', 'descriptor_id') if k in option}
                       for option in row['options']]
            menus.append({**{k: row[k] for k in fields if k in row}, 'options': options})
        ids = {menu['id'] for menu in menus}
        events = [e for e in events if e['opportunity_id'] in ids]
        plays = [dict(row) for row in db.execute("""
            SELECT id,account_id,video_id,playlist_ytm_id,recording_id,played_at
            FROM play_events p WHERE played_at>=? AND played_at<?
            AND EXISTS (SELECT 1 FROM play_event_sources s WHERE s.event_id=p.id AND s.source='live')
            ORDER BY played_at,id""", (since, until))]
        outcomes = [dict(row) for row in db.execute("""
            SELECT id,account_id,video_id,playlist_ytm_id,at,kind,position,duration,
                   capture_id,rating_status,rating_action_id,rating_source,rating_advance
            FROM player_events WHERE at>=? AND at<? AND
            (kind IN ('track_exit','ended','bye') OR rating_action_id IS NOT NULL)
            ORDER BY at,id""", (since, until))]
        if db.total_changes:
            raise RuntimeError('Expected a read-only connection')
    return dict(since=since, until=until, timezone=timezone, horizon=hours * 3600, menus=menus,
                events=events, plays=plays, outcomes=outcomes)


def playback_key(details):
    return (details.get('account_id'), details.get('video_id'), details.get('playlist'))


def playback_index(data):
    plays = defaultdict(list)
    for row in data['plays']:
        plays[row['account_id'], row['video_id'], row['playlist_ytm_id']].append(row)
    outcomes = {row['id']: row for row in data['outcomes']}
    ratings = {f"rating:{row['capture_id']}": row for row in outcomes.values()
               if row['capture_id'] and row['rating_action_id'] is not None
               and row['rating_source'] in ('api', 'action')}
    return plays, outcomes, ratings


def trace_playback(decision, index, tolerance=0):
    """Require one live onset per binding. A continuation is not another choice."""
    plays, outcomes, ratings = index
    matches = {}
    for event in decision['outcomes']:
        d = event['details']
        if event['kind'] not in ('start', 'experience') or d.get('kind') or not d.get('video_id'):
            continue
        subject = playback_key(d)
        key = (*subject, event['at'])
        rows = [p for p in plays.get(subject, ()) if p['played_at'] >= decision['choice']['at']
                and abs(p['played_at'] - event['at']) <= tolerance]
        if key in matches and event['kind'] != 'start':
            continue
        if subject[0] is not None and len(rows) == 1:
            play = rows[0]
            matches[key] = dict(play=play['id'], at=play['played_at'], recording=play['recording_id'],
                                start=event['kind'] == 'start',
                                continuation=bool(d.get('continuation')), exits=[], likes=[])
    for event in decision['outcomes']:
        d = event['details']
        key = (*playback_key(d), d.get('start_at'))
        if key not in matches or event['at'] < key[-1]:
            continue
        is_like = event['kind'] == 'save' and event['id'].startswith('rating:')
        rating = is_like or (event['kind'] == 'experience' and d.get('kind') == 'rating')
        raw = ratings.get(event['id']) if rating else outcomes.get(d.get('player_event_id'))
        if (not raw or raw['at'] != event['at'] or raw['at'] < matches[key]['at']
                or (raw['account_id'], raw['video_id'], raw['playlist_ytm_id']) != key[:3]):
            continue
        if rating:
            if raw['rating_status'] != d.get('rating_status', 'LIKE') or is_like != (raw['rating_status'] == 'LIKE'):
                continue
            field = 'likes' if is_like else 'other_ratings'
            matches[key].setdefault(field, []).append(raw['rating_action_id'])
        elif raw['kind'] == d.get('kind') and raw['kind'] in ('track_exit', 'ended', 'bye'):
            category = classify_exit(raw['position'], raw['duration'])
            if category == 'skip' and (raw['rating_advance'] or raw['kind'] != 'track_exit'):
                category = 'unknown'
            matches[key]['exits'].append((raw['id'], category))
    uses = Counter(match['play'] for match in matches.values())
    return [match for match in matches.values() if uses[match['play']] == 1]


def visible_options(menu, choice, events):
    visible = {oid for event in events if event['kind'] == 'visible'
               and not event['details'].get('panel_only') and event['at'] >= menu['at']
               and attribution.response_order(event) < attribution.response_order(choice)
               and event['observed_at'] <= choice['at'] for oid in event['visible']}
    return [str(o['id']) for o in sorted(menu['options'], key=lambda o: o['position'])
            if str(o['id']) in visible and not o.get('active')]


def choice_row(decision, events, index):
    menu, choice = decision['offer'], decision['choice']
    shown = visible_options(menu, choice, events)
    picked = choice['option_id']
    subtype = decision['option'].get('intent')
    # Both track and heading clicks can include recording_id. Only the former
    # supply a recording_key in RecordingRadioPlayback.select.
    song_click = subtype == 'direction' and any(
        choice['details'].get(k) is not None for k in ('recording_key', 'video_id'))
    timely = max(menu['observed_at'], menu.get('context_at') or menu['at']) <= choice['at']
    comparable = timely and picked in shown and len(shown) >= 2 and not song_click
    predicted = [oid for oid in menu['prediction'] or [] if oid in shown]
    rank = None
    if (comparable and menu['prediction_status'] == 'issued'
            and len(predicted) == len(shown) and set(predicted) == set(shown)):
        rank = predicted.index(picked) + 1
    early = [choice['at'] - e['at'] for e in events if e['kind'] == 'start' and e['at'] < choice['at']
             and e['option_id'] == picked and e['details'].get('choice_action_id') == choice['id']
             and choice['details'].get('episode_id') is not None
             and e['details'].get('episode_id') == choice['details'].get('episode_id')]
    return dict(menu=menu['id'], episode=choice['details'].get('episode_id') or menu['episode_id'],
                choice=choice['id'], at=choice['at'], start_before_choice_s=early,
                option=picked, intent=subtype, offered=len(menu['options']), visible=len(shown),
                position=shown.index(picked) + 1 if picked in shown else None, comparable=comparable,
                rank=rank, song_click=song_click,
                saved=any(e['kind'] == 'save' and e['details'].get('playlist_id') is not None
                          for e in decision['outcomes']),
                start=any(e['kind'] == 'start' for e in decision['outcomes']),
                plays=trace_playback(decision, index),
                nearby=trace_playback(decision, index, EXACT_TOLERANCE_S))


def ranking_baseline(choices, timezone):
    """Compare issued score order to display order, once per scorable menu."""
    first = {}
    for row in choices:
        if row['rank'] is not None:
            first.setdefault(row['menu'], row)
    daily = defaultdict(list)
    for row in first.values():
        day = datetime.fromtimestamp(row['at'], timezone).date().isoformat()
        daily[day].append(1 / row['rank'] - 1 / row['position'])
    if not daily:
        return None
    deltas = {k: mean(v) for k, v in daily.items()}
    return dict(menus=len(first), days=len(daily), score_first=sum(r['rank'] == 1 for r in first.values()),
                display_first=sum(r['position'] == 1 for r in first.values()),
                daily_reciprocal_rank_difference=deltas, average_difference=mean(deltas.values()))


def summarize(data, timezone):
    menus = {m['id']: m for m in data['menus']}
    events = attribution.observed_responses(data['events'], data['until'])
    by_menu = attribution.by_offer(events)
    index = playback_index(data)
    rows = defaultdict(list)
    for decision in attribution.actions(menus, events, data['horizon']):
        if decision['choice']['kind'] != 'choice':
            continue
        menu = decision['offer']
        rows[menu['format']].append(choice_row(decision, by_menu[menu['id']], index))
    summary = {}
    for surface in ('radio', 'mixes', 'albums'):
        issued = [m for m in menus.values() if m['format'] == surface]
        visible = [m for m in issued if any(e['kind'] == 'visible' and e['visible'] and e['at'] >= m['at']
                   and not e['details'].get('panel_only') for e in by_menu[m['id']])]
        choices = rows[surface]
        counts = Counter()
        days, episodes = defaultdict(set), defaultdict(set)
        for row in choices:
            plays = row['plays']
            outcome = any(p['exits'] or p['likes'] for p in plays)
            stages = dict(choices=True, seen=bool(row['position']), comparable=row['comparable'],
                          song_click=row['song_click'], saved=row['saved'],
                          predicted=bool(row['rank']), top=row['rank'] == 1, start=row['start'],
                          early_start=bool(row['start_before_choice_s']), nearby=bool(row['nearby']),
                          exact=bool(plays), exit=any(p['exits'] for p in plays),
                          like=any(p['likes'] for p in plays),
                          visible_outcome=bool(row['position']) and outcome,
                          predicted_outcome=bool(row['rank']) and outcome,
                          visible_start_outcome=bool(row['position']) and any(
                              p['start'] and (p['exits'] or p['likes']) for p in plays))
            for label, present in stages.items():
                counts[label] += int(present)
                if present:
                    days[label].add(datetime.fromtimestamp(row['at'], timezone).date().isoformat())
                    if row['episode'] is not None:
                        episodes[label].add(row['episode'])
        summary[surface] = dict(issued=len(issued), visible_menus=len(visible),
                                chosen_menus=len({r['menu'] for r in choices}), counts=counts,
                                baseline=ranking_baseline(choices, timezone),
                                days={k: len(v) for k, v in days.items()},
                                episodes={k: len(v) for k, v in episodes.items()})
    # Recurring context scores are a separate measurement from the overall menu forecast.
    class CapturedLedger:
        def records(self, kind):
            return {'opportunity': data['menus'], 'response': data['events']}[kind]

    recurring = recurring_audit(CapturedLedger(), data['until'], since=data['since'],
                                horizon=data['horizon'], timezone=data['timezone'])
    return dict(summary=summary, choices=rows, recurring=recurring)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, help='Read once, omit to replay saved inputs')
    parser.add_argument('--since', type=date.fromisoformat)
    parser.add_argument('--until', type=date.fromisoformat, help='Exclusive local date')
    parser.add_argument('--timezone', default='America/Costa_Rica')
    parser.add_argument('--output', type=Path, required=True, help='Private report directory')
    args = parser.parse_args()
    source = args.output / 'observations.json'
    if args.database:
        if not args.since or not args.until or args.since >= args.until:
            parser.error('Capture requires ordered --since and --until dates')
        args.output.mkdir(mode=0o700, parents=True, exist_ok=True)
        bounds = [datetime.combine(day, time.min, ZoneInfo(args.timezone)).timestamp()
                  for day in (args.since, args.until)]
        data = capture(args.database, *bounds, args.timezone)
        with source.open('x') as stream:
            json.dump(data, stream, sort_keys=True)
    frozen = source.read_bytes()
    data = json.loads(frozen)
    result = summarize(data, ZoneInfo(data['timezone']))
    result['sha256'] = hashlib.sha256(frozen).hexdigest()
    (args.output / 'audit.json').write_text(json.dumps(result, indent=2, sort_keys=True))
    print(json.dumps(result['summary'], indent=2))


if __name__ == '__main__':
    main()
