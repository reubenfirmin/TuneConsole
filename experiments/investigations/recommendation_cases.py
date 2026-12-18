"""Freeze three chronological, private evaluations from the Phase 1 audit."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from yt_playlist.rec import choice_attribution
from yt_playlist.rec.recap_metrics import SESSION_GAP
from . import recommendation_audit as audit


SOURCE = '2da316d3937305eee1af04cf23a3175866b112f3'
OBSERVATIONS = '7b6da5a80acfd394d4e114d1ffee10d5fdc677b06f4d91ff0b803fc4fa6296cb'
SPLITS = {'development': ('2026-11-16', '2026-12-06'),
          'validation': ('2026-12-06', '2026-12-16')}
CONFIRMATION = ('2026-12-17', '2027-01-16')


def subject(row):
    return row['account_id'], row['video_id'], row['playlist_ytm_id']


def menu_cases(decisions, grouped, counts):
    """One decision per menu. Keep follow-up playback out of the inputs."""
    seen = set()
    for decision, row in decisions:
        menu = decision['offer']
        counts['choices'] += 1
        if row['song_click']:
            counts['track_click'] += 1
        elif not row['comparable']:
            counts['insufficient_visible_or_late'] += 1
        elif row['menu'] in seen:
            counts['repeat'] += 1
        else:
            seen.add(row['menu'])
            shown = audit.visible_options(menu, decision['choice'], grouped[row['menu']])
            forecast = [oid for oid in menu['prediction'] if oid in shown] if row['rank'] else None
            if forecast is None:
                counts['no_forecast'] += 1
            yield dict(at=row['at'], surface=menu['format'], intent=row['intent'], episode=row['episode'],
                       menu=row['menu'], choice=row['choice'], displayed=shown, forecast=forecast,
                       selected=row['option'])


def preference_cases(plays, outcomes, bindings, counts):
    """Separate direct receipts from same-subject, closed-interval diagnostics."""
    by_subject = defaultdict(list)
    for event in outcomes:
        if event['kind'] == 'confirmed_rating':
            if event['rating_source'] not in ('api', 'action') or event['rating_action_id'] is None:
                continue
            counts['actions_' + event['rating_status']] += 1
        by_subject[subject(event)].append(event)
    owners = defaultdict(set)
    for play_id, links in bindings.items():
        for _, match in links:
            for action in [*match['likes'], *match.get('other_ratings', ())]:
                owners[action].add(play_id)
    clocks = Counter((p['account_id'], p['played_at']) for p in plays)
    next_start = {}
    rows = []
    for play in reversed(plays):
        account, video, playlist = subject(play)
        at, identity = play['played_at'], play['id']
        stop = next_start.get(account, float('inf'))
        next_start[account] = at
        if play['recording_id'] is None or account is None or not video or clocks[account, at] != 1:
            counts['ambiguous_or_missing_identity'] += 1
            continue
        events = by_subject[subject(play)]
        end = next((e for e in events if e['kind'] in ('track_exit', 'ended', 'bye')
                    and at < e['at'] < stop), None)
        direct, interval = [], []
        for event in events:
            if event['kind'] != 'confirmed_rating':
                continue
            action = event['rating_action_id']
            rating = dict(action=action, at=event['at'], status=event['rating_status'])
            if action in owners:
                if owners[action] == {identity} and len(bindings[identity]) == 1:
                    direct.append(rating)
                    counts['bound_' + rating['status']] += 1
            elif playlist and end and at < event['at'] < end['at']:
                interval.append(rating)
                counts['interval_' + rating['status']] += 1
        # Action lists preserve reversals. Empty lists never imply a negative.
        rows.append(dict(at=at, account=account, play=identity, recording=play['recording_id'],
                         video=video, playlist=playlist, bound=direct, interval_only=interval,
                         interval_exit=end['id'] if interval else None))
    return list(reversed(rows))


def continuity_cases(plays, bindings, counts):
    """Never bridge an intervening live play, another account or an episode boundary."""
    previous = {}
    clocks = Counter((p['account_id'], p['played_at']) for p in plays)
    for play in plays:
        account, _, playlist = subject(play)
        prior = previous.pop(account, None)
        links = bindings.get(play['id'], ())
        if (len(links) != 1 or play['recording_id'] is None or clocks[account, play['played_at']] != 1
                or not links[0][0]['episode']):
            counts['unbound_or_ambiguous'] += 1
            continue
        row, match = links[0]
        history = []
        if prior:
            last, origin, history = prior
            if play['played_at'] - last['played_at'] > SESSION_GAP:
                counts['session_gap'] += 1
                if row['song_click'] and match['start']:
                    counts['track_click_after_gap'] += 1
                history = []
            elif (last['playlist_ytm_id'] != playlist or origin['episode'] != row['episode']
                    or origin['surface'] != row['surface']):
                history = []
            elif row['choice'] == origin['choice']:
                if match['continuation'] and match['previous_at'] != last['played_at']:
                    counts['inconsistent_predecessor'] += 1
                    history = []
                else:
                    kind = 'continuation' if match['continuation'] else 'same_selection'
            elif match['start'] and last['played_at'] < row['at'] <= play['played_at']:
                kind = 'track_click' if row['song_click'] else 'new_selection'
            else:
                history = []
        if history:
            counts[kind] += 1
            yield dict(at=play['played_at'], account=account, episode=row['episode'],
                       decision_at=row['at'] if kind in ('track_click', 'new_selection') else None,
                       surface=row['surface'], history=history, target_play=play['id'],
                       target_recording=play['recording_id'], transition=kind, choice=row['choice'])
        else:
            counts['start_of_chain'] += 1
        history = [*history, dict(play=play['id'], recording=play['recording_id'], at=play['played_at'])]
        previous[account] = play, row, history[-8:]


def build_split(data, start, stop):
    # Filter before attribution so later withdrawals and confirmations cannot
    # change the earlier partition. Rebuild history from scratch at each split.
    menus = {m['id']: m for m in data['menus'] if start <= m['at'] < stop and m['observed_at'] < stop}
    events = [e for e in data['events'] if e['opportunity_id'] in menus
              and start <= e['at'] < stop and e['observed_at'] < stop]
    events = choice_attribution.observed_responses(events, stop)
    grouped = choice_attribution.by_offer(events)
    plays = sorted((p for p in data['plays'] if start <= p['played_at'] < stop),
                   key=lambda p: (p['played_at'], p['id']))
    outcomes = sorted((e for e in data['outcomes'] if start <= e['at'] < stop),
                      key=lambda e: (e['at'], e['id']))
    index = audit.playback_index(dict(plays=plays, outcomes=outcomes))
    subjects = {p['id']: subject(p) for p in plays}
    decisions, bindings = [], defaultdict(list)
    for decision in choice_attribution.actions(menus, events, data['horizon']):
        if decision['choice']['kind'] != 'choice':
            continue
        row = audit.choice_row(decision, grouped[decision['offer']['id']], index)
        row['surface'] = decision['offer']['format']
        decisions.append((decision, row))
        predecessors = {(*audit.playback_key(e['details']), e['at']): e['details'].get('start_at')
                        for e in decision['outcomes'] if e['details'].get('continuation')}
        for match in row['plays']:
            if match['continuation']:
                match['previous_at'] = predecessors.get((*subjects[match['play']], match['at']))
            bindings[match['play']].append((row, match))
    counts = {name: Counter() for name in ('menu', 'preference', 'continuity')}
    cases = dict(menu=list(menu_cases(decisions, grouped, counts['menu'])),
                 preference=preference_cases(plays, outcomes, bindings, counts['preference']),
                 continuity=list(continuity_cases(plays, bindings, counts['continuity'])))
    return cases, dict(live_plays=len(plays), issued=len(menus), coverage=counts)


def encode(value):
    return (json.dumps(value, sort_keys=True, allow_nan=False, separators=(',', ':')) + '\n').encode()


def freeze(source):
    raw = source.read_bytes()
    if sha256(raw).hexdigest() != OBSERVATIONS:
        raise ValueError('Expected the frozen Phase 1 reference observations')
    data = json.loads(raw)
    zone = ZoneInfo(data['timezone'])
    files = {}
    manifest = dict(source_revision=SOURCE, observations_sha256=OBSERVATIONS, timezone=data['timezone'],
                    horizon_seconds=data['horizon'], session_gap_seconds=SESSION_GAP,
                    seed=None, confirmation_reserved=CONFIRMATION,
                    scopes=dict(menu='visible selectable options at choice',
                                preference='identified exact live plays',
                                continuity='adjacent exact live plays in one episode'),
                    audit_sha256=sha256(Path(audit.__file__).read_bytes()).hexdigest(),
                    splits={}, generator_sha256=sha256(Path(__file__).read_bytes()).hexdigest())
    for name, dates in SPLITS.items():
        start, stop = [datetime.fromisoformat(d).replace(tzinfo=zone).timestamp() for d in dates]
        cases, stats = build_split(data, start, stop)
        stats.update(dates=dates, files={})
        for task, rows in cases.items():
            path = f'{name}-{task}.json'
            files[path] = encode(rows)
            stats['files'][path] = dict(rows=len(rows), sha256=sha256(files[path]).hexdigest())
        manifest['splits'][name] = stats
    files['manifest.json'] = encode(manifest)
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('observations', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--verify', action='store_true', help='Recompute and compare without writing')
    args = parser.parse_args()
    files = freeze(args.observations)
    if not args.verify:
        args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, content in files.items():
        path = args.output / name
        if args.verify:
            if path.read_bytes() != content:
                raise ValueError(f'Frozen file differs: {name}')
        else:
            with path.open('xb') as stream:
                stream.write(content)
    print(json.dumps(json.loads(files['manifest.json']), indent=2))


if __name__ == '__main__':
    main()
