"""Source projection, occurrence agreement and conflict retirement share writes."""
from yt_playlist.repos import album_catalog, album_tracklists, catalog_keys, metadata_runtime, track_sources


def test_effective_metadata_explicit_choice_and_library_preference(store):
    entry = store.tracks.upsert_track('source-projection', 'Projection', 'Projection artist',
                                     album='Original album', duration_s=100, library=False)
    rid = store.tracks.recording_for_source('source-projection')
    def projection():
        return tuple(store.conn.execute('SELECT effective_album,effective_duration_s,has_playable_source '
                                        'FROM recordings WHERE id=?', (rid,)).fetchone())
    assert projection() == ('Original album', 100, 1)
    with store.conn.atomic():
        metadata_runtime.choose(store.conn, entry, 'album', 'Chosen album', now=10.)
    assert projection() == ('Chosen album', 100, 1)
    with store.conn.atomic():
        track_sources.write_field(store.conn, entry, 'album', 'Provider album')
    assert projection() == ('Chosen album', 100, 1)
    with store.conn.atomic():
        metadata_runtime.choose(store.conn, entry, 'album', withdraw=True, now=11.)
    assert projection() == ('Provider album', 100, 1)
    with store.conn.atomic():
        second = track_sources.create(store.conn, rid, 'source-projection-second', None, 'Second', 'Projection artist')
        track_sources.write_field(store.conn, second, 'album', 'Saved album')
        track_sources.write_field(store.conn, second, 'duration_s', 200)
        track_sources.save_to_library(store.conn, (second,), 12.)
    assert projection() == ('Saved album', 200, 1)
    with store.conn.atomic():
        track_sources.remove_from_library(store.conn, 'source-projection-second')
    assert projection() == ('Provider album', 100, 1)
    with store.conn.atomic():
        track_sources.write_field(store.conn, entry, 'available', 0)
    assert projection() == ('Saved album', 200, 1)


def test_reassociation_updates_occurrence_and_both_source_projections(store):
    entries, ids = [], []
    for i in range(2):
        entries.append(store.tracks.upsert_track(f'projection-move-{i}', f'Projection {i}', 'Projection artist'))
        ids.append(store.tracks.recording_for_source(f'projection-move-{i}'))
    with store.conn.atomic():
        album = album_catalog.observe(store.conn, 'projection-move-album', title='Projection album')
        listing = album_tracklists.begin(store.conn, album, 'projection-move-album', expected_count=1)
        occurrence = album_tracklists.occurrence(store.conn, listing, entry_id=entries[0], position=0)
        album_tracklists.finish(store.conn, listing, complete=True)
        track_sources.reassign(store.conn, 'projection-move-0', ids[1])
    assert store.conn.execute('SELECT recording_id FROM album_track_occurrences WHERE id=?', (occurrence,)).fetchone()[0] == ids[1]
    assert store.conn.execute('SELECT has_playable_source FROM recordings WHERE id=?', (ids[0],)).fetchone()[0] == 0
    assert store.conn.execute('SELECT has_playable_source FROM recordings WHERE id=?', (ids[1],)).fetchone()[0] == 1


def test_source_and_recording_retirement_remove_runtime_conflict_heads(store):
    with store.conn.atomic():
        rid = store.conn.execute("INSERT INTO recordings(identity_key) VALUES ('projection-retire')").lastrowid
        entry = track_sources.create(store.conn, rid, 'projection-retire', None, 'Retire projection', 'Projection artist')
        metadata_runtime.store_conflict(store.conn, entry, rid, 'album', 'item', 999001, 0, 1, 10.)
        metadata_runtime.store_conflict(store.conn, entry, rid, 'bpm', 'recording', 999002, 0, 1, 10.)
        assert track_sources.delete(store.conn, entry)
        assert store.conn.execute('SELECT count(*) FROM metadata_conflicts WHERE runtime_id=999001').fetchone()[0] == 0
        assert catalog_keys.delete_recording(store.conn, rid)
    assert store.conn.execute('SELECT count(*) FROM metadata_conflicts WHERE runtime_id=999002').fetchone()[0] == 0


def test_local_reassociation_publishes_selected_score_evidence_and_replay_is_quiet(store, tmp_path, monkeypatch):
    from copy import deepcopy
    import pytest
    from tests.test_local_source_storage import snapshot
    from yt_playlist.repos import vibe_model_queries
    saved = snapshot(tmp_path)
    for row in saved['files'].values():
        row['album'] = ''
    store.tracks.publish_local_music(saved, 10.)
    def owners():
        return dict(store.conn.execute("SELECT local_id,recording_id FROM track_sources WHERE source_type='local'"))
    def revision():
        return store.conn.execute('SELECT evidence_revision FROM rec_vibe_pending WHERE position=0').fetchone()[0]
    before, original = revision(), owners()
    identified = deepcopy(saved)
    identified['files']['local-file-0']['identification'] = {
        'verified': True, 'recording_id': '11111111-1111-4111-8111-111111111111',
        'title': 'Song 0', 'artist': 'Artist'}
    def abort(_conn):
        raise RuntimeError('local evidence notification failed')
    with monkeypatch.context() as failure:
        failure.setattr(vibe_model_queries, 'evidence_changed', abort)
        with pytest.raises(RuntimeError, match='local evidence notification'):
            store.tracks.publish_local_music(identified, 11., previous=saved)
    assert owners() == original and revision() == before
    store.tracks.publish_local_music(identified, 11., previous=saved)
    assert owners()['local-file-0'] != original['local-file-0']
    assert revision() == before+1
    store.tracks.publish_local_music(identified, 12., previous=identified)
    assert revision() == before+1
