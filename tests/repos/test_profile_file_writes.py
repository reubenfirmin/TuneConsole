"""Profile receipt identity and rollback on current SQL owners."""
from contextlib import closing
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.repos import profile_file_writes as writes
from yt_playlist.repos.musical_profiles import MusicalProfilesRepo


@pytest.fixture
def conn(file_backed_store):
    return file_backed_store.conn


@pytest.mark.parametrize('changed', ['id', 'kind', 'digest', 'size'])
def test_mismatched_pack_cannot_complete_a_pending_receipt(conn, changed):
    with conn:
        identity, = writes.reserve(conn, [dict(kind='recording', digest=b'x'*32, size=100)])
    reference = ['song', 1, b'x'*32, 2, 'v', 'digest', identity, 100]
    if changed == 'id':
        reference[6] += 1
    elif changed == 'digest':
        reference[2] = b'y'*32
    elif changed == 'size':
        reference[7] += 1
    with pytest.raises(ValueError), conn:
        writes.complete(conn, 'source' if changed == 'kind' else 'recording', [reference])
    assert conn.execute("SELECT file_status FROM collection_file_writes WHERE kind='profile'").fetchone()[0] == 'pending'


def test_reservation_is_committed_and_receipt_update_rolls_back_with_heads(file_backed_store, conn):
    repo = MusicalProfilesRepo(file_backed_store)
    track = file_backed_store.tracks.upsert_track('SONG', 'Song', 'Artist', None, 100)
    subject = file_backed_store.tracks.catalog_subject(track)
    identity, = repo.reserve_files([dict(kind='recording', digest=b'x'*32, size=100)])
    with closing(sqlite3.connect(conn.execute('PRAGMA database_list').fetchone()[2])) as observer:
        assert observer.execute("SELECT file_address,file_status FROM collection_file_writes "
                                "WHERE kind='profile'").fetchone() == (identity, 'pending')
    assert not conn.in_transaction
    key, recording = subject['identity_key'], subject['recording_id']
    row = (key, '{}', 'v', 'digest')
    reference = (key, recording, b'x'*32, 2, 'v', 'digest', identity, 100)
    with pytest.raises(ValueError):
        repo.publish_recordings([row], 1, references=[(*reference[:-1], 101)])
    assert conn.execute("SELECT file_status FROM collection_file_writes WHERE kind='profile'").fetchone()[0] == 'pending'
    assert conn.execute('SELECT musical_profile_file_id FROM recordings WHERE id=?', (recording,)).fetchone()[0] is None
    repo.publish_recordings([row], 1, references=[reference])
    assert conn.execute('SELECT musical_profile_file_id FROM recordings WHERE id=?', (recording,)).fetchone()[0] == identity
    assert conn.execute("SELECT file_status FROM collection_file_writes WHERE kind='profile'").fetchone()[0] == 'ready'
