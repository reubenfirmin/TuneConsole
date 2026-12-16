"""#85 timestamped transient-event sources: real play_events timestamps with day-model fallback."""
import datetime
from contextlib import ExitStack
from time import perf_counter

from tests.derived_rating_support import seed_dislike, seed_like
from tests.store_fixture_support import initialize_consumer

import pytest

from yt_playlist.composition.store import Store


@pytest.fixture
def make_store(_pristine_current_schema):
    with ExitStack() as cleanup:
        def create():
            s = Store(":memory:")
            cleanup.callback(s.conn.close)
            initialize_consumer(s, _pristine_current_schema)
            assert s.accounts.upsert_account("main", None, True) == 1
            return s
        yield create


def test_plays_with_ts_prefers_real_timestamps(make_store):
    s = make_store()
    # day-model row at noon of day 100; live play_event later the same day with a REAL timestamp
    s.history.record_history_plays(1, 100 * 86400 + 50000, ["song|artist"])
    s.history.record_play_event(1, "song|artist", "v1", 100 * 86400 + 61000)
    out = s.history.recent_plays_with_ts()
    assert out == [("song|artist", 100 * 86400 + 61000)]


def test_plays_with_ts_day_model_fallback_and_order(make_store):
    s = make_store()
    s.history.record_history_plays(1, 100 * 86400 + 50000, ["old|a"])      # noon bucket only
    s.history.record_play_event(1, "new|b", "v2", 101 * 86400 + 3600.0)
    out = s.history.recent_plays_with_ts()
    assert [k for k, _ in out] == ["new|b", "old|a"]
    assert out[1][1] == 100 * 86400 + 43200                        # noon-of-day fallback ts


def test_plays_with_ts_limit(make_store):
    s = make_store()
    for i in range(5):
        s.history.record_play_event(1, f"k{i}|a", None, 1000.0 + i * 4000)
    assert len(s.history.recent_plays_with_ts(limit=2)) == 2


# --- #93v2 exclude_list_ids on recent_plays_with_ts: machine-queued radio plays are not taste
# evidence, and their day-granular history_items shadows (recorded provenance-free by the next YTM
# sync) must not resurrect them through the union's MAX(ts) GROUP BY key dedupe. ---

def test_exclusion_drops_radio_play_and_keeps_null_and_other_provenance(make_store):
    s = make_store()
    s.history.record_play_event(1, "radio|x", "v1", 100 * 86400 + 1000, playlist_ytm_id="PLRADIO")
    s.history.record_play_event(1, "other|y", "v2", 100 * 86400 + 2000, playlist_ytm_id="PLOTHER")
    s.history.record_play_event(1, "none|z", "v3", 100 * 86400 + 3000, playlist_ytm_id=None)
    out = s.history.recent_plays_with_ts(exclude_list_ids={"PLRADIO"})
    assert [k for k, _ in out] == ["none|z", "other|y"]


def test_radio_play_stays_excluded_when_history_shadow_lands_same_day(make_store):
    # The re-entry case: radio plays a track (provenance PLRADIO), then the next YTM history sync
    # re-records that same play as a provenance-free history_items noon-bucket row for the same key
    # and day. The union must NOT resurrect the play through that shadow.
    s = make_store()
    day = 100 * 86400
    s.history.record_play_event(1, "radio|x", "v1", day + 61000, playlist_ytm_id="PLRADIO")
    s.history.record_history_plays(1,day+70000,[("radio|x","Today")])
    assert s.history.recent_plays_with_ts(exclude_list_ids={"PLRADIO"}) == []


def test_radio_exclusion_uses_account_calendar_on_both_sides_of_utc(make_store):
    for zone,seconds in [('America/Costa_Rica',3600),('Pacific/Kiritimati',61000)]:
        s = make_store()
        day = 100 * 86400
        s.history.record_play_event(1,'radio|x','v1',day+seconds,playlist_ytm_id='PLRADIO',source_timezone=zone)
        s.history.record_history_plays(1,day+seconds+60,[('radio|x','Today')],source_timezone=zone)
        assert s.history.recent_plays_with_ts(exclude_list_ids={'PLRADIO'})==[]


def test_independent_adjacent_day_is_not_guessed_to_be_a_radio_shadow(make_store):
    for offset in (-1,1):
        s = make_store()
        day = 100*86400
        s.history.record_play_event(1,'radio|x','v1',day+61000,playlist_ytm_id='PLRADIO')
        s.history.record_history_plays(1,day+offset*86400+70000,['radio|x'])
        assert s.history.recent_plays_with_ts(exclude_list_ids={'PLRADIO'})==[
            ('radio|x',day+offset*86400+43200)]


def test_play_events_subject_time_indexes_exist(make_store):
    # Shadow suppression must probe canonical and unresolved subjects without
    # scanning every event. Current owners store those subjects separately.
    s = make_store()
    indexed_cols = {r["name"]: [c["name"] for c in s.conn.execute(f"PRAGMA index_info({r['name']})")]
                    for r in s.conn.execute("PRAGMA index_list(play_events)")}
    assert indexed_cols.get('ix_play_event_account_subject_time') == ['account_id', 'recording_id', 'played_at']
    assert indexed_cols.get('ix_play_event_unresolved_time') == ['unresolved_subject_key', 'played_at']
    for predicate, index in (
        ('account_id=1 AND recording_id=1 AND played_at>=0', 'ix_play_event_account_subject_time'),
        ("recording_id IS NULL AND unresolved_subject_key='song' AND played_at>=0", 'ix_play_event_unresolved_time'),
    ):
        plan = s.conn.execute('EXPLAIN QUERY PLAN SELECT 1 FROM play_events WHERE ' + predicate).fetchall()
        assert any('SEARCH' in row['detail'] and index in row['detail'] for row in plan)


def test_history_row_without_matching_radio_event_survives_exclusion(make_store):
    # Pre-live/organic history (no radio play_event on that key/day) must pass through untouched.
    s = make_store()
    s.history.record_history_plays(1, 100 * 86400 + 50000, ["organic|a"])
    out = s.history.recent_plays_with_ts(exclude_list_ids={"PLRADIO"})
    assert out == [("organic|a", 100 * 86400 + 43200)]


def test_shadow_suppression_is_day_scoped_not_key_global(make_store):
    # Same key: an organic history play on day 100, then a radio-queued play on day 102. Only day
    # 102's rows disappear; the day-100 organic listen still counts (with its own noon timestamp).
    s = make_store()
    s.history.record_history_plays(1, 100 * 86400 + 50000, ["song|a"])   # organic, day 100
    s.history.record_play_event(1, "song|a", "v1", 102 * 86400 + 61000, playlist_ytm_id="PLRADIO")
    s.history.record_history_plays(1,102*86400+70000,[("song|a","Today")])
    out = s.history.recent_plays_with_ts(exclude_list_ids={"PLRADIO"})
    assert out == [("song|a", 100 * 86400 + 43200)]              # day-100 noon ts, not day 102's


def test_empty_exclusion_is_identical_to_no_exclusion_arg(make_store):
    s = make_store()
    s.history.record_history_plays(1, 100 * 86400 + 50000, ["song|a"])
    s.history.record_play_event(1, "radio|x", "v1", 100 * 86400 + 61000, playlist_ytm_id="PLRADIO")
    baseline = s.history.recent_plays_with_ts()
    assert s.history.recent_plays_with_ts(exclude_list_ids=None) == baseline
    assert s.history.recent_plays_with_ts(exclude_list_ids=[]) == baseline
    assert s.history.recent_plays_with_ts(exclude_list_ids=set()) == baseline
    assert s.history.recent_plays_with_ts(limit=1, exclude_list_ids=None) == baseline[:1]   # limit still binds


def test_exclusion_respects_limit_param(make_store):
    s = make_store()
    for i in range(5):
        s.history.record_play_event(1, f"k{i}|a", None, 1000.0 + i * 4000)
    s.history.record_play_event(1, "radio|x", "v1", 999999.0, playlist_ytm_id="PLRADIO")
    out = s.history.recent_plays_with_ts(limit=2, exclude_list_ids={"PLRADIO"})
    assert len(out) == 2 and all(k != "radio|x" for k, _ in out)


@pytest.mark.parametrize('excluded', [None, {'PLRADIO'}])
def test_native_recent_history_keeps_subject_probes_within_serving_work(store, excluded, record_property):
    """History writes and reads stay bounded when unrelated subjects share a day."""
    accounts = [store.accounts.upsert_account(name, None, index == 0)
                for index, name in enumerate(('first', 'second'))]
    day = datetime.date(2026, 1, 2)
    noon = datetime.datetime(2026, 1, 2, 12, tzinfo=datetime.timezone.utc).timestamp()
    expected = {}
    callbacks, max_callbacks = 0, 15000

    def progress():
        nonlocal callbacks
        callbacks += 1
        return int(callbacks > max_callbacks)

    write_started = perf_counter()
    with store.conn, ExitStack() as cleanup:
        store.conn.set_progress_handler(progress, 1000)
        cleanup.callback(store.conn.set_progress_handler, None, 0)
        for index in range(1200):
            key = f'subject:{index}'
            recording = None
            if index % 2 == 0:
                recording = store.conn.execute('INSERT INTO recordings(identity_key) VALUES (?) RETURNING id',
                                               (key,)).fetchone()[0]
            unresolved = key if recording is None else None
            generated, radio = index % 4 == 0, index % 3 == 0
            stamp = noon + 1000 + index
            store.conn.execute('INSERT INTO play_events(id,account_id,raw_identity_key,recording_id,'
                'unresolved_subject_key,played_at,playlist_ytm_id,is_generated,day) '
                'VALUES (?,?,?,?,?,?,?,?,?)',
                (index + 1, accounts[0], key, recording, unresolved, stamp,
                 'PLRADIO' if radio else None, int(generated), day.isoformat()))
            store.conn.execute("INSERT INTO play_event_sources(event_id,source) VALUES (?,'live')", (index + 1,))
            observations = [(accounts[0], day, 'ytm_history'),
                            (accounts[0], day - datetime.timedelta(days=1), 'independent')]
            if index % 5 == 0:
                observations.append((accounts[0], day, 'independent'))
            if index % 7 == 0:
                observations.append((accounts[1], day, 'independent'))
            for account, observed_day, source in observations:
                store.conn.execute('INSERT INTO listening_observations(account_id,raw_identity_key,'
                    'recording_id,unresolved_subject_key,source_day,day,source,timezone,precision,'
                    "first_observed_at,last_observed_at) VALUES (?,?,?,?,?,?,?,'UTC','calendar_day',1,1)",
                    (account, key, recording, unresolved, observed_day.isoformat(), observed_day.isoformat(), source))
            expected[key] = (stamp if not generated and not (excluded and radio) else
                             noon if index % 5 == 0 or index % 7 == 0 else noon - 86400)
    record_property('write_sql_progress_callbacks_per_1000_steps', callbacks)
    record_property('write_seconds', perf_counter() - write_started)
    # Bound SQLite work instead of elapsed time, which varies under CI load.
    # The unmaterialized canonical views exceed this by repeatedly scanning
    # COALESCE(recording identity, unresolved identity) for each observation.
    callbacks, max_callbacks = 0, 3000
    store.conn.set_progress_handler(progress, 1000)
    try:
        actual = store.history.recent_plays_with_ts(exclude_list_ids=excluded)
    finally:
        store.conn.set_progress_handler(None, 0)
    assert dict(actual) == expected
    assert [timestamp for _, timestamp in actual] == sorted(expected.values(), reverse=True)


def test_liked_and_disliked_with_ts(make_store):
    s = make_store()
    seed_like(s, "liked|a", 5000.0, provenance="action")   # live-observed: has a real event time
    seed_like(s, "bulk|c", 5500.0)                         # sync-discovered: no real event time
    seed_dislike(s, "bad|b", 99999.0, 6000.0)
    # only the action-provenance like reaches the transient reader (sync likes have no true
    # timestamp, so they must not masquerade as fresh user actions)
    assert s.rec_model.recent_liked_with_ts() == [("liked|a", 5000.0)]
    assert s.rec_model.disliked_with_ts() == [("bad|b", 6000.0)]
