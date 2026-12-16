"""Personal listening portrait. Descriptive counts never become model training signals."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date as calendar_date, timedelta
import hashlib
import json
import math
import time

from yt_playlist.rec.listening_dates import day, midnight, timezone_name

SCHEMA = 2
FORMATS = ('mixes', 'albums', 'radio', 'liked', 'other')
FIELDS = ('plays', 'sightings', 'new_tracks', 'new_artists', 'artist_plays',
          'liked', 'rated', 'seconds', 'hearts', 'skulls', 'recent_discoveries', 'clears', 'skips',
          'discovery_tracks', 'discovery_artists')


def number(value):
    return type(value) in (int, float) and math.isfinite(value)


def document(value):
    try:
        result = json.loads(value or '{}')
        return result if isinstance(result, dict) else {}
    except (ValueError, TypeError):
        return {}


@dataclass(frozen=True)
class ListeningInputs:
    """Detached rows supplied in bounded batches by the query owner."""
    names: dict
    catalog: object
    radio_ids: object
    timezone: str
    mixes: object
    videos: dict
    player: object
    observations: object
    plays: object
    rating_actions: object
    feedback: object
    skips: object = ()
    worker_runs: object = ()


def calculate(facts, now):
    metadata = {}
    for batch in facts.catalog:
        metadata.update((row['identity_key'], {**row, 'artist': facts.names.get(str(row['artist_id']), row['artist'])})
                        for row in batch)
    radio_ids = set(facts.radio_ids)
    zone = timezone_name(facts.timezone)
    date_of = lambda at: day(at, zone)
    # Discovery begins when this installation runs its pools, even if nobody
    # listens or that first pass finds no candidates. Spotify/Takeout history
    # contains no such event and must never establish or move this date.
    starts = [row['started_at'] for row in facts.worker_runs
              if row['job'] == 'discovery' and row['status'] == 'completed'
              and row['started_at'] <= row['finished_at'] <= now]
    # Retained local pool output also proves that Discovery ran. Its writer
    # uses the local run's clock, not a provider's historical listening dates.
    # Keep that earlier evidence when the execution ledger began later.
    starts.extend(row['discovery_at'] for row in metadata.values()
                  if row.get('discovery_at') is not None and row['discovery_at'] <= now)
    discovery_at = min(starts, default=None)
    mixes = facts.mixes
    videos = facts.videos

    def format_of(playlist, album=False):
        if playlist in radio_ids:
            return 'radio'
        if album or (playlist or '').startswith('OLAK5uy_'):
            return 'albums'
        if playlist == 'LM':
            return 'liked'
        return 'mixes' if playlist in mixes else 'other'

    cells = defaultdict(lambda: dict.fromkeys(FIELDS, 0))

    def cell(date, key, format):
        meta = metadata.get(key, {})
        return cells[(date, meta.get('artist') or '', meta.get('genre') or '', format,
                      key or '', str(meta.get('artist_id') or ''))]

    # Only frozen start observations can establish the rating at the first
    # playback report. play_events.like_status changes on subsequent readouts.
    starts, contexts, previous = {}, {}, {}
    for batch in facts.player:
        for event in batch:
            identity = (event['account_id'], event['video_id'], event['playlist_ytm_id'])
            if event['kind'] == 'listen_start':
                starts[(*identity, event['at'])] = event
                contexts[identity] = event
                previous.pop(identity, None)
                continue
            position = event['position']
            if not number(position) or position < 0:
                if event['kind'] in ('ended', 'track_exit', 'bye'):
                    previous.pop(identity, None)
                    contexts.pop(identity, None)
                continue
            before = previous.get(identity)
            if before is not None:
                elapsed, progress = event['at'] - before['at'], position - before['position']
                # A seek, suspended tab or missing heartbeat does not establish
                # elapsed listening. Paused and muted intervals contribute zero.
                if (0 < elapsed <= 45 and 0 <= progress <= elapsed * 1.25 + 2
                        and not before['paused'] and not before['muted']):
                    key = videos.get(event['video_id'])
                    format = format_of(event['playlist_ytm_id'], contexts.get(identity, {}).get('is_album', False))
                    seconds = min(elapsed, progress)
                    # Split midnight intervals so date filters do not move time
                    # from the previous day into the next one.
                    boundary = midnight(event['at'], zone)
                    tail = min(elapsed, event['at'] - boundary)
                    cell(date_of(event['at']), key, format)['seconds'] += seconds * tail / elapsed
                    if tail < elapsed:
                        cell(date_of(before['at']), key, format)['seconds'] += seconds * (elapsed-tail) / elapsed
            previous[identity] = {'at': event['at'], 'position': position,
                'paused': (event['playback_state'] == 'paused' if event.get('playback_state') is not None else
                           False if event['kind'] == 'tick' else (before or {}).get('paused', False)),
                'muted': event.get('volume') == 0 if event['kind'] == 'volume' else
                    (before or {}).get('muted', False)}
            if event['kind'] in ('ended', 'track_exit', 'bye'):
                previous.pop(identity, None)
                contexts.pop(identity, None)

    # Earlier coarse evidence prevents an imported or live return being called a
    # discovery. Sightings remain separate units and never inflate exact plays.
    first_track, first_artist = {}, {}
    observations = []
    for batch in facts.observations:
        time.sleep(0)
        for row in batch:
            if row['day'] > date_of(now):
                continue
            observations.append(row)
            key = row['identity_key']
            first_track[key] = min(first_track.get(key, row['day']), row['day'])
            artist = metadata.get(key, {}).get('artist_id')
            if artist:
                first_artist[artist] = min(first_artist.get(artist, row['day']), row['day'])
    exact_days, discovered_tracks, discovered_artists = set(), set(), set()
    discovery_cohorts = {}
    subjects = defaultdict(lambda: {'days': set(), 'plays': 0, 'formats': set()})
    for batch in facts.plays:
        time.sleep(0)
        for play in batch:
            key, date = play['identity_key'], date_of(play['played_at'])
            identity = (play['account_id'], play['video_id'], play['playlist_ytm_id'])
            # Start captures share the play's timestamp; never borrow a later
            # replay's rating, another account's state or an unrelated playlist.
            start = starts.get((*identity, play['played_at']))
            if start is None:
                # The same play may gain its initially missing playlist later.
                # Its original account, video and clock still bind the snapshot.
                start = starts.get((play['account_id'], play['video_id'], None, play['played_at']), {})
            row = cell(date, key, format_of(play['playlist_ytm_id'], start.get('is_album', False)))
            row['plays'] += 1
            exact_days.add((key, date))
            if key not in discovered_tracks and date < first_track.get(key, '9999-12-31'):
                row['new_tracks'] += 1
                found = metadata.get(key, {}).get('discovery_at')
                if found is not None and found <= play['played_at']:
                    row['discovery_tracks'] += 1
                    discovery_cohorts[key] = {'first': date, 'repeats': defaultdict(int)}
            elif key in discovery_cohorts:
                discovery_cohorts[key]['repeats'][date] += 1
            discovered_tracks.add(key)
            first_track[key] = min(first_track.get(key, date), date)
            if (calendar_date.fromisoformat(date) - calendar_date.fromisoformat(first_track[key])).days < 28:
                row['recent_discoveries'] += 1
            subject = subjects[key]
            subject['days'].add(date)
            subject['plays'] += 1
            subject['formats'].add(format_of(play['playlist_ytm_id'], start.get('is_album', False)))
            artist = metadata.get(key, {}).get('artist_id')
            if artist:
                row['artist_plays'] += 1
                if artist not in discovered_artists and date < first_artist.get(artist, '9999-12-31'):
                    row['new_artists'] += 1
                    if row['discovery_tracks']:
                        row['discovery_artists'] += 1
                discovered_artists.add(artist)
                first_artist[artist] = min(first_artist.get(artist, date), date)
            rating = start.get('rating_status')
            if rating in ('LIKE', 'DISLIKE', 'INDIFFERENT'):
                row['rated'] += 1
                row['liked'] += rating == 'LIKE'
    seen_days = set(exact_days)
    for row in observations:
        signature = (row['identity_key'], row['day'])
        if signature not in seen_days:
            cell(row['day'], row['identity_key'], 'other')['sightings'] += 1
            seen_days.add(signature)
    # Keep confirmed hearts and skulls as dated actions. An unrate only counts
    # while it remains unrated: clearing a rating on the way to another rating
    # must not inflate the chart. The append-only event history stays intact.
    unrates = {}
    for batch in facts.rating_actions:
        time.sleep(0)
        for row in batch:
            key = row['identity_key']
            if key not in metadata:
                continue
            subject = (row['account_id'], key)
            if row['status'] == 'INDIFFERENT':
                unrates[subject] = row
            else:
                unrates.pop(subject, None)
                kind = 'hearts' if row['status'] == 'LIKE' else 'skulls'
                cell(date_of(row['at']), key, 'other')[kind] += 1
    for (_, key), row in unrates.items():
        if (row.get('current_status') in ('LIKE', 'DISLIKE')
                and row['at'] <= row['current_at'] <= now):
            continue
        cell(date_of(row['at']), key, 'other')['clears'] += 1
    for event in facts.skips:
        key = event['key']
        if key in metadata:
            cell(date_of(event['at']), key, 'other')['skips'] += 1
    retained = {'hearts': 0, 'skulls': 0}
    rating_genres = defaultdict(lambda: {'hearts': 0, 'skulls': 0})
    for batch in facts.feedback:
        for row in batch:
            kind = 'hearts' if row['kind'] == 'like' else 'skulls'
            retained[kind] += 1
            rating_genres[metadata.get(row['item_key'], {}).get('genre') or ''][kind] += 1
    # Imported ratings have no reliable action date. Only count their present
    # genre distribution, and keep the detached summary bounded.
    ordered_genres = sorted(rating_genres.items(), key=lambda item: (-sum(item[1].values()), item[0]))
    retained['genres'] = [{'name': name, **counts} for name, counts in ordered_genres[:19]]
    if len(ordered_genres) > 19:
        retained['genres'].append({'name': 'Other genres / untagged', 'combined': True,
            **{kind: sum(counts[kind] for _, counts in ordered_genres[19:]) for kind in ('hearts', 'skulls')}})
    retained['known_genre_hearts'] = sum(counts['hearts'] for name, counts in rating_genres.items() if name)
    retained['hearted_genres'] = sum(bool(name and counts['hearts']) for name, counts in rating_genres.items())
    leading = max((name for name in rating_genres if name), key=lambda name: (rating_genres[name]['hearts'], name), default=None)
    retained['leading_hearted_genre'] = {'name': leading, 'hearts': rating_genres[leading]['hearts']} if leading else None
    rows = [[*key[:4], *[round(values[field], 2) for field in FIELDS], *key[4:]]
            for key, values in sorted(cells.items())]
    # Discovery means an app-sourced song whose first listen followed its
    # discovery. Earlier listening/import evidence prevents a rediscovery from
    # becoming an introduction. Later graduation never removes that history.
    for key, cohort in discovery_cohorts.items():
        first = cohort['first']
        age = (calendar_date.fromisoformat(date_of(now))-calendar_date.fromisoformat(first)).days
        metadata[key]['cohort'] = {'first': first, 'age': age,
            'repeats': [[(calendar_date.fromisoformat(d)-calendar_date.fromisoformat(first)).days, count]
                        for d, count in sorted(cohort['repeats'].items())]}
    return {'schema': SCHEMA, 'built_at': now, 'today': date_of(now), 'timezone': zone,
        'discovery_start': date_of(discovery_at) if discovery_at is not None else None,
        'columns': ['day', 'artist', 'genre', 'format', *FIELDS, 'track', 'artist_id'], 'rows': rows,
        'catalog': metadata, 'retained': retained, 'first_seen': first_track,
        'subjects': {key: {**value, 'days': sorted(value['days']), 'formats': sorted(value['formats'])}
                     for key, value in subjects.items()}}


def feedback_chart(payload):
    """Prepare the existing Hearts and skulls chart with the Home edition."""
    fields = ('plays', 'liked', 'rated', 'hearts', 'skulls', 'clears')
    total = dict.fromkeys(fields, 0)
    today = calendar_date.fromisoformat(payload['today'])
    rows = [dict(zip(payload['columns'], row)) for row in payload['rows']
            if row[0] <= payload['today']]
    known = [row['day'] for row in rows if row.get('rated', 0)]
    actions = [row['day'] for row in rows
               if row.get('hearts', 0) or row.get('skulls', 0) or row.get('clears', 0)]
    # Imported listens and missing start snapshots cannot establish the rating
    # chart's calendar. A ratings-only installation can still show its actions.
    first = calendar_date.fromisoformat(min(known or actions, default=payload['today']))
    rows = [row for row in rows if row['day'] >= first.isoformat()]
    span = (today - first).days + 1
    period = 'month' if span > 1260 else 'week' if span > 180 else 'day'

    def bucket(value):
        if period == 'month':
            return value.replace(day=1)
        return value - timedelta(days=value.weekday()) if period == 'week' else value

    bins = defaultdict(lambda: dict.fromkeys(fields, 0))
    for row in rows:
        cell = bins[bucket(calendar_date.fromisoformat(row['day']))]
        for field in fields:
            value = row.get('rated', 0) if field == 'plays' else row.get(field, 0)
            total[field] += value
            cell[field] += value
    series, cursor = [], bucket(first)
    while cursor <= today:
        series.append({'day': cursor.isoformat(), **bins[cursor]})
        if period == 'month':
            cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
        else:
            cursor += timedelta(days=7 if period == 'week' else 1)
    return {'available': bool(total['rated'] or total['hearts'] or total['skulls'] or total['clears']),
            'total': total, 'series': series, 'period': period}


def partition(payload):
    """Content-addressed, bounded partitions; the compact manifest has no history rows."""
    # Charts use only discovery cohorts. Full song metadata belongs to the
    # Home edition calculation and is not sent with the chart partitions.
    cohorts = {key: {'cohort': value['cohort']} for key, value in payload['catalog'].items()
               if 'cohort' in value}
    cohort_entries = {}
    prefix = (f'{{"schema":{json.dumps(SCHEMA, separators=(",", ":"), allow_nan=False)},'
              f'"columns":{json.dumps(payload["columns"], separators=(",", ":"), allow_nan=False)},"rows":[')
    chunks, refs = {}, []
    pending_rows, pending_catalog = [], []
    pending_bytes, pending_keys = 0, set()
    first_day = last_day = None

    def flush():
        nonlocal first_day, last_day
        if not pending_rows:
            return
        encoded = f'{prefix}{",".join(pending_rows)}],"catalog":{{{",".join(pending_catalog)}}}}}'
        encoded_bytes = encoded.encode()
        key = hashlib.sha256(encoded_bytes).hexdigest()[:24]
        chunks[key] = encoded
        refs.append({'key': key, 'from': first_day, 'until': last_day, 'bytes': len(encoded_bytes)})
        pending_rows.clear()
        pending_catalog.clear()
        first_day = last_day = None

    for row in payload['rows']:
        key = row[-2]
        row_json = json.dumps(row, separators=(',', ':'), allow_nan=False)
        size = len(row_json.encode()) + 1
        catalog_entry = None
        if key not in pending_keys:
            if key in cohorts:
                catalog_entry = cohort_entries.get(key)
                if catalog_entry is None:
                    encoded_entry = (json.dumps(key, separators=(',', ':'), allow_nan=False) + ':'
                                     + json.dumps(cohorts[key], separators=(',', ':'), allow_nan=False))
                    catalog_entry = (encoded_entry, len(encoded_entry.encode()) + 1)
                    cohort_entries[key] = catalog_entry
                size += catalog_entry[1]
            else:
                size += len(key.encode()) + 6
        if pending_rows and (row[0][:7] != first_day[:7] or pending_bytes + size > 480*1024):
            flush()
            pending_bytes, pending_keys = 0, set()
            if key in cohorts and catalog_entry is None:
                catalog_entry = cohort_entries[key]
        if first_day is None:
            first_day = row[0]
        last_day = row[0]
        pending_rows.append(row_json)
        pending_bytes += size
        if key not in pending_keys:
            pending_keys.add(key)
            if catalog_entry is not None:
                pending_catalog.append(catalog_entry[0])
    flush()
    return chunks, {key: payload[key] for key in ('schema', 'built_at', 'today', 'timezone', 'columns', 'retained', 'discovery_start')} | {
        'chunks': refs, 'available': bool(payload['rows']),
        'generation': hashlib.sha256(''.join(chunks).encode()).hexdigest()[:24]}
