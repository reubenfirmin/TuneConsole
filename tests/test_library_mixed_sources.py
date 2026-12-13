"""Missing dual-source data must not prevent testing ordinary source choices."""
import pytest

from tests.library_image.mixed_sources import recording_cases
from yt_playlist.repos import track_sources


@pytest.mark.parametrize('matched', [False, True])
def test_mixed_source_cases_keep_real_identities_and_report_controlled_fallback(store, tmp_path, capsys, matched):
    path = tmp_path / 'audio.wav'
    path.write_bytes(b'RIFF')  # Queue planning checks presence; this test never plays audio.
    with store.conn:
        def recording(identity):
            return store.conn.execute('INSERT INTO recordings(identity_key,title,artist) VALUES (?,?,?)',
                                      (identity, identity, 'Artist')).lastrowid

        def local(identity):
            result = recording(identity)
            track_sources.create(store.conn, result, None, None, identity, 'Artist', local={
                'local_id': identity, 'local_root': str(tmp_path), 'local_path': str(path),
                'local_file': {'revision': [1, 2, 3, 4], 'details': {}}, 'local_present': 1})
            return result

        local_only = local('actual-local')
        youtube_only = recording('actual-youtube')
        track_sources.create(store.conn, youtube_only, 'actual-youtube', None, 'YouTube song', 'Artist')
        dual = None
        if matched:
            dual = local('actual-dual')
            track_sources.create(store.conn, dual, 'actual-dual', None, 'Dual song', 'Artist')
    before = [tuple(row) for row in store.conn.execute('SELECT * FROM track_sources ORDER BY id')]

    ids, sources = recording_cases(store)

    assert ids[0] == local_only and ids[2] == youtube_only
    assert set(sources[local_only]) == {'local'}
    assert set(sources[youtube_only]) == {'youtube'}
    assert set(sources[ids[1]]) == {'local', 'youtube'}
    after = [tuple(row) for row in store.conn.execute('SELECT * FROM track_sources ORDER BY id')]
    assert after[:len(before)] == before
    if matched:
        assert ids[1] == dual and after == before
        assert capsys.readouterr().out == ''
    else:
        assert ids[1] not in (local_only, youtube_only)
        assert len(after) == len(before) + 2
        assert 'no real match asserted' in capsys.readouterr().out
