"""Established bundle semantics survive typed publication without copied catalog rows."""
from copy import deepcopy
from dataclasses import replace

import pytest

from tests.recommendation_support import seed_compact_group_history
from tests.repos.test_typed_recommendation_publication import publish, collect
from tests.store_fixture_support import (
    _file_consumer_store, native_sql_calls, reuse_reporting_reader, without_query_timing,
)
from yt_playlist.core import bundle_plan, recommendation_plan
from yt_playlist.repos import recommendation_chunks
from yt_playlist.core import recommendation_outputs as outputs, recommendation_pools as pools
from yt_playlist.repos import metadata_writes as metadata
from yt_playlist.core.recommendation_content import FILE_KIND
from yt_playlist.rec import home_vibe, musical_character, vibe_pools
from yt_playlist.repos import recommendation_publication as publication
from yt_playlist.controllers.recommendation_proposals import RecommendationProposals


pytestmark = pytest.mark.usefixtures('without_query_timing', 'native_sql_calls')

@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """Bundle publication does not construct an HTTP application."""


@pytest.fixture
def recommendations(tmp_path, _pristine_current_schema, monkeypatch, native_sql_calls):
    # Bundle publication starts with the current catalog and real group files.
    with _file_consumer_store(tmp_path, _pristine_current_schema) as store:
        with reuse_reporting_reader(store, monkeypatch):
            seed_compact_group_history(store)
        assert {group['group_id'] for group in store.taste_groups.head()['groups']} == {
            'first-leaf', 'second-leaf'}
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()
        assert store.conn.execute('SELECT count(*) FROM recommendation_generation_surfaces WHERE selected=1').fetchone()[0] == 0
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


def prepare(store, value, fresh=None, key='converted', *, policy=None, reuse_existing=False):
    return store.recommendations.prepare_bundle(value, fresh, external_key=key,
                                               input_revision=None, created_at=10,
                                               reuse_existing=reuse_existing)


def test_complete_ranked_slots_share_content_and_leave_catalog_fields_with_owners(recommendations):
    store = recommendations
    value = bundle(store)
    value['all']['wheelhouse'][0]['artist_ids'] = ['@artist:999999']
    before = store.conn.total_changes
    prepared = prepare(store, value, value['all']['fresh'])
    assert store.conn.total_changes == before
    assert not store.conn.execute('SELECT 1 FROM recommendation_generations').fetchone()
    selected = {(slot.surface, slot.mode_key, slot.purpose): slot.pool for slot in prepared.slots}
    assert selected['home', 'all', 'wheelhouse'] == selected['home', 'small', 'wheelhouse']
    assert selected['home', 'all', 'fresh'] == selected['fresh', 'all', 'fresh']
    assert selected['vibe:calm', '', 'comfort'] == selected['vibe:calm', 'rare genre', 'comfort']
    assert [(row.recording_id, row.score, row.intensity_band, row.genre_key)
            for row in selected['radio', 'small', 'membership'].candidates] == [
                (2, .7, 12, 'rare genre'), (1, .9, 40, 'rock')]
    assert [row.recording_id for row in selected['radio', 'small', 'ppr'].candidates] == [1, 2]
    assert len(selected['radio', 'all', 'scores'].candidates) == 2
    encoded = b''.join(output.encoded for output in prepared.outputs)
    for copied in (b'obsolete', b'measurements', b'copied', b'history', b'year_cuts', b'intensity', b'artist_ids'):
        assert copied not in encoded
    assert b'explanation one' in encoded
    assert b'ppr-3' in encoded
    publish(store, prepared)
    assert store.recommendations.framing('home')['year_high'] == 2004
    assert [row['key'] for row in store.recommendations.page('radio', 'small', 'membership',
                                                          band=12, genres=['rare genre'])] == ['two']
    assert store.recommendations.display('home', 'all', 'wheelhouse', [1]) == {
        1: {'owner': ['recording', 2], 'reason': 'explanation two'}}


def test_missing_exact_owner_preserves_raw_rank_score_and_original_output(recommendations):
    store = recommendations
    value = bundle(store)
    missing = {**value['all']['wheelhouse'][0], 'key': 'missing-old-key', 'score': .8,
               'title': 'historical title', 'video_id': 'historical video'}
    value['all']['wheelhouse'].insert(1, missing)
    prepared = prepare(store, value)
    slot = next(slot for slot in prepared.slots if (slot.surface, slot.mode_key, slot.purpose) == ('home', 'all', 'wheelhouse'))
    assert slot.pool.candidates[1] == pools.UnresolvedCandidate('missing-old-key', .8)
    publish(store, prepared)
    assert [(row['key'], row['rank']) for row in store.recommendations.page('home', 'all', 'wheelhouse')] == [
        ('one', 0), ('two', 2)]
    archived = store.recommendations.display('home', 'all', 'wheelhouse', [1])[1]
    assert archived['reason'] == 'missing_recording'
    assert archived['unresolved_candidate'] == missing
    assert not store.conn.execute("SELECT 1 FROM recordings WHERE identity_key='missing-old-key'").fetchone()


def test_sparse_explanations_use_actual_rank_ranges_and_read_only_covering_files(recommendations, monkeypatch):
    store = recommendations
    with store.conn:
        store.conn.executemany('INSERT INTO recordings(id,identity_key) VALUES (?,?)', [(i, f'key-{i}') for i in range(3, 30)])
    value = bundle(store)
    prototype = value['all']['wheelhouse'][0]
    items = [{**prototype, 'key': f'key-{i}', 'reason': 'x' * 90} for i in range(3, 30)]
    for item in items[:10]:
        item.pop('reason')
    value = {'all': {'wheelhouse': items}}
    monkeypatch.setattr(bundle_plan, 'EXPLANATION_BYTES', 200)
    prepared = prepare(store, value)
    displays = [output for output in prepared.outputs if output.pool_digest]
    assert displays[0].first_rank == 10
    assert displays[-1].last_rank == 26
    publish(store, prepared)
    reads, original = [], store.recommendations.files.read
    def read(*args, **kwargs):
        reads.append(args[0])
        return original(*args, **kwargs)
    monkeypatch.setattr(store.recommendations.files, 'read', read)
    assert store.recommendations.display('home', 'all', 'wheelhouse', [0, 9]) == {}
    assert reads == []
    assert set(store.recommendations.display('home', 'all', 'wheelhouse', [11, 26])) == {11, 26}
    assert len(reads) == 2
    assert len(reads) < len(displays)


@pytest.mark.parametrize('change', [
    lambda value: value['all']['wheelhouse'][0].update(score=float('nan')),
    lambda value: value['all']['wheelhouse'][0].update(pool_policy='missing-policy'),
    lambda value: value['all']['wheelhouse'][0].update(queried_future_field=True),
    lambda value: value['_radio']['intensity']['clusters']['small'].update({'04': {'rock': ['one']}}),
    lambda value: value['_radio']['members']['small'].append('two'),
    lambda value: value['_radio']['members']['small'].remove('two'),
    lambda value: value['_meta'].update(year_cuts=[2004, 1987]),
    lambda value: value.update(_unknown={'membership': ['one']}),
])
def test_invalid_legacy_inputs_fail_before_ownership_or_file_publication(recommendations, change):
    store = recommendations
    value = bundle(store)
    change(value)
    before = store.conn.total_changes
    with pytest.raises(ValueError):
        prepare(store, value)
    assert store.conn.total_changes == before
    assert not store.conn.execute('SELECT 1 FROM recommendation_generations').fetchone()
    assert not store.conn.execute('SELECT 1 FROM recommendation_chunks').fetchone()


def test_conversion_budget_is_checked_before_accumulating_all_slots(recommendations, monkeypatch):
    store = recommendations
    monkeypatch.setattr(recommendation_plan, 'MAX_PLAN_BYTES', 10)
    with pytest.raises(ValueError, match='budget'):
        prepare(store, bundle(store))
    assert not store.conn.execute('SELECT 1 FROM recommendation_generations').fetchone()


def test_empty_unprepared_bundle_has_an_explicit_small_last_good_generation(recommendations):
    store = recommendations
    prepared = prepare(store, {}, [])
    publish(store, prepared)
    assert store.recommendations.head('home')
    assert store.recommendations.output('home', 'empty') == {}
    assert store.recommendations.page('fresh', 'all', 'fresh') == []


@pytest.mark.parametrize('failure', ['owner', 'range', 'overlap'])
def test_display_ownership_is_checked_against_the_exact_selected_ranked_pool(recommendations, failure):
    prepared = prepare(recommendations, bundle(recommendations))
    index, output = next((i, output) for i, output in enumerate(prepared.outputs) if output.pool_digest)
    values = list(prepared.outputs)
    if failure == 'owner':
        value = outputs._decode(output.encoded)['output']
        value['rows'][0][1] = ['recording', 999]
        values[index] = replace(output, encoded=outputs.encode(output.surface, output.chunk_key, value))
    elif failure == 'range':
        values[index] = replace(output, first_rank=1)
    else:
        key = 'overlapping-copy'
        value = outputs._decode(output.encoded)['output']
        values.append(replace(output, chunk_key=key, encoded=outputs.encode(output.surface, key, value)))
    with pytest.raises(ValueError, match='Display|display'):
        publication.validate(replace(prepared, outputs=tuple(values)))


def test_staged_bundle_preserves_current_head_until_publication_and_reuses_complete_pools(recommendations):
    store = recommendations
    prepared = prepare(store, bundle(store))
    original = publish(store, replace(prepared, external_key='original-serving'))

    build = store.recommendations.claim(prepared)
    assert build.generation_id != original.generation_id
    assert store.recommendations.stage(prepared, build)
    assert store.recommendations.head('home')['id'] == original.generation_id
    assert store.conn.execute('SELECT count(*) FROM collection_file_writes WHERE kind=? AND owner_id->>1=? '
                              "AND file_status='ready' AND chunk_generation_id=?",
                              (FILE_KIND, recommendation_chunks.OWNER, build.generation_id)).fetchone()[0] == len(prepared.outputs)
    store.recommendations.publish(build, 11)
    before = [tuple(row) for row in store.conn.execute('SELECT * FROM recommendation_candidates ORDER BY pool_id,rank')]
    second = publish(store, replace(prepared, external_key='next-bundle'))
    assert second.generation_id != build.generation_id
    assert store.recommendations.head('home')['id'] == second.generation_id
    assert before == [tuple(row) for row in store.conn.execute('SELECT * FROM recommendation_candidates ORDER BY pool_id,rank')]
    assert store.recommendations.display('home', 'all', 'wheelhouse', [1]) == {
        1: {'owner': ['recording', 2], 'reason': 'explanation two'}}
    assert not store.conn.execute('SELECT 1 FROM recommendation_generations WHERE build_owner IS NOT NULL').fetchone()
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('change', ['score', 'order', 'owner', 'musical', 'model', 'band', 'genre', 'unresolved'])
def test_reuse_checks_complete_numerical_facts_and_local_dependencies(recommendations, change):
    store = recommendations
    value = bundle(store)
    first = prepare(store, value, reuse_existing=True)
    publish(store, first)
    target = ('home', 'all', 'wheelhouse')
    items = value['all']['wheelhouse']
    if change == 'score':
        items[0]['score'] = .91
    elif change == 'order':
        items.reverse()
    elif change == 'owner':
        with store.conn:
            store.conn.execute("INSERT INTO recordings(id,identity_key) VALUES (3,'three')")
        items[0]['key'] = 'three'
    elif change == 'musical':
        items[0]['musical']['digest'] = 'new-local-profile'
    elif change == 'model':
        value['_radio']['generation'] = 'model-2'
    elif change in {'band', 'genre'}:
        target = ('radio', 'small', 'membership')
        bands = value['_radio']['intensity']['clusters']['small']
        if change == 'band':
            bands['13'] = bands.pop('12')
        else:
            bands['12']['different genre'] = bands['12'].pop('rare genre')
    else:
        items[0]['key'] = 'missing-historical-owner'
    second = prepare(store, value, key='changed-facts', reuse_existing=True)
    original = {(slot.surface, slot.mode_key, slot.purpose): slot.pool for slot in first.slots}
    selected = {(slot.surface, slot.mode_key, slot.purpose): slot.pool for slot in second.slots}
    assert selected[target].content_digest != original[target].content_digest
    publish(store, second)
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


def catalog(store):
    with store.conn:
        for recording, key in [(1, 'one'), (2, 'two')]:
            entry = store.conn.execute('INSERT INTO track_sources(video_id,recording_id,title,artist,album,duration_s,source_type) '
                'VALUES (?,?,?,?,?,?,?) RETURNING id', (key + '-current', recording, key + ' current title',
                                                     'current artist', 'current album', 180, 'youtube')).fetchone()[0]
            store.conn.execute("UPDATE track_sources SET library_origin='import',library_added_at=1 WHERE id=? AND library_origin IS NULL", (entry,))
            metadata.select(store.conn, entry, 'genre', 'current genre', 'fixture')
            metadata.select(store.conn, entry, 'mb_year', '2001', 'fixture')


def test_serving_hydrates_only_a_rank_page_from_current_canonical_metadata(recommendations, monkeypatch):
    store = recommendations
    catalog(store)
    publish(store, prepare(store, bundle(store)))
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
        store.conn.execute("UPDATE track_sources SET title='corrected after publication' WHERE video_id='one-current'")
    assert store.recommendations.candidate_page('home', 'all', 'wheelhouse', limit=1)['tracks'][0]['title'] == 'corrected after publication'


def test_unavailable_video_does_not_reset_rank_cursor_or_hide_following_candidates(recommendations):
    store = recommendations
    catalog(store)
    publish(store, prepare(store, bundle(store)))
    with store.conn:
        store.conn.execute("UPDATE track_sources SET available=0 WHERE video_id='one-current'")
    first = store.recommendations.candidate_page('home', 'all', 'wheelhouse', limit=1)
    assert first['tracks'] == [] and first['after'] == 0 and not first['exhausted']
    second = store.recommendations.candidate_page('home', 'all', 'wheelhouse', after=first['after'], limit=1)
    assert [track['key'] for track in second['tracks']] == ['two']
    assert second['after'] == 1 and second['exhausted']


def test_pinned_reader_keeps_one_generation_while_next_publication_switches_heads(recommendations):
    store = recommendations
    catalog(store)
    prepared = prepare(store, bundle(store))
    first = publish(store, prepared)
    with store.read_snapshot() as snapshot:
        reader = snapshot.store
        assert reader.recommendations.head('home')['id'] == first.generation_id
        second = publish(store, replace(prepared, external_key='next-serving-generation'))
        page = reader.recommendations.candidate_page('home', 'all', 'wheelhouse', limit=1)
        assert page['generation'] == first.generation_id
        assert page['tracks'][0]['key'] == 'one'
    assert store.recommendations.candidate_page('home', 'all', 'wheelhouse', limit=1)['generation'] == second.generation_id


def test_vibe_reader_reaches_selected_genre_pool_outside_main_head_without_legacy_decode(recommendations, monkeypatch):
    store = recommendations
    catalog(store)
    with store.conn:
        for key, genre in [('one', 'rock'), ('two', 'jazz')]:
            entry = store.conn.execute('SELECT id FROM track_sources WHERE video_id=?', (key + '-current',)).fetchone()[0]
            metadata.select(store.conn, entry, 'genre', genre, 'fixture')
    value = bundle(store)
    one, two = value['all']['wheelhouse']
    value['_vibes'] = {'version': home_vibe.VERSION, 'profile_version': musical_character.VERSION,
                       'pools': {'relax': {'comfort': [one]}},
                       'genres': {'relax': {'comfort': {'jazz': [two]}}}}
    publish(store, prepare(store, value))
    def forbidden(*args, **kwargs):
        pytest.fail('Typed vibe serving opened the legacy bundle')
    monkeypatch.setattr(RecommendationProposals, '_proposal_json', forbidden)
    monkeypatch.setattr(musical_character, 'load', lambda store, keys: {})
    candidates = vibe_pools.candidates(store, 'relax', 'comfort', include_genres=('jazz',))
    assert [(row['key'], row['genre'], row['video_id']) for row in candidates] == [('two', 'Jazz', 'two-current')]
    assert [row['key'] for row in vibe_pools.candidates(store, 'relax', 'comfort')] == ['one']
