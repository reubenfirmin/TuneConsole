"""Feedback changes publish once after complete repository writes, without triggers."""

import pytest

from yt_playlist.core.rating_feedback import Rating
from tests import catalog_write_support as catalog_writes
from yt_playlist.repos import artist_catalog, rating_observations


def revision(store):
    return store.conn.execute('SELECT refresh_revision FROM rec_vibe_pending WHERE position=0').fetchone()[0]


def recording(store, video='v'):
    store.tracks.upsert_track(video, video, 'Artist')
    key = store.tracks.identity_key_for_video(video)
    return key, store.tracks.recording_for_source(video)


@pytest.mark.parametrize('kind', ['dismiss', 'not_now', 'mute'])
@pytest.mark.parametrize('resolved', [False, True])
def test_feedback_subject_scope_expiry_and_noop(store, kind, resolved):
    key, rid = recording(store) if resolved else ('unknown|artist', None)
    before = revision(store)
    store.rec_model.record_feedback('suggest', key, kind, reason='vibe', scope='one', until=30., now=10.)
    assert revision(store) == before + 1
    row = store.conn.execute('SELECT * FROM rec_feedback WHERE item_key=?', (key,)).fetchone()
    assert (row['recording_id'], row['target_type']) == (rid, 'recording' if resolved else 'legacy_unresolved')
    assert key in store.rec_model.suppressed_keys('suggest', now=20., scope='one')
    assert key not in store.rec_model.suppressed_keys('suggest', now=20., scope='two')
    assert key not in store.rec_model.suppressed_keys('suggest', now=31., scope='one')
    store.rec_model.record_feedback('suggest', key, kind, reason='vibe', scope='one', until=30., now=10.)
    assert revision(store) == before + 1
    store.rec_model.record_feedback('suggest', key, kind, reason='artist', scope='one', until=40., now=11.)
    assert revision(store) == before + 2


def test_bulk_ratings_provenance_unban_and_clear_publish_once(store):
    keys = [recording(store, str(i))[0] for i in range(10)]
    states = {key: Rating('LIKE', 10.) for key in keys}
    before = revision(store)
    assert len(store.rec_model.apply_rating_feedback(states, dislike_seconds=50.)) == 10
    assert revision(store) == before + 1
    assert store.rec_model.apply_rating_feedback(states, dislike_seconds=50.) == {}
    assert revision(store) == before + 1
    store.rec_model.apply_rating_feedback({key: Rating('LIKE', 20., 'action') for key in keys}, dislike_seconds=50.)
    assert revision(store) == before + 2
    assert set(map(tuple, store.conn.execute("SELECT created_at,reason FROM rec_feedback WHERE kind='like'"))) == {(10., 'action')}
    store.rec_model.apply_rating_feedback({keys[0]: Rating('DISLIKE', 30.)}, dislike_seconds=50.)
    assert revision(store) == before + 3
    row = store.conn.execute("SELECT created_at,until FROM rec_feedback WHERE kind='dislike'").fetchone()
    assert tuple(row) == (30., 80.)
    store.rec_model.unban(keys[0], 40.)
    assert revision(store) == before + 4
    store.rec_model.unban(keys[0], 40.)
    assert revision(store) == before + 4
    assert store.rec_model.mark_graduated_once(keys[1], 'like_grad', 50.)
    assert revision(store) == before + 5
    assert not store.rec_model.mark_graduated_once(keys[1], 'like_grad', 60.)
    assert revision(store) == before + 5
    store.rec_model.clear_feedback()
    assert revision(store) == before + 6
    assert list(map(tuple, store.conn.execute('SELECT kind,created_at FROM rec_feedback'))) == [('like_grad', 50.)]
    store.rec_model.clear_feedback()
    store.rec_model.apply_rating_feedback({}, dislike_seconds=50.)
    assert revision(store) == before + 6


@pytest.mark.parametrize('direct', [False, True])
def test_association_keeps_age_expiry_and_earliest_guard(store, direct):
    key, _ = recording(store)
    store.rec_model.record_feedback('sync', key, 'dislike', reason='sync', until=90., now=30.)
    store.rec_model.mark_graduated_once(key, 'like_grad', 20.)
    donor = dict(surface='sync', item_key='previous', kind='dislike', reason='sync', scope='', created_at=10., until=50.)
    guard = dict(donor, surface='like_grad', kind='like_grad', reason='learned', created_at=5.)
    before = revision(store)

    def publish():
        states, prior = {key: Rating('DISLIKE', 100.)}, {key: [donor, guard]}
        if direct:
            with store.conn.atomic():
                rating_observations.apply(store.conn, states, prior_feedback=prior)
        else:
            store.rec_model.reassociate_rating_feedback(states, prior)

    publish()
    assert revision(store) == before + 1
    assert tuple(store.conn.execute("SELECT created_at,until,reason FROM rec_feedback WHERE kind='dislike'").fetchone()) == (10., 50., 'sync')
    assert tuple(store.conn.execute("SELECT created_at,reason FROM rec_feedback WHERE kind='like_grad'").fetchone()) == (5., 'learned')
    publish()
    assert revision(store) == before + 1


@pytest.mark.parametrize('operation', ['feedback', 'ratings', 'graduation', 'clear', 'unban'])
def test_feedback_row_and_request_rollback_together(store, operation):
    key, _ = recording(store)
    store.rec_model.record_feedback('suggest', key, 'dismiss', now=1.)
    before = revision(store)
    rows = list(map(tuple, store.conn.execute('SELECT * FROM rec_feedback')))
    with pytest.raises(RuntimeError, match='abort'), store.conn.atomic():
        if operation == 'feedback':
            store.rec_model.record_feedback('suggest', key, 'not_now', now=2., until=20.)
        elif operation == 'ratings':
            store.rec_model.apply_rating_feedback({key: Rating('LIKE', 2.)}, dislike_seconds=50.)
        elif operation == 'graduation':
            store.rec_model.mark_graduated_once(key, 'like_grad', 2.)
        elif operation == 'clear':
            store.rec_model.clear_feedback()
        else:
            store.rec_model.unban(key, 2.)
        assert revision(store) == before + 1
        raise RuntimeError('abort')
    assert revision(store) == before
    assert list(map(tuple, store.conn.execute('SELECT * FROM rec_feedback'))) == rows


@pytest.mark.parametrize('offline', [False, True])
def test_rekey_reuses_owner_refresh_and_keeps_feedback_subject(store, offline):
    key, rid = recording(store)
    store.rec_model.record_feedback('suggest', key, 'not_now', reason='vibe', scope='one', until=30., now=10.)
    prepared = store.recording_keys.repository.rekey_inputs(rid)
    before = revision(store)
    if offline:
        with store.conn.atomic():
            catalog_writes.rekey_state(store.conn, key, 'new|artist', rid)
    else:
        store.recording_keys.repository.apply_rekey(key, 'new|artist', rid, prepared['feedback'])
    assert revision(store) == before + 1
    row = store.conn.execute('SELECT * FROM rec_feedback').fetchone()
    assert (row['item_key'], row['recording_id'], row['created_at'], row['until'], row['reason'], row['scope']) == (
        'new|artist', rid, 10., 30., 'vibe', 'one')


@pytest.mark.parametrize('offline', [False, True])
def test_artist_feedback_reassociation_uses_owner_refresh(store, offline):
    previous = store.artists.ensure_artist('Previous')
    target = store.artists.ensure_artist('Target', provider='youtube', provider_id='target')
    store.rec_model.record_feedback('artist', '@artist:' + str(previous), 'mute', until=30., now=10.)
    before = revision(store)
    if offline:
        with store.conn.atomic():
            artist_catalog._reconcile_feature_state(store.conn, previous, target, 'youtube')
    else:
        store.artist_state.repository.apply_reconciliation(previous, target, [])
    assert revision(store) == before + 1
    row = store.conn.execute('SELECT artist_id,target_type,recording_id,created_at,until FROM rec_feedback').fetchone()
    assert tuple(row) == (target, 'artist', None, 10., 30.)
