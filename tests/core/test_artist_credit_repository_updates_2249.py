"""Complete artist-credit writes own their projections and refresh requests."""

import pytest

from yt_playlist.core.artist_credits import Credit, Member
from yt_playlist.repos import artist_catalog, artist_credit_storage


def requests(store):
    return (store.conn.execute('SELECT refresh_revision FROM rec_vibe_pending WHERE position=0').fetchone()[0],
            store.conn.execute("SELECT seq FROM sqlite_sequence WHERE name='content_refresh_queue'").fetchone()[0])


def credit(*members):
    return Credit(' & '.join(text for _, text in members), tuple(Member(aid, text) for aid, text in members))


def current(store, entry):
    return list(map(tuple, store.conn.execute('SELECT position,artist_id,credit,source FROM entry_artists '
                                             'WHERE entry_id=? ORDER BY position', (entry,))))


def projected(store, recording):
    primary = store.conn.execute('SELECT primary_credit_artist_id FROM recordings WHERE id=?', (recording,)).fetchone()[0]
    additional = {r[0] for r in store.conn.execute('SELECT artist_id FROM recording_additional_artists '
                                                 'WHERE recording_id=?', (recording,))}
    return primary, additional


def test_replacement_order_duplicates_trim_and_noop_publish_once(store):
    entry = store.tracks.upsert_track('v', 'Song', 'Artist')
    rid = store.tracks.recording_for_source('v')
    a, b, c = [store.artists.ensure_artist(name) for name in ('A', 'B', 'C')]
    before = requests(store)
    store.artists.repository.store_credit(entry, credit((c, 'C'), (a, 'A'), (b, 'B'), (a, 'A again')), 'test', 10.)
    assert requests(store) == tuple(n + 1 for n in before)
    assert current(store, entry) == [(0, c, 'C', 'test'), (1, a, 'A', 'test'),
                                     (2, b, 'B', 'test'), (3, a, 'A again', 'test')]
    assert projected(store, rid) == (min(a, b, c), {a, b, c} - {min(a, b, c)})
    before = requests(store)
    value = credit((b, 'B'), (a, 'A'))
    store.artists.repository.store_credit(entry, value, 'test', 20., delivery_key='two')
    assert requests(store) == tuple(n + 1 for n in before)
    assert current(store, entry) == [(0, b, 'B', 'test'), (1, a, 'A', 'test')]
    assert projected(store, rid) == (min(a, b), {a, b} - {min(a, b)})
    before = requests(store)
    store.artists.repository.store_credit(entry, value, 'test', 30., delivery_key='two')
    store.artists.repository.store_credit(entry, value, 'test', 40., delivery_key='three')
    assert requests(store) == before


@pytest.mark.parametrize('change', ['source', 'text', 'membership'])
def test_projection_change_kinds_preserve_refresh_scope(store, change):
    entry = store.tracks.upsert_track('v', 'Song', 'Artist')
    aid = store.artists.track_credits(entry)[0]['artist_id']
    value, source = credit((aid, 'Artist')), 'youtube'
    if change == 'source':
        source = 'other'
    elif change == 'text':
        value = credit((aid, 'Alias'))
    else:
        value = credit((store.artists.ensure_artist('Other'), 'Artist'))
    before = requests(store)
    statements = []
    store.conn.set_trace_callback(statements.append)
    try:
        store.artists.repository.store_credit(entry, value, source, 20.)
    finally:
        store.conn.set_trace_callback(None)
    assert requests(store) == (before[0] + (change != 'source'), before[1] + 1)
    # Text and provenance do not rebuild the unchanged recording artist set.
    if change != 'membership':
        assert not any('SET primary_credit_artist_id=' in sql for sql in statements)


@pytest.mark.parametrize('offline', [False, True])
def test_shared_recording_reconciliation_keeps_evidence_and_publishes_per_transaction(store, offline):
    first = store.tracks.upsert_track('first', 'First', 'Artist')
    second = store.tracks.upsert_track('second', 'Second', 'Artist')
    rid = store.tracks.recording_for_source('first')
    old = store.artists.track_credits(first)[0]['artist_id']
    target = store.artists.ensure_artist('Artist', provider='youtube', provider_id='known')
    guest = store.artists.ensure_artist('Guest')
    store.artists.repository.store_credit(second, credit((old, 'Artist'), (guest, 'Guest')), 'test', 10.)
    with store.conn.atomic():
        store.conn.execute('UPDATE track_sources SET recording_id=? WHERE id=?', (rid, second))
    evidence = list(map(tuple, store.conn.execute('SELECT * FROM artist_credits ORDER BY id')))
    projections = {entry: current(store, entry) for entry in (first, second)}
    before = requests(store)
    if offline:
        with store.conn.atomic():
            artist_catalog.reconcile_provisional(store.conn, old, target, source='youtube', now=20.)
    else:
        store.artists.reconcile_provisional(old, target, source='youtube', now=20.)
    assert requests(store) == (before[0] + (1 if offline else 2), before[1] + 1)
    for entry, rows in projections.items():
        assert current(store, entry) == [(p, target if a == old else a, text, source) for p, a, text, source in rows]
    assert projected(store, rid) == (min(target, guest), {target, guest} - {min(target, guest)})
    assert list(map(tuple, store.conn.execute('SELECT * FROM artist_credits ORDER BY id')))[:len(evidence)] == evidence
    before = requests(store)
    store.artists.reconcile_provisional(old, target, source='youtube', now=30.)
    assert requests(store) == before


@pytest.mark.parametrize('offline', [False, True])
def test_observation_reconciliation_publishes_completed_credits(store, offline):
    entry = store.tracks.upsert_track('v', 'Song', 'Artist')
    old = store.artists.track_credits(entry)[0]['artist_id']
    target = store.artists.ensure_artist('Artist', provider='youtube', provider_id='known')
    before = requests(store)
    if offline:
        with store.conn.atomic():
            artist_catalog.observe(store.conn, entry, 'Artist', [{'name': 'Artist', 'id': 'known'}], now=20.)
    else:
        store.artists.observe(entry, 'Artist', [{'name': 'Artist', 'id': 'known'}], now=20.)
    assert requests(store) == (before[0] + (1 if offline else 2), before[1] + 1)
    assert store.artists.resolve(old) == target
    assert projected(store, store.tracks.recording_for_source('v')) == (target, set())


def test_observation_marks_each_credit_commit_after_an_earlier_refresh_is_visible(store, monkeypatch):
    entry = store.tracks.upsert_track('v', 'Song', 'Artist')
    old = store.artists.track_credits(entry)[0]['artist_id']
    target = store.artists.ensure_artist('Artist', provider='youtube', provider_id='known')
    seen = []
    reconcile = store.artists.state.reconcile_artist
    save = store.artists.repository.store_credit

    def snapshot():
        with store.read_view() as reader:
            seen.append((requests(reader), current(reader, entry)))

    def reconcile_feature(*args, **kwargs):
        reconcile(*args, **kwargs)
        snapshot()

    def save_credit(*args, **kwargs):
        snapshot()
        return save(*args, **kwargs)

    monkeypatch.setattr(store.artists.state, 'reconcile_artist', reconcile_feature)
    monkeypatch.setattr(store.artists.repository, 'store_credit', save_credit)
    store.artists.observe(entry, 'Artist & Guest', [
        {'name': 'Artist', 'id': 'known'}, {'name': 'Guest', 'id': 'guest'}], now=20.)
    assert seen[0][1][0][1] == old
    assert seen[1][1][0][1] == target
    assert seen[1][0] == tuple(n + 1 for n in seen[0][0])
    assert requests(store) == tuple(n + 1 for n in seen[1][0])
    assert len(current(store, entry)) == 2


@pytest.mark.parametrize('offline', [False, True])
def test_verified_credit_replacement_still_requests_refresh(store, offline):
    entry = store.tracks.upsert_track('v', 'Song', 'Artist', credits=[{'name': 'Artist', 'id': 'previous'}])
    previous = store.artists.track_credits(entry)[0]['artist_id']
    target = store.artists.ensure_artist('Artist', provider='youtube', provider_id='other')
    before = requests(store)
    if offline:
        with store.conn.atomic():
            artist_catalog.observe(store.conn, entry, 'Artist', [{'name': 'Artist', 'id': 'other'}], now=20.)
    else:
        store.artists.observe(entry, 'Artist', [{'name': 'Artist', 'id': 'other'}], now=20.)
    assert requests(store) == tuple(n + 1 for n in before)
    assert store.artists.resolve(previous) == previous
    assert current(store, entry) == [(0, target, 'Artist', 'youtube')]


@pytest.mark.parametrize('offline', [False, True])
def test_observation_source_only_and_replay_are_quiet_for_recommendations(store, offline):
    entry = store.tracks.upsert_track('v', 'Song', 'Artist')
    before = requests(store)
    def observe(now):
        if offline:
            with store.conn.atomic():
                artist_catalog.observe(store.conn, entry, 'Artist', [{'name': 'Artist'}], source='other', now=now)
        else:
            store.artists.observe(entry, 'Artist', [{'name': 'Artist'}], source='other', now=now)
    observe(20.)
    assert requests(store) == (before[0], before[1] + 1)
    observe(30.)
    assert requests(store) == (before[0], before[1] + 1)


@pytest.mark.parametrize('offline', [False, True])
def test_complete_credit_write_and_pending_work_rollback_together(store, offline):
    entry = store.tracks.upsert_track('v', 'Song', 'Artist')
    tables = ('entry_artists', 'artist_credits', 'artist_credit_observations', 'recordings',
              'recording_additional_artists', 'content_refreshes', 'settings')
    before = {table: list(map(tuple, store.conn.execute(f'SELECT * FROM {table}'))) for table in tables}
    with pytest.raises(RuntimeError, match='abort'), store.conn.atomic():
        if offline:
            artist_catalog.observe(store.conn, entry, 'Other', [{'name': 'Other'}, {'name': 'Guest'}], now=20.)
        else:
            aid = store.artists.track_credits(entry)[0]['artist_id']
            store.artists.repository.store_credit(entry, credit((aid, 'Changed'), (aid, 'Again')), 'test', 20.)
        assert current(store, entry) != [tuple(row[1:]) for row in before['entry_artists']]
        raise RuntimeError('abort')
    assert {table: list(map(tuple, store.conn.execute(f'SELECT * FROM {table}'))) for table in tables} == before


def test_old_delivery_does_not_replace_later_selection(store):
    entry = store.tracks.upsert_track('v', 'Song', 'Artist')
    aid = store.artists.track_credits(entry)[0]['artist_id']
    old, new = credit((aid, 'Original')), credit((aid, 'Later'))
    store.artists.repository.store_credit(entry, old, 'test', 10., delivery_key='old')
    store.artists.repository.store_credit(entry, new, 'test', 20., delivery_key='new')
    before = requests(store)
    store.artists.repository.store_credit(entry, old, 'test', 30., delivery_key='old')
    assert current(store, entry) == [(0, aid, 'Later', 'test')]
    assert requests(store) == before


@pytest.mark.parametrize('offline', [False, True])
def test_identity_projection_rollback_keeps_current_and_immutable_credits(store, offline):
    entry = store.tracks.upsert_track('v', 'Song', 'Artist')
    previous = store.artists.track_credits(entry)[0]['artist_id']
    target = store.artists.ensure_artist('Artist', provider='youtube', provider_id='known')
    tables = ('artists', 'artist_aliases', 'entry_artists', 'artist_credits', 'artist_credit_observations',
              'recordings', 'recording_additional_artists', 'settings', 'content_refreshes')
    before = {table: list(map(tuple, store.conn.execute(f'SELECT * FROM {table}'))) for table in tables}
    with pytest.raises(RuntimeError, match='abort'), store.conn.atomic():
        if offline:
            artist_catalog.reconcile_provisional(store.conn, previous, target, source='youtube', now=20.)
        else:
            store.artists.repository.reconcile_identity(previous, target, 'youtube', 20.)
        assert current(store, entry)[0][1] == target
        assert projected(store, store.tracks.recording_for_source('v')) == (target, set())
        raise RuntimeError('abort')
    assert {table: list(map(tuple, store.conn.execute(f'SELECT * FROM {table}'))) for table in tables} == before


def test_projection_requires_caller_transaction(store):
    with pytest.raises(RuntimeError, match='outer transaction'):
        artist_credit_storage.update_projection(store.conn, 1, [])
