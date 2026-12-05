"""Opt-in, metadata-only replay of the owner's captured 200 failed-import rows.

This deliberately cannot contact a provider. Missing captures are unavailable
evidence, never successful empty searches. The report distinguishes those gaps
from confirmed unresolved decisions without changing the installed library.
"""
from collections import Counter
import hashlib
import json
from pathlib import Path
import urllib.error

import pytest
import requests

from tests.providers.check_youtube_roles_owner_review import Captured
from yt_playlist.controllers.recording_matching import RecordingMatcher
from yt_playlist.controllers.spotify_library import _resolve_album
from yt_playlist.core.recording_matching import description_key


ROOT = Path('/tmp/tuneconsole-1987-owner-import-20261204')
REPORT = ROOT / 'enrichment-capture-replay.json'


class CapturedProvider:
    operations = {'search', 'get_album', 'get_song', 'recording_candidates',
                  'recording_details', 'artist_details', 'release_details', 'linked_releases'}

    def __init__(self):
        self.calls = Counter()
        self.missing = {}
        self.searches = Captured()

    def __getattr__(self, operation):
        if operation not in self.operations:
            raise AttributeError(operation)
        return lambda *arguments, **options: self.request(operation, arguments, options)

    def request(self, operation, arguments, options):
        self.calls[operation] += 1
        key = json.dumps([operation, arguments, options], sort_keys=True)
        if operation == 'search':
            # Reuse the raw-response replay harness, exercising the current
            # SDK and IAO instead of its author's already parsed search cache.
            return self.searches.search(*arguments, **options)
        filename = hashlib.sha256(key.encode()).hexdigest() + '.json'
        path = ROOT / 'requests' / filename
        current = ROOT / 'role-audit-2069' / 'requests' / filename
        if current.exists():
            path = current
        # New facts may be captured separately without replacing the original
        # audit's provider responses.
        extra = ROOT / 'enrichment-requests' / filename
        if extra.exists():
            path = extra
        saved = json.loads(path.read_text()) if path.exists() else {}
        if 'response' not in saved:
            if (saved.get('error') or {}).get('code') == 404:
                raise urllib.error.HTTPError('https://musicbrainz.org/', 404, 'Not found', {}, None)
            self.missing[key] = saved.get('error') or 'not captured'
            raise TimeoutError('Provider evidence was not successfully captured')
        return saved['response']


def test_replay_all_captured_failures_with_the_importers_separate_evidence_pass(monkeypatch):
    if not (ROOT / 'complete-audit-final.json').exists():
        pytest.skip('Owner import captures are not available')
    baseline = json.loads((ROOT / 'complete-audit-final.json').read_text())
    monkeypatch.setattr('yt_playlist.controllers.spotify_library.with_retry', lambda call: call())
    monkeypatch.setattr(requests.Session, 'request',
                        lambda *args, **kwargs: pytest.fail('Capture replay attempted network access'))
    catalog = json.loads((ROOT / 'installed-evidence.json').read_text())
    provider = CapturedProvider()
    matcher = RecordingMatcher(catalog['catalog_rows'], catalog['aliases'],
                               retry=lambda call: call(), metadata=provider)
    tracks = [case for case in baseline['results'] if case['kind'] == 'Track']
    decisions = {description_key(case['source']): matcher.youtube(case['source'], provider, enrich=False)
                 for case in tracks}
    ordinary = dict(decisions)
    unresolved = [case['source'] for case in tracks
                  if not decisions[description_key(case['source'])]['match']]
    decisions.update(matcher.enrich_youtube(unresolved, provider))
    results = []
    for case in baseline['results']:
        if case['kind'] == 'Track':
            decision = decisions[description_key(case['source'])]
        else:
            source = {**case['source'], 'uri': 'spotify:album:' + case['identity'].rsplit('/', 1)[-1]}
            try:
                match, candidates = _resolve_album(provider, source, evidence=matcher.evidence,
                                                    albums=matcher.albums)
                decision = {'match': match, 'candidates': candidates,
                    'status': 'matched' if match else 'ambiguous' if sum(
                        candidate['confident'] for candidate in candidates) > 1 else 'unmatched'}
            except TimeoutError:
                decision = {'match': None, 'status': 'lookup_failed'}
        results.append({'kind': case['kind'], 'source': case['source'], 'rows': case['rows'],
                        'previous_status': (case.get('decision') or case).get('status'),
                        'ordinary_status': ordinary[description_key(case['source'])]['status']
                                           if case['kind'] == 'Track' else None,
                        'decision': decision})
    rows = [row['csv_row'] for case in results for row in case['rows']]
    assert sorted(rows) == list(range(1, 201))
    report = {'csv_sha256': baseline['csv_sha256'], 'covered_rows': len(rows),
        'track_outcomes': dict(Counter(case['decision']['status'] for case in results if case['kind'] == 'Track')),
        'album_outcomes': dict(Counter(case['decision']['status'] for case in results if case['kind'] == 'Album')),
        'provider_calls': dict(provider.calls), 'unavailable_requests': provider.missing,
        'missing_raw_captures': provider.searches.missing, 'results': results}
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    # Enrichment must retain every completed decision on identical inputs.
    # Historical audit totals also include SDK and other matching changes.
    lost = [case['source'] for case in results
            if case['ordinary_status'] == 'matched' and not case['decision']['match']]
    assert not lost, lost
    assert not provider.searches.missing
