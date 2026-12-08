"""Focused end-to-end checks for #1991, #1992, #1993, #1994, #1996, and #1997."""
import json
import logging
from types import SimpleNamespace

import pytest

from tests.conftest import _track
from yt_playlist.controllers.story_preparation import StoryPreparation
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE, PERMANENT_WORK
from yt_playlist.rec import (
    daily_model_selection as daily,
    listening_analytics,
    maintenance,
    model_health,
    permanent_taste,
    story_rules,
    trend_rollups,
    tv,
)


DAY = 86400


# --- #1997: Summary input deferral vs operational failure backoff ---

def test_summary_input_deferral_does_not_increment_failures_or_backoff_1997(store, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(maintenance, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    scheduled = []
    outcomes = [None, None, None, {'built_at': 100.0}]

    def execute(_label, _target, *_args):
        value = outcomes.pop(0)
        if isinstance(value, Exception):
            raise value
        return value

    projections = maintenance.Projections(
        store, lambda: 100.0, logging.getLogger(__name__),
        accepting=lambda: True,
        schedule=lambda kinds: scheduled.append(dict(kinds)) or True,
        execute=execute,
    )

    # Three consecutive deferrals (result=None) keep failures at 0 and retry quickly (2s, not 2/4/8s).
    for _ in range(3):
        assert projections.run('trends') is None
        assert projections.failures.get('trends', 0) == 0
        assert not projections.failed('trends')
        assert projections.retry_at['trends'] == clock[0] + 2
        clock[0] += 2

    # Next pass succeeds and records completion cleanly.
    assert projections.run('trends') == {'built_at': 100.0}
    assert projections.completed['trends'][-1] is True
    assert not projections.failed('trends')

    # Genuine exceptions still increment failures and enter exponential backoff.
    outcomes.extend([RuntimeError('db busy'), RuntimeError('db busy')])
    assert projections.run('trends') is None
    assert projections.failures['trends'] == 1
    assert projections.failed('trends')
    assert projections.retry_at['trends'] == clock[0] + 2

    clock[0] += 2
    assert projections.run('trends') is None
    assert projections.failures['trends'] == 2
    assert projections.retry_at['trends'] == clock[0] + 4


# --- #1993: Listening analytics, Trends/Recap, and Model Health publication ---

def test_listening_analytics_publishes_on_concurrent_listen_and_guards_timezone_and_reset_1993(
        store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('v1', 'Song One', 'Artist A', 'Album', 200, 1)
    key = store.tracks.identity_key_for_video('v1')
    store.history.record_play_event(account, key, 'v1', 1_750_000_000.0, source_timezone='UTC')

    from yt_playlist.controllers import analytics_preparation
    original_calc = analytics_preparation.calculate
    injected = []

    def calc_with_concurrent_listen(*args, **kwargs):
        result = original_calc(*args, **kwargs)
        if not injected:
            injected.append(True)
            # Ordinary new listen + metadata update during calculation must NOT veto publication.
            store.history.record_play_event(account, key, 'v1', 1_750_000_060.0, source_timezone='UTC')
            store.tracks.upsert_track('v2', 'Song Two', 'Artist B', 'Album', 180, 1)
        return result

    monkeypatch.setattr(analytics_preparation, 'calculate', calc_with_concurrent_listen)
    built = listening_analytics.build(store, 1_750_000_120.0)
    assert built is not None
    assert store.listening_analytics.encoded() is not None

    # Timezone change mid-calculation MUST defer publication (concrete destination guard).
    tz_changed = []

    def calc_with_tz_change(*args, **kwargs):
        result = original_calc(*args, **kwargs)
        if not tz_changed:
            tz_changed.append(True)
            store.settings.set_setting('listening_timezone', 'America/New_York')
        return result

    monkeypatch.setattr(analytics_preparation, 'calculate', calc_with_tz_change)
    assert listening_analytics.build(store, 1_750_000_200.0) is None

    # History reset/deletion mid-calculation MUST defer publication (no resurrecting deleted history).
    deleted = []

    def calc_with_reset(*args, **kwargs):
        result = original_calc(*args, **kwargs)
        if not deleted:
            deleted.append(True)
            with store.conn:
                store.conn.execute('DELETE FROM play_events')
        return result

    monkeypatch.setattr(analytics_preparation, 'calculate', calc_with_reset)
    assert listening_analytics.build(store, 1_750_000_300.0) is None


def test_trends_publishes_on_concurrent_listen_and_guards_reset_1993(store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('v1', 'Song One', 'Artist A', 'Album', 200, 1)
    key = store.tracks.identity_key_for_video('v1')
    store.history.record_play_event(account, key, 'v1', 1_750_000_000.0, source_timezone='UTC')

    from yt_playlist.controllers import trend_preparation
    original_calc = trend_preparation.calculate
    injected = []

    def calc_with_concurrent_listen(*args, **kwargs):
        result = original_calc(*args, **kwargs)
        if not injected:
            injected.append(True)
            store.history.record_play_event(account, key, 'v1', 1_750_000_060.0, source_timezone='UTC')
        return result

    monkeypatch.setattr(trend_preparation, 'calculate', calc_with_concurrent_listen)
    built = trend_rollups.build(store, 1_750_000_120.0)
    assert built is not None
    assert store.rec_proposals.get_proposals('trend_rollups') is not None

    # Concurrent newer destination write must NOT be overwritten.
    overwritten = []

    def calc_with_concurrent_destination(*args, **kwargs):
        result = original_calc(*args, **kwargs)
        if not overwritten:
            overwritten.append(True)
            store.trends.publish_rollup(json.dumps({'built_at': 1_750_000_500.0, 'story': None}), 1_750_000_500.0)
        return result

    monkeypatch.setattr(trend_preparation, 'calculate', calc_with_concurrent_destination)
    assert trend_rollups.build(store, 1_750_000_200.0) is None
    assert store.rec_proposals.get_proposals('trend_rollups')['built_at'] == 1_750_000_500.0


def test_model_health_publishes_on_concurrent_listen_and_keeps_newer_evidence_pending_1993(
        store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    store.tracks.upsert_track('v1', 'Song One', 'Artist A', 'Album', 200, 1)
    store.tracks.upsert_track('v2', 'Song Two', 'Artist B', 'Album', 200, 1)
    key1 = store.tracks.identity_key_for_video('v1')
    key2 = store.tracks.identity_key_for_video('v2')
    store.history.record_play_event(account, key1, 'v1', 1_750_000_000.0, source_timezone='UTC')

    injected = []

    def fake_calculate(_reader, now, stamp):
        if not injected:
            injected.append(True)
            store.history.record_play_event(account, key2, 'v2', 1_750_000_300.0, source_timezone='UTC')
        return {'version': model_health.VERSION, 'inputs': stamp, 'built_at': now,
                'holdout_days': 30, 'recall': {}, 'proj': {}, 'temporal': {}}

    monkeypatch.setattr(model_health, 'calculate', fake_calculate)
    report = model_health.prepare(store, 1_750_000_120.0)
    assert report is not None
    # Published with captured pre-listen stamp, so view() sees the newer listen is still pending!
    viewed = model_health.view(store, 1_750_000_120.0)
    assert viewed['health_ready'] is True
    assert viewed['health_pending'] is True


# --- #1991: Daily model selection preserves completed fits across evidence changes ---

def test_daily_selection_survives_evidence_and_metadata_during_final_fit_1991(
        store, monkeypatch):
    from tests.rec.test_daily_model_selection import _seed_catalog, _seed_library, configured_library

    library = configured_library(store, monkeypatch, _seed_library(store, _seed_catalog(store)))
    now = library['now']
    daily.maintain(store, now)
    daily.maintain(store, now + 5)

    # Inject a new listen and metadata update during final fit: completed selection MUST publish.
    original_fit = daily.training.build_vectors_from_baskets
    injected = []

    def fit_with_evidence(*args, **kwargs):
        result = original_fit(*args, **kwargs)
        if not injected:
            injected.append(True)
            store.history.record_play_event(library['account'], library['keys'][0], 'v0', now + 10)
            store.tracks.upsert_track('meta-new', 'Fresh Meta', 'Artist', 'Alb', 200, 1)
        return result

    monkeypatch.setattr(daily.training, 'build_vectors_from_baskets', fit_with_evidence)
    result = daily.maintain(store, now + 10)
    assert injected == [True]
    assert result['status'] == 'applied'
    assert result['selected']['dim'] == 3
    assert store.settings.get_setting('rec_dim') == '3'


def test_daily_selection_pause_during_final_fit_preserves_serving_model_1991(store, monkeypatch):
    from tests.rec.test_daily_model_selection import _seed_catalog, _seed_library, configured_library

    library = configured_library(store, monkeypatch, _seed_library(store, _seed_catalog(store)))
    now = library['now']
    daily.maintain(store, now)
    daily.maintain(store, now + 5)

    original_fit = daily.training.build_vectors_from_baskets

    def fit_with_pause(*args, **kwargs):
        result = original_fit(*args, **kwargs)
        store.settings.set_setting('rec_selection_paused', '1')
        return result

    monkeypatch.setattr(daily.training, 'build_vectors_from_baskets', fit_with_pause)
    result = daily.maintain(store, now + 10)
    assert result['status'] == 'failed'
    assert store.settings.get_setting('rec_dim') == '2'
    assert dict(store.rec_model.get_rec_vectors()) == dict(library['original'])


# --- #1992: TV pool retains completed searches and seed progress during input changes ---

def test_tv_prepare_retains_search_results_during_input_changes_and_filters_excluded_sources_1992(
        store, monkeypatch):
    account = store.accounts.upsert_account('main', None, True)
    t1 = store.tracks.upsert_track('s1', 'Song One', 'Artist One', 'Alb', 200, 1)
    t2 = store.tracks.upsert_track('s2', 'Song Two', 'Artist Two', 'Alb', 200, 1)
    pl = store.playlists.upsert_playlist(account, 'PL_LIB', 'Library', 2, 'h', 1)
    store.playlists.set_playlist_tracks(pl, [t1, t2])
    k1 = store.tracks.identity_key_for_video('s1')
    k2 = store.tracks.identity_key_for_video('s2')
    candidates = [
        {'key': k1, 'title': 'Song One', 'artist': 'Artist One', 'group': 'liked'},
        {'key': k2, 'title': 'Song Two', 'artist': 'Artist Two', 'group': 'liked'},
    ]
    monkeypatch.setattr(tv, 'seed_tracks', lambda _reader, _now, offset=0: candidates if offset == 0 else [])

    now = 1_750_000_000.0
    searches = []

    def fake_resolve(_client, batch, _limit):
        searches.append([item['key'] for item in batch])
        # Simulate concurrent listen + metadata update + explicit dislike/exclusion of k2 during search!
        store.history.record_play_event(account, k1, 's1', now + 5)
        store.tracks.upsert_track('s3', 'Song Three', 'Artist Three', 'Alb', 200, 1)
        store.rec_model.record_feedback('for_you', k2, 'dislike', until=now + 3600, now=now + 5)
        return [
            {'video_id': 'vid_ok_1234', 'source_key': k1, 'source_artist': 'Artist One',
             'title': 'Song One Live', 'artist': 'Artist One', 'kind': 'live',
             'group': 'liked', 'duration': 200},
            {'video_id': 'vid_ex_5678', 'source_key': k2, 'source_artist': 'Artist Two',
             'title': 'Song Two Live', 'artist': 'Artist Two', 'kind': 'live',
             'group': 'liked', 'duration': 200},
        ]

    monkeypatch.setattr(tv, 'resolve', fake_resolve)
    tv.prepare(store, object(), now)

    pool = tv.cached(store)
    assert pool is not None
    # Both seeds advanced in attempted progress, k1's video was retained, and excluded k2 was filtered out!
    assert set(pool['attempted']) == {k1, k2}
    assert [item['video_id'] for item in pool['items']] == ['vid_ok_1234']

    # Subsequent ordinary listens do NOT make TV due again and do NOT repeat searches.
    store.history.record_play_event(account, k1, 's1', now + 10)
    assert tv.due(store, now + 15) is False
    assert len(searches) == 1


# --- #1994: Story acquisition progresses independently when pool publication defers ---

def test_stories_acquire_and_save_summaries_even_when_pool_publication_defers_1994():
    stored = {}
    published_pools = []
    allow_publish = [False]

    subject = {'subject': 'artist:Boards of Canada', 'kind': 'artist', 'display': 'Boards of Canada'}

    class FakeWiki:
        def get(self, key):
            return stored.get(key)

        def put(self, key, kind, display, payload, at):
            stored[key] = {'subject': key, 'kind': kind, 'display': display,
                           'found': bool(payload), 'fetched_at': at, **(payload or {})}

        def should_refresh(self, key, row, _now):
            return row is None

        def is_fresh(self, _row, _now):
            return True

    class FakeProposals:
        def __init__(self):
            self.value = None

        def get_proposals(self, _surface):
            return self.value

        def prepare_home(self, encoded, now, surface):
            from contextlib import nullcontext
            return nullcontext((encoded, now, surface))

        def publish_home(self, publication, input_revision=None):
            published_pools.append(publication)
            self.value = json.loads(publication[0])

    class FakeReader:
        taxonomy = story_rules.EMPTY_TAXONOMY

        def __init__(self, proposals, wiki):
            self.rec_proposals = proposals
            self.wiki = wiki
            self.rec_ledger = SimpleNamespace(story_views=lambda: {})

        def ranked(self, _now):
            return [subject]

        def familiar(self, _now):
            return frozenset()

        def connected(self, subjects, _familiar, _now, summaries=None):
            return [subjects]

        def songs(self, _subject, _group, _now):
            return [{'key': 'k1', 'video_id': 'v1', 'title': 'Roygbiv', 'artist': 'Boards of Canada'}]

        def fetch_plan(self, groups, summaries=None):
            return [s for g in groups for s in g]

        def summary(self, subj, summaries):
            key = subj['subject']
            return summaries.get(key) if key in summaries else self.wiki.get(key)

        def decorate(self, _subj, local_thumbnail=True):
            return {'thumbnail': 'https://img/thumb.jpg', 'color': '#111', 'seed': 's', 'genre': 'electronic'}

    wiki = FakeWiki()
    proposals = FakeProposals()
    fetched_subjects = []

    def fake_fetch(subj, _now, _fetch_fn):
        fetched_subjects.append(subj['subject'])
        return {'title': 'Boards of Canada', 'extract': 'Scottish electronic music duo.',
                'url': 'https://en.wikipedia.org/wiki/Boards_of_Canada',
                'thumbnail': 'https://img/boc.jpg'}

    from contextlib import contextmanager

    @contextmanager
    def fake_snapshot():
        yield SimpleNamespace(
            inputs=FakeReader(proposals, wiki),
            revision=1,
            publish=lambda fn, **kw: (fn() or True) if allow_publish[0] else False,
        )

    prep = StoryPreparation(
        charts=None, genres=None, wiki=wiki, proposals=proposals, ledger=None, leans=None,
        snapshot=fake_snapshot, fetch=fake_fetch,
    )

    # Even while pool publication defers (allow_publish=False), pending Wikipedia acquisition runs & saves!
    assert prep.prepare(1000.0) is True
    assert fetched_subjects == ['artist:Boards of Canada']
    assert 'artist:Boards of Canada' in stored
    assert stored['artist:Boards of Canada']['found']
    assert published_pools == []

    # Once publication succeeds on the next turn, the already-acquired summary publishes without re-fetching!
    allow_publish[0] = True
    assert prep.prepare(1010.0) is False
    assert fetched_subjects == ['artist:Boards of Canada']
    assert len(published_pools) == 1
    assert proposals.value['cards'][0]['display'] == 'Boards of Canada'


# --- #1996: Permanent-taste multi-page replay preserves progress during grooming ---

def test_permanent_taste_replay_preserves_progress_across_enrichment_and_group_grooming_1996(
        file_backed_store):
    from tests.rec.test_permanent_taste import _track

    store = file_backed_store
    account = store.accounts.upsert_account('listener', None, True)
    t1 = _track(store, 'v1', 'Track One', 'Artist One', 'techno')
    t2 = _track(store, 'v2', 'Track Two', 'Artist One', 'techno')
    t3 = _track(store, 'v3', 'Track Three', 'Artist One', 'techno')
    start = 20 * DAY
    for idx, (key, vid) in enumerate(((t1, 'v1'), (t2, 'v2'), (t3, 'v3')), start=1):
        store.history.record_play_event(account, key, vid, start + idx * DAY, source_timezone='UTC')
    store.tracks.record_item_ratings(account, {'v1': 'LIKE'}, source='api', now=start + DAY + 30)

    cutoff = start + 5 * DAY
    # Page 1 advances cursor past day 1.
    assert permanent_taste.prepare(store, cutoff, page_size=1) is True
    work1 = store.rec_proposals.get_proposals(PERMANENT_WORK)
    assert work1['after'][0] == start + DAY

    # Simulate ongoing grooming between pages: metadata enrichment (content counter),
    # unrelated playlist write (evidence counter), and a live taste group change (group digest).
    store.tracks.upsert_track('v4', 'Enriched Track', 'Other Artist', 'Alb', 200, 1)
    store.playlists.upsert_playlist(account, 'PL_CHURN', 'Playlist Churn', 1, 'h', cutoff)
    with store.conn:
        store.conn.execute("UPDATE settings SET value=CAST(CAST(value AS INTEGER)+5 AS TEXT) "
                           "WHERE key='content_input_revision'")

    # Page 2 advances ratings_after past the day-1 like (NOT resetting after back to -1!).
    assert permanent_taste.prepare(store, cutoff, page_size=1) is True
    work2 = store.rec_proposals.get_proposals(PERMANENT_WORK)
    assert work2['after'][0] == start + DAY
    assert work2['ratings_after'][0] == start + DAY + 30

    # Page 3 advances after past day 2!
    assert permanent_taste.prepare(store, cutoff, page_size=1) is True
    work3 = store.rec_proposals.get_proposals(PERMANENT_WORK)
    assert work3['after'][0] == start + 2 * DAY

    # Remaining pages finish and publish the completed replay, then signal refinement is pending.
    finished = False
    for _ in range(10):
        more = permanent_taste.prepare(store, cutoff, page_size=1)
        pub = store.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
        if pub and not pub.get('partial') and pub.get('through') == cutoff:
            finished = True
            # Because content changed mid-replay, prepare() returns True for follow-up refinement.
            assert more is True
            break
    assert finished
    assert store.rec_proposals.get_proposals(PERMANENT_SURFACE)['facets']['artist:Artist One']['days'] == 3
