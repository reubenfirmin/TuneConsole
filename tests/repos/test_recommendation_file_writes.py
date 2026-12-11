"""Recommendation file identities commit pending and require exact completion."""
import pytest

from yt_playlist.repos import recommendation_file_writes as writes


@pytest.fixture
def receipts(store):
    return store.conn


@pytest.mark.parametrize('changed', ['identity', 'owner', 'surface', 'key', 'digest', 'size'])
def test_completion_requires_the_reserved_record_and_body(receipts, changed):
    with receipts:
        identity = writes.reserve(receipts, 'home_display_files', 'album_prepared', '0', ('a' * 64, 12))
    values = dict(identity=identity, owner='home_display_files', surface='album_prepared',
                  key='0', digest='a' * 64, size=12)
    values[changed] = dict(identity=identity + 1, owner='listening_output_files', surface='home_discovery',
                           key='1', digest='b' * 64, size=13)[changed]
    with pytest.raises(ValueError, match='reservation changed'), receipts:
        writes.complete(receipts, values['identity'], values['owner'], values['surface'], values['key'],
                        (f'/files/by-id/{identity % 256:02x}/{identity}.json',
                         values['digest'], values['size']))
    assert receipts.execute('SELECT file_status FROM collection_file_writes WHERE id=?', (identity,)).fetchone()[0] == 'pending'
    with receipts:
        writes.complete(receipts, identity, 'home_display_files', 'album_prepared', '0',
                        (f'/files/by-id/{identity % 256:02x}/{identity}.json', 'a' * 64, 12))
    assert receipts.execute('SELECT file_status FROM collection_file_writes WHERE id=?', (identity,)).fetchone()[0] == 'ready'


@pytest.mark.parametrize('filename', ['/files/by-id/02/2.json', '/files/by-id/00/1.json',
                                      '/files/aa/' + 'a' * 64 + '.json'])
def test_completion_rejects_crossed_or_noncanonical_file_receipts(receipts, filename):
    with receipts:
        identity = writes.reserve(receipts, 'home_display_files', 'album_prepared', '0', ('a' * 64, 12))
        other = writes.reserve(receipts, 'home_display_files', 'album_prepared', '0', ('a' * 64, 12))
    assert (identity, other) == (1, 2)
    with pytest.raises(ValueError, match='reservation changed'), receipts:
        writes.complete(receipts, identity, 'home_display_files', 'album_prepared', '0', (filename, 'a' * 64, 12))
    assert [status for status, in receipts.execute(
        'SELECT file_status FROM collection_file_writes WHERE id IN (?,?) ORDER BY id', (identity, other)
    )] == ['pending', 'pending']
