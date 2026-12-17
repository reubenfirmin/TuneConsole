"""Audit song outcomes and deliberate returns in the inspected Phase 1 window."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from yt_playlist.core import collection_files
from .recommendation_audit import summarize
from .recommendation_baseline import MANIFEST, checked
from .recommendation_cases import encode, subject


def supplement(database, data):
    """Read only the matching historical window. Reject changed play identities."""
    bounds = data['since'], data['until']
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        current = {p['id']: p for p in db.execute("""
            SELECT p.* FROM play_events p JOIN play_event_sources s ON s.event_id=p.id
            WHERE s.source='live' AND p.played_at>=? AND p.played_at<?""", bounds)}
        starts = defaultdict(list)
        for row in db.execute("""
                SELECT account_id,video_id,playlist_ytm_id,at,rating_status FROM player_events
                WHERE kind='listen_start' AND at>=? AND at<?""", bounds):
            starts[subject(row), row['at']].append(row['rating_status'])
        facts = {}
        for play in data['plays']:
            row = current.get(play['id'])
            if row is None or any(row[key] != value for key, value in play.items()):
                raise ValueError('Play identity differs from the frozen audit')
            statuses = starts[subject(play), play['played_at']]
            facts[str(play['id'])] = dict(generated=row['is_generated'],
                                         initial=statuses[0] if len(statuses) == 1 else None)
        sessions = {}
        for row in db.execute("""
                SELECT id,recovery_filename,recovery_digest,recovery_bytes FROM radio_sessions
                WHERE updated_at>=? AND updated_at<? ORDER BY id""", bounds):
            state = collection_files.read(row['recovery_filename'], row['recovery_digest'],
                                          row['recovery_bytes'], kind='radio-session', owner=row['id'])
            sessions[row['id']] = dict(start=state.get('started_at'), journal='journal' in state,
                replays=sum(e['kind'] == 'replay' and e.get('at') is not None and bounds[0] <= e['at'] < bounds[1]
                            for e in state.get('journal', ())))
    return dict(plays=facts, sessions=sessions)


def returns(plays, links, facts, until, horizon):
    """Count each recording once per account. Start with its first linked exposure."""
    history = defaultdict(list)
    for play in plays:
        if play['recording_id'] is not None and play['account_id'] is not None:
            history[play['account_id'], play['recording_id']].append(play)
    counts = Counter()
    for sequence in history.values():
        first = next((p for p in sequence if p['id'] in links), None)
        if first is None:
            continue
        at = first['played_at']
        if at + horizon > until:
            counts['insufficient_followup'] += 1
            continue
        counts['eligible'] += 1
        origin = links[first['id']][0]
        signals = set()
        for play in sequence:
            if not at < play['played_at'] < at + horizon:
                continue
            signals.add('repeated')
            if facts[str(play['id'])]['generated'] == 0:
                signals.add('outside_generated')
            if play['id'] not in links:
                continue
            row, match = links[play['id']]
            if (row['intent'] == 'seed' and match['start'] and row['option'] == play['video_id']
                    and row['position'] and row['menu'] != origin['menu']
                    and row['episode'] != origin['episode'] and at < row['at'] <= play['played_at']):
                signals.add('explicit_new_seed')
        counts.update(signals)
    return counts


def evaluate(data, extra, preference):
    choices = summarize(data, ZoneInfo(data['timezone']))['choices']
    assignments = defaultdict(list)
    for rows in choices.values():
        for row in rows:
            for match in row['plays']:
                assignments[match['play']].append((row, match))
    links = {pid: matches[0] for pid, matches in assignments.items() if len(matches) == 1}
    facts, sessions = extra['plays'], extra['sessions']
    ratings, initial, liked_initial = Counter(), Counter(), Counter()
    for row in preference:
        if row['play'] not in links:
            continue
        status = facts[str(row['play'])]['initial'] or 'unknown'
        initial[status] += 1
        for evidence in ('bound', 'interval_only'):
            for event in row[evidence]:
                ratings[evidence + '_' + event['status']] += 1
                if evidence == 'bound' and event['status'] == 'LIKE':
                    liked_initial[status] += 1
    clocks = Counter()
    for row in choices['radio']:
        for delay in row['start_before_choice_s']:
            admission = sessions.get(row['episode'], {}).get('start')
            clocks['early'] += 1
            if admission is not None:
                clocks['before_admission' if row['at'] - delay < admission else 'during_launch'] += 1
    return dict(linked_plays=len(links), ratings=ratings, initial=initial, liked_initial=liked_initial,
                clocks=clocks, sessions=len(sessions), journals=sum(s['journal'] for s in sessions.values()),
                replay_requests=sum(s['replays'] for s in sessions.values()),
                returns={days: returns(data['plays'], links, facts, data['until'], days * 86400)
                         for days in (1, 7)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('observations', type=Path)
    parser.add_argument('cases', type=Path)
    parser.add_argument('supplement', type=Path, help='Private file inside the audit directory')
    parser.add_argument('--database', type=Path, help='Capture once, omit to replay')
    args = parser.parse_args()
    manifest = checked(args.cases / 'manifest.json', MANIFEST)
    data = checked(args.observations, manifest['observations_sha256'])
    preference = []
    for name, split in manifest['splits'].items():
        filename = name + '-preference.json'
        preference.extend(checked(args.cases / filename, split['files'][filename]['sha256']))
    if args.database:
        content = encode(supplement(args.database, data))
        with args.supplement.open('xb') as stream:
            stream.write(content)
    raw = args.supplement.read_bytes()
    print(json.dumps(dict(sha256=sha256(raw).hexdigest(), **evaluate(data, json.loads(raw), preference)),
                     sort_keys=True, indent=2))


if __name__ == '__main__':
    main()
