"""Actual source evidence for the catalog's outstanding named relationships."""
from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
from time import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.library import track_detail
from yt_playlist.rec import catalog_source_grooming, catalog_work_grooming, home_cards, recipes
from yt_playlist.rec.surfaces import ForYouItem
from yt_playlist.repos import catalog_artist_evidence, catalog_grooming, catalog_source_grooming as source_repo, worker_settings
from yt_playlist.util.version_policy import VersionSelection, capture
from yt_playlist.web.app import create_app


RECORDINGS = (263, 559, 596, 804, 1953, 2990)


def test_named_source_and_retained_provider_inputs():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        marks = ','.join('?' for _ in RECORDINGS)
        sources = [dict(row) for row in store.conn.execute(
            f'SELECT * FROM track_sources WHERE recording_id IN ({marks}) ORDER BY id', RECORDINGS)]
        identifiers = [dict(row) for row in store.conn.execute(
            f'SELECT * FROM recording_identifiers WHERE recording_id IN ({marks}) ORDER BY id', RECORDINGS)]
        report.update(sources=sources, identifiers=identifiers,
            artist_context=[dict(row) for row in store.conn.execute('''
                SELECT DISTINCT a.id,a.name,a.provisional,a.contextual_credit,a.redirect_artist_id
                FROM artists a JOIN entry_artists c ON c.artist_id=a.id
                JOIN track_sources s ON s.id=c.entry_id WHERE s.recording_id IN (263,559,596,804,1953,2990)
            ''')],
            credits=catalog_artist_evidence.source_credits(store.conn, [row['id'] for row in sources]),
            work_subjects=[catalog_grooming._work_subject(store.conn, recording) for recording in RECORDINGS])
        by_video = {row['video_id']: row['id'] for row in sources if row['video_id']}
        report['retained_work_observations'] = [dict(reference=row,
            observation=store.enrichment_state.source_observation(by_video[row['input_video_id']], 'musicbrainz',
                'recording', row['value'], 'work_relations')) for row in identifiers
            if row['scheme'] == 'musicbrainz' and row['entity_type'] == 'recording'
            and row['input_video_id'] in by_video]
        report_file('named-source-evidence.json').write_text(json.dumps(report, indent=2))
        assert {row['recording_id'] for row in sources} == set(RECORDINGS)


def test_named_relationships_recover_reach_versions_and_saved_mix(monkeypatch):
    report = {'limits': 'Private actual library; captured public YouTube replies and controlled '
              'MusicBrainz outage. Existing verified exact Rust source, no new audio or provider writes. '
              'Provider cursors positioned at named inputs; normal bounded local song sweeps.'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time()
        sources, credits = catalog_grooming._official_album_track_inputs(store.conn, RECORDINGS)
        tracks = {row['recording_id']: row for row in sources}
        assert set(tracks) >= set(RECORDINGS)
        keys = dict(store.conn.execute('SELECT id,identity_key FROM recordings'))
        source_rows = [dict(row) for row in store.conn.execute(
            'SELECT * FROM track_sources WHERE recording_id IN (263,559,596,804,1953,2990) ORDER BY id')]
        curated = [tuple(row) for row in store.conn.execute(
            'SELECT playlist_id,position,recording_id,track_source_id FROM playlist_items '
            'WHERE playlist_id IN (959,960) ORDER BY playlist_id,position')]
        assert curated
        old_rust_artist = store.artists.track_credits(559)[0]['artist_id']
        assert store.artists.repository.identity_inputs(old_rust_artist)['ambiguous']
        # No pre-existing cloud MusicBrainz recording ID may supply eligibility.
        with store.conn.atomic():
            store.conn.execute("DELETE FROM recording_identifiers WHERE scheme='musicbrainz' "
                "AND entity_type='recording' AND recording_id IN (263,559,596,804,1953,2990)")
            worker_settings.save(store.conn, source_repo.STATE, json.dumps({'retained_cursor': 558}))
        assert catalog_source_grooming.run_one(store, now, {})
        assert store.artists.track_credits(559)[0]['artist_id'] == store.artists.track_credits(17034)[0]['artist_id']
        assert store.conn.execute('SELECT redirect_artist_id FROM artists WHERE id=?',
                                 (old_rust_artist,)).fetchone()[0] is None
        assert store.tracks.catalog_source_subject(559)['artist_browse_id'] is None

        provider_capture = json.loads((Path(__file__).parents[1] / 'fixtures/named_cover_song_credits.json').read_text())
        by_video = {row['video_id']: row for row in provider_capture['sources']}
        youtube = SimpleNamespace(get_song=lambda video: {'videoDetails': by_video[video]['details']},
            get_song_credits=lambda browse: by_video[browse.removeprefix('MPTC')]['credits'])

        def unavailable(*_, **__):
            raise IntegrationUnavailable('musicbrainz', 'Controlled MusicBrainz HTTP 503', now + 3600)

        monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', unavailable)
        proofs = []
        for recording in (263, 804, 1953, 2990):
            with store.conn.atomic():
                worker_settings.save(store.conn, catalog_grooming.WORK_STATE,
                    json.dumps({'metadata_search': True, 'cursor': recording - 1}))
            assert catalog_work_grooming._run_work_one(store, now, clients=lambda: {1: youtube})
            source = tracks[recording]
            proof = store.enrichment_state.source_observation(source['source_id'], 'youtube', 'item',
                source['video_id'], 'song_credits')
            assert proof and proof['writers']
            proofs.append(proof)
        for batch in range(30):
            store.tracks.groom_catalog_batch(now)
            policy = store.tracks.version_policy()
            if all(not VersionSelection(policy, existing=[keys[first]]).permits(keys[second])
                   for first, second in ((559, 596), (263, 1953), (804, 2990))):
                break
        else:
            pytest.fail('Named relationships did not reach the normal bounded song sweep')
        relationships = []
        for first, second in ((559, 596), (263, 1953), (804, 2990)):
            common = set(policy['confirmed_memberships'][keys[first]]) & set(
                policy['confirmed_memberships'][keys[second]])
            assert any(group.startswith('youtube-song-version:') for group in common)
            detail = store.tracks.recording_relationships(tracks[first]['video_id'])
            variants = track_detail.variants(store, store.tracks.recording_detail(first), detail)
            assert {row['recording_id'] for row in variants} >= {first, second}
            relationships.append(dict(recordings=[first, second], groups=sorted(common),
                                      variants=[row['recording_id'] for row in variants]))
        groups = [set(policy['confirmed_memberships'][keys[recording]]) for recording in (559, 263, 804)]
        assert all(groups[a].isdisjoint(groups[b]) for a, b in ((0, 1), (0, 2), (1, 2)))
        items = [ForYouItem(row['orig_title'], row['orig_artist'], row['album'], row['video_id'],
                           None, 1, 'most-played', keys[recording], 'comfort')
                 for recording, row in tracks.items() if recording in RECORDINGS]
        monkeypatch.setattr(recipes, 'roll_recipe', lambda *args, **kwargs: {
            'facets': {}, 'journey': 'shuffle', 'dj': {'seed': 1}})
        card = home_cards._carded(store, 'comfort', 'Comfort listening', items, now=now, version_policy=policy)
        assert len(card['tracks']) == 3
        selected = [asdict(item) for item in card['tracks']]
        durations = {row['video_id']: row['duration_s'] for row in tracks.values()}
        by_key = {key: recording for recording, key in keys.items()}
        selected_recordings = {by_key[item['key']] for item in selected}
        assert all(len(selected_recordings & set(pair)) == 1 for pair in ((559, 596), (263, 1953), (804, 2990)))
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            rejected = client.post('/home/generate', data={
                'name': 'Named duplicate versions', 'mix_card': '1', 'launch_id': 'named-duplicate',
                'tracks': json.dumps([{**asdict(item), 'duration': durations[item.video_id]} for item in items]),
                'recipe': json.dumps({'version_policy': capture(policy)}),
            }, headers={'HX-Request': 'true'})
            assert rejected.status_code == 200 and rejected.json() == {'rejected': True}
            response = client.post('/home/generate', data={
                'name': 'Named distinct songs', 'mix_card': '1', 'launch_id': 'named-distinct',
                'tracks': json.dumps([{**item, 'duration': durations[item['video_id']]} for item in selected]),
                'recipe': json.dumps({'version_policy': capture(policy)}),
            }, headers={'HX-Request': 'true'})
            assert response.status_code == 200, response.text
            saved = response.json()
            assert saved['added'] == 3
            playlist_id = int(saved['playlist_url'].rsplit('/', 1)[1])
            persisted = store.playlists.device_playlist(playlist_id)
            assert {row['recording_id'] for row in persisted['entries']} == selected_recordings
            page = client.get(saved['playlist_url'])
            assert page.status_code == 200
            assert all(title in page.text for title in ('Rust', 'The Sky Was Pink', 'Zombie'))
        refreshed_sources = [dict(row) for row in store.conn.execute(
            'SELECT * FROM track_sources WHERE recording_id IN (263,559,596,804,1953,2990) ORDER BY id')]
        differences = {before['id']: [field for field in before if before[field] != after[field]]
                       for before, after in zip(source_rows, refreshed_sources) if before != after}
        report['source_changes'] = differences
        # The isolated app cannot access the owner's audio folders. Its ordinary
        # folder check can change availability without changing retained sources.
        assert len(refreshed_sources) == len(source_rows)
        assert all(set(fields) <= {'available', 'effective_available'} for fields in differences.values()), differences
        assert [tuple(row) for row in store.conn.execute(
            'SELECT playlist_id,position,recording_id,track_source_id FROM playlist_items '
            'WHERE playlist_id IN (959,960) ORDER BY playlist_id,position')] == curated
        assert not store.conn.execute("SELECT 1 FROM recording_identifiers WHERE scheme='musicbrainz' "
            "AND entity_type='recording' AND recording_id IN (263,559,596,804,1953,2990)").fetchone()
        report.update(relationships=relationships, proofs=proofs, grooming_batches=batch + 1,
            preview_recordings=sorted(selected_recordings), saved=saved,
            preserved_sources_and_curated_playlists=True, cloud_recording_ids_required=False,
            provider_captured_at=provider_capture['captured_at'])
    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        for _ in range(30):
            restarted.tracks.groom_catalog_batch(now + 3600)
            if catalog_grooming._state(restarted.conn).get('version_cursor', 0) >= 2990:
                break
        policy = restarted.tracks.version_policy()
        assert all(not VersionSelection(policy, existing=[keys[first]]).permits(keys[second])
                   for first, second in ((559, 596), (263, 1953), (804, 2990)))
        assert {row['recording_id'] for row in restarted.playlists.device_playlist(
            playlist_id)['entries']} == selected_recordings
        report['restart_preserved'] = True
    report_file('named-relationships.json').write_text(json.dumps(report, indent=2))
