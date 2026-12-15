"""Verify the connection ownership guaranteed by the lookup_read boundary."""
from concurrent.futures import ThreadPoolExecutor
from tests.derived_rating_support import seed_dislike
from contextlib import ExitStack, contextmanager
from yt_playlist.core import sqlite as sqlite3
import threading

import pytest

from yt_playlist.core.activity import WorkClosing, cancellable_work
from yt_playlist.core.db_context import RequestRead
from yt_playlist.repos.base import Repo, lookup_read


def assert_lock_owned(lock, expected):
    # Both lock types are reentrant. Acquisition by this thread plus exclusion
    # of a different thread proves ownership without a lock-specific property.
    assert lock.acquire(blocking=False)
    lock.release()

    def available():
        acquired = lock.acquire(blocking=False)
        if acquired:
            lock.release()
        return acquired

    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(available).result(timeout=2) is (not expected)


class LookupProbe(Repo):
    @lookup_read
    def value(self, observed, failure=None):
        assert_lock_owned(self._lock, True)
        observed.append(self._store)
        value = self.conn.execute("SELECT value FROM settings WHERE key='probe'").fetchone()[0]
        if failure is not None:
            raise failure('controlled method failure')
        return value


def test_track_admission_reuses_available_connection_and_contended_inputs_use_private_views(
        file_backed_store, monkeypatch):
    store = file_backed_store
    readers = []
    read_view = store.read_view

    @contextmanager
    def observed_view():
        with read_view() as reader:
            readers.append(reader)
            yield reader

    monkeypatch.setattr(store, 'read_view', observed_view)
    entry = store.tracks.upsert_track('import-video', 'Imported song', 'Artist', 'Record', 200,
        artist_browse_id='UC_import', album_browse_id='MPRE_import', thumbnail='https://example.test/cover.jpg',
        available=True, video_type='MUSIC_VIDEO_TYPE_ATV', created_at=100)
    subject = store.tracks.catalog_subject(entry)
    album, = store.conn.execute("SELECT album_id FROM album_provider_ids WHERE provider='youtube' AND provider_id=?",
                                ('MPRE_import',)).fetchone()
    reads = [lambda: store.recording_keys.repository.key_candidates(subject['identity_key']),
             lambda: store.recording_keys.repository.listening_keys(subject['recording_id']),
             lambda: store.tracks.repository.catalog_metadata_inputs(entry, ('genre',)),
             lambda: store.tracks.repository.artwork_inputs(entry),
             lambda: store.tracks.local_sources.has_local_sources(),
             lambda: store.artists.repository.credit_observation_inputs(entry),
             lambda: store.albums.repository.linked_artist_inputs(album)]
    expected = [read() for read in reads]
    readers.clear()
    entered, release = threading.Event(), threading.Event()

    def writer():
        with store._lock:
            store.conn.execute("INSERT INTO settings VALUES ('import-owner','uncommitted')")
            try:
                entered.set()
                assert release.wait(10)
            finally:
                store.conn.rollback()

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(writer)
        try:
            assert entered.wait(2)
            actual = pool.submit(lambda: [read() for read in reads]).result(timeout=5)
            assert actual == expected
            assert not pending.done()
        finally:
            release.set()
        pending.result(timeout=2)
    assert len(readers) == len(reads)
    for reader in readers:
        assert not reader.conn.in_transaction
    store._close_reader_pool(permanent=False)
    for reader in readers:
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            reader.conn.execute('SELECT 1')


def test_admission_only_opens_local_comparison_for_present_files(file_backed_store, tmp_path, monkeypatch):
    from tests.web.test_recording_ratings import identified_local

    store = file_backed_store
    identified_local(store, tmp_path)
    readers = []
    read_view = store.read_view

    @contextmanager
    def observed_view():
        with read_view() as reader:
            readers.append(reader)
            yield reader

    monkeypatch.setattr(store, 'read_view', observed_view)
    assert store.tracks.local_sources.has_local_sources() is True
    readers.clear()
    store.tracks.upsert_track('present-upload', 'Unrelated', 'Other Artist', duration_s=200)
    present = len(readers)
    store.conn.execute("UPDATE track_sources SET local_present=0 WHERE source_type='local'")
    store.conn.commit()
    assert store.tracks.local_sources.has_local_sources() is False
    readers.clear()
    store.tracks.upsert_track('absent-upload', 'Unrelated Two', 'Other Artist', duration_s=200)
    # Present local files add exactly the two local comparison lookups.
    assert present - len(readers) == 2
    for reader in readers:
        assert not reader.conn.in_transaction
    store._close_reader_pool(permanent=False)
    for reader in readers:
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            reader.conn.execute('SELECT 1')


def test_composed_read_keeps_its_original_snapshot_after_an_independent_commit(file_backed_store):
    store = file_backed_store
    store.settings.set_setting('probe', 'original')
    try:
        with store.read_snapshot() as snapshot:
            outer = snapshot.store
            assert outer.settings.get_setting('probe') == 'original'
            store.settings.set_setting('probe', 'new commit')
            with outer.read_view() as nested:
                assert nested.settings.get_setting('probe') == 'original'
            # Closing the nested composition must leave its enclosing view usable.
            assert outer.settings.get_setting('probe') == 'original'
        assert store.settings.get_setting('probe') == 'new commit'
    finally:
        store.conn.close()


def test_vector_count_only_retains_files_for_composed_reads(file_backed_store, monkeypatch):
    store = file_backed_store
    with store.conn:
        store.conn.execute("INSERT INTO recordings(identity_key) VALUES ('song')")
    rows = [('song', b'\x00\x00\x80\x3f')]
    store.rec_model.replace_rec_vectors(rows)
    retained = store._retained_readers
    leases = []

    @contextmanager
    def observed():
        with retained():
            leases.append('open')
            yield
            leases.append('closed')

    monkeypatch.setattr(store, '_retained_readers', observed)
    count = store.rec_model.rec_vectors_count
    store._close_reader_pool(permanent=False)
    assert count() == 1
    pooled, = store._reader_pool
    assert count() == 1
    assert store._reader_pool == [pooled]
    with store._lock:
        try:
            store.conn.execute('DELETE FROM recording_embedding_files')
            assert count() == 0
            with ThreadPoolExecutor(1) as pool:
                assert pool.submit(count).result(timeout=5) == 1
        finally:
            store.conn.rollback()
    assert leases == []
    with RequestRead(store).entered():
        assert count() == 1
        assert leases == ['open']
        assert store.rec_model.get_rec_vectors() == rows
    assert leases == ['open', 'closed']
    with store.read_snapshot() as snapshot:
        store.rec_model.replace_rec_vectors([])
        assert snapshot.store.rec_model.rec_vectors_count() == 1
        assert count() == 0


def test_reporting_composition_reads_new_commits_without_a_transaction(file_backed_store):
    store = file_backed_store
    store.settings.set_setting('probe', 'original')
    with store.read_view() as outer:
        assert outer.settings.get_setting('probe') == 'original'
        assert not outer.conn.in_transaction
        store.settings.set_setting('probe', 'new commit')
        with outer.read_view() as nested:
            assert nested is outer
            assert nested.settings.get_setting('probe') == 'new commit'
            assert not nested.conn.in_transaction
        assert outer.settings.get_setting('probe') == 'new commit'


@pytest.mark.parametrize('route', ['memory', 'available', 'owned', 'private'])
@pytest.mark.parametrize('failure', [None, ValueError, WorkClosing])
def test_lookup_owns_its_connection_and_releases_on_every_exit(request, route, failure):
    store = request.getfixturevalue('memory_store' if route == 'memory' else 'file_backed_store')
    store.settings.set_setting('probe', 'committed')
    observed = []
    try:
        with ExitStack() as stack:
            owner = store
            if route == 'private':
                owner = stack.enter_context(store.read_view())
            if route == 'owned':
                stack.enter_context(store._lock)
                store.conn.execute("UPDATE settings SET value='uncommitted' WHERE key='probe'")
                stack.callback(store.conn.rollback)
            if failure is None:
                assert LookupProbe(owner).value(observed) == (
                    'uncommitted' if route == 'owned' else 'committed')
            else:
                with pytest.raises(failure, match='controlled method failure'):
                    LookupProbe(owner).value(observed, failure)
            if route in ('available', 'memory'):
                assert len(observed) == 1
                assert observed[0] is not store and observed[0]._read_only
                assert_lock_owned(observed[0]._lock, False)
            else:
                assert observed == [owner]
                assert_lock_owned(owner._lock, route == 'owned')
        assert_lock_owned(store._lock, False)
        if route == 'private':
            assert not owner.conn.in_transaction
            store._close_reader_pool(permanent=False)
            with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                owner.conn.execute('SELECT 1')
        assert store.settings.get_setting('probe') == 'committed'
        with pytest.raises(WorkClosing), cancellable_work(lambda: True):
            LookupProbe(store).value(observed)
        assert len(observed) == 1, 'Cancellation must happen before entering the method'
        assert_lock_owned(store._lock, False)
    finally:
        store.conn.close()


@pytest.mark.parametrize('failure', [None, ValueError, WorkClosing])
def test_busy_lookup_owns_private_connection_and_closes_it_on_every_exit(file_backed_store, failure):
    store = file_backed_store
    store.settings.set_setting('probe', 'committed')
    entered, release = threading.Event(), threading.Event()
    observed = []

    def writer():
        with store._lock:
            store.conn.execute("UPDATE settings SET value='uncommitted' WHERE key='probe'")
            try:
                entered.set()
                assert release.wait(5), 'Lookup waited for the serving connection'
            finally:
                store.conn.rollback()

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(writer)
            try:
                assert entered.wait(2)
                if failure is None:
                    assert LookupProbe(store).value(observed) == 'committed'
                else:
                    with pytest.raises(failure, match='controlled method failure'):
                        LookupProbe(store).value(observed, failure)
                assert not pending.done(), 'The private read must finish while publication is active'
                assert len(observed) == 1
                reader = observed[0]
                assert reader is not store and reader._read_only
                assert_lock_owned(reader._lock, False)
                if failure is None:
                    assert not reader.conn.in_transaction
                    store._close_reader_pool(permanent=False)
                with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                    reader.conn.execute('SELECT 1')
            finally:
                release.set()
            pending.result(timeout=2)
        assert_lock_owned(store._lock, False)
        assert store.settings.get_setting('probe') == 'committed'
    finally:
        store.conn.close()


@pytest.mark.parametrize('operation', [
    'muted_album_ids', 'video_tracks_detail', 'get_playlist',
    'disliked_identity_keys', 'disliked_key_page', 'identity_key_for_video',
])
def test_home_reads_keep_owned_changes_and_finish_before_a_busy_writer(file_backed_store, operation):
    store = file_backed_store
    entered, release = threading.Event(), threading.Event()
    try:
        if operation in ('disliked_identity_keys', 'disliked_key_page'):
            keys = []
            for index in range(5):
                video = f'disliked-{index}'
                store.tracks.upsert_track(video, f'Song {index}', 'Artist', None, 100)
                keys.append(store.tracks.identity_key_for_video(video))
            keys.sort()
            for key in (keys[0], keys[1], keys[3], keys[4]):
                seed_dislike(store, key, until=200, now=100)
            # A second surface must not consume a distinct-key page slot, and
            # other feedback must not enter either dislike projection.
            store.rec_model.record_feedback('radio', keys[1], 'dislike', scope='other',
                                            until=200, now=101)
            store.rec_model.record_feedback('for_you', keys[2], 'dismiss', now=101)
            change = ("UPDATE rec_feedback SET kind='dismiss' WHERE item_key=? AND kind='dislike'",
                      (keys[1],))
            if operation == 'disliked_identity_keys':
                read = store.rec_model.disliked_identity_keys
                committed = {keys[0], keys[1], keys[3], keys[4]}
                uncommitted = {keys[0], keys[3], keys[4]}
            else:
                read = lambda: store.rec_model.disliked_key_page(after=keys[0], limit=2)
                committed, uncommitted = [keys[1], keys[3]], [keys[3], keys[4]]
        elif operation == 'identity_key_for_video':
            observed = store.tracks.upsert_track('observed-video', 'First song', 'Artist', None, 100)
            other = store.tracks.upsert_track('other-video', 'Other song', 'Artist', None, 100)
            original = store.tracks.catalog_subject(observed)
            target = store.tracks.catalog_subject(other)
            assert original['recording_id'] != target['recording_id']
            assert original['identity_key'] != target['identity_key']
            read = lambda: (store.tracks.identity_key_for_video('observed-video'),
                            store.tracks.identity_key_for_video('unknown-video'))
            change = ('UPDATE track_sources SET recording_id=? WHERE id=?',
                      (target['recording_id'], observed))
            committed = (original['identity_key'], None)
            uncommitted = (target['identity_key'], None)
        elif operation == 'muted_album_ids':
            artist = store.artists.ensure_artist('Muted', provider='youtube', provider_id='UCmuted')
            store.discovery.upsert_discovered_album('B', 'Muted', 'Record', None, None, 1,
                                                   artist_id=artist)
            store.rec_model.record_feedback('for_you', f'artist:@artist:{artist}', 'mute',
                                            now=1, until=90)
            read = lambda: store.rec_model.muted_album_ids(['B', 'B', 'absent'], 100)
            change = ("UPDATE rec_feedback SET until=150 WHERE artist_id=? AND kind='mute'", (artist,))
            committed, uncommitted = set(), {'B'}
        elif operation == 'video_tracks_detail':
            store.tracks.upsert_track('v1', 'First', 'Artist', None, 100, thumbnail='/committed.png')
            store.tracks.upsert_track('v2', 'Second', 'Artist', None, 100, thumbnail='/second.png')
            read = lambda: [(row['video_id'], row['thumbnail']) for row in
                            store.charts.video_tracks_detail(['v2', 'absent', 'v1', 'v2'])]
            change = ("UPDATE track_sources SET thumbnail='/uncommitted.png', effective_thumbnail='/uncommitted.png' "
                      "WHERE video_id='v1'", ())
            committed = [('v2', '/second.png'), ('v1', '/committed.png'), ('v2', '/second.png')]
            uncommitted = [('v2', '/second.png'), ('v1', '/uncommitted.png'), ('v2', '/second.png')]
        else:
            identity = store.accounts.upsert_account('Main', None, True)
            playlist = store.playlists.upsert_playlist(identity, 'P', 'Committed', 0, '', 1)

            def read():
                row = store.playlists.get_playlist(playlist)
                return row.title, row.account_id, row.provider_playlist_id

            change = ("UPDATE playlists SET title='Uncommitted' WHERE id=?", (playlist,))
            committed = ('Committed', identity, 'P')
            uncommitted = ('Uncommitted', identity, 'P')

        def mutate():
            store.conn.execute(*change)
            if operation == 'identity_key_for_video':
                assert store.conn.execute('PRAGMA foreign_key_check').fetchone() is None

        store.conn.commit()
        assert read() == committed

        # A caller that owns the write transaction must keep its own view.
        with store._lock:
            mutate()
            try:
                assert read() == uncommitted
                assert store.conn.in_transaction
            finally:
                store.conn.rollback()
        assert read() == committed

        def writer():
            with store._lock:
                mutate()
                try:
                    entered.set()
                    assert release.wait(10), 'Foreground read waited for the writer'
                finally:
                    store.conn.rollback()

        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = pool.submit(writer)
            try:
                assert entered.wait(2)
                assert pool.submit(read).result(timeout=2) == committed
                assert not pending.done() and not release.is_set()
            finally:
                release.set()
            pending.result(timeout=2)
        assert read() == committed
    finally:
        store.conn.close()
