"""Fill uncaptured retrieval evidence for #1987; no audio or provider writes.

Run explicitly. Inputs are retained private-catalog/source captures, so this
diagnostic does not claim to observe the installed worker or a live import.
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
from pathlib import Path

import requests
from ytmusicapi import YTMusic

from yt_playlist.controllers.recording_matching import RecordingMatcher
from yt_playlist.controllers.spotify_library import source_description
from yt_playlist.providers import musicbrainz


ROOT = Path('/tmp/tuneconsole-1987-current-workload')
DECISIONS = ROOT / 'complete-credits'


def test_complete_prior_uncaptured_retrieval_workload():
    previous = json.loads(Path('/tmp/tuneconsole-1987-playlist-simulation/production-retrieval.json').read_text())
    facts = json.loads(Path('/tmp/tuneconsole-dev-1987-evidence/source-metadata.json').read_text())
    catalog = json.loads(Path('/tmp/tuneconsole-1987-exhaustive-inputs/test-0001/spotify-catalog-inputs.json').read_text())
    descriptions = [description for row in catalog for description in (
        row, {**row, 'title': row.get('orig_title') or row['title'],
              'artist': row.get('orig_artist') or row['artist']})]
    cases = {}
    for row in previous:
        if row['decision']['match']:
            continue
        source = row['source']
        metadata = facts.get(source.get('uri'))
        metadata = ({'title': metadata['current_title'],
                     'artists': [{'name': name} for name in metadata['current_artists']],
                     'duration_s': metadata['duration_s']} if metadata else None)
        source = source_description(source, metadata)
        case = cases.setdefault(source['uri'], {'source': source, 'playlists': []})
        case['playlists'].append(row['playlist'])
    assert len(previous) == 1247
    assert sum(len(case['playlists']) for case in cases.values()) == 112
    DECISIONS.mkdir(parents=True, exist_ok=True)
    requests_root = ROOT / 'requests'
    requests_root.mkdir(exist_ok=True)

    def chunk(rows):
        with requests.Session() as session:
            session.request = partial(session.request, timeout=(5, 15))
            public = YTMusic(requests_session=session)
            matcher = RecordingMatcher(descriptions, retry=lambda call: call())

            class Observed:
                def request(self, operation, *arguments, **options):
                    key = json.dumps([operation, arguments, options], sort_keys=True)
                    path = requests_root / (hashlib.sha256(key.encode()).hexdigest() + '.json')
                    if path.exists():
                        saved = json.loads(path.read_text())
                        if 'response' in saved:
                            return saved['response']
                    saved = {'operation': operation, 'arguments': arguments, 'options': options,
                             'captured_at': datetime.now(timezone.utc).isoformat()}
                    try:
                        saved['response'] = getattr(public, operation)(*arguments, **options)
                        return saved['response']
                    except Exception as error:
                        saved['error'] = {'class': type(error).__name__, 'detail': str(error)[:600]}
                        raise
                    finally:
                        path.write_text(json.dumps(saved, indent=2, ensure_ascii=False) + '\n')

                def search(self, query, filter, **options):
                    return self.request('search', query, filter=filter, **options)

                def get_album(self, browse):
                    return self.request('get_album', browse)

            client = Observed()
            for case in rows:
                key = hashlib.sha256(case['source']['uri'].encode()).hexdigest()
                destination = DECISIONS / (key + '.json')
                if destination.exists():
                    continue
                decision = matcher.youtube(case['source'], client)
                observed = {**case, 'decision': decision,
                            'checked_at': datetime.now(timezone.utc).isoformat()}
                destination.write_text(json.dumps(observed, indent=2, ensure_ascii=False) + '\n')
                print(case['source']['title'], decision['status'], flush=True)

    rows = list(cases.values())
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(chunk, (rows[::2], rows[1::2])))
    observed = [json.loads((DECISIONS / (hashlib.sha256(case['source']['uri'].encode()).hexdigest() + '.json')).read_text())
                for case in rows]
    summary = {'catalog_rows': len(catalog), 'previous_total_occurrences': len(previous),
               'checked_unique_descriptions': len(observed),
               'checked_occurrences': sum(len(row['playlists']) for row in observed),
               'unique_outcomes': dict(Counter(row['decision']['status'] for row in observed)),
               'occurrence_outcomes': dict(Counter(row['decision']['status']
                   for row in observed for _ in row['playlists'])),
               'scope': 'Captured catalog; fresh public metadata on first run, retained responses on resume',
               'results': observed}
    (DECISIONS / 'summary.json').write_text(json.dumps(summary, indent=2, ensure_ascii=False) + '\n')
    assert summary['checked_occurrences'] == 112
    assert all(row['decision']['status'] in {'matched', 'ambiguous', 'unmatched', 'unavailable', 'lookup_failed'}
               for row in observed)


def test_replay_captured_workload_after_upload_description_fix():
    baseline = json.loads((DECISIONS / 'summary.json').read_text())
    catalog = json.loads(Path('/tmp/tuneconsole-1987-exhaustive-inputs/test-0001/spotify-catalog-inputs.json').read_text())
    descriptions = [description for row in catalog for description in (
        row, {**row, 'title': row.get('orig_title') or row['title'],
              'artist': row.get('orig_artist') or row['artist']})]
    requested, uncaptured = [], []

    class Captured:
        def request(self, operation, *arguments, **options):
            key = json.dumps([operation, arguments, options], sort_keys=True)
            path = ROOT / 'requests' / (hashlib.sha256(key.encode()).hexdigest() + '.json')
            requested.append(key)
            if not path.exists():
                uncaptured.append(key)
                raise ValueError('Uncaptured request is not a provider miss')
            saved = json.loads(path.read_text())
            if 'response' not in saved:
                raise ValueError(saved['error'])
            return saved['response']

        def search(self, query, filter, **options):
            return self.request('search', query, filter=filter, **options)

        def get_album(self, browse):
            return self.request('get_album', browse)

    matcher = RecordingMatcher(descriptions, retry=lambda call: call())
    observed = []
    for row in baseline['results']:
        decision = matcher.youtube(row['source'], Captured())
        observed.append({**row, 'before': row['decision'], 'decision': decision})
    summary = {'scope': 'Exact successful public metadata responses from the completed baseline; no network',
               'checked_unique_descriptions': len(observed), 'checked_occurrences': baseline['checked_occurrences'],
               'unique_outcomes': dict(Counter(row['decision']['status'] for row in observed)),
               'occurrence_outcomes': dict(Counter(row['decision']['status']
                   for row in observed for _ in row['playlists'])),
               'uncaptured_requests': uncaptured, 'requested': requested, 'results': observed}
    (DECISIONS / 'replay-after-upload-description.json').write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + '\n')
    assert not uncaptured
    assert len(observed) == 102
    assert all(row['decision']['match'] for row in observed if row['before']['match'])


def test_current_catalog_reader_and_aliases_with_retained_and_fresh_metadata():
    baseline = json.loads((DECISIONS / 'summary.json').read_text())
    catalog = json.loads(Path('/tmp/tuneconsole-1987-current-matcher-inputs.json').read_text())
    fresh = []
    attempted = set()
    session = requests.Session()
    session.request = partial(session.request, timeout=(5, 15))
    public = YTMusic(requests_session=session)

    class Captured:
        def request(self, operation, *arguments, **options):
            key = json.dumps([operation, arguments, options], sort_keys=True)
            path = ROOT / 'requests' / (hashlib.sha256(key.encode()).hexdigest() + '.json')
            saved = json.loads(path.read_text()) if path.exists() else {}
            if 'response' not in saved and key not in attempted:
                attempted.add(key)
                fresh.append(key)
                saved = {'operation': operation, 'arguments': arguments, 'options': options,
                         'captured_at': datetime.now(timezone.utc).isoformat()}
                try:
                    provider = musicbrainz if operation in ('recording_details', 'artist_details') else public
                    saved['response'] = getattr(provider, operation)(*arguments, **options)
                except Exception as error:
                    saved['error'] = {'class': type(error).__name__, 'detail': str(error)[:600]}
                path.write_text(json.dumps(saved, indent=2, ensure_ascii=False) + '\n')
            if 'response' not in saved:
                raise ValueError(saved['error'])
            return saved['response']

        def search(self, query, filter, **options):
            return self.request('search', query, filter=filter, **options)

        def get_album(self, browse):
            return self.request('get_album', browse)

        def recording_details(self, reference):
            return self.request('recording_details', reference)

        def artist_details(self, reference):
            return self.request('artist_details', reference)

    client = Captured()
    matcher = RecordingMatcher(catalog['rows'], catalog['aliases'], retry=lambda call: call(), metadata=client)
    try:
        results = [{**row, 'decision': matcher.youtube(row['source'], client)} for row in baseline['results']]
    finally:
        session.close()
    summary = {'scope': catalog['access'], 'catalog_captured_at': catalog['captured_at'],
        'catalog_descriptions': len(catalog['rows']), 'artist_alias_keys': len(catalog['aliases']),
        'fresh_metadata_requests': sorted(set(fresh)), 'results': results,
        'unique_outcomes': dict(Counter(row['decision']['status'] for row in results)),
        'occurrence_outcomes': dict(Counter(row['decision']['status'] for row in results for _ in row['playlists']))}
    (DECISIONS / 'current-catalog-and-aliases.json').write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + '\n')
    assert len(results) == 102
    assert all(row['decision']['match'] is None for row in results
               if row['source']['uri'] == 'spotify:track:3zI9627N2ApWZYNOyEapMl')
