"""Current recording credits own artist evidence and transactional refreshes."""
from contextlib import closing
from dataclasses import replace

import pytest

from tests.audio_model_support import save_measured_vibe
from tests.core.predecessor_catalog import seed_entry
from tests.core.test_repository_publication_guards_2249 import install_publication_predecessor
from yt_playlist.composition.store import Store
from yt_playlist.core.artist_credits import Credit, Member
from yt_playlist.core.migrations import migrate, regular, remove_vibe_artist_snapshots as change
from yt_playlist.repos import artist_catalog, content_work, track_sources, vibe_model_queries


def credit(*artists):
    return Credit(' & '.join(name for _, name in artists), tuple(Member(aid, name) for aid, name in artists))


def jobs(conn):
    return {row[0] for row in conn.execute('SELECT group_key FROM rec_vibe_pending WHERE position>0')}


def measured(store, entry, vibe='relax'):
    rid = store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry,)).fetchone()[0]
    with store.conn.atomic():
        save_measured_vibe(store.conn, rid, vibe, .8)
        store.conn.execute('DELETE FROM rec_vibe_pending WHERE position>0')
    return rid


def test_upgrade_discards_json_jobs_and_preserves_scores_with_transactional_rollback(tmp_path, monkeypatch):
    path = tmp_path / 'artist-upgrade.db'
    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    with closing(store.conn) as conn:
        install_publication_predecessor(store, boundary)
        entry = seed_entry(conn, 'credit-migration', 'Song', 'Current')
        with conn.atomic():
            rid = conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry,)).fetchone()[0]
            old = conn.execute("INSERT INTO artists(name,provisional) VALUES ('Former',1)").lastrowid
            current = conn.execute("INSERT INTO artists(name,provisional) VALUES ('Current',1)").lastrowid
            conn.execute("INSERT INTO entry_artists VALUES (?,0,?,'Current','fixture')", (entry, current))
            save_measured_vibe(conn, rid, 'relax', .8)
            conn.execute('UPDATE recording_vibes SET artist_key=? WHERE recording_id=?', (f'[{old}]', rid))
            conn.execute('DELETE FROM rec_vibe_pending WHERE position>0')
            conn.executemany('INSERT INTO rec_vibe_pending(group_key,revision,cursor) VALUES (?,?,?)',
                [('*', 3, 'keep-progress'), ('*next', 2, ''), ('*acousticbrainz', 4, '7'),
                 ('@joint-artist:release:777', 5, '17'),
                 ('["artist","[999999]",null]', 9, 'discard'),
                 ('["genre",null,"rock"]', 4, 'discard')])
        pending = list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position')))
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        triggers = dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'"))
        fields = ','.join(row[1] for row in conn.execute('PRAGMA table_info(recording_vibes)') if row[1] != 'artist_key')
        scores = list(map(tuple, conn.execute('SELECT ' + fields + ' FROM recording_vibes')))
        measurements = list(map(tuple, conn.execute('SELECT * FROM measurements')))
        migration = regular.CHANGES[boundary]

        def interrupted(connection, context):
            migration.apply(connection, context)
            raise RuntimeError('interrupted artist cutover')

        with monkeypatch.context() as trial:
            trial.setattr(regular, 'CHANGES', (*regular.CHANGES[:boundary], replace(migration, apply=interrupted)))
            with pytest.raises(RuntimeError, match='interrupted artist cutover'):
                migrate(conn)
        assert list(map(tuple, conn.execute('SELECT * FROM rec_vibe_pending ORDER BY position'))) == pending
        assert dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE type='trigger'")) == triggers
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == history
        with monkeypatch.context() as cutover:
            cutover.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
            store.init_schema()
            assert list(map(tuple, conn.execute('SELECT ' + fields + ' FROM recording_vibes'))) == scores
            assert list(map(tuple, conn.execute('SELECT * FROM measurements'))) == measurements
            assert jobs(conn) == {'*', '*next', '*acousticbrainz', '@joint-artist:release:777',
                                  f'@joint-artist:relax:{old}', f'@joint-artist:relax:{current}'}
            assert [tuple(row) for row in conn.execute('SELECT group_key,revision,cursor FROM rec_vibe_pending '
                'WHERE group_key IN (\'*\',\'*next\',\'*acousticbrainz\',\'@joint-artist:release:777\') ORDER BY position')] == [
                    ('*', 3, 'keep-progress'), ('*next', 2, ''), ('*acousticbrainz', 4, '7'), ('@joint-artist:release:777', 5, '17')]
            assert set(triggers) - {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")} == {
                'vibe_sample_reassociation'}
            assert 'artist_key' not in {row[1] for row in conn.execute('PRAGMA table_info(recording_vibes)')}
            assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        store.init_schema()
    with closing(Store.open_current(path).conn) as conn:
        assert list(map(tuple, conn.execute('SELECT ' + fields + ' FROM recording_vibes'))) == scores
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:len(history)] == history


@pytest.mark.parametrize('notify', [False, True])
def test_credit_replacement_moves_evidence_and_queues_both_artists_without_losing_new_work(store, notify):
    entry = store.tracks.upsert_track('donor', 'Donor', 'Former', library=True)
    old = store.artists.track_credits(entry)[0]['artist_id']
    current = store.artists.ensure_artist('Current', provider='youtube', provider_id='current-artist')
    rid = measured(store, entry)
    before = store.vibe_predictions.joint_revision()
    rows = store.vibe_predictions.joint_inputs(['relax'], 16, {old})['relax']
    assert len(rows) == 1 and rows[0]['artists'] == [old]
    captured = content_work.pending(store.conn, 100)
    with store.conn.atomic():
        selected = store.artists.repository
        if notify:
            selected.store_credit(entry, credit((current, 'Current')), 'fixture', 20.)
        else:
            artist_catalog.reconcile_provisional(store.conn, old, current, source='fixture', now=20.)
        content_work.acknowledge(store.conn, captured)
    assert store.vibe_predictions.joint_revision() != before
    assert jobs(store.conn) == {f'@joint-artist:relax:{old}', f'@joint-artist:relax:{current}'}
    assert not store.vibe_predictions.joint_inputs(['relax'], 16, {old})['relax']
    after = store.vibe_predictions.joint_inputs(['relax'], 16, {current})['relax']
    assert after == [{**rows[0], 'artists': [current]}]
    assert store.conn.execute('SELECT measurement_id FROM recording_vibes WHERE recording_id=?', (rid,)).fetchone()[0] == rows[0]['measurement']
    key = store.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (rid,)).fetchone()[0]
    assert key in {key for key, _ in content_work.pending(store.conn, 100)}


def test_credit_order_aliases_duplicate_sources_and_over_limit_sets(store):
    entry = store.tracks.upsert_track('donor', 'Donor', 'Artist', library=True)
    first = store.artists.track_credits(entry)[0]['artist_id']
    second = store.artists.ensure_artist('Guest')
    store.artists.repository.store_credit(entry, credit((first, 'Artist'), (second, 'Guest')), 'fixture', 10.)
    rid = measured(store, entry)
    before = store.vibe_predictions.joint_revision()
    store.artists.repository.store_credit(entry, credit((second, 'Alias'), (first, 'Artist')), 'fixture', 20.)
    assert store.vibe_predictions.joint_revision() == before
    assert not jobs(store.conn)
    with store.conn.atomic():
        duplicate = track_sources.create(store.conn, rid, 'copy', None, 'Donor', 'Artist')
    store.artists.repository.store_credit(duplicate, credit((first, 'Artist'), (second, 'Guest')), 'fixture', 30.)
    rows = store.vibe_predictions.joint_inputs(['relax'], 1, {first, second})['relax']
    assert len(rows) == 1 and rows[0]['artists'] == sorted([first, second])
    more = [store.artists.ensure_artist(f'Extra {index}') for index in range(15)]
    store.artists.repository.store_credit(duplicate,
        credit(*[(aid, str(aid)) for aid in (first, second, *more)]), 'fixture', 40.)
    assert not store.vibe_predictions.joint_inputs(['relax'], 16, {first})['relax']


def test_credit_publication_and_dependency_queues_rollback_together(store):
    entry = store.tracks.upsert_track('donor', 'Donor', 'Former', library=True)
    old = store.artists.track_credits(entry)[0]['artist_id']
    current = store.artists.ensure_artist('Current')
    rid = measured(store, entry)
    before = store.vibe_predictions.joint_revision()
    with pytest.raises(RuntimeError), store.conn.atomic():
        store.artists.repository.store_credit(entry, credit((current, 'Current')), 'fixture', 20.)
        raise RuntimeError('rollback')
    assert vibe_model_queries.recording_artists(store.conn, (rid,))[rid] == [old]
    assert store.vibe_predictions.joint_revision() == before
    assert not jobs(store.conn)


def test_source_move_refreshes_former_and_current_donors_and_rolls_back(store):
    source = store.tracks.upsert_track('moving', 'Moving', 'Former', library=True)
    destination = store.tracks.upsert_track('destination', 'Destination', 'Current', library=True)
    old_artist = store.artists.track_credits(source)[0]['artist_id']
    current_artist = store.artists.track_credits(destination)[0]['artist_id']
    previous = measured(store, source)
    current = measured(store, destination)
    before = store.vibe_predictions.joint_revision()
    with pytest.raises(RuntimeError), store.conn.atomic():
        assert track_sources.reassign(store.conn, 'moving', current)
        raise RuntimeError('rollback')
    assert store.tracks.recording_for_source('moving') == previous
    assert store.vibe_predictions.joint_revision() == before
    assert not jobs(store.conn)
    with store.conn.atomic():
        assert track_sources.reassign(store.conn, 'moving', current)
    assert not store.conn.execute('SELECT 1 FROM recording_vibes WHERE recording_id=?', (previous,)).fetchone()
    assert vibe_model_queries.recording_artists(store.conn, (previous, current)) == {
        previous: [], current: sorted([old_artist, current_artist])}
    assert jobs(store.conn) == {f'@joint-artist:relax:{old_artist}', f'@joint-artist:relax:{current_artist}'}
    assert store.vibe_predictions.joint_revision() != before
    revision = store.vibe_predictions.joint_revision()
    with store.conn.atomic():
        assert not track_sources.reassign(store.conn, 'moving', current)
    assert store.vibe_predictions.joint_revision() == revision
