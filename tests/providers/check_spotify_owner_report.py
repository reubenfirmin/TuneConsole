"""Explicit metadata-only audit of every row in the owner's failed-import CSV."""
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
from yt_playlist.controllers.spotify_library import _resolve_album, source_description
from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
from yt_playlist.providers import musicbrainz


ROOT = Path('/tmp/tuneconsole-1987-owner-import-20261204')
OUTPUT = ROOT / 'role-audit-2069'


def test_audit_every_downloaded_failure():
    evidence = json.loads((ROOT / 'installed-evidence.json').read_text())
    facts = json.loads(Path('/tmp/tuneconsole-dev-1987-evidence/source-metadata.json').read_text())
    source_rows, retained = {}, {}
    for transfer in evidence['transfers'].values():
        value = transfer['value']
        playlist = value.get('source') or {}
        for position, row in enumerate(playlist.get('tracks', ())):
            key = playlist['name'], row.get('uri')
            source_rows[key] = row
            if position < len(value.get('decisions', ())):
                retained[key] = value['decisions'][position]
    for playlist in evidence['job']['source']['playlists']:
        for row in playlist['tracks']:
            source_rows.setdefault((playlist['name'], row.get('uri')), row)

    tracks, albums = {}, {}
    for number, row in enumerate(evidence['failure_rows'], 1):
        if row['Type'] == 'Track':
            uri = 'spotify:track:' + row['Spotify URL'].rsplit('/', 1)[-1]
            source = source_rows[row['Playlist'], uri]
            if metadata := facts.get(uri):
                source = source_description(source, {
                    'title': metadata['current_title'],
                    'artists': [{'name': name} for name in metadata['current_artists']],
                    'duration_s': metadata['duration_s']})
            case = tracks.setdefault(uri, {'source': source, 'rows': [], 'retained': []})
            case['rows'].append({'csv_row': number, **row})
            case['retained'].append(retained.get((row['Playlist'], uri)))
        else:
            case = albums.setdefault(row['Spotify URL'], {
                'source': {'title': row['Title'], 'artist': row['Artist']}, 'rows': []})
            case['rows'].append({'csv_row': number, **row})
    assert len(tracks) == 163 and len(albums) == 32
    requests_root = OUTPUT / 'requests'
    requests_root.mkdir(parents=True, exist_ok=True)
    raw_root = OUTPUT / 'raw'
    raw_root.mkdir(exist_ok=True)
    destinations = OUTPUT / 'tracks'
    destinations.mkdir(exist_ok=True)
    album_destinations = OUTPUT / 'albums'
    album_destinations.mkdir(exist_ok=True)

    def audit(chunk):
        with requests.Session() as session:
            session.request = partial(session.request, timeout=(5, 15))
            sdk = YTMusic(requests_session=session)
            send = sdk._send_request

            def raw_request(endpoint, body, additionalParams=''):
                # Preserve raw credit roles before the SDK parses them. The
                # prior audit's parsed search cache has already lost pageType.
                key = json.dumps([endpoint, body, additionalParams], sort_keys=True)
                path = raw_root / (hashlib.sha256(key.encode()).hexdigest() + '.json')
                if path.exists():
                    return json.loads(path.read_text())['response']
                response = send(endpoint, body, additionalParams)
                path.write_text(json.dumps({'endpoint': endpoint, 'body': body,
                    'params': additionalParams, 'response': response}, ensure_ascii=False) + '\n')
                return response

            sdk._send_request = raw_request
            public = YouTubeMusicAccess(sdk)

            class Observed:
                def request(self, operation, *arguments, **options):
                    key = json.dumps([operation, arguments, options], sort_keys=True)
                    path = requests_root / (hashlib.sha256(key.encode()).hexdigest() + '.json')
                    if operation != 'search' and not path.exists():
                        previous = ROOT / 'requests' / path.name
                        if previous.exists():
                            path = previous
                    saved = json.loads(path.read_text()) if path.exists() else {}
                    if 'response' not in saved:
                        saved = {'operation': operation, 'arguments': arguments, 'options': options,
                                 'captured_at': datetime.now(timezone.utc).isoformat()}
                        try:
                            provider = musicbrainz if operation in (
                                'recording_candidates', 'recording_details', 'artist_details',
                                'release_details', 'linked_releases') else public
                            saved['response'] = getattr(provider, operation)(*arguments, **options)
                        except Exception as error:
                            saved['error'] = {'class': type(error).__name__, 'detail': str(error)[:800]}
                        path.write_text(json.dumps(saved, ensure_ascii=False, indent=2) + '\n')
                    if 'response' not in saved:
                        raise ValueError(saved['error'])
                    return saved['response']

                def search(self, query, filter, **options):
                    return self.request('search', query, filter=filter, **options)

                def get_album(self, browse):
                    return self.request('get_album', browse)

                def get_song(self, video):
                    return self.request('get_song', video)

                def recording_details(self, reference):
                    return self.request('recording_details', reference)

                def recording_candidates(self, title, artist, **options):
                    return self.request('recording_candidates', title, artist, **options)

                def artist_details(self, reference):
                    return self.request('artist_details', reference)

                def release_details(self, reference):
                    return self.request('release_details', reference)

                def linked_releases(self, url):
                    return self.request('linked_releases', url)

            client = Observed()
            matcher = RecordingMatcher(evidence['catalog_rows'], evidence['aliases'],
                                       retry=lambda call: call(), metadata=client)
            for kind, identity, case in chunk:
                directory = destinations if kind == 'Track' else album_destinations
                path = directory / (hashlib.sha256(identity.encode()).hexdigest() + '.json')
                # Recompute decisions against the current matcher; only raw
                # provider responses are reusable evidence between audit runs.
                outcome = {**case, 'identity': identity,
                           'checked_at': datetime.now(timezone.utc).isoformat()}
                if kind == 'Track':
                    outcome['decision'] = matcher.youtube(case['source'], client)
                    match = outcome['decision']['match']
                    if match:
                        try:
                            details = client.request('get_song', match['videoId'])
                            outcome['source_playability'] = details.get('playabilityStatus')
                            outcome['source_video_details'] = details.get('videoDetails')
                        except Exception as error:
                            outcome['source_lookup_error'] = str(error)[:800]
                    status = outcome['decision']['status']
                else:
                    try:
                        match, candidates = _resolve_album(client, case['source'])
                        outcome.update(match=match, candidates=candidates)
                        status = 'matched' if match else 'ambiguous' if sum(
                            candidate['confident'] for candidate in candidates) > 1 else 'unmatched'
                    except Exception as error:
                        outcome['error'] = str(error)[:800]
                        status = 'lookup_failed'
                    outcome['status'] = status
                path.write_text(json.dumps(outcome, ensure_ascii=False, indent=2) + '\n')
                print(kind, case['source']['title'], status, flush=True)

    work = [('Track', identity, case) for identity, case in tracks.items()] + [
            ('Album', identity, case) for identity, case in albums.items()]
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(audit, (work[::2], work[1::2])))
    results = []
    for kind, identity, case in work:
        directory = destinations if kind == 'Track' else album_destinations
        path = directory / (hashlib.sha256(identity.encode()).hexdigest() + '.json')
        results.append({'kind': kind, **json.loads(path.read_text())})
    covered = [row['csv_row'] for result in results for row in result['rows']]
    assert sorted(covered) == list(range(1, 201))
    summary = {'csv_sha256': evidence['csv_sha256'], 'covered_rows': len(covered),
               'unique_tracks': len(tracks), 'unique_albums': len(albums),
               'track_outcomes': dict(Counter(row['decision']['status'] for row in results if row['kind'] == 'Track')),
               'album_outcomes': dict(Counter(row['status'] for row in results if row['kind'] == 'Album')),
               'results': results}
    (OUTPUT / 'complete-audit.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n')
