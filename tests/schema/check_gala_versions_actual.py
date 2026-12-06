"""Named Gala sources, retained credits and generated-playlist regression."""
from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
from time import perf_counter, time
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.library import track_detail
from yt_playlist.library.playlist_generated import create_generated_playlist
from yt_playlist.rec import catalog_work_grooming, home_cards, recipes
from yt_playlist.rec.surfaces import ForYouItem
from yt_playlist.repos import catalog_grooming, worker_settings
from yt_playlist.util.version_policy import VersionSelection


def test_gala_source_evidence():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    with closing(Store(path).conn) as conn:
        sources, credits = catalog_grooming._official_album_track_inputs(conn, (1429, 2091))
        report['sources'] = sources
        report['performing_credits'] = credits
        report['identifiers'] = [dict(row) for row in conn.execute(
            'SELECT * FROM recording_identifiers WHERE recording_id IN (1429,2091) ORDER BY id')]
        report['incident_playlist'] = [dict(row) for row in conn.execute(
            'SELECT position,recording_id,track_source_id FROM playlist_items '
            'WHERE playlist_id=960 ORDER BY position')]
        report_file('gala-source-evidence.json').write_text(json.dumps(report, indent=2))
        assert {row['recording_id'] for row in sources} >= {1429, 2091}
        assert {row['recording_id'] for row in report['incident_playlist']} >= {1429, 2091}


def test_gala_writer_evidence_reaches_versions_preview_and_saved_mix(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time()
        recordings = (1429, 2091)
        # The baseline may already retain these credits from an earlier pass.
        # Begin a bounded local pass at the family, independently of acquisition.
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.STATE, json.dumps({'version_cursor': 1428}))
        sources, original_credits = catalog_grooming._official_album_track_inputs(store.conn, recordings)
        assert [row['recording_id'] for row in sources] == list(recordings)
        assert [len(original_credits[row['source_id']]) for row in sources] == [3, 1]
        keys = dict(store.conn.execute('SELECT id,identity_key FROM recordings WHERE id IN (1429,2091)'))
        identifiers = [tuple(row) for row in store.conn.execute(
            'SELECT * FROM recording_identifiers WHERE recording_id IN (1429,2091) ORDER BY id')]
        playlists = [tuple(row) for row in store.conn.execute(
            'SELECT playlist_id,position,recording_id,track_source_id FROM playlist_items '
            'WHERE playlist_id IN (959,960) ORDER BY playlist_id,position')]
        assert {row[2] for row in playlists if row[0] == 960} >= set(recordings)
        capture = json.loads((Path(__file__).parents[1] / 'fixtures/gala_song_credits.json').read_text())
        by_video = {row['video_id']: row for row in capture['sources']}
        youtube = SimpleNamespace(
            get_song=lambda video: {'videoDetails': by_video[video]['details']},
            get_song_credits=lambda browse: by_video[browse.removeprefix('MPTC')]['credits'])

        def unavailable(*_, **__):
            raise IntegrationUnavailable('musicbrainz', 'Controlled MusicBrainz HTTP 503', now + 3600)

        monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', unavailable)
        monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_details', unavailable)
        batches = []
        for recording in recordings:
            with store.conn.atomic():
                worker_settings.save(store.conn, catalog_grooming.WORK_STATE,
                    json.dumps({'metadata_search': True, 'cursor': recording - 1}))
            started = perf_counter()
            assert catalog_work_grooming._run_work_one(store, now, clients=lambda: {1: youtube})
            proof = store.enrichment_state.source_observation(recording, 'youtube', 'item',
                next(row['video_id'] for row in sources if row['recording_id'] == recording), 'song_credits')
            assert proof and len(proof['writers']) == 3
            assert str(recording) in json.loads(worker_settings.read(store.conn, catalog_grooming.WORK_STATE))['retries']
            batches.append({'recording': recording, 'seconds': perf_counter() - started, 'proof': proof})
        # New proof makes the existing local sweep due, including the older peer.
        state = catalog_grooming._state(store.conn)
        assert not state.get('song_versions_done') and state['version_cursor'] <= 1428
        for _ in range(10):
            store.tracks.groom_catalog_batch(now)
            policy = store.tracks.version_policy()
            if not VersionSelection(policy, existing=[keys[1429]]).permits(keys[2091]):
                break
        else:
            pytest.fail('Gala writer relationship did not reach the normal bounded sweep')
        common = set(policy['confirmed_memberships'][keys[1429]]) & set(policy['confirmed_memberships'][keys[2091]])
        assert common
        detail = store.tracks.recording_relationships('Qvu033SBMYU')
        variants = track_detail.variants(store, store.tracks.recording_detail(1429), detail)
        assert {row['recording_id'] for row in variants} >= set(recordings)
        items = [ForYouItem(row['orig_title'], row['orig_artist'], row['album'], row['video_id'],
                           None, 1, 'most-played', keys[row['recording_id']], 'comfort') for row in sources]
        monkeypatch.setattr(recipes, 'roll_recipe', lambda *args, **kwargs: {
            'facets': {}, 'journey': 'shuffle', 'dj': {'seed': 1}})
        card = home_cards._carded(store, 'comfort', 'Comfort listening', items, now=now, version_policy=policy)
        assert len(card['tracks']) == 1
        saved = create_generated_playlist(store, 'Gala writer regression',
            [{**asdict(item), 'duration': next(row['duration_s'] for row in sources
                                              if row['video_id'] == item.video_id)} for item in items], None, now=now)
        assert len(saved['tracks']) == 1 and saved['excluded_versions'] == 1
        persisted = [dict(row) for row in store.conn.execute('''
            SELECT pi.recording_id,pi.track_source_id FROM playlist_items pi
            JOIN playlists p ON p.id=pi.playlist_id WHERE p.title='Gala writer regression'
        ''')]
        assert len(persisted) == 1 and persisted[0]['recording_id'] in recordings
        assert catalog_grooming._official_album_track_inputs(store.conn, recordings) == (sources, original_credits)
        assert [tuple(row) for row in store.conn.execute(
            'SELECT * FROM recording_identifiers WHERE recording_id IN (1429,2091) ORDER BY id')] == identifiers
        assert [tuple(row) for row in store.conn.execute(
            'SELECT playlist_id,position,recording_id,track_source_id FROM playlist_items '
            'WHERE playlist_id IN (959,960) ORDER BY playlist_id,position')] == playlists
        with closing(Store(path).conn) as restarted:
            from yt_playlist.repos.recording_relationships import policy as read_policy
            assert not VersionSelection(read_policy(restarted), existing=[keys[1429]]).permits(keys[2091])
        report.update(sources=sources, credits=original_credits, provider_capture=capture,
            work_batches=batches, shared_groups=sorted(common), saved=persisted,
            preview_recordings=[item.key for item in card['tracks']],
            original_sources_identifiers_credits_and_playlists_preserved=True,
            limits='Private library; captured public YouTube responses replayed with controlled work cursor and '
                   'MusicBrainz outage; card sequencing controlled; normal bounded local sweep; no audio or provider writes.')
        report_file('gala-versions.json').write_text(json.dumps(report, indent=2))
