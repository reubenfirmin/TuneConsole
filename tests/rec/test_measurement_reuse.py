from contextlib import closing, contextmanager

import pytest

from yt_playlist.core import schema_inspection
from yt_playlist.core.activity import Activity
from yt_playlist.core.playback_feedback import drain
from yt_playlist.core.store import Store
from yt_playlist.rec import measurement, scorecard
from tests.conftest import seed_catalog_track
from tests.store_fixture_support import (
    bounded_consumer_schema, initialize_consumer, native_sql_calls, reuse_reporting_reader, without_query_timing,
)


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """Measurement workers and repository checks do not construct an HTTP app."""


def _cards():
    return [{"lane": f"lane-{i}", "tracks": [{"key": "song|artist", "score": i}],
             "ranker": "ppr", "experiment": {"share": .5, "cluster": f"cluster-{i}"},
             "counterfactual": {"ranker": "lane", "tracks": [{"key": "song|artist", "score": -i}]}}
            for i in range(4)]


def _record_visible_tracks(store, now):
    offers = []
    for card in _cards():
        for policy, selected in [('live', card), ('counterfactual', card['counterfactual'])]:
            offers.append({'items': selected['tracks'], 'lane': card['lane'],
                           'ranker': selected['ranker'], 'experiment': card['experiment'],
                           'policy_kind': policy, 'propensity': .5 if policy == 'live' else 0})
    measurement.record_offers(store, 'radio', offers, now)


def _served_ids(store, start, end):
    facts = store.rec_ledger.repository.scorecard_facts()
    return [row['id'] for kind in ('live', 'counterfactual')
            for row in facts.owners({'song|artist'}, start, end, policy_kind=kind)]


def test_track_response_shares_one_reader_and_retains_offer_facts(store, monkeypatch):
    seed_catalog_track(store, 'song|artist', 'Song', 'Artist', video_id='video')
    snapshots = []
    original = store.read_view
    @contextmanager
    def counted_snapshot(**kwargs):
        snapshots.append(True)
        with original(**kwargs) as view:
            yield view
    monkeypatch.setattr(store, 'read_view', counted_snapshot)
    _record_visible_tracks(store, 100)
    _record_visible_tracks(store, 101)
    assert len(snapshots) == 2
    assert store.rec_ledger.repository.impression_count() == 0
    assert drain(store) == 2
    assert store.rec_ledger.repository.impression_count() == 16
    identities = _served_ids(store, 100, 101)
    assert len(identities) == 16
    served = [scorecard.served_recommendation(store, identity) for identity in identities]
    assert {(offer['provenance']['policy_kind'], offer['provenance']['propensity'],
             offer['provenance']['ranker']) for offer in served} == {
        ('live', .5, 'ppr'), ('counterfactual', 0, 'lane')}


def test_failed_card_does_not_drop_remaining_response_measurements(store, monkeypatch):
    seed_catalog_track(store, 'song|artist', 'Song', 'Artist', video_id='video')
    original = measurement._prepare_impressions
    calls = []
    def fail_first(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError("instrumentation failure")
        return original(*args, **kwargs)
    monkeypatch.setattr(measurement, '_prepare_impressions', fail_first)
    _record_visible_tracks(store, 100)
    assert len(calls) == 8
    assert drain(store) == 1
    assert store.rec_ledger.repository.impression_count() == 7


@pytest.fixture(scope='module')
def measurement_schema():
    with bounded_consumer_schema(entries=(('rock', 'Rock'),), snapshot_guards=False) as schema:
        yield schema


@pytest.fixture
def measurement_worker(tmp_path, monkeypatch, measurement_schema, native_sql_calls, without_query_timing):
    store = Store(tmp_path / "state.db")
    with closing(store.conn), schema_inspection.reuse_tables(store.conn):
        store.conn.execute('PRAGMA synchronous=OFF')
        initialize_consumer(store, measurement_schema, snapshot_guards=False)
        store.conn.execute('PRAGMA wal_autocheckpoint=0')
        seed_catalog_track(store, 'song|artist', 'Song', 'Artist', video_id='video')
        work = Activity()
        work.coordinator.writer = store
        # Retention and candidate hydration are below queue ownership and policy
        # attribution. Preserve actual snapshots, configuration capture and writes.
        monkeypatch.setattr(store.rec_ledger, 'scorecard_inputs', lambda *args, **kwargs: None)
        track = {'video_id': 'video', 'title': 'Song', 'artist': 'Artist'}
        monkeypatch.setattr(type(store.rec_query), 'tracks_by_keys', lambda self, keys: {'song|artist': track})
        monkeypatch.setattr(type(store.rec_query), 'content_inputs_by_keys', lambda self, keys: {'song|artist': track})
        monkeypatch.setattr(type(store.discovery), 'discovered_tracks_by_keys', lambda self, keys: {})
        try:
            with reuse_reporting_reader(store, monkeypatch):
                yield store, work
        finally:
            work.coordinator.shutdown()
            assert work.coordinator.join(5)


def test_journal_preserves_all_offers_and_projects_bounded_batches(measurement_worker):
    store, work = measurement_worker
    for _ in range(9):
        _record_visible_tracks(store, 100)
    assert store.playback_feedback.pending() == 9
    assert work.command(drain, store, limit=1) == 1
    assert store.rec_ledger.repository.impression_count() == 8
    assert store.playback_feedback.pending() == 8
    while store.playback_feedback.pending():
        work.command(drain, store)
    assert store.rec_ledger.repository.impression_count() == 72
    identities = _served_ids(store, 100, 100)
    assert len(identities) == 72
    for identity in identities:
        trace = scorecard.served_recommendation(store, identity)
        assert trace['provenance']['candidate']['video_id'] == 'video'
        assert trace['provenance']['policy_kind'] in ('live', 'counterfactual')
