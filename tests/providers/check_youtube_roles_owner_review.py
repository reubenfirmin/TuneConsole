"""Independent offline replay through current raw-search parsing and matching."""
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest
import requests

from yt_playlist.controllers.recording_matching import RecordingMatcher
from yt_playlist.controllers.spotify_library import _resolve_album
from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
from yt_playlist.integrations.youtube_music_sdk import BridgeClient, STUB_AUTH


ROOT = Path('/tmp/tuneconsole-1987-owner-import-20261204')
CAPTURES = ROOT / 'role-audit-2069'
OUTPUT = Path('/tmp/tuneconsole-root-review-2069-owner-replay-20261205.json')


def key(value):
    return json.dumps(value, sort_keys=True)


class Captured:
    def __init__(self):
        self.raw = {}
        self.calls = Counter()
        self.missing = []
        for path in (CAPTURES / 'raw').glob('*.json'):
            data = json.loads(path.read_text())
            body = {name: value for name, value in data['body'].items() if name != 'context'}
            self.raw[key([data['endpoint'], body, data['params']])] = data['response']
        self.sdk = BridgeClient(STUB_AUTH)
        self.sdk._send_request = self.raw_request
        self.public = YouTubeMusicAccess(self.sdk)

    def raw_request(self, endpoint, body, additionalParams=''):
        self.calls['raw:' + endpoint] += 1
        body = {name: value for name, value in body.items() if name != 'context'}
        lookup = key([endpoint, body, additionalParams])
        if lookup not in self.raw:
            self.missing.append({'kind': 'raw', 'endpoint': endpoint, 'body': body,
                                 'params': additionalParams})
            raise ValueError('No recorded raw response for this request')
        return deepcopy(self.raw[lookup])

    def request(self, operation, *arguments, **options):
        self.calls[operation] += 1
        if operation == 'search':
            # Never reuse the author's already parsed search-response cache.
            return self.public.search(*arguments, **options)
        name = hashlib.sha256(key([operation, arguments, options]).encode()).hexdigest() + '.json'
        paths = [CAPTURES / 'requests' / name, ROOT / 'requests' / name]
        path = next((path for path in paths if path.exists()), None)
        if path is None:
            self.missing.append({'kind': 'metadata', 'operation': operation,
                                 'arguments': arguments, 'options': options})
            raise ValueError('No recorded metadata response for this request')
        data = json.loads(path.read_text())
        if 'response' not in data:
            raise ValueError(data.get('error'))
        return deepcopy(data['response'])

    def search(self, query, filter, **options):
        return self.request('search', query, filter=filter, **options)

    def __getattr__(self, operation):
        return lambda *arguments, **options: self.request(operation, *arguments, **options)


def test_all_owner_rows_with_raw_search_reparsed_and_no_network(monkeypatch):
    monkeypatch.setattr(requests.Session, 'request',
                        lambda *args, **kwargs: pytest.fail('Offline replay attempted network access'))
    evidence = json.loads((ROOT / 'installed-evidence.json').read_text())
    prior = json.loads((CAPTURES / 'complete-audit.json').read_text())
    assert evidence['csv_sha256'] == prior['csv_sha256'] == (
        '806eda75b54e9f7c21491475fcb0b49dc56bcf4e6b0cc313970cd2df51b1b652')
    observed = Captured()
    matcher = RecordingMatcher(evidence['catalog_rows'], evidence['aliases'],
                               retry=lambda call: call(), metadata=observed)
    results = []
    for case in prior['results']:
        result = {name: deepcopy(case[name]) for name in ('kind', 'source', 'identity', 'rows')}
        if case['kind'] == 'Track':
            result['decision'] = matcher.youtube(case['source'], observed)
            result['previous_status'] = case['decision']['status']
            result['retained_statuses'] = [row.get('status') if row else None
                                           for row in case.get('retained', [])]
        else:
            try:
                match, candidates = _resolve_album(observed, case['source'], evidence=matcher.evidence,
                                                    albums=matcher.albums)
                result.update(match=match, candidates=candidates, status=(
                    'matched' if match else 'ambiguous' if sum(row['confident'] for row in candidates) > 1
                    else 'unmatched'))
            except Exception as error:
                result.update(status='lookup_failed', error=str(error))
            result['previous_status'] = case['status']
        results.append(result)
    covered = [row['csv_row'] for result in results for row in result['rows']]
    summary = {'csv_sha256': prior['csv_sha256'], 'covered_rows': sorted(covered),
               'source': 'Owner metadata and raw YouTube captures; non-search provider replies retained',
               'network': 'forbidden', 'calls': dict(observed.calls), 'missing_captures': observed.missing,
               'track_outcomes': dict(Counter(row['decision']['status'] for row in results
                                             if row['kind'] == 'Track')),
               'album_outcomes': dict(Counter(row['status'] for row in results if row['kind'] == 'Album')),
               'results': results}
    OUTPUT.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n')
    assert sorted(covered) == list(range(1, 201))
    psychic, = [row for row in results if row['kind'] == 'Track'
                 and row['source']['title'] == 'Psychic Attack']
    match = psychic['decision']['match']
    assert psychic['decision']['status'] == 'matched'
    assert match['videoId'] == 'nTPowpLULsw'
    assert match['artists'] == [{'name': 'ROD MODELL'}]
    assert match['uploaders'][0]['name'] == 'A I X E L E N T'
    assert match['uploaders'][0]['pageType'] == 'MUSIC_PAGE_TYPE_USER_CHANNEL'
    assert match['provider_title'] == 'ROD MODELL - Psychic Attack'
    assert match['metadata_basis'] == 'video_title'
    assert observed.calls['raw:search'] > 0
