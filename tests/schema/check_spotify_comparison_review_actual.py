"""Observe #1987's real comparison population and saved aliases on a snapshot."""
from collections import Counter
from contextlib import closing
import io
import json
from pathlib import Path
import zipfile

from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from tests.web.test_spotify_data_route import _import_library
from yt_playlist.controllers.spotify_library import source_description
from yt_playlist.core import recording_matching as policy
from yt_playlist.core.store import Store
from yt_playlist.util.matching import normalize
from yt_playlist.web.app import create_app
from yt_playlist.providers import musicbrainz


def observe_metadata(monkeypatch):
    """Replay the two cases' real public responses in the offline container.

    Other enrichment responses are controlled empty, not evidence that the
    provider lacks them. This check targets the two demonstrated regressions.
    """
    captured = json.loads(Path('/tmp/tuneconsole-dev-1987-evidence/provider.json').read_text())
    requests = []
    def details(reference):
        requests.append(('recording', reference))
        return captured['recordings'].get(reference, {'id': reference})
    def artist(reference):
        requests.append(('artist', reference))
        return captured['artists'].get(reference, {'id': reference})
    def candidates(title, name, *, album, duration_s):
        requests.append(('search', title, name, album, duration_s))
        # Candidate rejection belongs to the production matcher under review.
        return captured['search']
    monkeypatch.setattr(musicbrainz, 'recording_details', details)
    monkeypatch.setattr(musicbrainz, 'artist_details', artist)
    monkeypatch.setattr(musicbrainz, 'recording_candidates', candidates)
    return requests


def test_current_import_comparisons_use_saved_credits_aliases_and_complete_contents(monkeypatch):
    provider_evidence = observe_metadata(monkeypatch)
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed private actual-library snapshot')
    metadata = json.loads(Path('/tmp/tuneconsole-dev-1987-evidence/source-metadata.json').read_text())
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        store.conn.execute('PRAGMA query_only=ON')
        job = store.settings.spotify_import_job()
        source = job['source']
        assert len(source['playlists']) == 69
        assert sum(len(p['tracks']) for p in source['playlists']) == 1247
        matcher = store.tracks.recording_matcher()
        rows = store.playlists.repository.import_comparison_rows(job['account_id'])
        destinations = {}
        for row in rows:
            playlist = destinations.setdefault(row['playlist_id'], {
                'title': row['playlist_title'], 'tracks': []})
            if row['recording_id'] is not None:
                playlist['tracks'].append(row)
        observed = []
        for playlist in source['playlists']:
            descriptions = []
            for row in playlist['tracks']:
                facts = metadata.get(row.get('uri'))
                # These stored diagnostic facts use different field names from
                # the provider contract; adapt them before the real policy call.
                facts = ({'title': facts['current_title'], 'artists': facts['current_artists'],
                          'duration_s': facts['duration_s']} if facts else None)
                descriptions.append(source_description(row, facts))
            candidates = [{**target, 'id': identity} for identity, target in destinations.items()
                          if normalize(target['title']) == normalize(playlist['name'])]
            identical = [target['id'] for target in candidates
                         if matcher.same_playlist(descriptions, target['tracks'])]
            missing = [] if identical else [row for row in descriptions if not any(
                policy.agrees(row, target, aliases=matcher.aliases)
                for candidate in candidates for target in candidate['tracks'])]
            observed.append({'name': playlist['name'], 'source_count': len(descriptions),
                'status': 'identical' if identical else 'different' if candidates else 'new',
                'identical_ids': identical,
                'candidates': [{'id': target['id'], 'title': target['title'],
                                'count': len(target['tracks'])} for target in candidates],
                'strict_metadata_missing': missing})
        named = next(p for p in source['playlists'] if p['name'] == 'Ritueel')
        catalog_named = [{'source': row, 'decision': matcher.catalog(row, youtube=True)}
                         for row in named['tracks'] if row['title'] in {
                             'Gaivotas', 'State 20', 'Mosaic', 'Rooms - Mixed'}]
        assert len(catalog_named) == 4
        assert all(row['decision']['match'] for row in catalog_named), catalog_named
        evidence.update(account=job['account_id'], source_playlists=len(observed),
            saved_aliases=len(matcher.aliases), dmt_alias=matcher.aliases.get('dmt'),
            counts=dict(Counter(row['status'] for row in observed)), comparisons=observed,
            named_catalog_matches=catalog_named,
            metadata_scope=f'Captured current facts for {len(metadata)} source descriptions; other sources use retained export text')
        evidence['musicbrainz_evidence_requests'] = provider_evidence
        evidence['musicbrainz_scope'] = 'Real captured responses for reopened cases; other responses controlled empty'
        report_file('spotify-actual-comparison-review.json').write_text(
            json.dumps(evidence, indent=2, ensure_ascii=False) + '\n')
        print('Actual import comparisons', evidence['counts'], 'Dmt alias:', evidence['dmt_alias'])
        assert evidence['counts'] == {'identical': 28, 'different': 39, 'new': 2}


def test_approved_duplicates_are_kept_and_named_catalog_recordings_are_saved_through_http(monkeypatch):
    provider_evidence = observe_metadata(monkeypatch)
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed private actual-library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.1.21.dev0')
    metadata = json.loads(Path('/tmp/tuneconsole-dev-1987-evidence/source-metadata.json').read_text())

    def facts(uri):
        row = metadata.get(uri)
        return ({'title': row['current_title'], 'artists': row['current_artists'],
                 'duration_s': row['duration_s']} if row else None)

    monkeypatch.setattr('yt_playlist.providers.spotify.track_metadata', facts)
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        original = store.settings.spotify_import_job()
        selected = [p for p in original['source']['playlists']
                    if p['name'] in {'Groovy Downtempo', 'Monkey Juice', 'Astatine', 'Ritueel'}]
        assert len(selected) == 4
        catalog, _ = store.tracks.repository.recording_matching_inputs()
        catalog = {row['video_id']: policy.youtube_row(row) for row in catalog if row.get('video_id')}
        # Writes and unresolved lookups are controlled. Existing catalog reads,
        # comparisons, HTTP admission, mirroring and result persistence are real.
        provider = FakeClient(catalog=catalog)
        payload = io.BytesIO()
        with zipfile.ZipFile(payload, 'w') as archive:
            archive.writestr('Playlist1.json', json.dumps({'playlists': [
                {'name': p['name'], 'items': [{'track': {
                    'trackName': r['title'], 'artistName': r['artist'],
                    'albumName': r['album'], 'trackUri': r['uri']}}
                    for r in p['tracks']]} for p in selected]}))
        app = create_app(store, lambda: {original['account_id']: provider}, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            job = _import_library(client, store, original['account_id'], payload=payload.getvalue(),
                                  indices=range(len(selected)), albums=False)
            report = job['report']
            created = []
            for remote_id, title, _ in provider.created:
                playlist = store.playlists.get_playlist_for_account(original['account_id'], remote_id)
                tracks = [dict(row) for row in store.conn.execute('''
                    SELECT c.recording_id,c.video_id,c.title,c.artist,pt.position
                    FROM playlist_tracks pt JOIN catalog_tracks c ON c.id=pt.track_id
                    WHERE pt.playlist_id=? ORDER BY pt.position
                ''', (playlist.id,))]
                created.append({'title': title, 'id': playlist.id, 'tracks': tracks,
                    'provider_order': [row['videoId'] for row in provider.get_playlist(remote_id, limit=None)['tracks']]})
            evidence.update(entry='POST /import/spotify-library then /import/spotify-library/start',
                selected_names=[p['name'] for p in selected], report=report, created=created,
                transport='Controlled empty unresolved searches and provider writes; real existing Collection and source input',
                saved_report_unchanged=store.settings.spotify_import_job()['report'] == report)
            evidence['musicbrainz_evidence_requests'] = provider_evidence
            evidence['musicbrainz_scope'] = 'Real captured responses for reopened cases; other responses controlled empty'
            report_file('spotify-http-comparison-review.json').write_text(
                json.dumps(evidence, indent=2, ensure_ascii=False) + '\n')
            named = next(p for p in created if p['title'] == 'Ritueel')
            named_ids = {row['video_id']: row['recording_id'] for row in named['tracks']}
            assert named_ids['B4epwsRTmjQ'] == 2620  # Gaivotas
            assert named_ids['rkNMUgL8hlM'] == 2621  # State 20
            assert named_ids['tC7fq3rAFEo'] == 1790  # Mosaic
            assert named_ids['yu4ZmA7_q8w'] == 580  # Rooms - Mixed
            assert [r['video_id'] for r in named['tracks']] == named['provider_order']
            assert evidence['saved_report_unchanged']
            by_name = {row['name']: row for row in report['details']['playlists']}
            assert by_name['Astatine']['reason'] == 'already_exists'
            for name in ('Groovy Downtempo', 'Monkey Juice'):
                assert by_name[name]['reason'] == 'already_exists', by_name[name]
