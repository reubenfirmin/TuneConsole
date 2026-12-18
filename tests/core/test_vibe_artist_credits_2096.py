"""Current recording credits own artist evidence and transactional refreshes."""

import pytest

from tests.audio_model_support import save_measured_vibe
from yt_playlist.core.artist_credits import Credit, Member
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
