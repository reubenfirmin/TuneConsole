"""Growth reports describe actual music state, independently of notice dismissal."""
from tests.conftest import seed_catalog_track
from tests.enrichment_support import complete_entries, complete_discovered
from tests.test_artist_start import Catalog, client_for
from yt_playlist.rec import account_growth, home_preferences
from yt_playlist.library import onboarding_evidence
from yt_playlist.providers import deepseek, enrichment, lastfm


def catalog(store, processed=9, total=10):
    store.settings.set_setting('last_sync_at', '900')
    for index in range(total):
        entry = seed_catalog_track(store, f'song {index}|artist', f'Song {index}', 'Artist',
                                   video_id=f'video-{index}')
        if index < processed:
            complete_entries(store, [entry], 1)
    onboarding_evidence.metadata(store, 1000)


def ready_radio():
    return {'seeds': [{'video_id': f'video-{i}', 'key': f'song {i}|artist'} for i in range(4)],
            'seedMenu': 'real-menu', 'state': {}}


def nodes(state):
    return {node['id']: node for node in state['nodes']}


def test_integration_recommendations_start_one_and_two_days_after_live_listening(store, monkeypatch):
    monkeypatch.setattr(lastfm, 'api_key', lambda _store: None)
    account = store.accounts.upsert_account('main', None, True)
    seed_catalog_track(store, 'song|artist', 'Song', 'Artist', video_id='song')
    store.settings.set_setting('last_sync_at', '-1000000')
    store.history.import_play_events(account, [('song|artist', 'song', -100000)], source='spotify')

    def read(now):
        state = nodes(account_growth.view(store, now))
        assert account_growth.integration_recommendations(store, now) == {
            identity: state[identity]['recommendation_at'] for identity in ('lastfm', 'takeout')}
        return state

    before = read(3 * 86400)
    assert before['lastfm']['recommendation_at'] is None
    assert before['takeout']['recommendation_at'] is None
    assert before['lastfm']['href'] == '/setup?tab=enrichment#setup-lastfm'
    assert before['takeout']['href'] == '/setup?tab=import#setup-takeout'
    first = 120
    store.history.record_play_event(account, 'song|artist', 'song', first)
    for elapsed, lastfm_due, takeout_due in (
            (0, False, False), (86400 - 1, False, False), (86400, True, False),
            (2 * 86400 - 1, True, False), (2 * 86400, True, True)):
        state = read(first + elapsed)
        assert state['lastfm']['recommendation_at'] == (first + 86400 if lastfm_due else None)
        assert state['takeout']['recommendation_at'] == (first + 2 * 86400 if takeout_due else None)
        # A recommendation does not claim the integration has been completed.
        assert all(state[name]['unlocked'] and not state[name]['ready'] for name in ('lastfm', 'takeout'))


def test_integrations_stop_recommending_after_connection_or_import(store, monkeypatch):
    monkeypatch.setattr(lastfm, 'api_key',
                        lambda source: source.settings.get_setting('lastfm_api_key') or None)
    account = store.accounts.upsert_account('main', None, True)
    seed_catalog_track(store, 'song|artist', 'Song', 'Artist', video_id='song')
    store.history.record_play_event(account, 'song|artist', 'song', 120)
    now = 120 + 2 * 86400

    def read():
        state = nodes(account_growth.view(store, now))
        assert account_growth.integration_recommendations(store, now) == {
            identity: state[identity]['recommendation_at'] for identity in ('lastfm', 'takeout')}
        return state

    assert all(read()[name]['recommendation_at'] is not None for name in ('lastfm', 'takeout'))
    store.settings.set_setting('lastfm_api_key', 'controlled-key')
    state = read()
    assert state['lastfm']['connected'] and not state['lastfm']['ready']
    assert state['lastfm']['recommendation_at'] is None
    # An empty Takeout import remains actionable; actual imported history retires the recommendation.
    store.history.record_takeout_import('empty-import', account, now, [], 0)
    assert read()['takeout']['recommendation_at'] is not None
    # Existing successful-import state also works without the qualifying map evidence.
    store.settings.set_setting('takeout_imported_at', str(now))
    assert read()['takeout']['recommendation_at'] is None
    store.settings.delete_setting('takeout_imported_at')
    assert read()['takeout']['recommendation_at'] is not None
    store.history.import_play_events(account, [('song|artist', 'song', 60)], source='takeout')
    assert read()['takeout']['recommendation_at'] is None


def test_guidance_follows_artist_picks_then_owned_music_without_demanding_more_listens(store):
    from yt_playlist.library.generated_acquisition import create_generated_playlist
    from yt_playlist.rec import artist_start

    def guidance():
        return nodes(account_growth.view(store, 1000))

    assert 'Choose 3 artists' in guidance()['albums']['how_to']
    fake = Catalog()
    account = store.accounts.upsert_account('main', None, True)
    for page in fake._artists.values():
        for song in page['songs']['results']:
            fake._catalog[song['videoId']] = song
    artists = artist_start.ArtistCatalog(lambda: {account: fake})
    for index in range(3):
        artists.select(store, f'UCartist{index}', True, 1000.)
    # Mirroring the generated set must not switch an empty-library listener to
    # instructions that presume an existing personal collection.
    create_generated_playlist(store, 'My first set', store.discovery.starter_tracks(), fake, 1000., account)
    picked = guidance()
    assert 'artists you chose' in picked['albums']['how_to']
    assert 'Play your first set' in picked['albums']['how_to']
    assert 'Save playlists or albums' in picked['rediscover']['how_to']
    assert 'saved playlists and albums' not in picked['albums']['how_to']

    seed_catalog_track(store, 'owned|artist', 'Owned song', 'Artist', video_id='owned')
    onboarding_evidence.library_changed(store, 1000)
    owned = guidance()
    for identity in ('foundation', 'albums', 'discover', 'listening', 'radio'):
        assert ('saved playlists and albums' in owned[identity]['how_to'] or
                'syncing your playlists, listening history, and preferences' in owned[identity]['how_to'])
        assert 'Play your first set' not in owned[identity]['how_to']
        assert 'Choose 3 artists' not in owned[identity]['how_to']
    assert 'Keep TuneConsole open' in owned['albums']['how_to']
    assert store.history.play_events_since(0) == []
    for state in (picked, owned):
        for node in state.values():
            copy = ' '.join(node[field] for field in ('detail', 'how_to', 'status')).lower()
            assert 'taste model' not in copy and 'prepar' not in copy
            assert 'connect the extension' not in copy


def test_guidance_uses_saved_albums_even_before_their_songs_arrive(store):
    store.collection.add_saved_album({'browse': 'MPREready', 'title': 'My record', 'artist': 'Artist'})
    state = nodes(account_growth.view(store, 1000))
    assert 'saved playlists and albums' in state['albums']['how_to']
    assert 'Choose 3 artists' not in state['foundation']['how_to']


def test_status_observes_published_progress_without_response_caches(file_backed_store):
    store = file_backed_store
    catalog(store, processed=10, total=10)
    def read():
        with store.read_view(pinned=True) as reader:
            reader.conn.set_authorizer(lambda *_args: 1)
            result = account_growth.view(reader, 1000)
            assert account_growth.view(reader, 1000) == result
            return result

    first = read()
    assert read() == first
    assert not nodes(first)['listening']['usable']
    store.onboarding_progress.record(1000, facts={'mixes': True, 'radio_ready': True})
    assert nodes(read())['listening']['usable']
    onboarding_evidence.discovery(store, 1000, {'discovery_tracks': [{}] * 10})
    assert nodes(read())['discover']['usable']
    assert nodes(read())['radio']['usable']
    first['health']['total'] = -1
    store.tracks.upsert_track('new-owned', 'New song', 'Artist', None, 200)
    onboarding_evidence.metadata(store, 1000)
    assert read()['health']['total'] == 11


def test_health_counts_distinct_scoped_recordings_from_empty_through_new_additions(store):
    def health():
        onboarding_evidence.metadata(store, 1000)
        value = account_growth.view(store, 1000)['health']
        return tuple(value[name] for name in ('total', 'processed', 'percent', 'label'))

    assert health() == (0, 0, 0, 'Waiting for music')
    owned = store.tracks.upsert_track('owned', 'Owned', 'Artist', None, 200)
    complete_entries(store, [owned], 10)
    owned_key = store.tracks.identity_key_for_video('owned')
    store.discovery.upsert_discovered_track(
        owned_key, 'owned', 'Owned', 'Artist', None, None, None, None, 'radio:review', 20)
    discovered_key = store.discovery.upsert_discovered_track(
        'discovered|artist', 'discovered', 'Discovered', 'Artist',
        None, None, None, None, 'radio:review', 20)
    # Cached catalog entries outside both memberships must not enter the count.
    cached = store.tracks.observe_track_entry('cached', 'Cached', 'Artist', now=20)
    complete_entries(store, [cached], 21)
    for video in ('owned', 'discovered', 'cached'):
        assert store.tracks.song_library_membership(video)['owned'] == (video == 'owned')
    assert store.discovery.discovered_track_keys() == {owned_key, discovered_key}
    assert health() == (2, 1, 50, 'Getting to know your music')

    complete_discovered(store, [discovered_key], 30)
    # Processing coverage can be complete while listening menus still prepare.
    assert health() == (2, 2, 100, 'Ready to keep growing')
    store.tracks.upsert_track('new', 'New song', 'Artist', None, 200)
    assert health() == (3, 2, 66, 'Getting to know your music')


def test_health_excludes_available_provider_refresh_jobs_until_they_finish(store):
    def health():
        onboarding_evidence.metadata(store, 1000)
        value = account_growth.view(store, 1000)['health']
        return tuple(value[name] for name in ('total', 'processed', 'percent'))

    state = store.enrichment_state
    state.reconcile_provider_configuration({'deezer': {'fingerprint': 'old', 'status': 'available'}})
    entry = store.tracks.upsert_track('review', 'Review song', 'Artist', None, 200)
    key = store.tracks.identity_key_for_video('review')
    recording = store.tracks.catalog_subject(entry)['recording_id']
    state.record_enrichment_attempt(key, 'deezer', {}, now=10)
    complete_entries(store, [entry], 11)
    assert health() == (1, 1, 100)

    state.reconcile_provider_configuration({'deezer': {'fingerprint': 'new', 'status': 'available'}})
    assert state.enrichment_provider_jobs(recording) == ['deezer']
    assert health() == (1, 0, 0)
    state.reconcile_provider_configuration({'deezer': {'fingerprint': 'new', 'status': 'disabled'}})
    coverage = {row['provider']: row for row in state.repository.coverage_inputs(recording)}
    assert coverage['deezer']['pending']
    assert health() == (1, 1, 100)

    state.reconcile_provider_configuration({'deezer': {'fingerprint': 'new', 'status': 'available'}})
    assert health() == (1, 0, 0)
    state.record_enrichment_attempt(key, 'deezer', {}, retry=True, now=20, error='temporary failure')
    assert health() == (1, 0, 0)
    state.record_enrichment_attempt(key, 'deezer', {}, now=60)
    assert state.enrichment_provider_jobs(recording) == []
    assert state.enrichment_provider_state(recording)['deezer']['status'] == 'no_match'
    assert health() == (1, 1, 100)


def test_readiness_requires_usable_outputs_and_defers_home_choice(store):
    catalog(store)
    state = account_growth.view(store, 1000)
    assert state['health']['processed'] == 9
    assert nodes(state)['radio']['state'] == 'untouched'
    assert not state['home_choice_available']
    from tests.test_growth_journey import early_journey
    early_journey(store)
    complete_entries(store, [store.tracks.track_ids_for_videos(['first'])['first']], 1)
    complete_discovered(store, store.discovery.discovered_track_keys(), 1)
    onboarding_evidence.metadata(store, 1000)
    store.onboarding_progress.record(1000, facts={'mixes': True, 'radio_candidates': 4})
    state = account_growth.view(store, 1000)
    assert nodes(state)['radio']['state'] == 'ready', state['health']
    assert nodes(state)['listening']['state'] == 'ready'
    assert nodes(state)['albums']['state'] == 'ready'
    assert state['home_choice_available']
    store.settings.set_setting('home_format', 'albums')
    assert not account_growth.view(store, 1000)['home_choice_available']


def test_soundcheck_uses_arriving_catalog_and_actual_play_without_waiting_for_full_sync(store):
    def first():
        return nodes(account_growth.view(store, 1000))['first']

    assert first()['state'] == 'untouched'
    store.tracks.observe_track_entry('unverified', 'Unverified', 'Artist', now=1)
    assert first()['state'] == 'untouched'
    seed_catalog_track(store, 'first|artist', 'First song', 'Artist', video_id='first')
    onboarding_evidence.first_sounds(store, 1000)
    assert first()['state'] == 'ready'
    identity = store.accounts.upsert_account('main', None, True)
    store.history.import_play_events(identity, [('first|artist', 'first', 1)])
    assert first()['state'] == 'ready'
    store.history.record_play_event(identity, 'first|artist', 'first', 1)
    assert first()['state'] == 'explored'
    assert store.settings.get_setting('last_sync_at') is None
    assert store.settings.get_setting('home_format') is None


def test_incidental_live_play_without_a_playable_first_set_does_not_light_soundcheck(store):
    from types import SimpleNamespace
    from yt_playlist.library.live_plays import handle_play_event

    store.accounts.upsert_account('main', None, True)
    assert handle_play_event(SimpleNamespace(store=store), {
        'type': 'play', 'title': 'Incidental', 'artist': 'Artist',
        'videoId': 'incidental', 'brandId': '', 'likeStatus': 'INDIFFERENT',
    }, 1.)
    assert not store.readiness.playable_owned()
    state = account_growth.view(store, 1000)
    assert nodes(state)['first']['state'] == 'untouched'


def test_deliberate_use_is_distinct_and_continuing_growth_does_not_reset_it(store):
    catalog(store)
    store.rec_proposals.put_proposals('listening_choices', {'home_format': {
        'episodes': {'mixes': 1, 'albums': 0, 'radio': 1}}}, 1000)
    onboarding_evidence.choices(store, 1000)
    store.onboarding_progress.record(1000, usable=('listening', 'albums', 'radio'))
    state = account_growth.view(store, 1000)
    assert nodes(state)['radio']['state'] == 'explored'
    assert nodes(state)['listening']['state'] == 'explored'
    assert nodes(state)['albums']['state'] == 'ready'
    seed_catalog_track(store, 'new|artist', 'New song', 'Artist', video_id='new')
    onboarding_evidence.metadata(store, 1001)
    state = account_growth.view(store, 1001)
    assert state['health']['processed'] == 9 and state['health']['total'] == 11
    assert nodes(state)['radio']['state'] == 'explored'


def test_albums_precede_mixes_even_when_mixes_finish_preparing_first(store):
    catalog(store)
    store.onboarding_progress.record(1000, usable=('first', 'foundation', 'discover', 'listening'))
    state = account_growth.view(store, 1000)
    assert not nodes(state)['listening']['ready']
    assert not nodes(state)['albums']['ready']
    assert nodes(state)['listening']['href'] == ''
    assert nodes(state)['first']['href'] == ''
    store.onboarding_progress.record(1001, usable=('albums',))
    state = account_growth.view(store, 1001)
    assert nodes(state)['listening']['ready']
    assert nodes(state)['albums']['ready']
    assert nodes(state)['albums']['href'] == '/#album-choices'


def test_keys_and_empty_imports_are_not_completed_bonuses(store, monkeypatch):
    catalog(store)
    monkeypatch.setattr(enrichment, 'provider_configuration', lambda *_args:
                        {'lastfm': {'status': 'available', 'fingerprint': 'current'}})
    monkeypatch.setattr(deepseek, 'settings', lambda _store, _now:
                        {'configured': True, 'enabled': True, 'status': None})
    onboarding_evidence.metadata(store, 1000)
    state = account_growth.view(store, 1000)
    assert nodes(state)['lastfm']['state'] == 'preparing'
    assert nodes(state)['lastfm']['connected']
    assert not nodes(state)['lastfm']['ready']
    assert nodes(state)['deepseek']['state'] == 'preparing'
    assert nodes(state)['takeout']['state'] == 'untouched'
    assert all(nodes(state)[name]['bonus'] for name in ('lastfm', 'deepseek', 'takeout'))


def test_lastfm_connection_tracks_configuration_without_waiting_for_coverage(store, monkeypatch):
    monkeypatch.setattr(lastfm, 'api_key',
                        lambda source: source.settings.get_setting('lastfm_api_key') or None)

    def music_details():
        return nodes(account_growth.view(store, 1000))['lastfm']

    assert not music_details()['connected']
    store.settings.set_setting('lastfm_api_key', 'controlled-key')
    assert music_details()['connected']
    assert not music_details()['ready']
    store.settings.set_setting('enrichment_order', '[{"name":"lastfm","enabled":false}]')
    assert not music_details()['connected']
    store.settings.set_setting('enrichment_order', '[]')
    assert music_details()['connected']
    store.settings.set_setting('lastfm_api_key', '')
    assert not music_details()['connected']


def test_lastfm_bonus_requires_current_refresh_and_real_coverage(store, monkeypatch):
    catalog(store)
    monkeypatch.setattr(enrichment, 'provider_configuration', lambda *_args:
                        {'lastfm': {'status': 'available', 'fingerprint': 'current'}})
    store.enrichment_state.reconcile_provider_configuration(
        {'lastfm': {'fingerprint': 'current', 'status': 'available'}})
    completed = []
    for index in range(9):
        store.enrichment_state.record_enrichment_attempt(f'song {index}|artist', 'lastfm', {}, now=1000)
        completed.append(store.tracks.track_detail(f'video-{index}')['recording_id'])
    # Completing the enclosing pass advances its scheduling timestamp after
    # provider answers were recorded. It doesn't erase successful coverage.
    store.enrichment_queue.mark_recordings_enriched(completed, 1001)
    onboarding_evidence.metadata(store, 1000)
    state = account_growth.view(store, 1000)
    assert nodes(state)['lastfm']['state'] == 'explored'
    from yt_playlist.repos import provider_frontiers
    with store.conn:
        provider_frontiers.start(store.conn, 'lastfm', 0, 'current')
    onboarding_evidence.metadata(store, 1000)
    assert nodes(account_growth.view(store, 1000))['lastfm']['state'] == 'preparing'
    with store.conn:
        provider_frontiers.clear(store.conn, 'lastfm')
    store.enrichment_state.reconcile_provider_configuration(
        {'lastfm': {'fingerprint': 'previous', 'status': 'available'}})
    onboarding_evidence.metadata(store, 1000)
    assert nodes(account_growth.view(store, 1000))['lastfm']['state'] == 'preparing'


def test_home_choice_endpoint_requires_readiness_and_preserves_navigation_distinction(store, monkeypatch):
    client = client_for(store, Catalog())
    store.settings.set_setting('home_format', 'albums')
    assert client.post('/home/growth/format', data={'format': 'radio'}).status_code == 409
    assert store.settings.get_setting('home_format') == 'albums'
    monkeypatch.setattr(account_growth, 'view', lambda *_args, **_kwargs:
                        {'ready_formats': {'mixes': True, 'albums': True, 'radio': True},
                         'ready_areas': {'radio': True}})
    assert client.post('/home/growth/format', data={'format': 'mixes'}).status_code == 204
    assert store.settings.get_setting('home_format') == 'mixes'
    client.post('/home/format', data={'panel': 'radio'})
    assert store.settings.get_setting('home_format') == 'mixes'
    assert client.post('/home/growth/format', data={'format': 'vibes'}).status_code == 422


def test_vibe_use_requires_a_choice_and_confirmed_start_of_the_actual_vibe_offer():
    offers = {'menu': {'id': 'menu', 'format': 'mixes', 'episode_id': 'episode', 'at': 1,
                        'vibe': 'relax', 'options': [{'id': 'relax-set', 'descriptor_id': 1}]}}
    choice = {'id': 'choice', 'kind': 'choice', 'opportunity_id': 'menu', 'option_id': 'relax-set', 'at': 2}
    start = {'id': 'start', 'kind': 'start', 'opportunity_id': 'menu', 'option_id': 'relax-set', 'at': 3}
    assert home_preferences.compile_usage(offers, [start], 10, 30)['vibe_episodes'] == 0
    assert home_preferences.compile_usage(offers, [choice], 10, 30)['vibe_episodes'] == 0
    assert home_preferences.compile_usage(offers, [choice, start], 10, 30)['vibe_episodes'] == 1
    # Old compact choices with no frozen purpose cannot establish historical use.
    del offers['menu']['vibe']
    assert home_preferences.compile_usage(offers, [choice, start], 10, 30)['vibe_episodes'] == 0
    offers['menu']['options'][0]['recipe'] = {'vibe': 'relax'}
    assert home_preferences.compile_usage(offers, [choice, start], 10, 30)['vibe_episodes'] == 1


def test_vibe_evidence_is_accumulated_without_read_time_feature_work(store, monkeypatch):
    from yt_playlist.core.onboarding_progress import MAIN_PATH
    from yt_playlist.rec import home_cards

    store.onboarding_progress.record(1000, used=('tv',))
    assert not account_growth.view(store, 1000)['vibes_ready']
    store.onboarding_progress.record(1001, facts={'vibes_ready': True})
    assert nodes(account_growth.view(store, 1001))['vibes']['ready']
    # Refreshes cannot revoke an earned stop or make reads select new menus.
    store.onboarding_progress.record(1002, facts={'vibes_ready': False, 'mixes': False})
    def unexpected(*args, **kwargs):
        raise AssertionError('Status rebuilt music outputs')
    monkeypatch.setattr(home_cards.HomeCards, 'cards', unexpected)
    monkeypatch.setattr(type(store.readiness), 'vibe_evidence', unexpected)
    state = account_growth.view(store, 1002)
    assert state['vibes_ready']
    assert nodes(state)['vibes']['ready']
    assert set(MAIN_PATH[:-1]) <= set(store.onboarding_progress.read()['unlocked'])
