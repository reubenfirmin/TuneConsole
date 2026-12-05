"""Explicit metadata-only investigation of every #1987 failed Spotify match.

Uses public YouTube metadata without credentials, audio, playback or library writes.
Captures are retained outside pytest's disposable fixtures for offline diagnosis.
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
import json
from pathlib import Path
import re

import requests
from ytmusicapi import YTMusic

from yt_playlist.controllers import spotify_library as spotify
from yt_playlist.core import recording_matching
from yt_playlist.util.matching import fuzzy_ratio, normalize, track_artist


INPUTS = Path('/tmp/tuneconsole-1987-final-diagnosis/test-0001')
OUTPUT = Path('/tmp/tuneconsole-1987-replay')


def _safe(row):
    return {key: row[key] for key in (
        'videoId', 'browseId', 'title', 'artists', 'album', 'duration', 'duration_seconds',
        'year', 'isAvailable', 'available', 'videoType', 'resultType') if key in row}


def _scores(source, result):
    title, artist = result.get('title') or '', track_artist(result)
    values = {
        'combined': fuzzy_ratio(normalize(source['title'] + ' ' + source['artist']),
                                normalize(title + ' ' + artist)),
        'title': fuzzy_ratio(normalize(source['title']), normalize(title)),
        'artist': fuzzy_ratio(normalize(source['artist']), normalize(artist))}
    failed = []
    if not result.get('videoId'):
        failed.append('no_video_id')
    reason = recording_matching.comparison(source, result)
    if reason != 'matched':
        failed.append(reason)
    if result.get('available') is False or result.get('isAvailable') is False:
        failed.append('unavailable')
    return dict(candidate=_safe(result), **values, failed=failed)


def _capture(client, source, name, *, query=None, result_filter='songs', options=None):
    OUTPUT.mkdir(parents=True, exist_ok=True)
    path = OUTPUT / (name + '.json')
    if path.exists():
        saved = json.loads(path.read_text())
        if 'results' in saved:
            return saved
    query = query or source['title'] + ' ' + source['artist']
    saved = dict(source=source, query=query, filter=result_filter,
                 options=options or {}, captured_at=datetime.now(timezone.utc).isoformat())
    try:
        results = client.search(query, filter=result_filter, **(options or {})) or []
        results = [_safe(row) for row in results]
        saved.update(results=results, decision=spotify.recording_match(results, source),
                     candidate_tests=[_scores(source, row) for row in results])
    except Exception as error:
        saved.update(error=type(error).__name__, detail=str(error)[:600])
    path.write_text(json.dumps(saved, indent=2) + '\n')
    return saved


def _client(session):
    session.request = partial(session.request, timeout=(5, 15))
    return YTMusic(requests_session=session)


def test_named_public_search_probe():
    named = json.loads((INPUTS / 'spotify-ritueel-catalog.json').read_text())
    cases = [row['source'] for row in named if row['status'] != 'matched']
    with requests.Session() as session:
        client = _client(session)
        results = [_capture(client, row, 'probe-' + str(index)) for index, row in enumerate(cases)]
    assert all('results' in row for row in results), [row.get('detail') for row in results if 'error' in row]
    print(json.dumps([dict(source=row['source'], status=row['decision']['status'],
                           candidates=len(row['results'])) for row in results]))


def test_named_search_variants():
    named = json.loads((INPUTS / 'spotify-ritueel-catalog.json').read_text())
    cases = [row['source'] for row in named if row['status'] != 'matched']
    report = []
    with requests.Session() as session:
        client = _client(session)
        for index, source in enumerate(cases):
            variants = ((f'"{source["title"]}" {source["artist"]}', 'songs'),
                        (f'{source["title"]} {source["artist"]}', None),
                        (f'{source["album"]} {source["artist"]}', 'albums'))
            for variant, (query, result_filter) in enumerate(variants):
                result = _capture(client, source, f'named-{index}-{variant}',
                                  query=query, result_filter=result_filter)
                report.append(result)
    (OUTPUT / 'named-variants.json').write_text(json.dumps(report, indent=2) + '\n')
    assert all('results' in result for result in report)


def test_every_failed_playlist_search():
    rows = json.loads((INPUTS / 'spotify-preview-catalog.json').read_text())
    sources = {}
    for row in rows:
        if row['preview_status'] != 'matched':
            source = row['source']
            sources.setdefault((source['title'], source['artist']), []).append(row)
    summary = []
    with requests.Session() as session:
        client = _client(session)
        for index, (key, occurrences) in enumerate(sources.items()):
            source = occurrences[0]['source']
            capture = _capture(client, source, 'track-' + str(index).zfill(4))
            summary.append(dict(index=index, source=source, occurrences=len(occurrences),
                                original_statuses=dict(Counter(row['preview_status'] for row in occurrences)),
                                replay_status=capture.get('decision', {}).get('status'),
                                error=capture.get('error')))
            if (index + 1) % 20 == 0:
                print(f'Captured {index + 1}/{len(sources)} failed song queries', flush=True)
            (OUTPUT / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    assert sum(row['occurrences'] for row in summary) == 706
    assert all(row['replay_status'] for row in summary), 'Inspect captured transport/parser errors'


def test_every_failed_album_search():
    albums = json.loads((INPUTS / 'spotify-album-duplicates.json').read_text())
    sources = [row for row in albums if row['resolution']['status'] in ('unmatched', 'ambiguous', 'lookup_failed')]
    summary = []
    with requests.Session() as session:
        client = _client(session)
        for index, row in enumerate(sources):
            source = row['source']
            capture = _capture(client, source, 'album-' + str(index).zfill(3), result_filter='albums')
            candidates = spotify.album_candidates(capture.get('results') or [], source, limit=None)
            summary.append(dict(source=source, original=row['resolution'], current=candidates,
                                confident=sum(candidate['confident'] for candidate in candidates),
                                error=capture.get('error')))
            (OUTPUT / 'album-summary.json').write_text(json.dumps(summary, indent=2) + '\n')
    assert len(summary) == 36
    assert all(not row['error'] for row in summary)


def test_the_few_short_queries():
    named = json.loads((INPUTS / 'spotify-ritueel-catalog.json').read_text())
    source = next(row['source'] for row in named if row['source']['title'].startswith('The Few'))
    queries = ('"The Few" "Ben Lukas Boysen"', 'The Few Ben Lukas Boysen',
               '"The Few" "Douglas Greed"', 'The Few Radio Edit Instrumental')
    captures = []
    with requests.Session() as session:
        client = _client(session)
        for index, query in enumerate(queries):
            for result_filter in ('songs', 'videos', None):
                capture = _capture(client, source, f'few-short-{index}-{result_filter}',
                                   query=query, result_filter=result_filter)
                captures.append(capture)
    assert all('results' in row for row in captures)


def test_failed_song_query_controls():
    summary = json.loads((OUTPUT / 'summary.json').read_text())
    assert len(summary) == 661
    cases = [row for row in summary if row['replay_status'] == 'unmatched']

    def collect(chunk):
        with requests.Session() as session:
            client = _client(session)
            for position, row in enumerate(chunk):
                index, source = row['index'], row['source']
                _capture(client, source, f'control-{index:04d}-spelling', options={'ignore_spelling': True})
                _capture(client, source, f'control-{index:04d}-quoted',
                         query=f'"{source["title"]}" {source["artist"]}', options={'ignore_spelling': True})
                if (position + 1) % 20 == 0:
                    print(f'Query controls captured for {position + 1}/{len(chunk)} songs in this chunk', flush=True)

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(collect, (cases[::2], cases[1::2])))
    assert all((OUTPUT / f'control-{row["index"]:04d}-quoted.json').exists() for row in cases)


def test_failed_album_query_controls():
    rows = json.loads((OUTPUT / 'album-summary.json').read_text())
    with requests.Session() as session:
        client = _client(session)
        for index, row in enumerate(rows):
            source = row['source']
            for variant, query in enumerate((f'"{source["title"]}" {source["artist"]}',
                                             f'"{source["title"]}"')):
                _capture(client, source, f'album-control-{index:03d}-{variant}',
                         query=query, result_filter='albums', options={'ignore_spelling': True})
    assert all((OUTPUT / f'album-control-{index:03d}-1.json').exists() for index in range(len(rows)))


def test_remaining_base_title_searches():
    """Test retrieval separately from acceptance; never choose a different version."""
    rows = json.loads((OUTPUT / 'coverage-inspection.json').read_text())['remaining']

    def collect(chunk):
        with requests.Session() as session:
            client = _client(session)
            for position, row in enumerate(chunk):
                source = row['source']
                base = re.split(r'\s[-–—]\s|\s*[\[(]', source['title'], maxsplit=1)[0]
                index = int(Path(row['replay_file']).stem.split('-')[1])
                query = f'"{base}" {source["artist"]}'
                _capture(client, source, f'base-{index:04d}-songs', query=query,
                         options={'ignore_spelling': True})
                _capture(client, source, f'base-{index:04d}-videos', query=query,
                         result_filter='videos', options={'ignore_spelling': True})
                if (position + 1) % 10 == 0:
                    print(f'Base-title controls captured for {position + 1}/{len(chunk)} songs', flush=True)

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(collect, (rows[::2], rows[1::2])))
    assert len(rows) == 146
    assert all((OUTPUT / ('base-' + Path(row['replay_file']).stem.split('-')[1] + '-videos.json')).exists()
               for row in rows)


def test_named_version_video_searches():
    rows = json.loads((OUTPUT / 'playlist-complete-diagnosis.json').read_text())
    cases = {row['replay_file']: row for row in rows
             if row['diagnostic_reason'] == 'search_does_not_return_requested_title_artist_and_version'}

    def collect(chunk):
        with requests.Session() as session:
            client = _client(session)
            for row in chunk:
                index = int(Path(row['replay_file']).stem.split('-')[1])
                _capture(client, row['source'], f'version-{index:04d}-videos', result_filter='videos',
                         options={'ignore_spelling': True})
                uri = row['source'].get('uri') or ''
                path = OUTPUT / f'spotify-{index:04d}.json'
                if not path.exists() and uri.startswith('spotify:track:'):
                    url = 'https://open.spotify.com/embed/track/' + uri.rsplit(':', 1)[-1]
                    saved = dict(url=url, source=row['source'])
                    try:
                        response = session.get(url, timeout=(5, 15))
                        saved['status'] = response.status_code
                        match = re.search(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', response.text, re.S)
                        if match:
                            saved['metadata'] = json.loads(match.group(1))
                    except Exception as error:
                        saved['error'] = type(error).__name__
                    path.write_text(json.dumps(saved, indent=2) + '\n')

    values = list(cases.values())
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(collect, (values[::2], values[1::2])))
    assert len(cases) == len(values) > 0


def test_remaining_source_album_tracklists():
    rows = json.loads((OUTPUT / 'playlist-complete-diagnosis.json').read_text())
    cases = {row['replay_file']: row for row in rows
             if row['diagnostic_reason'] == 'search_does_not_return_requested_title_artist_and_version'}

    def collect(chunk):
        with requests.Session() as session:
            client = _client(session)
            for position, row in enumerate(chunk):
                index = int(Path(row['replay_file']).stem.split('-')[1])
                source = row['source']
                album_source = dict(title=source['album'], artist=source['artist'])
                captures = [_capture(client, album_source, f'release-{index:04d}-{variant}',
                                     query=query, result_filter='albums', options={'ignore_spelling': True})
                            for variant, query in enumerate((source['album'] + ' ' + source['artist'],
                                                             '"' + source['album'] + '"'))]
                results = [result for capture in captures for result in capture.get('results') or []]
                candidates = spotify.album_candidates(results, album_source, limit=None)
                albums = [candidate for candidate in candidates if candidate['title_score'] >= .92]
                for candidate in albums[:3]:
                    browse = candidate['browse_id']
                    path = OUTPUT / f'release-tracks-{index:04d}-{browse}.json'
                    if path.exists():
                        continue
                    saved = dict(source=source, candidate=candidate)
                    try:
                        album = client.get_album(browse)
                        saved['album'] = dict(title=album.get('title'), artists=album.get('artists'),
                                             year=album.get('year'),
                                             tracks=[_safe(track) for track in album.get('tracks') or []])
                    except Exception as error:
                        saved['error'] = type(error).__name__
                    path.write_text(json.dumps(saved, indent=2) + '\n')
                if (position + 1) % 10 == 0:
                    print(f'Source-album tracklists inspected for {position + 1}/{len(chunk)} sources', flush=True)

    values = list(cases.values())
    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(collect, (values[::2], values[1::2])))
    assert len(cases) == 57
