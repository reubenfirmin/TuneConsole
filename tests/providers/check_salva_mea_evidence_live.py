"""Explicit public metadata inspection for the reported Salva Mea recordings."""
from datetime import datetime, timezone
from functools import partial
import json

import requests
from ytmusicapi import YTMusic

from tests.library_image.fixtures import report_file


def test_capture_salva_mea_public_evidence():
    report = {'captured_at': datetime.now(timezone.utc).isoformat(),
              'access': 'Unauthenticated public metadata only; no audio or installed-library changes',
              'sources': []}
    with requests.Session() as session:
        session.request = partial(session.request, timeout=6)
        youtube = YTMusic(requests_session=session)
        for video in ('4X0K31SnwZk', 'EicDoCL8aa0', '-CHYrbT__wo'):
            item = {'video_id': video}
            report['sources'].append(item)
            for key, method, identity in (
                    ('song', youtube.get_song, video),
                    ('credits', youtube.get_song_credits, 'MPTC' + video)):
                try:
                    item[key] = method(identity)
                except Exception as error:
                    item[key + '_error'] = f'{type(error).__name__}: {error}'
    report_file('/tmp/tuneconsole-dev-1793-salva-mea-public.json').write_text(json.dumps(report, indent=2) + '\n')
    assert len(report['sources']) == 3


def test_capture_way_out_west_provider_leads():
    report = {'captured_at': datetime.now(timezone.utc).isoformat(),
              'access': 'Public recording leads only; no exact-upload association', 'recordings': []}
    with requests.Session() as session:
        for reference in ('7b98adb6-04b6-48fb-85f4-c7824f483293', '8037ea68-ca47-42e8-84ce-d95d0f29ecd3'):
            item = {'reference': reference}
            report['recordings'].append(item)
            try:
                response = session.get('https://musicbrainz.org/ws/2/recording/' + reference,
                    params={'inc': 'artist-credits+releases+work-rels', 'fmt': 'json'},
                    headers={'User-Agent': 'TuneConsole/0.0 catalog metadata investigation'}, timeout=6)
                item['status'] = response.status_code
                if response.ok:
                    item['payload'] = response.json()
            except Exception as error:
                item['error'] = f'{type(error).__name__}: {error}'
    report_file('/tmp/tuneconsole-dev-1793-way-out-west-public.json').write_text(json.dumps(report, indent=2) + '\n')
    assert len(report['recordings']) == 2


def test_capture_official_salva_mea_provider_leads():
    report = {'captured_at': datetime.now(timezone.utc).isoformat(), 'recordings': [],
              'access': 'Public metadata leads; no exact-source confirmation or audio'}
    references = ('02d75165-7b5b-41f1-8843-1b051e93774e',
                  '166c9e44-18a6-4493-92de-5b0519397e37',
                  '08ecaf5d-4b3e-43fc-9f1f-9bd0ce34c2eb',
                  '465d736a-844d-4d9b-926f-351ff9926c4c',
                  '65256f8e-fc8a-4a93-b880-719d74a8d0ab')
    with requests.Session() as session:
        for reference in references:
            item = {'reference': reference}
            report['recordings'].append(item)
            try:
                response = session.get('https://musicbrainz.org/ws/2/recording/' + reference,
                    params={'inc': 'artist-credits+releases+work-rels', 'fmt': 'json'},
                    headers={'User-Agent': 'TuneConsole/0.0 catalog metadata investigation'}, timeout=6)
                item['status'] = response.status_code
                if response.ok:
                    item['payload'] = response.json()
            except requests.RequestException as error:
                item['error'] = f'{type(error).__name__}: {error}'
    report_file('/tmp/tuneconsole-dev-1793-official-provider-leads.json').write_text(
        json.dumps(report, indent=2) + '\n')
    assert len(report['recordings']) == len(references)


def test_capture_salva_mea_work_and_album_search():
    report = {'captured_at': datetime.now(timezone.utc).isoformat(), 'responses': []}
    requests_to_make = (
        ('recording/166c9e44-18a6-4493-92de-5b0519397e37',
         {'inc': 'artist-credits+releases+work-rels', 'fmt': 'json'}),
        ('work/463b78e6-518d-3bdc-890d-40fa041e5dac',
         {'inc': 'artist-rels+aliases', 'fmt': 'json'}),
        ('recording', {'query': 'recording:"Salva Mea" AND artist:"Faithless" AND release:"Faithless 2.0"',
                       'fmt': 'json', 'limit': 25}),
        ('work', {'query': 'work:"salva mea" AND artist:"Maxwell Fraser" '
                           'AND artist:"Ayalah Bentovim" AND artist:"Rollo Armstrong"',
                  'fmt': 'json', 'limit': 25}),
        *((f'artist/{reference}', {'inc': 'aliases', 'fmt': 'json'}) for reference in
          ('debd408d-72b3-4c14-a0eb-dd4fe526e240', '5bdb71fc-d841-4fa7-a83a-e1af16739b98',
           '68480d3a-4929-4098-b26a-84b7d88a33fe')))
    with requests.Session() as session:
        for path, params in requests_to_make:
            item = {'path': path, 'params': params}
            report['responses'].append(item)
            try:
                response = session.get('https://musicbrainz.org/ws/2/' + path, params=params,
                    headers={'User-Agent': 'TuneConsole/0.0 catalog metadata investigation'}, timeout=6)
                item['status'] = response.status_code
                if response.ok:
                    item['payload'] = response.json()
            except requests.RequestException as error:
                item['error'] = f'{type(error).__name__}: {error}'
    report_file('/tmp/tuneconsole-dev-1793-work-and-search.json').write_text(
        json.dumps(report, indent=2) + '\n')
    assert len(report['responses']) == len(requests_to_make)
