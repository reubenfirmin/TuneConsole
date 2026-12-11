"""Foreign-date reconciliation visits affected evidence once per ingestion batch."""
import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from yt_playlist.repos import listening_calendar_storage as listening_calendar
from yt_playlist.repos import listening_writes as listening


def stamp(local, timezone='UTC'):
    return dt.datetime.fromisoformat(local).replace(tzinfo=ZoneInfo(timezone)).timestamp()


def account(store, timezone='UTC'):
    iid = store.accounts.upsert_account('main', None, True)
    with store.conn:
        listening.calendar(store.conn, iid, timezone)
    return iid


@pytest.mark.parametrize('size', [20, 80, 250])
def test_history_batch_reconciles_once_with_one_exact_lookup_per_scope(store, monkeypatch, size):
    iid = account(store)
    at = stamp('2026-10-20T12:00:00')
    keys = [f'song-{i}' for i in range(size)]
    store.history.import_listening_events(iid, [(key, None, at) for key in keys])
    calls = []
    original = store.listening_calendar.reconcile

    def reconcile(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(store.listening_calendar, 'reconcile', reconcile)
    sql = []
    store.conn.set_trace_callback(sql.append)
    try:
        added = store.history.record_history_plays(iid, at, [(key, 'Today') for key in keys],
                                                  source_timezone='America/Los_Angeles')
    finally:
        store.conn.set_trace_callback(None)
    assert added == 0
    assert len(calls) == (size + 127) // 128
    assert sum(len(call['observations']) for call in calls) == size
    lookups = [statement for statement in sql if statement.startswith('SELECT pe.played_at,c.day')]
    assert len(lookups) == size
    assert all('pe.played_at>=' in statement and 'pe.played_at<' in statement for statement in lookups)
    assert store.history.listening_day_counts(iid) == dict.fromkeys(keys, 1)


def test_same_scope_reuses_lookup_across_sources_and_skips_unchanged_projection(store):
    iid = account(store)
    at = stamp('2026-10-20T12:00:00')
    store.history.import_listening_events(iid, [('song', None, at)])
    scope = 'song', '2026-10-20', 'America/Los_Angeles'
    with store.conn:
        for source in ('independent', 'ytm_history'):
            listening.observe_day(store.conn, iid, *scope[:2], source, scope[2], at, reconcile=False)
        listening.reconcile_foreign_days(store.conn, iid, observations={scope})
    sql = []
    store.conn.set_trace_callback(sql.append)
    try:
        with store.conn:
            listening.reconcile_foreign_days(store.conn, iid, observations={scope})
    finally:
        store.conn.set_trace_callback(None)
    assert sum(statement.startswith('SELECT pe.played_at,c.day') for statement in sql) == 1
    assert not any(statement.startswith('UPDATE listening_observations SET day=') for statement in sql)
    assert {row[0] for row in store.conn.execute('SELECT source FROM listening_observations')} == {
        'independent', 'ytm_history'}
    assert store.history.listening_day_counts(iid) == {'song': 1}


@pytest.mark.parametrize('ingest', ['live', 'takeout', 'spotify'])
def test_exact_ingestion_revisits_only_affected_recording_and_source_date(store, monkeypatch, ingest):
    iid = account(store, 'America/Costa_Rica')
    at = stamp('2026-10-21T05:30:00')
    with store.conn:
        for key, day in [('song', '2026-10-20'), ('song', '2026-10-21'), ('other', '2026-10-21')]:
            listening.observe_day(store.conn, iid, key, day, 'ytm_history', 'UTC', at, reconcile=False)
    visited = []
    original = store.listening_calendar.repository.exact_days

    def rows(account_id, key, start, end):
        visited.append((key, dt.datetime.fromtimestamp(start, dt.timezone.utc).date().isoformat()))
        return original(account_id, key, start, end)

    monkeypatch.setattr(store.listening_calendar.repository, 'exact_days', rows)

    def record(timestamp):
        if ingest == 'live':
            store.history.record_play_event(iid, 'song', None, timestamp)
        elif ingest == 'takeout':
            store.history.import_listening_events(iid, [('song', None, timestamp)])
        else:
            store.history.import_spotify_listens(iid, [('spotify:song', timestamp, 'Artist', 'song')])

    record(at)
    assert visited == [('song', '2026-10-21')]
    assert store.conn.execute("SELECT day FROM listening_observations WHERE account_id=? AND raw_identity_key='song' "
                              "AND source_day='2026-10-21'",(iid,)).fetchone()[0] == '2026-10-20'
    visited.clear()
    record(at + 7200)
    assert visited == [('song', '2026-10-21')]
    # Two account dates now anchor the same UTC date: the coarse projection clears.
    assert all(row[0] is None for row in store.conn.execute('SELECT day FROM listening_observations'))
    assert store.history.listening_day_counts(iid) == {'song': 2}


@pytest.mark.parametrize('date,day_hours', [('2026-03-08', 23), ('2026-11-01', 25)])
def test_exact_lookup_uses_real_dst_day_bounds(store, monkeypatch, date, day_hours):
    iid = account(store)
    start = stamp(date + 'T00:00:00', 'America/New_York')
    end = start + day_hours * 3600
    store.history.import_listening_events(iid, [('song', None, at) for at in
                                             (start - 1, start + 3600, end)])
    scope = 'song', date, 'America/New_York'
    converted = []
    original = listening_calendar.day_at

    def day_at(at, timezone):
        converted.append(at)
        return original(at, timezone)

    monkeypatch.setattr(listening_calendar, 'day_at', day_at)
    with store.conn:
        listening.observe_day(store.conn, iid, *scope[:2], 'ytm_history', scope[2], start, reconcile=False)
        listening.reconcile_foreign_days(store.conn, iid, observations={scope})
    assert converted == [start + 3600]
    assert store.conn.execute('SELECT day FROM listening_observations').fetchone()[0] == date


def test_observation_scope_plan_uses_account_recording_source_date_index(store):
    iid = account(store)
    sql = []
    store.conn.set_trace_callback(sql.append)
    try:
        listening.reconcile_foreign_days(store.conn, iid,
                                         observations={('song', '2026-10-20', 'UTC')})
    finally:
        store.conn.set_trace_callback(None)
    query = next(statement for statement in sql if statement.startswith('WITH affected'))
    plan = [row[3] for row in store.conn.execute('EXPLAIN QUERY PLAN ' + query)]
    for index,subject in [('ix_listening_observation_canonical_scope','recording_id'),
                          ('ix_listening_observation_unresolved_scope','unresolved_subject_key')]:
        assert any('SEARCH o USING INDEX '+index in detail
                   and all(field+'=?' in detail for field in ('account_id',subject,'source_day','timezone'))
                   for detail in plan),'\n'.join(plan)


def test_resolved_and_unresolved_contributions_share_a_key_without_losing_ambiguity_or_scope(store):
    iid = account(store,'America/Costa_Rica')
    at = stamp('2026-10-21T05:30:00')
    with store.conn:
        listening.observe_day(store.conn,iid,'shared','2026-10-21','captured','UTC',at,reconcile=False)
    store.history.record_play_event(iid,'shared',None,at)
    # A recording can be admitted while an older capture still awaits explicit
    # subject resolution. Both interpretations remain independent evidence.
    with store.conn:
        recording = store.conn.execute("INSERT INTO recordings(identity_key) VALUES ('shared')").lastrowid
        listening.observe_day(store.conn,iid,'shared','2026-10-21','independent','UTC',at,reconcile=False)
    sql = []
    store.conn.set_trace_callback(sql.append)
    try:
        store.history.record_play_event(iid,'shared',None,at+7200)
    finally:
        store.conn.set_trace_callback(None)
    rows = list(store.conn.execute("SELECT raw_identity_key,recording_id,day,source FROM listening_observations ORDER BY id"))
    assert [tuple(row) for row in rows]==[('shared',None,None,'captured'),('shared',recording,None,'independent')]
    assert store.history.listening_day_counts(iid)=={'shared':2}
    query = next(statement for statement in sql if statement.startswith('SELECT pe.played_at,c.day'))
    plan = [row[3] for row in store.conn.execute('EXPLAIN QUERY PLAN '+query)]
    for index,subject in [('ix_play_event_account_subject_time','recording_id'),
                          ('ix_play_event_account_unresolved_time','unresolved_subject_key')]:
        assert any(index in detail and 'account_id=?' in detail and subject+'=?' in detail
                   and 'played_at>?' in detail and 'played_at<?' in detail for detail in plan),'\n'.join(plan)


@pytest.mark.parametrize('unrelated', [10, 60])
def test_alias_collisions_do_not_reproject_unrelated_foreign_history(store, monkeypatch, unrelated):
    iid = account(store)
    at = stamp('2026-10-20T12:00:00')
    with store.conn:
        for i in range(unrelated):
            listening.observe_day(store.conn, iid, f'unrelated-{i}', '2026-10-20',
                                  'ytm_history', 'America/New_York', at)
    first = store.tracks.upsert_track('first', 'Wise One', 'Artist', '', 180)
    key = store.tracks.catalog_subject(first)['identity_key']
    store.history.record_play_event(iid, key, 'first', at)
    with store.conn:
        for source in ['ytm_history', 'independent']:
            listening.observe_day(store.conn, iid, key, '2026-10-20', source,
                                  'America/New_York', at)
    visited, original = [], listening_calendar.foreign_rows

    def rows(*args, **kwargs):
        for row in original(*args, **kwargs):
            visited.append(row['identity_key'])
            yield row

    monkeypatch.setattr(listening_calendar, 'foreign_rows', rows)
    store.tracks.upsert_track('second', 'Wise One', 'Artist', '', 180)
    new = store.tracks.catalog_subject(first)['identity_key']
    assert visited == [new, new]
    assert new != key and store.history.listening_day_counts(iid) == {new: 1}
    assert store.conn.execute("SELECT COUNT(*) FROM listening_observations WHERE day IS NULL").fetchone()[0] == unrelated


@pytest.mark.parametrize('partial', [False, True])
def test_recording_association_scopes_accounts_sources_dst_and_ambiguity(store, monkeypatch, partial):
    iids = [store.accounts.upsert_account(name, None, index==0) for index,name in enumerate(('a', 'b'))]
    for iid in iids:
        with store.conn:
            listening.calendar(store.conn, iid, 'UTC')
    old = store.tracks.upsert_track('old', 'Old', 'Artist', '', 180)
    target = store.tracks.upsert_track('target', 'Target', 'Artist', '', 180)
    recording = store.tracks.catalog_subject(target)['recording_id']
    if partial:
        store.tracks.upsert_track('sibling', 'Sibling', 'Artist', '', 180)
        store.tracks.associate_youtube_item('sibling', store.tracks.catalog_subject(old)['recording_id'],
            source='review', evidence={'same': True}, now=1, same_recording=True)
    keys = {video: store.tracks.identity_key_for_video(video) for video in ('old', 'target')}
    # The DST source date spans two UTC dates; merging exact evidence makes it ambiguous.
    times = [stamp('2026-11-01T01:30:00', 'America/New_York'),
             stamp('2026-11-01T23:30:00', 'America/New_York')]
    for iid in iids:
        for video, at in zip(('old', 'target'), times):
            store.history.record_play_event(iid, keys[video], video, at)
            with store.conn:
                for source in ('ytm_history', 'independent'):
                    listening.observe_day(store.conn, iid, keys[video], '2026-11-01', source,
                                          'America/New_York', at)
                listening.observe_day(store.conn, iid, 'unrelated', '2026-11-01',
                                      'ytm_history', 'America/New_York', at)
    raw = list(map(tuple, store.conn.execute('SELECT id,raw_identity_key,source_day,source,timezone '
                                             'FROM listening_observations ORDER BY id')))
    visited, original = [], listening_calendar.foreign_rows

    def rows(*args, **kwargs):
        for row in original(*args, **kwargs):
            visited.append(row['identity_key'])
            yield row

    monkeypatch.setattr(listening_calendar, 'foreign_rows', rows)
    store.tracks.associate_youtube_item('old', recording, source='review', evidence={'same': True},
                                      now=max(times) + 1, same_recording=not partial)
    assert 'unrelated' not in visited and len(visited) == 8
    assert list(map(tuple, store.conn.execute('SELECT id,raw_identity_key,source_day,source,timezone '
                                             'FROM listening_observations ORDER BY id'))) == raw
    for iid in iids:
        assert store.history.listening_day_counts(iid) == {keys['target']: 2}
    assert all(row[0] is None for row in store.conn.execute('SELECT day FROM listening_observations'))
