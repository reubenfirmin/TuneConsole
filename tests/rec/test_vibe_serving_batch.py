"""Specialist score reads preserve full-profile selection and exact provenance."""
from types import SimpleNamespace

import pytest

from tests.recommendation_support import mark_video_unavailable
from tests.store_fixture_support import file_consumer_store
from tests.vibe_menu_support import vibe_selection
from yt_playlist.core.vibe_publication import PreparedVibes
from yt_playlist.rec import group_home, home_vibe, musical_character, rec_params, stored_groups, vibe_pools, vibe_serving


@pytest.mark.parametrize('artist_cap,album_cap', [(1, 2), (2, 1)], ids=['artist', 'album'])
@pytest.mark.parametrize('has_compatible_reserve', [True, False])
@pytest.mark.parametrize('equivalent_reserves', [False, True], ids=['different-edits', 'same-edit'])
def test_group_vibe_refill_preserves_variety_when_possible(
        monkeypatch, artist_cap, album_cap, has_compatible_reserve, equivalent_reserves):
    same_edit = {'orig_title': 'Song (Beat Edit)', 'artist_browse_id': 'channel', 'duration': 233}
    first = {'key': 'first-video', 'artist_ids': [1], 'album': 'album-1', **same_edit}
    duplicate = {'key': 'duplicate-video', 'artist_ids': [2 if artist_cap == 1 else 1],
                 'album': 'album-2', **same_edit}
    others = [{'key': f'track-{index}', 'artist_ids': [index], 'album': f'album-{index}'}
              for index in range(3, 13)]
    blocked = {'key': 'first-reserve', 'artist_ids': [1], 'album': 'album-1'}
    compatible = {'key': 'second-reserve', 'artist_ids': [2], 'album': 'album-2'}
    if equivalent_reserves:
        reserve_edit = {**same_edit, 'orig_title': 'Reserve (Beat Edit)'}
        blocked.update(reserve_edit)
        compatible.update(reserve_edit)
    preferred = [first, duplicate, *others]
    candidates = [*preferred, blocked]
    if has_compatible_reserve:
        candidates.append(compatible)
    elif equivalent_reserves:
        candidates.append({**blocked, 'key': 'second-blocked-video'})
    for rank, candidate in enumerate(candidates):
        candidate['pool_rank'] = rank

    group = {'id': 1, 'group_id': 1, 'name': 'Group', 'display': True}
    data = {'by_version': {1: group}, 'meta': {}, 'vibe_rank': SimpleNamespace(preset='uplift'),
            'preview': {'groups': [group]},
            'allocation': {1: 1.0}, 'adjacency': {}}
    selection = SimpleNamespace(
        preset='uplift',
        reader=SimpleNamespace(conn=None),
        affinities={candidate['key']: .8 for candidate in candidates},
        load_lanes=lambda *_args, **_kwargs: ({'wheelhouse': candidates}, {}),
        lane_eligibility=lambda _ranks: None,
        lane_groups=lambda *_args, **_kwargs: {1: candidates},
        hydrate=lambda _cards: None,
    )
    selection.vibe_order = stored_groups.Selection.vibe_order.__get__(selection)
    monkeypatch.setattr(group_home.live_group_queries, 'adjacent_groups', lambda *_args: [])
    monkeypatch.setattr(group_home, 'library_lanes', lambda *_args: ['wheelhouse'])
    monkeypatch.setattr(rec_params, 'get_param',
                        lambda _store, name: {'modes_artist_cap': artist_cap, 'modes_album_cap': album_cap}[name])

    card, = group_home._assemble(None, 0, data, (), (), selection, None, boundary=.8)
    assert card['group_id'] == 1
    refill = compatible if has_compatible_reserve else blocked
    assert card['tracks'] == [first, *others, refill]


def test_deep_dive_reuses_pinned_plays_and_rechecks_later_listening(file_backed_store, monkeypatch):
    from yt_playlist.rec import home_cards, journeys
    from yt_playlist.repos.recommendation_publications import RecommendationPublicationsRepo
    from yt_playlist.util.matching import identity_key

    store = file_backed_store
    account = store.accounts.upsert_account('Listening', None, True)
    items = []
    for index in range(12):
        title, artist, video = f'Deep song {index}', f'Deep artist {index}', f'deep-{index}'
        store.tracks.upsert_track(video, title, artist, None, None)
        items.append({'key': identity_key(title, artist), 'video_id': video,
                      'title': title, 'artist': artist, 'genre': 'Rock', 'musical': None})
    counts = {}
    for index, item in enumerate(items[:6]):
        store.history.record_play_event(account, item['key'], item['video_id'], 100000 + index * 86400,
                                        source_timezone='UTC')
        counts[item['key']] = 1
    store.history.record_play_event(account, items[0]['key'], items[0]['video_id'], 100000 + 20 * 86400,
                                    source_timezone='UTC')
    counts[items[0]['key']] = 2
    assert store.rec_query.play_counts() == counts
    catalog = {'journey_catalog': {'genres': {}, 'decades': {}, 'axes': {'Rock': ('rock', None)}}}

    def expected(plays):
        return [item['key'] for item in journeys.journey_order(items, 'deep_dive', 7,
            lambda item: {'artist': item['artist'], 'genre': 'Rock', 'family': 'rock',
                          'energy': .5, 'decade': None, 'plays': plays.get(item['key'], 0), 'recency': 0.})]

    original = RecommendationPublicationsRepo.candidate_play_counts
    calls = []
    def play_counts(repo, keys):
        calls.append(set(keys))
        return original(repo, keys)
    monkeypatch.setattr(RecommendationPublicationsRepo, 'candidate_play_counts', play_counts)
    expected_keys = {item['key'] for item in items}
    first = expected(counts)
    with store.read_view(pinned=True) as reader:
        for _ in range(4):
            actual = home_cards._order_by_journey(reader, [dict(item) for item in items], 'deep_dive', 7, catalog)
            assert [item['key'] for item in actual] == first
    assert calls == [expected_keys]
    for day in range(4):
        store.history.record_play_event(account, items[-1]['key'], items[-1]['video_id'],
                                        100000 + (30 + day) * 86400, source_timezone='UTC')
    counts[items[-1]['key']] = 4
    second = expected(counts)
    assert second != first
    with store.read_view(pinned=True) as reader:
        actual = home_cards._order_by_journey(reader, [dict(item) for item in items], 'deep_dive', 7, catalog)
        assert [item['key'] for item in actual] == second
    assert calls == [expected_keys, expected_keys]


def test_rediscovery_batches_cards_and_shadows_without_reusing_changed_history(
        file_backed_store, monkeypatch):
    from yt_playlist.rec import home_cards, journeys
    from yt_playlist.repos.rec_query import RecQueryRepo

    store = file_backed_store
    account = store.accounts.upsert_account('Listening', None, True)
    items = []
    for index in range(24):
        video = f'revisit-{index}'
        store.tracks.upsert_track(video, f'Revisit {index}', f'Artist {index}', None, None)
        items.append({'key': store.tracks.identity_key_for_video(video), 'video_id': video,
                      'title': f'Revisit {index}', 'artist': f'Artist {index}',
                      'genre': 'Rock', 'musical': None})
    for index, item in enumerate(items[:20]):
        store.history.record_play_event(account, item['key'], item['video_id'], 100000 + index * 86400,
                                        source_timezone='UTC')
    cards = [{'tracks': items[:12], 'counterfactual': {'tracks': items[12:]}},
             {'tracks': items[6:18]}]
    calls, query = [], RecQueryRepo.track_last_played

    def last_played(repo, keys):
        calls.append(tuple(keys))
        return query(repo, keys)

    monkeypatch.setattr(RecQueryRepo, 'track_last_played', last_played)

    def check():
        # Derive the ordering from retained evidence, including never-played keys.
        last = dict(store.history.recent_plays_with_ts())
        orders = []
        with store.read_view(pinned=True) as reader:
            selection = {'journey_catalog': home_cards._completion_catalog(reader, cards)}
            assert set(selection['journey_catalog']['keys']) == {item['key'] for item in items}
            for source in (items[:12], items[12:], items[6:18]):
                expected = journeys.journey_order(source, 'rediscovery', 7,
                    lambda item: {'artist': item['artist'], 'genre': 'Rock', 'family': 'rock',
                        'energy': .5, 'decade': None, 'plays': 0, 'recency': last.get(item['key'], 0.)})
                actual = home_cards._order_by_journey(reader, [dict(item) for item in source],
                                                     'rediscovery', 7, selection)
                orders.append([item['key'] for item in actual])
                assert orders[-1] == [item['key'] for item in expected]
        return orders

    before = check()
    assert len(calls) == 1 and set(calls[0]) == {item['key'] for item in items}
    store.history.record_play_event(account, items[0]['key'], items[0]['video_id'], 4000000,
                                    source_timezone='UTC')
    assert check() != before
    assert len(calls) == 2


def test_all_presets_match_full_profile_selection_and_only_open_selected_profiles(vibe_selection, monkeypatch):
    store = vibe_selection
    stored, load = vibe_pools._stored_pools, musical_character.load
    signatures = set()
    for preset in home_vibe.PRESETS:
        with monkeypatch.context() as patch:
            full_opened = []
            full_digests = set()
            def full(reader, preset, lanes, include, avoid, **options):
                return stored(reader, preset, lanes, include, avoid, ranking_only=False)
            def full_profiles(reader, keys):
                full_opened.extend(keys)
                result = load(reader, keys)
                full_digests.update(profile['digest'] for profile in result.values())
                return result
            patch.setattr(vibe_pools, '_stored_pools', full)
            patch.setattr(musical_character, 'load', full_profiles)
            expected = vibe_pools.assemble(store, 1000, preset)
        assert len(set(full_opened)) == len(full_digests) == 116
        opened = []
        with monkeypatch.context() as patch:
            def selected(reader, keys):
                opened.extend(keys)
                return load(reader, keys)
            patch.setattr(musical_character, 'load', selected)
            actual = vibe_serving.assemble(store, 1000, preset)
        assert actual == expected
        assert len(actual) == 4
        selected_keys = {track['key'] for card in actual for track in card['tracks']}
        assert set(opened) == selected_keys
        assert len(opened) == len(selected_keys)
        assert all(track['musical']['digest'] == track['serving_context']['musical_digest']
                   and track['serving_context']['vibe'] == preset for card in actual for track in card['tracks'])
        # Adaptive group mixes select Fresh on its own. Compare its lean read to
        # the complete profile and independent eligibility reads it replaces.
        with store.read_view(pinned=True) as reader:
            previous_fresh = vibe_pools.eligible(reader, vibe_pools.candidates(reader, preset, 'fresh'),
                                                1000, 'fresh')
            previous_fresh.sort(key=lambda item: home_vibe.order_key(item, preset))
            previous_fresh = vibe_pools.diversify(previous_fresh,
                int(rec_params.get_param(reader, 'modes_artist_cap')),
                int(rec_params.get_param(reader, 'modes_album_cap')))
            opened.clear()
            with monkeypatch.context() as patch:
                patch.setattr(musical_character, 'load', selected)
                fresh = vibe_pools.pick(reader, 1000, preset, 'fresh')
            assert fresh == previous_fresh
            assert set(opened) == {track['key'] for track in fresh}
        signatures.add(tuple(tuple(track['key'] for track in card['tracks']) for card in actual))
    assert len(signatures) > 1


def _retract_relax_estimates(store):
    estimates = store.vibe_predictions.acousticbrainz_estimate_page(0, store.tracks.repository.source_count())
    removed = [(row['recording_id'], row['vibe']) for row in estimates if row['vibe'] == 'relax']
    assert removed
    store.vibe_predictions.publish_prepared(PreparedVibes(
        measurements=[], samples=[], predictions=[], publications=[], deleted=[], cohorts=set(),
        deleted_estimates=removed))


def test_missing_relational_score_preserves_full_profile_order(store, monkeypatch, vibe_menus):
    _retract_relax_estimates(store)
    stored = vibe_pools._stored_pools
    expected = vibe_serving.assemble(store, 1000, 'relax')
    def full(reader, preset, lanes, include, avoid, **options):
        return stored(reader, preset, lanes, include, avoid, ranking_only=False)
    monkeypatch.setattr(vibe_pools, '_stored_pools', full)
    assert vibe_serving.assemble(store, 1000, 'relax') == expected


@pytest.mark.parametrize('change', ['removed_favorites', 'recent_listening'])
def test_retained_comfort_rechecks_current_evidence(file_backed_store, vibe_menu_template, change):
    from yt_playlist.rec import vibe_readiness

    store = file_backed_store
    lanes = vibe_menu_template.restore(store)
    head = store.recommendations.pool('home', 'all', 'wheelhouse')
    with store.read_view(pinned=True) as reader:
        assert vibe_readiness.ready(reader, 1000, 0)
        assert any(card['lane'] == 'comfort' for card in vibe_serving.assemble(reader, 1000, 'relax'))
    if change == 'removed_favorites':
        playlist, = (row for row in store.playlists.get_playlists() if row.provider_playlist_id == 'LM')
        store.playlists.set_playlist_tracks(playlist.id, [])
    else:
        account = store.accounts.upsert_account('Listening', None, True)
        for track in lanes['comfort']:
            store.history.record_play_event(account, track['key'], track['video_id'], 1001,
                                            source_timezone='UTC')
    with store.read_view(pinned=True) as reader:
        assert not vibe_readiness.ready(reader, 1002, 0)
        for preset in home_vibe.PRESETS:
            actual = vibe_serving.assemble(reader, 1002, preset)
            assert actual == vibe_pools.assemble(reader, 1002, preset)
            assert all(card['lane'] != 'comfort' for card in actual)
    assert store.recommendations.pool('home', 'all', 'wheelhouse') == head


@pytest.mark.usefixtures('native_sql_calls')
def test_retained_menus_follow_current_fits_without_republication(file_consumer_store, monkeypatch):
    from tests.genre_catalog_support import bound_catalog
    from tests.musical_support import publish_measured_vibes
    from tests.recommendation_support import publish_bundles
    from tests.test_growth_readiness import vibe_menu_inputs
    from yt_playlist.rec import musical_profiles, vibe_readiness

    store = file_consumer_store
    bound_catalog(monkeypatch, entries=(('jazz', 'Jazz'),))
    rec_params.set_param(store, 'comfort_min_pool', 6)
    # The first library card can draw twelve from both lanes. Leave at least
    # four library tracks for the second card and keep independent reserves.
    vibe_menus, inputs = vibe_menu_inputs(store, lane_count=8, fresh_count=6, comfort_count=6)

    def publish_fits(inputs, now):
        profiles = {key: musical_profiles.resolve([], overrides={**attrs, 'intensity': 1 - attrs['mood_relaxed']})
                    for key, attrs in inputs.items()}
        store.musical_profiles.publish_recordings([
            (key, musical_profiles.canonical(profile), profile['version'], musical_profiles.digest(profile))
            for key, profile in profiles.items()], now)
        for preset in home_vibe.PRESETS:
            publish_measured_vibes(store, preset, {
                key: home_vibe.heuristic_affinity(profile, preset) for key, profile in profiles.items()}, now)

    # The worker and its use of measured inputs have their own tests. Start
    # with real persisted fits and change them without replacing the menu.
    publish_fits(inputs, 1000)
    publish_bundles(store, {'all': vibe_menus, '_meta': {'comfort_pool': 6}},
                    vibes=True, genre_reserves=False, retain_payload=False)
    head = store.recommendations.pool('home', 'all', 'wheelhouse')
    with store.read_view(pinned=True) as reader:
        assert vibe_readiness.ready(reader, 1000, 0)
        original = vibe_serving.assemble(reader, 1000, 'relax')
    changed_inputs = {track['key']: {'mood_relaxed': .1 if index % 2 == 0 else .9,
                                    'mood_happy': .2 if index % 2 == 0 else .8}
                      for lane, tracks in vibe_menus.items() if lane != 'fresh'
                      for index, track in enumerate(tracks)}
    publish_fits(changed_inputs, 1001)
    changed = False
    with store.read_view(pinned=True) as reader:
        assert vibe_readiness.ready(reader, 1000, 0)
        for preset in home_vibe.PRESETS:
            actual = vibe_serving.assemble(reader, 1000, preset)
            expected = vibe_pools.assemble(reader, 1000, preset)
            assert actual == expected
            assert len(actual) == 4
            assert all(track['serving_context']['vibe'] == preset
                       and track['musical']['digest'] == track['serving_context']['musical_digest']
                       for card in actual for track in card['tracks'])
            if preset == 'relax':
                changed = actual != original
    assert changed
    assert store.recommendations.pool('home', 'all', 'wheelhouse') == head


@pytest.mark.parametrize('minimum', [0, .35])
@pytest.mark.parametrize('distributions', [({}, {}), ({'Techno': .9, 'Rock': .1}, {}),
    ({}, {'1990': .8, '2000': .2}), ({'Techno': .9, 'Rock': .1}, {'1990': .8, '2000': .2})])
def test_completion_retains_original_seeded_journey_and_dj(store, monkeypatch, minimum, distributions):
    from yt_playlist.rec import recipes, rec_params, transient
    genres, eras = distributions
    monkeypatch.setattr(store.rec_query, 'recipe_facet_keys',
        lambda: (dict.fromkeys(genres, 1), dict.fromkeys(eras, 1)))
    monkeypatch.setattr(recipes, 'taste_breadth', lambda _store: {'families': genres})
    monkeypatch.setattr(recipes, 'era_distribution', lambda _store: list(eras.items()))
    monkeypatch.setattr(transient, 'facet_leans', lambda *_: {'genre:Techno': -100, 'era:2000': -100})
    rec_params.set_param(store, 'facet_mult_min', minimum)
    for weights in ({}, {'genre:Techno': 0, 'genre:Rock': 0, 'era:1990': 0, 'era:2000': 0}):
        monkeypatch.setattr(store.rec_model, 'get_weights', lambda **_: weights)
        for lane in ('wheelhouse', 'explore', 'comfort', 'fresh', 'temporal'):
            for seed in range(12):
                original = recipes.roll_recipe(store, lane, seed=seed, now=1000)
                completed = recipes.roll_recipe(store, lane, seed=seed, now=1000, ordering_only=True)
                assert completed == {key: original[key] for key in ('journey', 'dj')}


def test_authorization_is_limited_to_the_guarded_operation_and_store(store, monkeypatch):
    from yt_playlist.rec import mix_tuning
    store.settings.set_setting(home_vibe.SETTING, 'relax')
    store.settings.set_setting(mix_tuning.VIBE_UPDATED_AT_SETTING, '1000')
    monkeypatch.setattr(home_vibe, '_access', lambda *_: False)
    assert home_vibe.current(store, 1000) == ''
    with home_vibe.authorized(store):
        assert home_vibe.current(store, 1000) == 'relax'
        with home_vibe.natural():
            assert home_vibe.current(store, 1000) == ''
        other = SimpleNamespace(settings=store.settings, _read_only=True,
                                conn=store.conn, _lock=store._lock,
                                memoized_read=store.memoized_read, history=store.history,
                                player_events=store.player_events)
        assert home_vibe.current(other, 1000) == ''
    assert home_vibe.current(store, 1000) == ''


def test_cached_readiness_document_is_immutable_and_rechecks_current_profiles(store, vibe_menus):
    from yt_playlist.rec import vibe_readiness
    first = vibe_readiness.load(store, (), ())
    assert first is not None
    with pytest.raises(TypeError):
        first['tracks'][0]['order']['relax'] = (0, 0, 0)
    _retract_relax_estimates(store)
    current = vibe_readiness.load(store, (), ())
    assert current is not None
    assert all('relax' not in track['supported'] for track in current['tracks'])
    assert not vibe_readiness.ready(store, 1000, 0)
    # Revalidation never mutates the shared publication or its old support.
    assert any('relax' in track['supported'] for track in first['tracks'])
    with pytest.raises(TypeError):
        current['tracks'][0]['order']['relax'] = (0, 0, 0)


def test_republishing_provider_scores_preserves_retained_menu(file_backed_store, vibe_menu_template):
    from yt_playlist.rec import vibe_readiness

    store = file_backed_store
    vibe_menu_template.restore(store)
    head = store.recommendations.pool('home', 'all', 'wheelhouse')
    estimates = store.vibe_predictions.acousticbrainz_estimate_page(0, store.tracks.repository.source_count())
    original = [(row['score'], row['recording_id'], row['vibe'])
                for row in estimates if row['vibe'] == 'release']
    assert original
    with store.read_view(pinned=True) as before:
        assert vibe_readiness.ready(before, 1000, 0)
        saved = vibe_readiness.load(before, (), ())
        store.vibe_predictions.publish_acousticbrainz_page(original, None)
        with store.read_view(pinned=True) as obsolete:
            value = vibe_readiness.load(obsolete, (), ())
            assert value is not None
            assert any('relax' in track['supported'] for track in value['tracks'])
            assert any('release' in track['supported'] for track in value['tracks'])
            # Check the warmed key and a cold key, plus an uncached reader.
            assert vibe_readiness.ready(obsolete, 1000, 0)
            assert vibe_readiness.ready(obsolete, 1001, 0)
            with store.read_view() as uncached:
                assert vibe_readiness.ready(uncached, 1000, 0)
            assert vibe_readiness.ready(before, 1000, 0)
            store.vibe_predictions.publish_acousticbrainz_page(original, None)
            with store.read_view(pinned=True) as restored:
                assert vibe_readiness.ready(restored, 1000, 0)
                assert vibe_readiness.load(restored, (), ()) == saved
                assert vibe_readiness.ready(obsolete, 1000, 0)
                assert vibe_readiness.ready(before, 1000, 0)
    assert store.recommendations.pool('home', 'all', 'wheelhouse') == head


def test_explicit_selection_overrides_only_its_own_pinned_reader(store, monkeypatch):
    from yt_playlist.rec import mix_tuning
    store.settings.set_setting(home_vibe.SETTING, 'relax')
    store.settings.set_setting(mix_tuning.VIBE_UPDATED_AT_SETTING, '1000')
    monkeypatch.setattr(home_vibe, '_access', lambda *_: False)
    with store.read_view(pinned=True) as reader:
        store.settings.set_setting(home_vibe.SETTING, 'concentrate')
        assert reader.settings.get_setting(home_vibe.SETTING) == 'relax'
        with home_vibe.authorized(store, 'concentrate'):
            assert home_vibe.current(reader, 1000) == 'concentrate'
            other = SimpleNamespace(settings=reader.settings, _read_only=True,
                                    conn=reader.conn, _lock=reader._lock,
                                    memoized_read=reader.memoized_read, history=reader.history,
                                    player_events=reader.player_events)
            assert home_vibe.current(other, 1000) == ''
            with home_vibe.natural():
                assert home_vibe.current(reader, 1000) == ''
        assert home_vibe.current(reader, 1000) == ''
        with home_vibe.authorized(store, ''):
            assert home_vibe.current(reader, 1000) == ''


def test_new_catalog_reads_recheck_changed_membership_and_live_feedback(store, monkeypatch, vibe_menus):
    from tests.derived_rating_support import seed_dislike
    from yt_playlist.repos.rec_query import RecQueryRepo
    original_read = RecQueryRepo.group_candidates
    catalog_reads = []
    def read(repo, keys):
        catalog_reads.append(tuple(keys))
        return original_read(repo, keys)
    monkeypatch.setattr(RecQueryRepo, 'group_candidates', read)
    def select(now):
        with store.read_view(pinned=True) as reader:
            return vibe_serving.assemble(reader, now, 'relax')
    original = select(1000)
    first = original[0]['tracks'][0]
    assert select(1001) == original
    catalog_keys = catalog_reads[0]
    catalog_count = catalog_reads.count(catalog_keys)
    recording = store.tracks.track_detail(first['video_id'])['recording_id']
    store.enrichment_queue.mark_recordings_enriched([recording], 1002)
    assert select(1002) == original
    assert catalog_reads.count(catalog_keys) == catalog_count + 1
    seed_dislike(store, first['key'], until=1003, now=1001)
    assert first['key'] not in {item['key'] for card in select(1002) for item in card['tracks']}
    assert first['key'] in {item['key'] for card in select(1004) for item in card['tracks']}
    mark_video_unavailable(store, first['video_id'], now=1004)
    assert first['key'] not in {item['key'] for card in select(1005) for item in card['tracks']}


def test_vibe_menu_copies_keep_scores_profiles_and_payloads_private(
        memory_store, file_backed_store, vibe_menu_template):
    store = memory_store
    from tests.prepared_fixture_support import roots

    template = vibe_menu_template
    first, second = template.restore(store), template.restore(file_backed_store)
    assert first == second == template.result
    keys = [track['key'] for lane in second.values() for track in lane]
    assert len(keys) == 116
    profiles = template.source.musical_profiles.by_keys(keys)
    assert len(profiles) == 116
    assert store.musical_profiles.by_keys(keys) == file_backed_store.musical_profiles.by_keys(keys) == profiles
    namespaces = [set(roots(target.conn).values()) for target in (template.source, store, file_backed_store)]
    assert all(left.isdisjoint(right) for index, left in enumerate(namespaces) for right in namespaces[index + 1:])
    scores = template.source.conn.execute('SELECT * FROM recording_vibes ORDER BY recording_id,vibe').fetchall()
    expected = vibe_serving.assemble(file_backed_store, 1000, 'relax')
    assert len(expected) == 4
    first['fresh'].clear()
    store._fixture_bundle_payload['all']['fresh'].clear()
    with store.conn:
        store.conn.execute("DELETE FROM recording_vibes WHERE vibe='relax'")
    assert second == template.result and len(second['fresh']) == 48
    for other in (template.source, file_backed_store):
        assert other.conn.execute('SELECT * FROM recording_vibes ORDER BY recording_id,vibe').fetchall() == scores
        assert len(other._fixture_bundle_payload['all']['fresh']) == 48
    assert vibe_serving.assemble(file_backed_store, 1000, 'relax') == expected


def test_ordered_selection_stops_after_eligible_diverse_tracks_fill_the_card():
    tracks = [{'key': str(index), 'artist': 'Repeated' if index < 20 else str(index),
               'album': str(index), 'genre': 'Jazz', 'video_id': str(index)} for index in range(160)]
    checked = []
    class Owned(dict):
        def get(self, key):
            checked.append(key)
            return super().get(key)
    owned = Owned((item['key'], item) for item in tracks)
    inputs = ({'0'}, owned, {}, {}, {}, 3600, set(), {'Jazz': ('Jazz', None)})
    selected = vibe_pools.diversify(vibe_pools.iter_eligible(None, tracks, 0, 'wheelhouse', inputs=inputs), 2, 2)
    assert [item['key'] for item in selected] == ['1', '2', *map(str, range(20, 30))]
    assert checked == list(map(str, range(30)))
    assert selected == vibe_pools.diversify(vibe_pools.eligible(None, tracks, 0, 'wheelhouse', inputs=inputs), 2, 2)


def test_vibe_selection_fills_past_the_same_edit_and_keeps_distinct_edits():
    edit = {'orig_title': 'A song (Beat Edit)', 'artist_browse_id': 'artist-1', 'duration': 233}
    tracks = [
        {'key': 'original-credit', 'artist': 'The Artist', **edit},
        {'key': 'alternate-credit', 'artist': 'Artist', **edit},
        {'key': 'radio-edit', **edit, 'orig_title': 'A song (Radio Edit)'},
        {'key': 'longer-edit', **edit, 'duration': 240},
        {'key': 'another-artist', **edit, 'artist_browse_id': 'artist-2'},
        {'key': 'unconfirmed-credit', **edit, 'artist_browse_id': None},
        {'key': 'unknown-duration', **edit, 'duration': 0},
        *({'key': str(index)} for index in range(7)),
    ]
    selected = vibe_pools.diversify(tracks, 2, 2)
    assert [track['key'] for track in selected] == [track['key'] for track in tracks if track is not tracks[1]][:12]


def test_batched_catalog_matches_separate_video_metadata_after_corrections(store):
    from tests.conftest import seed_catalog_track
    from yt_playlist.repos import metadata_writes as metadata

    entry = seed_catalog_track(store, 'owned|artist', 'Owned', 'Artist', video_id='owned',
                               genre='Jazz', duration_s=120)
    alternative = store.tracks.upsert_track('alternative', 'Owned', 'Artist', '', 200)
    with store.conn:
        metadata.select(store.conn, alternative, 'genre', 'Rock', 'fixture')
    store.discovery.upsert_discovered_track('new|other', 'new', 'New', 'Other', '', None,
                                            'Soul', None, None, 1)
    items = [{'key': 'owned|artist', 'genre': 'Jazz'}, {'key': 'new|other', 'genre': 'Soul'}]
    keys = [item['key'] for item in items]
    for change in ('original', 'genre', 'availability'):
        if change == 'genre':
            with store.conn:
                metadata.select(store.conn, entry, 'genre', 'Ambient', 'correction')
        elif change == 'availability':
            mark_video_unavailable(store, 'owned', now=1000)
        owned = store.rec_query.tracks_by_keys(keys)
        discoveries = store.discovery.candidate_tracks_by_keys(keys)
        separate = store.rec_eligibility.offer_metadata(
            [row['video_id'] for row in [*owned.values(), *discoveries.values()]])
        with store.read_view(pinned=True) as reader:
            actual = vibe_pools.eligibility_inputs(reader, items, 1000)
        assert actual[3] == {key: separate[row['video_id']]
                             for key, row in {**discoveries, **owned}.items()}
        assert {key: {field: row[field] for field in owned[key]} for key, row in actual[1].items()} == owned
        assert actual[2] == discoveries


@pytest.mark.parametrize('hydrated', [False, True])
def test_local_only_vibe_candidates_keep_their_own_duration(store, tmp_path, hydrated):
    from tests.test_local_source_storage import snapshot

    local = snapshot(tmp_path)
    local['files']['local-file-0']['duration'] = 60
    local['files']['local-file-1']['duration'] = 600
    store.tracks.publish_local_music(local, 10)
    songs = store.rec_query.library_songs()
    items = [{**song, '_radio_fresh': False} for song in songs]
    store.settings.set_setting('rec_param:max_track_minutes', '5')

    with store.read_view(pinned=True) as reader:
        inputs = vibe_pools.eligibility_inputs(reader, items, 1000, hydrated=hydrated)
        eligible = list(vibe_pools.iter_eligible(reader, items, 1000, 'wheelhouse', inputs=inputs))

    assert sorted(song['duration' if hydrated else 'duration_s'] for song in inputs[1].values()) == [60, 600]
    assert {song['key'] for song in eligible} == {
        song['key'] for song in songs if song['title'] == 'Song 0'}


@pytest.mark.parametrize('hydrated', [False, True])
def test_local_vibe_genres_and_sources_follow_each_recording(store, tmp_path, hydrated):
    from tests.test_local_source_storage import snapshot

    store.tracks.publish_local_music(snapshot(tmp_path), 10)
    for local_id, genre in [('local-file-0', 'Jazz'), ('local-file-1', 'Rock')]:
        entry = store.conn.execute('SELECT id FROM track_sources WHERE local_id=?', (local_id,)).fetchone()[0]
        store.tracks.set_track_genre(entry, genre)
    songs = store.rec_query.library_songs()
    items = ([{**song, '_radio_fresh': False} for song in songs] if hydrated
             else [{'key': song['key'], 'genre': song['genre']} for song in songs])
    expected = {song['key']: song for song in songs}

    with store.read_view(pinned=True) as reader:
        inputs = vibe_pools.eligibility_inputs(reader, items, 1000, hydrated=hydrated)
        def select(**filters):
            return list(vibe_pools.iter_eligible(reader, items, 1000, 'wheelhouse', inputs=inputs, **filters))

        selected = select()
        assert {song['key'] for song in selected} == set(expected)
        assert {song['local_id'] for song in selected} == {'local-file-0', 'local-file-1'}
        assert all(song['recording_id'] == expected[song['key']]['recording_id'] for song in selected)
        assert {song['key'] for song in select(include_genres={'jazz'})} == {
            song['key'] for song in songs if song['genre'] == 'Jazz'}
        assert {song['key'] for song in select(avoid_genres={'jazz'})} == {
            song['key'] for song in songs if song['genre'] == 'Rock'}


def test_cached_catalog_cannot_be_changed_by_a_selection_reader(store):
    from tests.conftest import seed_catalog_track
    seed_catalog_track(store, 'owned|artist', 'Owned', 'Artist', video_id='owned',
                       genre='Jazz', duration_s=120)
    items = [{'key': 'owned|artist', 'genre': 'Jazz'}]
    with store.read_view(pinned=True) as reader:
        first = vibe_pools.eligibility_inputs(reader, items, 1000)
        with pytest.raises(TypeError):
            first[1]['owned|artist']['title'] = 'Changed'
        with pytest.raises(TypeError):
            first[3]['owned|artist'] = {}
    with store.read_view(pinned=True) as reader:
        second = vibe_pools.eligibility_inputs(reader, items, 1001)
        assert second[1]['owned|artist']['title'] == 'Owned'
        assert second[3]['owned|artist']['duration'] == 120


def test_library_recordings_keep_their_lane_when_playback_uses_another_video(store, monkeypatch):
    from tests.conftest import seed_catalog_track
    from yt_playlist.repos import metadata_writes as metadata
    from yt_playlist.repos.discovery import DiscoveryRepo

    key = 'shared|artist'
    rid = seed_catalog_track(store, key, 'Shared', 'Artist', video_id='owned-video',
                             genre='Jazz', duration_s=120)
    # Two YouTube videos of one explicitly established recording, with independent
    # owned and discovery membership. A title match alone is not identity.
    with store.conn:
        entry = store.conn.execute('INSERT INTO track_sources(source_type,video_id,recording_id,title,artist) '
                                   "VALUES ('youtube','discovery-video',?,'Shared','Artist')", (rid,)).lastrowid
        from yt_playlist.repos import source_metadata
        source_metadata.refresh_entries(store.conn, (entry,))
        store.conn.execute('UPDATE recordings SET discovery_entry_id=?,discovery_found_at=1 WHERE id=?',
                           (entry, rid))
        metadata.select(store.conn, entry, 'genre', 'Rock', 'fixture')
    items = [{'key': key}]
    calls, original = [], DiscoveryRepo.candidate_tracks_by_keys

    def read(repo, keys):
        calls.append(list(keys))
        return original(repo, keys)

    monkeypatch.setattr(DiscoveryRepo, 'candidate_tracks_by_keys', read)
    with store.read_view(pinned=True) as reader:
        inputs = vibe_pools.eligibility_inputs(reader, items, 1000)
        assert inputs[1][key]['video_id'] == 'owned-video'
        assert inputs[2] == {}
        assert list(vibe_pools.iter_eligible(reader, items, 1000, 'fresh', inputs=inputs)) == []
        assert [item['key'] for item in vibe_pools.iter_eligible(
            reader, items, 1000, 'wheelhouse', inputs=inputs)] == [key]
    assert calls == [[]]
    mark_video_unavailable(store, 'owned-video', now=1001)
    with store.read_view(pinned=True) as reader:
        inputs = vibe_pools.eligibility_inputs(reader, items, 1001)
        assert inputs[1][key]['video_id'] == 'discovery-video'
        assert inputs[2] == {}
        assert list(vibe_pools.iter_eligible(reader, items, 1001, 'fresh', inputs=inputs)) == []
        assert [item['video_id'] for item in vibe_pools.iter_eligible(
            reader, items, 1001, 'wheelhouse', inputs=inputs)] == ['discovery-video']
    assert calls == [[], []]
    assert store.tracks.remove_song_library_membership('owned-video')
    with store.read_view(pinned=True) as reader:
        inputs = vibe_pools.eligibility_inputs(reader, items, 1002)
        assert inputs[1] == {}
        assert inputs[2][key]['video_id'] == 'discovery-video'
        current_items = [{'key': key, 'genre': inputs[2][key]['genre']}]
        assert [item['key'] for item in vibe_pools.iter_eligible(
            reader, current_items, 1002, 'fresh', inputs=inputs)] == [key]
    assert calls == [[], [], [key]]


def test_shared_completion_metadata_matches_separate_cards_and_invalidates_after_corrections(store, monkeypatch):
    from copy import deepcopy
    from tests.conftest import seed_catalog_track
    from yt_playlist.repos import metadata_writes as metadata
    from yt_playlist.rec import home_cards, journeys, recipes
    from yt_playlist.repos.rec_query import RecQueryRepo

    items, entries = [], []
    for index in range(48):
        title, artist = f'Song {index}', f'Artist {index % 5}'
        key = f'song {index}|artist {index % 5}'
        entries.append(seed_catalog_track(store, key, title, artist, video_id=f'video-{index}',
            genre='Jazz' if index % 2 else 'Ambient', mb_year=str(1980 + index)))
        items.append({'key': key, 'title': title, 'artist': artist, 'video_id': f'video-{index}',
                      'genre': 'Old tag', 'year': 2020 if index % 3 else None, 'musical': None})
    # An alternate video's metadata and an out-of-corpus artist fallback must
    # keep the same interpretation as the original per-card queries.
    alternate = store.tracks.upsert_track('alternate', 'Song 0', 'Artist 0', '', 180)
    with store.conn:
        metadata.select(store.conn, alternate, 'genre', 'Rock', 'fixture')
    items[15] = {'key': 'fresh|artist 0', 'title': 'Fresh', 'artist': 'Artist 0',
                 'video_id': 'fresh', 'genre': '', 'musical': None}
    cards = [{'lane': lane, 'label': lane, 'mode_id': index, 'ranker': 'fixture',
              'tracks': items[index * 12:(index + 1) * 12],
              'counterfactual': {'tracks': list(reversed(items[index * 12:(index + 1) * 12]))}}
             for index, lane in enumerate(('wheelhouse', 'explore', 'comfort', 'fresh'))]
    monkeypatch.setattr(RecQueryRepo, 'play_counts', lambda _: {item['key']: index for index, item in enumerate(items)})
    monkeypatch.setattr(RecQueryRepo, 'track_last_played', lambda _, keys: {key: index for index, key in enumerate(sorted(keys))})
    reads, original = [], RecQueryRepo.track_genres_and_decades
    def counted(repo, keys):
        reads.append(tuple(keys))
        return original(repo, keys)
    monkeypatch.setattr(RecQueryRepo, 'track_genres_and_decades', counted)
    for correction in (False, True):
        if correction:
            with store.conn:
                metadata.select(store.conn, entries[25], 'genre', 'Soul', 'correction')
                metadata.select(store.conn, entries[25], 'mb_year', '1951', 'correction')
        with store.read_view(pinned=True) as reader:
            catalog_reads = []
            for journey in journeys.JOURNEYS:
                monkeypatch.setattr(recipes, 'roll_recipe', lambda *_, **__: {
                    'journey': journey, 'dj': {'seed': 31, 'stickiness': .5}})
                expected = [home_cards._complete_card(reader, deepcopy(card), 1000, 0, None, None)
                            for card in cards]
                before = len(reads)
                actual = []
                for card in cards:
                    def complete():
                        return home_cards._complete_card(reader, deepcopy(card), 1000, 0, None,
                            {'journey_catalog': home_cards._completion_catalog(reader, cards)})
                    actual.append(reader.memoized_read(('completion-parity', journey, card['lane']), complete))
                catalog_reads.extend(reads[before:])
                assert actual == expected
            assert len(catalog_reads) == 1
            assert len(catalog_reads[0]) == 48
