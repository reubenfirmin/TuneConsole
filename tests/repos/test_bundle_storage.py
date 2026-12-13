"""Established bundle semantics survive typed publication without copied catalog rows."""
from copy import deepcopy
from dataclasses import replace

import pytest

from tests.recommendation_support import seed_compact_group_history
from tests.recommendation_support import publish_bundles
from tests.store_fixture_support import (
    _file_consumer_store, native_sql_calls, reuse_reporting_reader, without_query_timing,
)
from yt_playlist.core import recommendation_pools as pools
from yt_playlist.repos import metadata_writes as metadata, source_metadata, track_sources
from yt_playlist.rec import home_vibe, musical_character, vibe_pools
from yt_playlist.controllers.recommendation_proposals import RecommendationProposals


pytestmark = pytest.mark.usefixtures('without_query_timing', 'native_sql_calls')

@pytest.fixture
def recommendations(tmp_path, _pristine_current_schema, monkeypatch, native_sql_calls):
    # Bundle publication starts with the current catalog and real group files.
    with _file_consumer_store(tmp_path, _pristine_current_schema) as store:
        with reuse_reporting_reader(store, monkeypatch):
            seed_compact_group_history(store)
        assert {group['group_id'] for group in store.taste_groups.head()['groups']} == {
            'first-leaf', 'second-leaf'}
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
        assert store.conn.execute('SELECT count(*) FROM recommendation_pools').fetchone()[0] == 0
        assert store._snapshot_revisions.conn is store.conn
        yield store


@pytest.fixture
def recommendation_reads(recommendations, monkeypatch):
    with reuse_reporting_reader(recommendations, monkeypatch):
        yield recommendations


def bundle(store):
    items = [dict(key=key, title='obsolete title', artist='obsolete artist', video_id='obsolete-video',
                  genre='obsolete genre', year=1900, score=score, reason='explanation ' + key,
                  musical={'digest': key + '-input', 'measurements': ['old', 'copied', 'history']})
             for key, score in [('one', .9), ('two', .7)]]
    return {'all': {'wheelhouse': deepcopy(items), 'fresh': deepcopy(items)},
            'small': {'wheelhouse': deepcopy(items)},
            '_meta': {'comfort_pool': 2, 'year_cuts': [1987, 2004], 'full_pools': True, 'unmodeled': False,
                      'musical_generation': 'musical-input', 'ppr_policy': {'algorithm': 'ppr-3'}},
            '_radio': {'generation': 'model-1', 'space': 'content-space', 'members': {'small': ['two', 'one']},
                       'scores': {'one': .9, 'two': .7},
                       'intensity': {'version': 1, 'profile_version': 'profile-2',
                                     'clusters': {'small': {'12': {'rare genre': ['two']}, '40': {'rock': ['one']}}}}},
            '_ppr': {'small': ['one', 'two']},
            '_vibes': {'version': 'vibes-5', 'profile_version': 'profile-2',
                       'pools': {'calm': {'comfort': deepcopy(items)}},
                       'genres': {'calm': {'comfort': {'rare genre': deepcopy(items)}}}}}

def catalog(store):
    with store.conn:
        for recording, key in [(1, 'one'), (2, 'two')]:
            entry = store.conn.execute('INSERT INTO track_sources(video_id,recording_id,title,artist,album,duration_s,source_type) '
                'VALUES (?,?,?,?,?,?,?) RETURNING id', (key + '-current', recording, key + ' current title',
                                                     'current artist', 'current album', 180, 'youtube')).fetchone()[0]
            store.conn.execute("UPDATE track_sources SET library_origin='import',library_added_at=1 WHERE id=? AND library_origin IS NULL", (entry,))
            source_metadata.refresh_entries(store.conn, (entry,))
            metadata.select(store.conn, entry, 'genre', 'current genre', 'fixture')
            metadata.select(store.conn, entry, 'mb_year', '2001', 'fixture')


def test_serving_hydrates_only_a_rank_page_from_current_canonical_metadata(recommendations, monkeypatch):
    store = recommendations
    catalog(store)
    publish_bundles(store, bundle(store))
    def forbidden(*args, **kwargs):
        pytest.fail('Bounded candidate serving attempted to decode the legacy bundle')
    monkeypatch.setattr(RecommendationProposals, '_proposal_json', forbidden)
    page = store.recommendations.candidate_page('home', 'all', 'wheelhouse', limit=1)
    assert page['after'] == 0 and not page['exhausted']
    assert len(page['tracks']) == 1
    track = page['tracks'][0]
    assert track['pool_rank'] == 0 and 'rank' not in track
    assert (track['key'], track['title'], track['artist'], track['video_id'], track['genre'], track['year']) == (
        'one', 'one current title', 'current artist', 'one-current', 'current genre', 2001)
    assert (track['score'], track['reason'], track['duration'], track['_radio_fresh']) == (
        .9, 'explanation one', 180, False)
    with store.conn:
        entry_id = store.conn.execute("SELECT id FROM track_sources WHERE video_id='one-current'").fetchone()[0]
        track_sources.write_field(store.conn, entry_id, 'title', 'corrected after publication')
    assert store.recommendations.candidate_page('home', 'all', 'wheelhouse', limit=1)['tracks'][0]['title'] == 'corrected after publication'


def test_unavailable_video_does_not_reset_rank_cursor_or_hide_following_candidates(recommendations):
    store = recommendations
    catalog(store)
    publish_bundles(store, bundle(store))
    with store.conn:
        entry_id = store.conn.execute("SELECT id FROM track_sources WHERE video_id='one-current'").fetchone()[0]
        track_sources.write_field(store.conn, entry_id, 'available', 0)
    first = store.recommendations.candidate_page('home', 'all', 'wheelhouse', limit=1)
    assert first['tracks'] == [] and first['after'] == 0 and not first['exhausted']
    second = store.recommendations.candidate_page('home', 'all', 'wheelhouse', after=first['after'], limit=1)
    assert [track['key'] for track in second['tracks']] == ['two']
    assert second['after'] == 1 and second['exhausted']


def test_individual_move_keeps_readers_history_and_unrelated_slots(recommendations):
    store = recommendations
    catalog(store)
    rec = store.recommendations
    publish_bundles(store, bundle(store))
    slot = ('home', 'all', 'wheelhouse')
    other = ('home', 'small', 'wheelhouse')
    original = rec.pool(*other)
    assert rec.pool(*slot)['id'] != original['id']
    before = rec.candidate_page(*slot, limit=2)['tracks']
    with store.read_snapshot() as snapshot:
        reader = snapshot.store.recommendations
        assert reader.page(*slot)[0]['key'] == 'one'
        rec.revise_rankings(*slot, [pools.RankingChange(2, -1, .6, 'new reason')], evaluated_at=20)
        assert reader.candidate_page(*slot, limit=2)['tracks'] == before
    assert rec.pool(*other) == original
    assert [t['key'] for t in rec.candidate_page(*other, limit=2)['tracks']] == ['one', 'two']
    assert [(t['key'], t['reason']) for t in rec.candidate_page(*slot, limit=2)['tracks']] == [
        ('two', 'new reason'), ('one', 'explanation one')]
    rec.explain_candidates(('home', 'all', 'wheelhouse'), before)
    assert [(t['key'], t['pool_rank'], t['reason']) for t in before] == [
        ('one', 0, 'explanation one'), ('two', 1, 'new reason')]
    identity = rec.pool(*slot)['id']
    writes = []
    store.conn.create_function('record_move', 2, lambda pool, song: writes.append((pool, song)))
    store.conn.execute('CREATE TEMP TRIGGER trace_move AFTER UPDATE ON recommendation_candidates '
                       'BEGIN SELECT record_move(NEW.pool_id, NEW.recording_id); END')
    try:
        rec.revise_rankings(*slot, [pools.RankingChange(1, -1, .1, 'tie')], evaluated_at=21)
    finally:
        store.conn.execute('DROP TRIGGER trace_move')
    assert writes == [(identity, 1)]
    assert rec.pool(*slot)['id'] == identity
    assert [(t['key'], t['rank']) for t in rec.page(*slot)] == [('one', 0), ('two', 1)]
    assert rec.repository.ranking_entries(*slot, [1, 2])[2]['evaluated_at'] == 20
    rec.explain_candidates(('home', 'all', 'wheelhouse'), before)
    assert before[0]['reason'] == 'tie'


def test_insert_remove_merge_and_interrupted_ranking_changes(recommendations):
    store = recommendations
    rec = store.recommendations
    slot = ('home', 'all', 'wheelhouse')
    publish_bundles(store, {'all': {'wheelhouse': [{'key': 'one', 'score': .4}]}})
    edit = pools.RankingChange
    rec.revise_rankings(*slot, [edit(2, -1, .1)], evaluated_at=100)
    assert rec.pool(*slot)['eligible_count'] == 2
    with pytest.raises(ValueError, match='placement'):
        rec.revise_rankings(*slot, [edit(1, None), edit(2, 12, float('nan'))], evaluated_at=101)
    assert [row['key'] for row in rec.page(*slot)] == ['two', 'one']
    rec.revise_rankings(*slot, [edit(2, None)], evaluated_at=102)
    assert rec.pool(*slot)['eligible_count'] == 1
    rec.revise_rankings(*slot, [edit(2, 0, .9)], evaluated_at=103)
    with store.conn:
        store.conn.execute('UPDATE recordings SET redirect_recording_id=1 WHERE id=2')
    rec.revise_rankings(*slot, [edit(2, -1, .95)], evaluated_at=104)
    assert [(row['key'], row['score']) for row in rec.page(*slot)] == [('one', .4)]
    assert rec.pool(*slot)['eligible_count'] == 1
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
