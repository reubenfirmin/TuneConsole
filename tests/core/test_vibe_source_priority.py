"""Ordinary upgrade changes source priority without changing saved calculations."""
from contextlib import closing

from tests.audio_model_support import save_measured_vibe
from tests.genre_catalog_support import bound_catalog
from tests.core.predecessor_catalog import seed_entry
from yt_playlist.core import metadata_file_contract
from yt_playlist.core.migrations import metadata_file_layout, migrate, regular, schema_bootstrap
from yt_playlist.core.native_metadata_policy import source_key as native_source_key
from yt_playlist.composition.store import Store


def test_upgrade_prefers_saved_prediction_and_preserves_refresh_progress(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    path = tmp_path / 'installed.db'
    store = Store(path)
    with closing(store.conn) as conn:
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:283])
            migrate(conn)
        store._bind_repositories()
        entry = seed_entry(conn, 'target', 'Target', 'Artist')
        recording = store.tracks.catalog_subject(entry)['recording_id']
        mbid = '11111111-2222-3333-4444-555555555555'
        source_key = native_source_key('acousticbrainz', 'recording', mbid)
        native_file = metadata_file_layout.metadata_path(
            path.with_name(path.name + '.metadata-runtime'), 'native', (source_key,), 1
        )
        native_file.parent.mkdir(parents=True, exist_ok=True)
        native_file.write_bytes(
            metadata_file_contract.encode('native', (source_key,), 1, {'field_sources': {}, 'history': []})
        )
        with conn.atomic():
            conn.execute('UPDATE recordings SET mb_recording_id=?,effective_mb_recording_id=? WHERE id=?',
                         (mbid, mbid, recording))
            conn.execute(
                "INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,status) "
                "VALUES (?,'musicbrainz','recording',?,'musicbrainz','accepted')",
                (recording, mbid),
            )
            conn.execute(
                "INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id) "
                "VALUES (?,'acousticbrainz','recording',?)",
                (source_key, mbid),
            )
            conn.execute(
                "INSERT INTO rec_musical_links(source_key,recording_id,delivery_id,acousticbrainz_classifiers) "
                "VALUES (?,?,'run-1','[0.2,0.2,0.2,0.2,0.2,0.2,0.2,0.2]')",
                (source_key, recording),
            )
            conn.execute("UPDATE recordings SET acousticbrainz_estimates=? WHERE id=?",
                         ('{"relax":[0.9,"provider-input"]}', recording))
            version = conn.execute("INSERT INTO vibe_versions(value) VALUES ('saved-prediction')").lastrowid
            prediction = conn.execute('INSERT INTO predictions(recording_id,vibe,score,support,kind,'
                "lineage_complete,policy_version_id,predicted_at) VALUES (?,'relax',.4,.3,'artist',0,?,20.)",
                (recording, version)).lastrowid
            conn.execute('INSERT INTO recording_vibes(recording_id,vibe,score,support,source,prediction_id,'
                "inputs_version_id) VALUES (?,'relax',.4,.3,'artist',?,?)", (recording, prediction, version))
            conn.execute('DELETE FROM rec_vibe_pending WHERE position>0')
            conn.execute("INSERT INTO rec_vibe_pending(group_key,cursor) VALUES ('*','visited')")
        assert conn.execute("SELECT source FROM served_vibe_fits WHERE vibe='relax'").fetchone()[0] == 'acousticbrainz_estimate'
        prediction_fields = 'id,recording_id,vibe,score,support,kind,predicted_at'
        fit_fields = 'recording_id,vibe,score,support,source,prediction_id'
        before = list(map(tuple, conn.execute(f'SELECT {prediction_fields} FROM predictions')))
        current = list(map(tuple, conn.execute(f'SELECT {fit_fields} FROM recording_vibes')))

        store.init_schema()
        assert tuple(conn.execute("SELECT source,score,prediction_id FROM served_vibe_fits WHERE vibe='relax'").fetchone()) == (
            'artist', .4, prediction)
        assert list(map(tuple, conn.execute(f'SELECT {prediction_fields} FROM predictions'))) == before
        assert list(map(tuple, conn.execute(f'SELECT {fit_fields} FROM recording_vibes'))) == current
        assert dict(conn.execute('SELECT group_key,cursor FROM rec_vibe_pending WHERE position>0')) == {
            '*': 'visited', '*next': ''}
        with conn.atomic():
            save_measured_vibe(conn, recording, 'relax', .1)
        assert tuple(conn.execute("SELECT source,score FROM served_vibe_fits WHERE vibe='relax'").fetchone()) == (
            'audio_measurement', .1)
        with conn.atomic():
            conn.execute('DELETE FROM recording_vibes WHERE recording_id=?', (recording,))
            conn.execute("UPDATE rec_vibe_pending SET cursor='continued' WHERE group_key='*'")
        assert tuple(conn.execute("SELECT source,score FROM served_vibe_fits WHERE vibe='relax'").fetchone()) == (
            'acousticbrainz_estimate', .9)
        assert conn.execute('PRAGMA foreign_key_check').fetchone() is None

    reopened = Store(path)
    with closing(reopened.conn) as conn:
        reopened.init_schema()
        assert dict(conn.execute('SELECT group_key,cursor FROM rec_vibe_pending WHERE position>0')) == {
            '*': 'continued', '*next': ''}
