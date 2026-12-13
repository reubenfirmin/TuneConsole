"""Sample state changes queue preparation and embedding retirement stays atomic."""
import pytest

from tests.test_audio_vibes import sample
from yt_playlist.repos import sample_identity, content_work, catalog_keys, research_replay


def test_sample_reservation_completion_replay_remap_and_rollback(store, monkeypatch):
    data = sample()
    store.tracks.upsert_track(data['video_id'], data['title'], data['artist'])
    rid = store.tracks.recording_for_source(data['video_id'])
    reference = {'filename': 'sample-file', 'content_digest': 'a'*64}
    def revision():
        return store.conn.execute('SELECT revision FROM content_refreshes JOIN recordings USING(identity_key) '
                                  'WHERE id=?', (rid,)).fetchone()[0]
    before = revision()
    store.audio_vibes.repository.reserve_sample(data, reference, 10., expected=[])
    assert revision() == before+1
    store.audio_vibes.repository.complete_sample(data['id'], reference)
    assert revision() == before+2
    store.audio_vibes.repository.complete_sample(data['id'], reference)
    assert revision() == before+2
    def abort(*_args, **_kwargs):
        raise RuntimeError('sample notification failed')
    with monkeypatch.context() as failure:
        failure.setattr(content_work, 'for_recording', abort)
        with pytest.raises(RuntimeError, match='sample notification'):
            with store.conn.atomic():
                sample_identity.remap_files(store.conn, [('replacement', data['id'])])
    assert store.conn.execute('SELECT filename FROM sample_attributes WHERE id=?', (data['id'],)).fetchone()[0] == 'sample-file'
    with store.conn.atomic():
        sample_identity.remap_files(store.conn, [('replacement', data['id'])])
        sample_identity.remap_files(store.conn, [('replacement', data['id'])])
    assert revision() == before+3
    with store.conn.atomic():
        research_replay.remap_file_references(
            store.conn, [('sample_attributes', 'filename')],
            {'replacement': 'replayed'}, [('replayed', data['id'])])
    assert revision() == before+4
    assert store.conn.execute('SELECT filename FROM sample_attributes WHERE id=?', (data['id'],)).fetchone()[0] == 'replayed'


def test_redirect_retires_prepared_outputs_in_same_transaction(store):
    from yt_playlist.repos import prepared_inputs
    ids = []
    for i in range(2):
        store.tracks.upsert_track(f'retire-{i}', f'Retire {i}', 'Retiring artist')
        ids.append(store.tracks.recording_for_source(f'retire-{i}'))
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (ids[0],)).fetchone()[0]
    with store.conn.atomic():
        prepared_inputs.upsert(store.conn, key, {'library': None, 'discovered': None}, 'e'*64, 10., 1)
    with pytest.raises(RuntimeError):
        with store.conn.atomic():
            catalog_keys.redirect(store.conn, *ids, 'user', '{}')
            raise RuntimeError('rollback redirect')
    assert store.conn.execute('SELECT 1 FROM prepared_recording_inputs WHERE recording_id=?', (ids[0],)).fetchone()
    with store.conn.atomic():
        catalog_keys.redirect(store.conn, *ids, 'user', '{}')
    assert not store.conn.execute('SELECT 1 FROM prepared_recording_inputs WHERE recording_id=?', (ids[0],)).fetchone()


def test_artist_redirect_retires_its_embeddings_and_preserves_other_owners(store):
    from yt_playlist.repos import artist_catalog, embedding_files
    ids = [store.artists.ensure_artist(f'Embedding retirement {i}') for i in range(3)]
    ids[1] = store.artists.ensure_artist('Embedding retirement 1', provider='youtube',
                                       provider_id='2249-embedding-target', previous=ids[1])
    basis = store.conn.execute("SELECT model_version,dimensions FROM artist_embedding_files WHERE space='content' LIMIT 1").fetchone()
    version, dimensions = tuple(basis) if basis else ('retirement-test', 1)
    with store.conn.atomic():
        embedding_files.publish(store.conn, 'artist', 'content', version, dimensions,
                                [(identity, b'\0'*(dimensions*4), 10., i+1) for i, identity in enumerate(ids)])
    with pytest.raises(RuntimeError, match='rollback redirect'):
        with store.conn.atomic():
            artist_catalog.redirect(store.conn, ids[0], ids[1], 'user', 11.)
            raise RuntimeError('rollback redirect')
    def owners():
        return {row[0] for row in store.conn.execute(
            'SELECT artist_id FROM artist_embedding_files WHERE artist_id IN (?,?,?)', ids)}
    assert owners() == set(ids)
    with store.conn.atomic():
        artist_catalog.redirect(store.conn, ids[0], ids[1], 'user', 11.)
    assert owners() == set(ids[1:])
