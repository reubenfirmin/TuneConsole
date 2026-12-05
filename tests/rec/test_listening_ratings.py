"""Rating evidence, honest denominators, and variety across qualified readings."""
from tests.conftest import seed_catalog_track
from tests.rec.test_listening_editions import NOW, Repo, add, data
from yt_playlist.library import ratings
from yt_playlist.rec import listening_analytics, listening_editions, listening_insights


def find(payload, family):
    return next(s for s in listening_insights.candidates(payload) if s['family'] == family)


def test_known_start_share_includes_unknowns_without_rewriting_them_from_current_ratings():
    payload = data()
    for day in ('2026-10-21', '2026-10-22', '2026-10-23'):
        add(payload, 'one', 'Artist', day, 10, rated=8, liked=6)
    story = find(payload, 'liked_starts')
    assert story['stat'] == 75
    assert story['rating_counts'] == {'liked': 18, 'not_liked': 6, 'unknown': 6}
    assert '24 of 30 plays' in story['evidence']
    for row in payload['rows']:
        row[payload['columns'].index('rated')] = 0
        row[payload['columns'].index('liked')] = 0
    payload['retained'] = {'hearts': 10, 'skulls': 0}
    assert not any(s['family'] == 'liked_starts' for s in listening_insights.candidates(payload))


def test_confirmed_reversals_and_clears_remain_actions_and_collection_is_undated(store, monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    iid = store.accounts.upsert_account('main', None, True)
    for i in range(9):
        seed_catalog_track(store, f'k{i}', f'Song {i}', f'Artist {i}', video_id=f'v{i}',
                           genre=('Jazz' if i < 5 else 'House') if i != 8 else None)
        ratings.record_observations(store, iid, {f'v{i}': 'LIKE'}, source='sync', now=NOW-1000)
    ratings.record_confirmed(store, iid, 'v0', 'DISLIKE', NOW-300)
    ratings.record_confirmed(store, iid, 'v0', 'INDIFFERENT', NOW-200)
    ratings.record_confirmed(store, iid, 'v0', 'LIKE', NOW-100)
    payload = listening_analytics.build(store, NOW)
    # All three transitions remain recorded; the intermediate unrate is not a
    # lasting removal and must not inflate the chart.
    metrics = [dict(zip(payload['columns'], row)) for row in payload['rows']]
    assert {kind: sum(r[kind] for r in metrics) for kind in ('hearts', 'skulls', 'clears')} == {
        'hearts': 1, 'skulls': 1, 'clears': 0}
    assert not any(s['family'] == 'rating_actions' for s in listening_insights.candidates(payload))
    collection = find(payload, 'rating_collection')
    assert collection['title'] == 'Your hearts span 2 genres.'
    assert '8 of 9 hearts have a genre' in collection['evidence']
    assert collection['period_label'] == 'Current ratings'
    assert sum(g['hearts'] for g in collection['rating_genres']) == 9
    assert not any(s['family'] == 'liked_starts' for s in listening_insights.candidates(payload))


def test_low_genre_coverage_does_not_claim_preference_breadth():
    payload = data()
    payload['retained'] = {'hearts': 100, 'skulls': 3, 'known_genre_hearts': 4, 'hearted_genres': 2,
                          'genres': [{'name': 'Jazz', 'hearts': 2, 'skulls': 0}]}
    assert not any(s['family'] == 'rating_collection' for s in listening_insights.candidates(payload))


def test_unrates_exclude_later_ratings_but_preserve_the_last_removal_and_other_accounts(store, monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    main = store.accounts.upsert_account('Main', None, True)
    other = store.accounts.upsert_account('Other', 'other-brand', False)
    for i in range(3):
        seed_catalog_track(store, f'unrate-{i}', f'Song {i}', 'Artist', video_id=f'unratevid{i}')
        ratings.record_confirmed(store, main, f'unratevid{i}', 'LIKE', NOW-500)
        ratings.record_confirmed(store, main, f'unratevid{i}', 'INDIFFERENT', NOW-400)
    ratings.record_confirmed(store, main, 'unratevid0', 'DISLIKE', NOW-300)
    ratings.record_confirmed(store, main, 'unratevid1', 'LIKE', NOW-300)
    ratings.record_confirmed(store, main, 'unratevid1', 'INDIFFERENT', NOW-200)
    # Another account's rating does not reverse the main account's unrate.
    ratings.record_confirmed(store, other, 'unratevid1', 'LIKE', NOW-100)
    # A later remote observation also establishes that this song was re-rated.
    ratings.record_observations(store, main, {'unratevid2': 'DISLIKE'}, source='sync', now=NOW-100)
    payload = listening_analytics.build(store, NOW)
    rows = [dict(zip(payload['columns'], row)) for row in payload['rows']]
    assert sum(row['clears'] for row in rows) == 1
    assert [row['track'] for row in rows if row['clears']] == ['unrate-1']
    with store.read_snapshot() as snapshot:
        history = [row for batch in snapshot.store.listening_analytics.rating_actions(NOW) for row in batch]
    assert sum(row['status'] == 'INDIFFERENT' for row in history) == 4


def test_choices_include_skips_once_per_playback_without_rating_advances_or_completions(store, monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    main = store.accounts.upsert_account('Main', None, True)
    for i in range(6):
        video = f'skipvid{i}'
        seed_catalog_track(store, f'skip-{i}', f'Skipped song {i}', 'Artist', video_id=video)
        at = NOW - (i % 3) * 86400 - 1000
        # One explicit Next followed by two observations of its exit is one skip.
        for offset, kind in enumerate(('next', 'track_exit', 'bye')):
            store.player_events.record_player_event(main, kind, video, 20+offset, 200, 'PL', None, at+offset)
        # A later, distinct measured exit of the same song is a second skip.
        store.player_events.record_player_event(main, 'track_exit', video, 20, 200, 'PL', None, at+100)
        # A rating-caused advance and its exit are not a separate skip.
        store.player_events.record_player_event(main, 'next', video, 20, 200, 'PL',
                                                '{"rating_advance":true}', at+200)
        store.player_events.record_player_event(main, 'track_exit', video, 21, 200, 'PL', None, at+201)
        for offset, position in ((300, 1), (400, 200)):
            store.player_events.record_player_event(main, 'track_exit', video, position, 200, 'PL', None, at+offset)
    payload = listening_analytics.build(store, NOW)
    story = find(payload, 'rating_actions')
    assert story['rating_counts'] == {'hearts': 0, 'skulls': 0, 'clears': 0, 'skips': 12}
    assert story['evidence'] == '0 ratings and 12 skips over the past two weeks.'
    assert story['rating_track_count'] == 6
    assert all(row['skips'] == 2 for row in story['rating_tracks'])
    assert sum(row['skips'] for row in story['rating_days']) == 12


def test_skip_and_remote_rerating_refresh_the_prepared_choices(store):
    from yt_playlist.rec.summary_inputs import inputs

    main = store.accounts.upsert_account('Main', None, True)
    seed_catalog_track(store, 'refresh', 'Song', 'Artist', video_id='refreshvid')
    ratings.record_confirmed(store, main, 'refreshvid', 'LIKE', NOW-300)
    ratings.record_confirmed(store, main, 'refreshvid', 'INDIFFERENT', NOW-200)
    before = inputs(store, 'analytics', NOW)
    store.player_events.record_player_event(main, 'next', 'refreshvid', None, None, 'PL', None, NOW-100)
    after_skip = inputs(store, 'analytics', NOW)
    assert after_skip != before
    ratings.record_observations(store, main, {'refreshvid': 'LIKE'}, source='sync', now=NOW-50)
    assert inputs(store, 'analytics', NOW) != after_skip


def exploring():
    payload = data()
    for artist in ('Ada', 'Bea', 'Cleo'):
        add(payload, artist+'old', artist, '2026-06-01')
        add(payload, artist+'old', artist, '2026-10-23')
        for i in range(5):
            add(payload, artist+str(i), artist, f'2026-10-{20+i%3}')
    return payload


def test_another_deeper_artist_cannot_repeat_the_theme_when_likes_offer_new_analysis():
    payload, repo = exploring(), Repo()
    first = listening_editions.prepare(payload, repo, NOW)
    assert [s['family'] for s in first['stories']].count('deeper') == 1
    repo.edition = first
    lead = first['stories'][0]
    repo.views = {lead['id']: NOW, 'hero:'+lead['id']: NOW, 'family:'+lead['family']: NOW}
    # Rating evidence arrives while this reading remains held.
    for day in ('2026-10-22', '2026-10-23', '2026-10-24'):
        add(payload, 'rated', 'Other', day, 30, rated=30, liked=21)
    assert listening_editions.prepare(payload, repo, NOW+3600) == first
    following = listening_editions.prepare(payload, repo, NOW+21601)
    assert following['stories'][0]['family'] == 'liked_starts'
    assert any(s['family'] == 'deeper' for s in following['stories'])  # useful support survives cooldown
    repo.edition = following
    repo.views.update({s['id']: NOW+21601 for s in following['stories']})
    repo.views['hero:'+following['stories'][0]['id']] = NOW+21601
    assert listening_editions.prepare(payload, repo, NOW+86400)['stories'] == following['stories']


def test_unchanged_collection_keeps_identity_across_week_boundary():
    payload = data()
    payload['retained'] = {'hearts': 40, 'skulls': 2, 'known_genre_hearts': 40, 'hearted_genres': 2,
        'leading_hearted_genre': {'name': 'Jazz', 'hearts': 25},
        'genres': [{'name': 'Jazz', 'hearts': 25, 'skulls': 1}, {'name': 'House', 'hearts': 15, 'skulls': 1}]}
    before = find(payload, 'rating_collection')
    payload['today'] = '2026-11-03'
    assert find(payload, 'rating_collection')['id'] == before['id']


def mixed_evidence():
    payload = exploring()
    # This installation began running Discovery pools on October 18, before
    # the first Discovery listen below. Imported August history is separate.
    payload['discovery_start'] = '2026-10-18'
    # An established history predates this window; a single old imported day
    # cannot establish discovery, and recent listening actually returns to it.
    for i in range(100):
        add(payload, f'prior{i%30}', 'Established', f'2026-08-{1+i%14:02}', 1)
    for day in ('2026-10-19', '2026-10-21', '2026-10-23'):
        add(payload, 'prior0', 'Established', day, 10)
    # Reported sparse coverage: 17 known starts, 7 likes, 279 total plays.
    add(payload, 'sparse', 'Other', '2026-10-23', 221, rated=17, liked=7)
    add(payload, 'glory', 'Laika', '2026-10-24', 0, hearts=1)
    for day in ('2026-10-19', '2026-10-20', '2026-10-21', '2026-10-22', '2026-10-23'):
        add(payload, 'sparse', 'Other', day, 0, new_tracks=0, seconds=1200)
    # Explicit exact first encounters from a mature full-history ledger.
    for i in range(10):
        add(payload, f'discovery{i}', f'New artist{i}', f'2026-10-{19+i%5}',
            1, new_tracks=1, new_artists=1, artist_plays=1)
    payload['retained'] = {'hearts': 553, 'skulls': 62, 'known_genre_hearts': 465, 'hearted_genres': 113,
        'leading_hearted_genre': {'name': 'Techno', 'hearts': 34},
        'genres': [{'name': 'Techno', 'hearts': 34, 'skulls': 3},
                   {'name': 'Complextro', 'hearts': 2, 'skulls': 6},
                   {'name': '', 'hearts': 88, 'skulls': 1},
                   {'name': 'Other genres / untagged', 'combined': True, 'hearts': 429, 'skulls': 52}]}
    return payload


def test_reported_sparse_share_and_single_heart_do_not_displace_four_useful_analyses():
    payload, repo = mixed_evidence(), Repo()
    # Simulate the rejected edition, including cooldown of all useful subjects.
    repo.edition = {'version': listening_editions.VERSION-1, 'day': '2026-10-24', 'built_at': NOW,
        'timezone': 'UTC', 'stories': [{'id': 'old-share'}, {'id': 'old-heart'}],
        'recent_subjects': [['artist:Ada', 'ratings:collection', 'format:albums', 'discovery:recent']]}
    for story in listening_insights.candidates(payload):
        repo.views.update({story['id']: NOW, 'hero:'+story['id']: NOW, 'family:'+story['family']: NOW})
    edition = listening_editions.prepare(payload, repo, NOW+60)
    assert len(edition['stories']) == 4
    families = {s['family'] for s in edition['stories']}
    assert len(families) == 4
    assert {'discovery', 'rating_collection', 'formats'} <= families
    assert families & {'deeper', 'return'}
    assert '2 hearts and 6 skulls' in find(payload, 'rating_collection')['evidence']
    repo.edition = edition
    assert listening_editions.prepare(payload, repo, NOW+3600) == edition
    assert listening_editions.prepare(payload, repo, NOW+86400)['stories'] == edition['stories']


def test_exact_17_of_279_and_one_heart_alone_never_earn_a_feature():
    payload = data()
    add(payload, 'song', 'Artist', '2026-10-23', 279, rated=17, liked=7)
    add(payload, 'glory', 'Laika', '2026-10-24', 0, hearts=1)
    assert listening_insights.candidates(payload) == []
    assert not listening_editions.prepare(payload, Repo(), NOW)['available']


def test_slow_earned_heart_requires_several_distinct_earlier_listening_days():
    payload = data()
    for day in ('2026-10-19', '2026-10-20', '2026-10-21', '2026-10-22'):
        add(payload, 'glory', 'Laika', day)
    add(payload, 'glory', 'Laika', '2026-10-24', 0, hearts=1)
    stories = listening_insights.candidates(payload)
    assert len(stories) == 1 and stories[0]['family'] == 'slow_heart'
    assert '4 days' in stories[0]['evidence']
    assert stories[0]['title'] == 'Glory. A slowly earned heart.'
    assert stories[0]['decision_day'] == '2026-10-24'
    assert stories[0]['timeline'][0]['counts'] == {
        day: 1 for day in ('2026-10-19', '2026-10-20', '2026-10-21', '2026-10-22')}


def test_slow_heart_chart_retains_all_supporting_days_and_the_actual_heart_date():
    payload = data()
    for day in ('2024-04-28', '2024-04-30', '2025-03-27'):
        add(payload, 'flott flyt', 'Diskjokke', day)
    # Several source rows on one day still establish just one listening day.
    add(payload, 'flott flyt', 'Diskjokke', '2024-04-28', 2)
    add(payload, 'flott flyt', 'Diskjokke', '2026-10-22', 0, hearts=1)
    add(payload, 'flott flyt', 'Diskjokke', '2026-10-23', 5)
    add(payload, 'flott flyt', 'Diskjokke', '2023-01-01', 0, sightings=1)
    story = find(payload, 'slow_heart')
    assert story['since'] == '2024-04-28'
    assert story['until'] == '2026-10-23'
    assert story['decision_day'] == '2026-10-22'
    assert story['period_label'] == 'Apr 28, 2024 – Oct 22, 2026'
    assert '3 days' in story['evidence']
    assert story['timeline'][0]['counts'] == {
        '2024-04-28': 3, '2024-04-30': 1, '2025-03-27': 1}


def test_slow_heart_refreshes_an_existing_held_card_without_changing_its_identity():
    payload, repo = data(), Repo()
    for day in ('2024-04-28', '2024-04-30', '2025-03-27'):
        add(payload, 'flott flyt', 'Diskjokke', day)
    add(payload, 'flott flyt', 'Diskjokke', '2026-10-24', hearts=1)
    first = listening_editions.prepare(payload, repo, NOW)
    assert len(first['stories']) == 1
    old = {**first['stories'][0], 'title': 'Flott Flyt. A slow-earned heart.',
           'since': '2026-10-11', 'timeline': [{**first['stories'][0]['timeline'][0],
                                            'counts': {'2026-10-24': 1}}]}
    old.pop('decision_day')
    repo.edition = {**first, 'version': listening_editions.VERSION-1, 'stories': [old]}
    refreshed = listening_editions.prepare(payload, repo, NOW+60)
    assert refreshed['id'] == first['id']
    assert refreshed['version'] == listening_editions.VERSION
    assert refreshed['stories'] == first['stories']


def test_discovery_requires_history_and_real_plays_and_retains_daily_denominators():
    payload = mixed_evidence()
    story = find(payload, 'discovery')
    assert sum(d['new_tracks'] for d in story['discovery_days']) == 10
    assert sum(d['plays'] for d in story['discovery_days']) == sum(
        r[payload['columns'].index('plays')] for r in payload['rows'] if r[0] >= '2026-10-11')
    assert 'First appearances in your recorded listening history over the past 14 days' in story['evidence']
    assert 'You may have heard them before' in story['evidence']
    assert 'Compared with' not in story['evidence']
    payload['rows'] = [r for r in payload['rows'] if r[0] >= '2026-10-11']
    assert not any(s['family'] == 'discovery' for s in listening_insights.candidates(payload))


def test_rating_story_song_details_reconcile_with_confirmed_actions_and_daily_totals(store, monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_LISTENING_CHARTS', '1')
    store.settings.set_setting('listening_timezone', 'America/Costa_Rica')
    iid = store.accounts.upsert_account('main', None, True)
    for i in range(8):
        seed_catalog_track(store, f'action-{i}', f'Song {i}', f'Artist {i}', video_id=f'actionvid{i}')
        at = NOW - (i % 3) * 86400
        ratings.record_observations(store, iid, {f'actionvid{i}': 'LIKE'}, source='sync', now=at-300)
        ratings.record_confirmed(store, iid, f'actionvid{i}', 'DISLIKE', at-200)
        ratings.record_confirmed(store, iid, f'actionvid{i}', 'INDIFFERENT', at-100)
        ratings.record_confirmed(store, iid, f'actionvid{i}', 'LIKE', at)
        ratings.record_confirmed(store, iid, f'actionvid{i}', 'LIKE', at+1)
        ratings.record_observations(store, iid, {f'actionvid{i}': 'LIKE'}, source='sync', now=at+2)
    seed_catalog_track(store, 'native', 'Native rating', 'Artist', video_id='nativevid')
    ratings.record_observations(store, iid, {'nativevid': 'LIKE'}, source='action', now=NOW-10)
    payload = listening_analytics.build(store, NOW+3)
    story = find(payload, 'rating_actions')
    assert story['rating_counts'] == {'hearts': 8, 'skulls': 8, 'clears': 0, 'skips': 0}
    assert story['evidence'] == '16 ratings and 0 skips over the past two weeks.'
    assert story['rating_track_count'] == 8
    assert len(story['rating_tracks']) == 6
    assert story['rating_other_counts'] == {'hearts': 2, 'skulls': 2, 'clears': 0, 'skips': 0}
    for kind, total in story['rating_counts'].items():
        assert sum(row[kind] for row in story['rating_days']) == total
        assert sum(row[kind] for row in story['rating_tracks']) + story['rating_other_counts'][kind] == total
    assert all(row['name'].startswith('Song ') and row['video_id'].startswith('actionvid')
               for row in story['rating_tracks'])
    assert story['rating_tracks'][0]['last_day'] == '2026-10-24'


def test_new_account_and_one_old_import_do_not_establish_discovery():
    payload = data()
    for i in range(100):
        add(payload, f'new{i}', f'Artist{i}', f'2026-10-{19+i%5}',
            1, new_tracks=1, new_artists=1, artist_plays=1)
    assert not any(s['family'] == 'discovery' for s in listening_insights.candidates(payload))
    add(payload, 'import', 'Earlier', '2026-06-01', 0, sightings=1)
    assert not any(s['family'] == 'discovery' for s in listening_insights.candidates(payload))
    # Even a long imported baseline is insufficient without continuity: an
    # entirely first-seen new capture window must not announce 100% discovery.
    for i in range(100):
        add(payload, f'prior{i%30}', 'Earlier', f'2026-08-{1+i%14:02}', 0, sightings=1)
    assert not any(s['family'] == 'discovery' for s in listening_insights.candidates(payload))
