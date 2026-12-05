"""Offline production-policy replay against the captured #1987 input.

No provider calls or library writes. Captures are evidence, not product aliases.
"""
from collections import Counter
import io
import json
from pathlib import Path

from yt_playlist.controllers.recording_matching import RecordingMatcher
from yt_playlist.controllers.spotify_library import source_description
from yt_playlist.core import recording_matching as policy
from yt_playlist.integrations.spotify import SpotifyIAO


def test_production_playlist_comparison():
    root = Path('/tmp/tuneconsole-1987-playlist-simulation')
    inputs = json.loads(Path('/tmp/tuneconsole-1987-playlist-simulation-capture/test-0001/'
                            'spotify-playlist-simulation-inputs.json').read_text())
    metadata = json.loads((root / 'source-metadata.json').read_text())
    report = []
    for playlist in inputs['prepared']['playlists']:
        sources = [source_description(row, metadata.get(row.get('uri')))
                   for row in playlist['tracks']]
        candidates = [row for row in inputs['playlists']
                      if policy.text_key(row['name']) == policy.text_key(playlist['name'])]
        identical = any(policy.same_playlist(sources, row['tracks']) for row in candidates)
        missing = []
        for source in sources:
            if not any(policy.agrees(source, target) for row in candidates for target in row['tracks']):
                missing.append(source)
        report.append(dict(name=playlist['name'], identical=identical, candidates=bool(candidates),
                           missing=missing))
    destination = root / 'production-comparison.json'
    destination.write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n')
    counts = Counter('identical' if row['identical'] else 'different' if row['candidates'] else 'new'
                     for row in report)
    print('Production comparison', dict(counts))
    prior = json.loads((root / 'normalization-simulation.json').read_text())
    for comparison in prior:
        if comparison['status'] != 'identical':
            continue
        failed = []
        for pair in comparison['comparison']['pairs']:
            source, target = pair['source'], pair['target']
            source = source_description(source, metadata.get(source.get('uri')))
            if not policy.agrees(source, target):
                failed.append(dict(source=source, target=target))
        if failed:
            print('Previously equivalent', comparison['name'], json.dumps(failed, ensure_ascii=False))
    for row in report:
        if row['missing'] and row['candidates']:
            print(row['name'], [(item['title'], item['artist']) for item in row['missing']])
    assert len(report) == 69


def test_captured_catalog_and_provider_retrieval():
    """Exercise the production controller; absent captures are unknown, not misses."""
    root = Path('/tmp/tuneconsole-1987-replay')
    queries, albums, facts = {}, {}, {}
    for path in root.glob('*.json'):
        capture = json.loads(path.read_text())
        if not isinstance(capture, dict):
            continue
        if 'query' in capture and 'results' in capture:
            key = (capture['query'].casefold(), capture.get('filter'),
                   bool(capture.get('options', {}).get('ignore_spelling')))
            queries[key] = capture['results']
        if 'album' in capture and 'candidate' in capture:
            albums[capture['candidate']['browse_id']] = capture['album']
        if capture.get('metadata') and capture.get('source', {}).get('uri'):
            raw = ('<script id="__NEXT_DATA__">' + json.dumps(capture['metadata']) + '</script>').encode()
            facts[capture['source']['uri']] = SpotifyIAO._track_description(io.BytesIO(raw))
    facts.update(json.loads(Path('/tmp/tuneconsole-1987-playlist-simulation/source-metadata.json').read_text()))
    catalog = json.loads(Path('/tmp/tuneconsole-1987-exhaustive-inputs/test-0001/spotify-catalog-inputs.json').read_text())
    descriptions = [description for row in catalog for description in (
        row, {**row, 'title': row.get('orig_title') or row['title'],
              'artist': row.get('orig_artist') or row['artist']})]
    missing = Counter()
    class CapturedClient:
        def search(self, query, filter, *, ignore_spelling=False):
            key = query.casefold(), filter, ignore_spelling
            if key not in queries:
                missing[key] += 1
                raise LookupError('Query not captured')
            return queries[key]
        def get_album(self, browse):
            if browse not in albums:
                raise LookupError('Album not captured')
            return albums[browse]
    matcher = RecordingMatcher(descriptions, retry=lambda call: call())
    inputs = json.loads(Path('/tmp/tuneconsole-1987-playlist-simulation-capture/test-0001/'
                            'spotify-playlist-simulation-inputs.json').read_text())
    report = []
    for playlist in inputs['prepared']['playlists']:
        for source in playlist['tracks']:
            metadata = facts.get(source.get('uri')) or {}
            wanted = source_description(source, metadata)
            decision = matcher.youtube(wanted, CapturedClient())
            report.append(dict(playlist=playlist['name'], source=wanted, decision=decision))
    Path('/tmp/tuneconsole-1987-playlist-simulation/production-retrieval.json').write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + '\n')
    print('Captured production retrieval', dict(Counter(row['decision']['status'] for row in report)))
    print('Uncaptured query attempts', sum(missing.values()), '; not evidence of provider misses')
    named = {row['source']['title']: row for row in report if row['playlist'] == 'Ritueel'}
    for title in ('State 20', 'Mosaic', 'Rooms - Mixed', 'Gaivotas'):
        assert named[title]['decision']['match'], named[title]
        print(title, named[title]['decision']['match']['videoId'])
    assert len(report) == 1247
