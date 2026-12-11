"""Festival availability follows real serving outputs, including partial preparation."""
import json
from tests.enrichment_support import complete_discovered, complete_library_entries
from tests.derived_rating_support import seed_dislike

import pytest

from tests.conftest import seed_catalog_track
from tests.home_fixture_support import (
    home_pages_only, home_page_bytecode, install_home_routes, without_metadata_providers)
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, initialize_consumer, mock_snapshot_coordinator, native_sql_calls)
from tests.store_fixture_support import file_consumer_store as store
from tests.onboarding_support import publish_live_mix_inputs, publish_personal_album, publish_personal_mix
from tests.test_tv_stream import video
from yt_playlist.composition import playback_feedback
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.rec import account_growth, growth_access, choice_evidence, home_prepared, tv
from yt_playlist.composition import into_recently
from yt_playlist.library import onboarding_evidence
from yt_playlist.composition import vibes_access_composition


def project_observations(store):
    while store.playback_feedback.pending():
        assert playback_feedback.drain(store) > 0


@pytest.fixture(scope='module')
def _pristine_current_schema(vibe_journey_schema):
    assert vibe_journey_schema.execute('SELECT count(*) FROM recordings').fetchone()[0] == 0
    assert vibe_journey_schema.execute('PRAGMA query_only').fetchone()[0] == 1
    assert vibe_journey_schema._revision_script
    return vibe_journey_schema


def publish_destinations(store, now=1000):
    """Controlled usable output for each new destination; no readiness overrides."""
    with store._lock:
        _publish_destinations(store, now)


def _publish_destinations(store, now):
    tracks = [{'key': f'new {i}|new artist {i}', 'video_id': f'new-song-{i}', 'title': f'New song {i}',
               'artist': f'New artist {i}', 'genre': 'Jazz'} for i in range(10)]
    for track in tracks:
        store.discovery.upsert_discovered_track(track['key'], track['video_id'], track['title'],
            track['artist'], None, None, track['genre'], None, 'radio:seed', now)
    store.rec_proposals.put_proposals(home_prepared.DISCOVERY_SURFACE, {
        'discovery_albums': [], 'discovery_artists': [], 'discovery_tracks': tracks}, now)
    master = next((identity for identity in store.accounts.get_accounts() if identity.is_master), None)
    listener = master.id if master else store.accounts.upsert_account('Main', None, True)
    for i in range(12):
        video_id = f'old-song-{i}'
        if store.tracks.identity_key_for_video(video_id) is None:
            seed_catalog_track(store, f'old {i}|artist', f'Old favorite {i}', 'Artist', video_id=video_id)
        store.tracks.record_item_rating(listener, video_id, 'LIKE', source='api', now=now)
    store.rec_proposals.put_proposals(home_prepared.REVISIT_SURFACE,
        {'rediscover_tracks': [{'key': f'old {i}|artist'} for i in range(12)]}, now)
    store.rec_proposals.put_proposals(tv.SURFACE, {'schema': tv.SCHEMA, 'key': 'ready',
        'at': now, 'attempted': [], 'items': [video(i) for i in range(12)]}, now)
    card = {'kind': 'artist', 'subject': 'artist:New artist', 'display': 'New artist', 'title': 'New artist',
            'extract': 'Jazz brings improvisation into the music.', 'thumbnail': '/static/icon.png',
            'color': '#4269aa', 'seed': 1, 'genre': 'Jazz', 'depth': 0,
            'url': 'https://en.wikipedia.org/wiki/Jazz', 'songs': tracks[:3]}
    store.rec_proposals.put_proposals(into_recently.SURFACE,
        {'schema': into_recently.SCHEMA, 'built_at': now, 'cards': [
            {**card, 'subject': f'artist:New artist {i}', 'title': f'New artist {i}',
             'display': f'New artist {i}'} for i in range(3)]}, now)
    onboarding_evidence.library_changed(store, now)
    onboarding_evidence.discovery(store, now, store.rec_proposals.get_proposals(home_prepared.DISCOVERY_SURFACE))
    onboarding_evidence.revisit(store, now, store.rec_proposals.get_proposals(home_prepared.REVISIT_SURFACE))
    onboarding_evidence.television(store, now, [video(i) for i in range(12)])
    onboarding_evidence.stories(store, now, store.rec_proposals.get_proposals(into_recently.SURFACE)['cards'])


def publish_journey_prefix(store, now=1000, *, vibe_template=None):
    from tests.test_growth_journey import early_journey
    from tests.test_growth_readiness import publish_vibe_menus

    if vibe_template is not None:
        vibe_template.restore(store)
    if store.tracks.identity_key_for_video('first') is None:
        early_journey(store)
    if store.tracks.identity_key_for_video('prepared-0') is None:
        publish_personal_mix(store, now=now)
    if vibe_template is None:
        publish_vibe_menus(store)
    else:
        from copy import deepcopy
        from tests.recommendation_support import publish_bundles

        # The shared source already owns all 100 real profiles. Add the earlier
        # journey outputs and republish their actual Vibe candidates together;
        # rebuilding numeric profiles would repeat the same completed producer.
        publish_bundles(store, deepcopy(vibe_template.bundles), now, vibes=True)


def finish_full_journey(store, now=1000):
    publish_destinations(store, now=now)
    complete_journey(store, now=now)


def complete_journey(store, now=1000):
    store.settings.set_setting('radio_seed_offer', json.dumps({
        'menu_id': 'current-radio', 'tracks': [
            {'key': f'prepared {i}|artist', 'video_id': f'prepared-{i}'} for i in range(4)]}))
    complete_library_entries(store, now)
    complete_discovered(store, store.discovery.discovered_track_keys(), now)
    onboarding_evidence.metadata(store, now)
    store.onboarding_progress.record(now, facts={'radio_candidates': 4})


def publish_full_journey(store, now=1000):
    publish_journey_prefix(store, now=now)
    finish_full_journey(store, now=now)


@pytest.fixture
def mix_count_store(tmp_path, monkeypatch, native_sql_calls):
    # Snapshot conflict detection and Vibe's genre catalog are independent of live mix count.
    with bounded_consumer_schema((('house', 'House'), ('jazz', 'Jazz')), snapshot_guards=False) as schema:
        with _file_consumer_store(tmp_path, schema, snapshot_guards=False) as database:
            with mock_snapshot_coordinator(database, monkeypatch):
                yield database


@pytest.fixture
def growth_web(mix_count_store, home_pages_only, without_metadata_providers, monkeypatch):
    from tests.test_onboarding_routes import _client

    install_home_routes(monkeypatch)
    _, client = _client(mix_count_store)
    with client:
        yield client


@pytest.mark.parametrize('count', [1, 3, 4])
def test_four_eligible_mixes_are_required_everywhere(
        mix_count_store, count, growth_web, monkeypatch, home_pages_only, without_metadata_providers):
    store = mix_count_store
    client = growth_web
    # This gate consumes completed Foundation/Discover prerequisites. Their
    # 48-subject preparation belongs to the journey and readiness tests; keep
    # the earlier playable album format and every counted mix real here.
    store.onboarding_progress.record(1000, usable=('foundation', 'discover'))
    seed_catalog_track(store, 'first|artist', 'First song', 'Artist', video_id='first')
    publish_personal_album(store, count=2)
    store.settings.set_setting('last_sync_at', '1')
    publish_live_mix_inputs(store, count=count)
    expected = count == 4
    for _ in range(2):
        home = client.get('/')
        state = client.get('/home/growth').json()
        setup = client.get('/home/onboard/status').json()['setup']
        assert state['ready_formats']['mixes'] is expected
        assert state['ready_areas']['directions'] is expected
        assert setup['mixes_ready'] is expected
        assert setup['complete'] is True  # Long play is an earlier usable format.
        assert 'id="onboarding-feed"' not in home.text
    if expected:
        seed_dislike(store, 'live comfort 0|artist 0', until=None, now=1000)
        assert client.get('/home/growth').json()['ready_formats']['mixes']
        assert client.get('/home/onboard/status').json()['setup']['mixes_ready']


def test_new_destinations_require_prerequisites_and_keep_earned_access(store, monkeypatch):
    # Numerical Vibe evidence is a completed lower-layer result here. Its real
    # menu/evidence agreement is owned by test_growth_readiness and the Vibe
    # access test below. Keep actual prerequisite ordering, destination outputs
    # and their live feedback/eligibility reads under test.
    monkeypatch.setattr(type(store.readiness), 'vibe_evidence', lambda *args: (12, 0))
    # Foundation's 48-subject ranked reserve is owned by
    # test_growth_readiness::test_foundation_needs_existing_taste_and_a_sizable_ranked_eligible_reserve.
    # Here its completed result is a prerequisite to the real destination
    # coordinator; late outputs must stay inaccessible until it becomes ready.
    store.onboarding_progress.record(1000, usable=('vibes',))

    def areas():
        return account_growth.view(store, 1000)['ready_areas']

    assert not any(areas().values())
    publish_destinations(store)
    ready = areas()
    assert not any(ready.values()), 'Later output must not skip the foundation'
    assert not ready['directions'] and not ready['radio']
    seed_catalog_track(store, 'first|artist', 'First song', 'Artist', video_id='first')
    store.onboarding_progress.record(1000, usable=('foundation',))
    store.rec_proposals.put_proposals('album_prepared', {
        'built_at': 1000, 'context': {}, 'items': [
            {'browse_id': f'MPRE{i}', 'title': f'Record {i}', 'artist': f'Artist {i}',
             'classification': 'discovery', 'score': .8} for i in range(2)]}, 1000)
    onboarding_evidence.albums(store, 1000, store.rec_proposals.get_proposals('album_prepared'))
    publish_personal_mix(store)
    publish_live_mix_inputs(store)
    complete_journey(store)
    assert all(areas().values())
    store.rec_model.record_feedback('for_you', 'new 0|new artist 0', 'dismiss', now=1000)
    seed_dislike(store, 'old 0|artist', until=None, now=1000)
    store.rec_proposals.put_proposals(tv.SURFACE, {'schema': tv.SCHEMA, 'key': 'empty',
        'at': 1000, 'attempted': [], 'items': []}, 1000)
    store.rec_proposals.put_proposals(into_recently.SURFACE,
        {'schema': into_recently.SCHEMA, 'built_at': 1000, 'cards': [{'extract': 'Incomplete'}]}, 1000)
    unavailable = areas()
    assert all(unavailable[key] for key in ('tv', 'discover', 'rediscover', 'recent'))


def test_only_next_connected_destinations_are_preparing(store):
    seed_catalog_track(store, 'arriving|artist', 'Arriving', 'Artist', video_id='arriving')
    onboarding_evidence.first_sounds(store, 1000)
    def nodes():
        return {node['id']: node for node in account_growth.view(store, 1000)['nodes']}

    initial = nodes()
    assert initial['foundation']['state'] == 'preparing'
    assert all(initial[key]['state'] == 'untouched'
               for key in ('albums', 'radio', 'vibes', 'tv', 'discover', 'rediscover', 'recent'))
    publish_personal_mix(store)
    next_stops = nodes()
    assert next_stops['foundation']['state'] == 'preparing'
    assert all(next_stops[key]['state'] == 'untouched' for key in ('albums', 'vibes', 'tv', 'rediscover', 'recent'))


def test_prepared_radio_cannot_skip_other_formats_or_reconnect_to_the_entrance(store):
    from tests.test_account_growth import catalog

    catalog(store)
    store.settings.delete_setting('last_sync_at')
    store.settings.set_setting('radio_seed_offer', json.dumps({
        'tracks': [{'video_id': f'video-{i}', 'key': f'song {i}|artist'} for i in range(4)],
        'menu_id': 'prepared-radio'}))
    store.onboarding_progress.record(1000, facts={'radio_candidates': 4})
    stops = {node['id']: node for node in account_growth.view(store, 1000)['nodes']}
    assert stops['radio']['usable'] and not stops['radio']['ready']
    assert not stops['listening']['ready'] and not stops['albums']['ready']
    assert stops['radio']['parent'] == 'listening'
    assert stops['first']['ready']


@pytest.mark.parametrize('mixes,albums,radio', [(False, False, False), (False, True, False),
                                              (True, False, False), (True, True, True)])
def test_available_destinations_have_a_continuous_path_even_when_preparation_finishes_out_of_order(
        store, mixes, albums, radio):
    store.onboarding_progress.record(1000, usable=('first', 'foundation'))
    publish_destinations(store)
    store.onboarding_progress.record(1000, facts={'mixes': mixes, 'albums': albums, 'radio_ready': radio})
    state = account_growth.view(store, 1000)
    stops = {node['id']: node for node in state['nodes']}
    for stop in stops.values():
        if stop['id'] == 'first' or stop['optional'] or not stop['ready']:
            continue
        ancestors = set()
        current = stop
        while current['id'] != 'first':
            assert current['id'] not in ancestors
            ancestors.add(current['id'])
            current = stops[current['parent']]
            assert current['ready'], (stop['id'], current['id'])
    if albums and not radio:
        assert stops['albums']['parent'] == 'foundation'


@pytest.mark.parametrize('format', [None, 'mixes', 'albums', 'radio', 'vibes', 'tv'])
def test_retained_access_matches_the_existing_journey_without_claiming_ready_output(store, format):
    from tests.home_fixture_support import returning_listener

    if format == 'tv':
        tv.record_draw(store, [])
    elif format:
        returning_listener(store, format)
    state = account_growth.view(store, 1000)
    for area in ('directions', 'album-choices', 'radio', 'tv', 'discover', 'vibes', 'recent', 'rediscover'):
        assert account_growth.retained_access(store, area) == growth_access.has_access(state, area)
    assert not any(state['ready_areas'].values())
    assert not state['vibes_ready']


def test_earned_mix_guard_does_not_assemble_later_vibe_readiness(store, monkeypatch):
    from fastapi.testclient import TestClient
    from tests.home_fixture_support import publish_menu, returning_listener
    from yt_playlist.web.app import create_app

    publish_menu(store, now=1000)
    returning_listener(store, 'mixes', now=1000)
    monkeypatch.setattr(account_growth, 'view', lambda *args, **kwargs:
                        pytest.fail('An earned Mix fragment guard assembled the whole journey'))
    with TestClient(create_app(store, lambda: {}, now_fn=lambda: 1000, background_work=False),
                    base_url='http://127.0.0.1') as client:
        response = client.get('/home/cards')
    assert response.status_code == 200 and 'gen-wheelhouse' in response.text


@pytest.fixture(scope='module')
def vibe_journey_schema():
    with bounded_consumer_schema((('house', 'House'), ('jazz', 'Jazz'))) as schema:
        yield schema


@pytest.fixture
def vibe_journey_store(vibe_journey_schema):
    from yt_playlist.composition.store import Store

    store = Store(':memory:')
    try:
        initialize_consumer(store, vibe_journey_schema)
        yield store
    finally:
        store.conn.close()


@pytest.fixture
def vibe_journey(vibe_journey_store, monkeypatch):
    from tests.home_fixture_support import publish_menu
    from tests.musical_support import prepare_profiles
    from tests.recommendation_support import seed_publication_subjects
    from tests.test_growth_readiness import record_vibe_menu_observations

    store = vibe_journey_store
    # This coordinator consumes completed Foundation and Vibe pool decisions.
    # Their independent real capacity/selection owners live in growth_readiness.
    # Keep current SQL sound evidence, every intervening destination and their
    # eligibility reads real, rather than rebuilding 100 unchanged profiles.
    store.onboarding_progress.record(1000, usable=('foundation', 'vibes'))
    publish_menu(store, tracks_per_card=1)
    publish_live_mix_inputs(store)
    key = 'measured|artist'
    entry = seed_catalog_track(store, key, 'Measured', 'Artist', video_id='measured', genre='Jazz')
    record_vibe_menu_observations(store, {key: entry}, {key: {'mood_relaxed': .9, 'mood_happy': .8}})
    prepare_profiles(store)
    store.rec_proposals.put_proposals('album_prepared', {'built_at': 1000, 'context': {}, 'items': [
        {'browse_id': f'MPRE{i}', 'title': f'Record {i}', 'artist': f'Artist {i}',
         'classification': 'discovery', 'score': .8} for i in range(2)]}, 1000)
    onboarding_evidence.albums(store, 1000, store.rec_proposals.get_proposals('album_prepared'))
    tracks = [{'key': f'new {i}|artist', 'video_id': f'new-{i}', 'title': f'New {i}',
               'artist': 'Artist', 'genre': 'Jazz'} for i in range(10)]
    seed_publication_subjects(store, tracks, discoveries=[track['key'] for track in tracks])
    store.rec_proposals.put_proposals(home_prepared.DISCOVERY_SURFACE,
        {'discovery_albums': [], 'discovery_artists': [], 'discovery_tracks': tracks}, 1000)
    onboarding_evidence.discovery(store, 1000, store.rec_proposals.get_proposals(home_prepared.DISCOVERY_SURFACE))
    store.rec_proposals.put_proposals(tv.SURFACE, {'schema': tv.SCHEMA, 'key': 'ready',
        'at': 1000, 'attempted': [], 'items': [video(i) for i in range(tv.QUEUE_SIZE)]}, 1000)
    onboarding_evidence.television(store, 1000, [video(i) for i in range(tv.QUEUE_SIZE)])
    complete_journey(store)
    return store


def assert_vibe_access_agrees(store, monkeypatch, expected, now=1000, radio=None):
    state = account_growth.view(store, now)
    assert growth_access.has_access(state, 'vibes') is expected
    with monkeypatch.context() as patch:
        patch.setattr(into_recently, 'load', lambda *a, **k: pytest.fail('Vibe access loaded articles'))
        from yt_playlist.providers import deepseek
        patch.setattr(deepseek, 'settings', lambda *a, **k: pytest.fail('Vibe access loaded bonuses'))
        assert vibes_access_composition.allowed(store, now) is expected


@pytest.mark.parametrize('radio_case', ['prepared', 'empty-offer', 'short-offer', 'no-offer'])
def test_vibe_access_matches_journey_and_omits_unrelated_destinations(vibe_journey, monkeypatch, radio_case):
    store = vibe_journey
    if radio_case == 'prepared':
        assert_vibe_access_agrees(store, monkeypatch, True)
        return
    saved_offer = store.settings.get_setting('radio_seed_offer')
    seeds = json.loads(saved_offer)['tracks'][:3] if radio_case == 'short-offer' else []
    if radio_case == 'no-offer':
        store.settings.delete_setting('radio_seed_offer')
    else:
        store.settings.set_setting('radio_seed_offer', json.dumps({'menu_id': 'changed', 'tracks': seeds}))
    radio = {'state': {'active': True}, 'seedMenu': None if radio_case == 'no-offer' else 'changed', 'seeds': seeds}
    assert_vibe_access_agrees(store, monkeypatch, True, radio=radio)
    assert_vibe_access_agrees(store, monkeypatch, True, radio={**radio, 'state': {'active': False}})


def test_tv_history_keeps_prefix_but_never_invents_vibe_output(vibe_journey, monkeypatch):
    from yt_playlist.core.vibe_publication import PreparedVibes

    store = vibe_journey
    assert_vibe_access_agrees(store, monkeypatch, True)
    store.rec_proposals.put_proposals(tv.SURFACE, {}, 1001)
    assert_vibe_access_agrees(store, monkeypatch, True, now=1001)
    store.tv_preparation.record_draw([])
    assert_vibe_access_agrees(store, monkeypatch, True, now=1002)
    estimates = store.vibe_predictions.acousticbrainz_estimate_page(0, 1)
    assert estimates
    store.vibe_predictions.publish_prepared(PreparedVibes(
        measurements=[], samples=[], predictions=[], publications=[], deleted=[], cohorts=set(),
        deleted_estimates=[(row['recording_id'], row['vibe']) for row in estimates]))
    assert_vibe_access_agrees(store, monkeypatch, True, now=1003)


@pytest.mark.parametrize(('mixes_ready', 'prior_vibe', 'expected'), [
    (False, False, False), (True, False, True), (False, True, True),
])
def test_direct_recent_links_follow_vibe_progression(recent_growth_store, monkeypatch, mixes_ready, prior_vibe, expected):
    from tests.test_onboarding_routes import _client

    store = recent_growth_store
    store.settings.set_setting('last_sync_at', '1')
    # Reuse musical inputs, with a fresh progress file whose ordinary Mix
    # producer has or has not completed. No status read can fill that gap.
    store.onboarding_progress.path.unlink(missing_ok=True)
    store.onboarding_progress.record(1000, usable=('first', 'foundation', 'albums', 'vibes'),
                                    facts={'mixes': mixes_ready})
    publish_destinations(store)
    complete_journey(store)
    if prior_vibe:
        option = {'id': 'chosen', 'label': 'A Jazz mix', 'intent': 'energy_arc', 'genres': ['Jazz']}
        offer = choice_evidence.issue(store, 'mixes', [option], 997, context={}, vibe='relax')
        for action, at in (('choice', 998), ('start', 999)):
            assert choice_evidence.respond(store, offer, action, at, option_id='chosen')
        project_observations(store)
        assert choice_evidence.compile_report(store, 1000)['home_format']['vibe_episodes'] == 1
        assert account_growth.retained_access(store, 'vibes')
    _, client = _client(store)
    with client:
        assert vibes_access_composition.allowed(store, 1000) is expected
        for query in ('', '?navigation=true'):
            assert client.get('/home/growth' + query).json()['ready_areas']['recent'] is expected
        status = 200 if expected else 409
        assert client.get('/home/into-recently').status_code == status
        assert client.post('/home/into-recently/impressions', json={'subjects': []}).status_code == (
            204 if expected else 409)
        fragment = client.get('/?panel=recent&fragment=1')
        assert fragment.status_code == status
        assert ('class="into-story' in fragment.text) is expected


def test_real_vibe_choice_start_and_withdrawal_control_earned_access(vibe_journey_store, monkeypatch):
    store = vibe_journey_store
    option = {'id': 'chosen', 'label': 'A Jazz mix', 'intent': 'energy_arc', 'genres': ['Jazz']}
    ordinary = choice_evidence.issue(store, 'mixes', [option], 1000, context={})
    assert 'vibe' not in choice_evidence.opportunity(store, ordinary)
    for action in ('choice', 'start'):
        assert choice_evidence.respond(store, ordinary, action, 1001, option_id='chosen')
    project_observations(store)
    usage = choice_evidence.compile_report(store, 1001)['home_format']
    assert usage['episodes']['mixes'] == 1 and usage['vibe_episodes'] == 0
    identity = choice_evidence.issue(store, 'mixes', [option], 1002, context={}, vibe='relax')
    assert identity != ordinary
    project_observations(store)
    offer = choice_evidence.opportunity(store, identity)
    assert offer['vibe'] == 'relax'
    assert all('descriptor_id' in row and not {'recipe', 'tracks', 'keys'} & row.keys() for row in offer['options'])
    assert choice_evidence.respond(store, identity, 'choice', 1002, option_id='chosen')
    project_observations(store)
    assert not choice_evidence.compile_report(store, 1002)['home_format']['vibe_episodes']
    assert_vibe_access_agrees(store, monkeypatch, False, now=1003)
    assert choice_evidence.respond(store, identity, 'start', 1004, option_id='chosen')
    project_observations(store)
    assert choice_evidence.compile_report(store, 1004)['home_format']['vibe_episodes'] == 1
    assert account_growth.retained_access(store, 'vibes')
    assert_vibe_access_agrees(store, monkeypatch, True, now=1004)
    state = account_growth.view(store, 1004)
    vibe = next(node for node in state['nodes'] if node['id'] == 'vibes')
    assert not state['vibes_ready'] and vibe['used'] and vibe['unlocked']
    assert choice_evidence.respond(store, identity, 'withdraw', 1005,
        details={'action_id': f'{identity}:choice:chosen'})
    project_observations(store)
    assert not choice_evidence.compile_report(store, 1005)['home_format']['vibe_episodes']
    assert account_growth.retained_access(store, 'vibes')
    assert_vibe_access_agrees(store, monkeypatch, True, now=1005)
