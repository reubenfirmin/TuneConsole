"""Replay the reported Columbia pair through the worker and generated-playlist paths."""
from contextlib import closing
from dataclasses import asdict
import json
from time import perf_counter, time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.library import track_detail
from yt_playlist.library.playlist_generated import create_generated_playlist
from yt_playlist.rec import home_cards, recipes
from yt_playlist.rec.surfaces import ForYouItem
from yt_playlist.repos import catalog_grooming, worker_settings
from yt_playlist.util.version_policy import VersionSelection


def test_columbia_versions_across_albums_reach_preview_and_saved_mix(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time()
        recordings = (854, 5807)
        sources = [dict(row) for row in store.conn.execute('''
            SELECT s.id,s.recording_id,s.video_id,s.orig_title,s.orig_artist,s.album,s.duration_s,
                   s.video_type,s.artist_browse_id,s.album_browse_id,r.identity_key
            FROM track_sources s JOIN recordings r ON r.id=s.recording_id
            WHERE s.video_id IN ('GUPawrbV1U4','CLWX8yBYfzI') ORDER BY s.recording_id
        ''')]
        assert [row['recording_id'] for row in sources] == list(recordings)
        assert {row['orig_title'] for row in sources} == {'Columbia'}
        assert {row['orig_artist'] for row in sources} == {'Oasis'}
        assert len({row['album'] for row in sources}) == 2
        # Provider durations can be revised between baseline captures. Preserve
        # the actual values below; different-duration matching has unit coverage.
        assert all(377 <= row['duration_s'] <= 378 for row in sources)
        assert len({row['artist_browse_id'] for row in sources}) == 1
        identifiers_before = [tuple(row) for row in store.conn.execute('''
            SELECT * FROM recording_identifiers WHERE recording_id IN (854,5807) ORDER BY id
        ''')]
        original_playlist = [tuple(row) for row in store.conn.execute('''
            SELECT position,recording_id,track_source_id FROM playlist_items
            WHERE playlist_id=959 ORDER BY position
        ''')]
        assert {row[1] for row in original_playlist} >= set(recordings)
        monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 1)
        batches = []
        for recording in recordings:
            # Focus the normal bounded worker entry point on each named record.
            # Only the private snapshot's cursor is controlled; metadata is real.
            with store.conn.atomic():
                worker_settings.save(store.conn, catalog_grooming.STATE, json.dumps({
                    'album_done': True, 'version_cursor': recording - 1}))
            started = perf_counter()
            store.tracks.groom_catalog_batch(now)
            assert catalog_grooming._state(store.conn)['version_cursor'] == recording
            batches.append({'recording_id': recording, 'seconds': perf_counter() - started})
        keys = {row['recording_id']: row['identity_key'] for row in sources}
        policy = store.tracks.version_policy()
        memberships = policy['confirmed_memberships']
        common = set(memberships[keys[854]]) & set(memberships[keys[5807]])
        assert common
        assert not VersionSelection(policy, existing=[keys[854]]).permits(keys[5807])
        detail = store.tracks.recording_relationships('GUPawrbV1U4')
        assert 5807 in {row['id'] for members in detail['group_members'].values() for row in members}
        current_track = store.tracks.recording_detail(854)
        versions = track_detail.variants(store, current_track, detail)
        assert {row['recording_id'] for row in versions} >= set(recordings)
        items = [ForYouItem(row['orig_title'], row['orig_artist'], row['album'], row['video_id'],
                           None, 1, 'most-played', row['identity_key'], 'comfort') for row in sources]
        # Control only sequencing so both actual records are offered to the card.
        monkeypatch.setattr(recipes, 'roll_recipe', lambda *args, **kwargs: {
            'facets': {}, 'journey': 'shuffle', 'dj': {'seed': 1}})
        card = home_cards._carded(store, 'comfort', 'Comfort listening', items, now=now,
                                  version_policy=policy)
        assert len(card['tracks']) == 1
        result = create_generated_playlist(store, 'Columbia version regression',
            [{**asdict(item), 'duration': sources[index]['duration_s']} for index, item in enumerate(items)],
            None, now=now)
        assert len(result['tracks']) == 1 and result['excluded_versions'] == 1
        saved = [dict(row) for row in store.conn.execute('''
            SELECT pi.recording_id,pi.track_source_id FROM playlist_items pi
            JOIN playlists p ON p.id=pi.playlist_id
            WHERE p.title='Columbia version regression' ORDER BY pi.position
        ''')]
        assert len(saved) == 1 and saved[0]['recording_id'] in recordings
        assert [tuple(row) for row in store.conn.execute('''
            SELECT * FROM recording_identifiers WHERE recording_id IN (854,5807) ORDER BY id
        ''')] == identifiers_before
        assert [tuple(row) for row in store.conn.execute('''
            SELECT position,recording_id,track_source_id FROM playlist_items
            WHERE playlist_id=959 ORDER BY position
        ''')] == original_playlist
        assert [dict(row) for row in store.conn.execute('''
            SELECT s.id,s.recording_id,s.video_id,s.orig_title,s.orig_artist,s.album,s.duration_s,
                   s.video_type,s.artist_browse_id,s.album_browse_id,r.identity_key
            FROM track_sources s JOIN recordings r ON r.id=s.recording_id
            WHERE s.video_id IN ('GUPawrbV1U4','CLWX8yBYfzI') ORDER BY s.recording_id
        ''')] == sources
        with closing(Store(path).conn) as restarted:
            from yt_playlist.repos.recording_relationships import policy as read_policy
            assert not VersionSelection(read_policy(restarted), existing=[keys[854]]).permits(keys[5807])
        report_file('columbia-versions.json').write_text(json.dumps({
            'sources': sources, 'worker_batches': batches, 'shared_groups': sorted(common),
            'preview_recordings': [item.key for item in card['tracks']], 'saved': saved,
            'distinct_recording_and_source_ids_preserved': True,
            'candidate_identifiers_unchanged': True, 'original_playlist_unchanged': True,
            'limits': 'Private library snapshot; controlled cursor and sequencing; no provider or audio calls.',
        }, indent=2))
