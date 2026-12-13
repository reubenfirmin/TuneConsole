"""Home keeps prepared display content while reporting reads see new commits."""
import pytest
import json
from copy import deepcopy
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.home_fixture_support import browser_store, home_routes_only, publish_menu, returning_listener, without_metadata_providers
from tests.store_fixture_support import (
    bounded_consumer_schema, file_consumer_store as file_backed_store,
    native_sql_calls, without_query_timing,
)
from tests.onboarding_support import publish_live_mix_inputs
from yt_playlist.repos import recommendation_impressions
from yt_playlist.web.app import create_app
from yt_playlist.rec.home_prepared import ROTATING_CARDS
from yt_playlist.web.routes.home_views import HomeViews
from yt_playlist.web.spotify_import import load_job, save_job
from yt_playlist.core.worker_coordinator import BACKGROUND


pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing',
                                    'composition_routes', 'without_metadata_providers')


@pytest.fixture(scope='module')
def _pristine_current_schema():
    # Composition consumes already installed SQL and completed menus. Keep
    # real revision guards and private readers for the metadata-update race.
    with bounded_consumer_schema((('house', 'House'), ('jazz', 'Jazz'))) as schema:
        yield schema


@pytest.fixture
def composition_routes(monkeypatch, home_routes_only):
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, home, setup

    # The import notice is part of this composition. Construct its actual
    # setup route together with Home, without unrelated feature routers.
    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [module.build(ctx)
        for module in (app_update, audio_vibes, home, setup)])


def client_for(store, *, now=1000):
    account = store.accounts.upsert_account('main', None, True)
    return TestClient(create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: now,
                                 background_work=False),
                      base_url='http://127.0.0.1')


@pytest.mark.parametrize('maintenance', [False, True])
def test_live_home_reads_metadata_changes_on_the_next_request(browser_store, maintenance):
    store = browser_store
    tracks = publish_live_mix_inputs(store)
    returning_listener(store, 'mixes', now=1000)
    track = next(track for track in tracks if track['video_id'].startswith('live-wheelhouse-'))
    previous_head = store.recommendations.pool('home', 'all', 'wheelhouse')
    with client_for(store) as client:
        store._evidence_maintenance = int(maintenance)
        first = client.get('/')
        assert first.status_code == 200
        assert track['title'] in client.get('/home/cards').text
        video = track['video_id']
        track_id = store.tracks.track_ids_for_videos([video])[video]
        store.tracks.set_track_title(track_id, 'Corrected title')
        following = client.get('/')
        assert following.status_code == 200
        cards = client.get('/home/cards').text
        assert 'Corrected title' in cards
        assert track['title'] not in cards
        assert store.recommendations.pool('home', 'all', 'wheelhouse') == previous_head


@pytest.mark.parametrize('background_commit', [False, True])
def test_home_reuses_version_memberships_within_each_response_during_evidence_maintenance(
        browser_store, monkeypatch, background_commit):
    from yt_playlist.repos import recording_versions

    store = browser_store
    publish_live_mix_inputs(store)
    returning_listener(store, 'mixes', now=1000)
    original = recording_versions.policy
    calls = []

    def policy(*args, **kwargs):
        calls.append(True)
        if background_commit:
            # Commit on the actual background owner while this response keeps
            # its pinned reader and the connection already passed to policy.
            client.app.state.ctx.work.start_worker(store.settings.set_setting,
                args=('background_test_cursor', str(len(calls)))).result(5)
        return original(*args, **kwargs)

    with client_for(store) as client:
        monkeypatch.setattr(recording_versions, 'policy', policy)
        store._evidence_maintenance = 1
        counts = []
        for _ in range(2):
            response = client.get('/?panel=directions&fragment=1')
            assert response.status_code == 200
            assert 'gen-card-body' in response.text
            counts.append(len(calls))
        assert counts == [1, 2]


def test_home_ignores_expired_tuning_before_coordinator_cleanup(browser_store):
    from yt_playlist.rec import mix_tuning

    store = browser_store
    publish_live_mix_inputs(store)
    returning_listener(store, 'mixes', now=1000)
    with mix_tuning.adjusting(store, 1000):
        store.rec_model.set_lean('genre:house', 1.5, 1000)
    assert store.rec_model.get_leans()
    with client_for(store, now=1000 + mix_tuning.TTL_S + 1) as client:
        response = client.get('/?panel=directions&fragment=1')
        assert response.status_code == 200
        assert response.context['tuning_active'] is False
        # A read ignores expired controls immediately. Scheduled maintenance
        # owns cleanup; navigation must not borrow the writer to perform it.
        assert store.rec_model.get_leans() == {'genre:house': 1.5}
        client.app.state.ctx.work.command(mix_tuning.expire, store, 1000 + mix_tuning.TTL_S + 1)
        assert store.rec_model.get_leans() == {}
        assert store.settings.get_setting(mix_tuning.UPDATED_AT_SETTING) is None


def test_failed_home_visit_does_not_advance_only_some_cards(file_backed_store, caplog):
    store = file_backed_store
    returning_listener(store, 'mixes', now=1000)
    store.conn.execute("CREATE TEMP TRIGGER interrupt_visit BEFORE INSERT ON recommendation_exposure_counts "
                       f"WHEN NEW.surface='{recommendation_impressions.CARD}' "
                       "BEGIN SELECT RAISE(ABORT,'Interrupted visit accounting'); END")
    with client_for(store) as client:
        assert client.get('/').status_code == 200
        assert client.get('/?panel=directions&fragment=1').status_code == 200
    assert 'Interrupted visit accounting' in caplog.text
    assert {card: store.rec_ledger.card_views(card) for card in ROTATING_CARDS} == {
        card: 0 for card in ROTATING_CARDS}
    assert not store.conn.in_transaction
    store.conn.execute('DROP TRIGGER interrupt_visit')
    with client_for(store) as client:
        assert client.get('/').status_code == 200
        assert client.get('/?panel=directions&fragment=1').status_code == 200
    assert {card: store.rec_ledger.card_views(card) for card in ROTATING_CARDS} == {
        card: int(card in ('wheelhouse', 'explore', 'comfort', 'fresh', 'cards')) for card in ROTATING_CARDS}


def test_prepared_albums_and_stories_arrive_when_their_tab_opens(
        file_backed_store, home_routes_only, without_metadata_providers):
    from tests.onboarding_support import publish_personal_album
    from yt_playlist.rec import album_choices, album_tuning, choice_evidence
    from yt_playlist.composition import into_recently

    store = file_backed_store
    client = client_for(store)
    # This composition check consumes completed albums/articles for a returning
    # listener. Model fitting and the first-use journey have their own owners.
    publish_personal_album(store, count=2)
    returning_listener(store, 'vibes', now=1000)
    song = {'key': 'album track|artist', 'video_id': 'album-track',
            'title': 'Album track', 'artist': 'Artist'}
    store.rec_proposals.put_proposals(into_recently.SURFACE, {
        'schema': into_recently.SCHEMA, 'built_at': 1000, 'cards': [
            {'kind': 'artist', 'subject': f'artist:Artist {index}',
             'display': f'Artist {index}', 'title': f'Artist {index}',
             'extract': 'A complete prepared article.', 'thumbnail': '/static/icon.png',
             'url': 'https://en.wikipedia.org/wiki/Jazz', 'color': '#4269aa',
             'seed': index, 'genre': 'Jazz', 'depth': 0, 'songs': [song]}
            for index in range(3)]}, 1000)
    from yt_playlist.library import onboarding_evidence
    onboarding_evidence.stories(store, 1000, store.rec_proposals.get_proposals(into_recently.SURFACE)['cards'])
    store.settings.set_setting('home_format', 'albums')
    with client:
        home = client.get('/')
        assert home.status_code == 200
        assert home.context['home_default_panel'] == 'album-choices'
        assert home.context['album_board'] is None
        assert 'data-home-skeleton' in home.text
        album_panel = client.get('/?panel=album-choices&fragment=1')
        assert album_panel.status_code == 200
        home_panel = home
        home = album_panel
        board = home.context['album_board']
        assert len(board['albums']) >= 2 and home.context['story_board'] is None
        assert 'id="home-album-choices"' in home.text
        assert 'aria-label="Into recently"' not in home.text
        recent = client.get('/?panel=recent&fragment=1')
        assert recent.status_code == 200
        assert len(recent.context['story_board']['groups']) == 3
        assert recent.context['album_board'] is None
        assert 'aria-label="Into recently"' in recent.text
        assert 'hx-trigger="home-area-open" hx-swap="innerHTML"' in home_panel.text.split(
            'data-dash="album-choices"', 1)[1].split('</section>', 1)[0]
        held = choice_evidence.opportunity(store, board['opportunity_id'])
        assert held['album_menu']['standing_defaults'] == album_tuning.defaults(store)
        ids = [album['browse_id'] for album in board['albums']]
        assert [option['id'] for option in held['options']] == ids
        # Existing fragment interactions reuse the same complete menu/context.
        fragment = client.get('/home/album-choices')
        assert fragment.status_code == 200
        assert fragment.context['opportunity_id'] == board['opportunity_id']
        assert [album['browse_id'] for album in fragment.context['albums']] == ids
        returning_listener(store, 'albums', now=1000)
        album_choices.set_feedback(store, ids[0], 'reject', 1000)
        following = client.get('/?panel=album-choices&fragment=1')
        assert ids[0] not in [album['browse_id'] for album in following.context['album_board']['albums']]
        assert following.context['album_board']['opportunity_id'] != board['opportunity_id']


def test_home_embeds_radio_display_metadata_without_serializing_frozen_model_inputs(file_backed_store, monkeypatch):
    from yt_playlist.web.radio_projection import home_view

    store = file_backed_store
    payload = publish_menu(store)
    returning_listener(store, 'mixes', now=1000)
    returning_listener(store, 'radio', now=1000)
    track = {**payload['menus'][0]['protos'][0]['tracks'][0], 'saved': True,
             'musical': {'observations': ['private-model-input'] * 2000},
             'serving_context': {'frozen': ['private-model-input'] * 2000}}
    bootstrap = {'state': {'active': False, 'playlist_id': 'saved-radio', 'position': 0,
        'history_count': 1, 'tracks': [track], 'history': [track],
        'directions': [{'id': 'stream', 'slot': 2, 'active': True, 'anchor': track,
                        'tracks': [track], 'decay_remaining': 2, 'decay_total': 3}],
        'tuning': {'comfort': .7, 'theme': .4, 'energy': .8}},
        'seeds': [track], 'seedMenu': 'seed-menu', 'playback': {'connected': False, 'now_playing': None}}
    before = deepcopy(bootstrap)
    expected = {key: value for key, value in track.items() if key not in ('musical', 'serving_context')}
    projected = home_view(bootstrap)
    assert projected['seeds'] == [expected]
    assert projected['state']['tracks'] == projected['state']['history'] == [expected]
    assert projected['state']['directions'] == [{**bootstrap['state']['directions'][0],
                                                'anchor': expected, 'tracks': [expected]}]
    assert projected['state']['tuning'] == bootstrap['state']['tuning']
    assert len(json.dumps(projected)) < len(json.dumps(bootstrap)) / 20
    projected['seeds'][0]['title'] = 'Only this display copy'
    assert bootstrap == before
    with client_for(store) as client:
        monkeypatch.setattr(client.app.state.ctx.radio, 'bootstrap', lambda **kwargs: bootstrap)
        mixes = client.get('/?panel=directions')
        assert mixes.status_code == 200 and 'seed-menu' not in mixes.text
        opening = client.get('/?panel=radio')
        assert opening.status_code == 200
        assert 'private-model-input' not in opening.text
        assert 'seed-menu' not in opening.text
        opening = client.get('/?panel=radio&fragment=1')
        assert opening.status_code == 200
        assert 'private-model-input' not in opening.text
        assert 'seed-menu' in opening.text
        assert 'saved-radio' in opening.text
        launch = client.get('/?radio_playlist=42')
        assert launch.status_code == 200
        assert launch.context['home_default_panel'] == 'radio'
        assert launch.context['radio_bootstrap'] is None
        assert 'panel=radio&amp;fragment=1&amp;radio_playlist=42' in launch.text
    assert bootstrap == before


@pytest.mark.parametrize('status', ['running', 'done', 'error'])
@pytest.mark.parametrize(('format', 'panel'), [
    ('mixes', 'directions'), ('albums', 'album-choices'), ('radio', 'radio'),
])
def test_pending_import_does_not_replace_the_chosen_home_destination(file_backed_store, status, format, panel):
    from tests.onboarding_support import publish_personal_album

    store = file_backed_store
    if format == 'albums':
        publish_personal_album(store, count=2)
    else:
        publish_live_mix_inputs(store)
    returning_listener(store, format, now=1000)
    store.settings.set_setting('home_format', format)
    client = client_for(store)
    previous = {'status': status, 'account_id': store.accounts.get_accounts()[0].id,
                'phase': 'import', 'started_at': 900, 'report': {}}
    with client:
        # Startup recovery owns stale pre-restart jobs. Supply this page's
        # current import after it drains, so navigation alone is under test.
        client.app.state.ctx.work.coordinator.call(lambda: None, priority=BACKGROUND)
        client.app.state.ctx.work.command(save_job, store, previous)
        opening = client.get('/')
        assert opening.status_code == 200
        assert opening.context['home_default_panel'] == panel
        assert opening.context['onboarding'] is False
        assert 'id="spotify-library-notice"' not in opening.text
        assert 'Needs attention' in opening.text
        notices = client.get('/?panel=notices&fragment=1')
        assert notices.status_code == 200
        assert 'id="spotify-library-notice"' in notices.text
        assert notices.context['home_default_panel'] == 'notices'
        assert load_job(store) == previous
        assert store.settings.get_setting('home_format') == format


@pytest.mark.parametrize('status', ['running', 'done', 'error'])
def test_pending_import_keeps_the_onboarding_map(file_backed_store, status):
    store = file_backed_store
    client = client_for(store)
    previous = {'status': status, 'account_id': store.accounts.get_accounts()[0].id,
                'phase': 'import', 'started_at': 900, 'report': {}}
    with client:
        client.app.state.ctx.work.coordinator.call(lambda: None, priority=BACKGROUND)
        client.app.state.ctx.work.command(save_job, store, previous)
        opening = client.get('/')
        assert opening.status_code == 200
        assert opening.context['onboarding'] is True
        assert opening.context['home_default_panel'] == 'unlocks'
        assert opening.context['growth']['nodes']
        assert 'id="onboarding-feed"' in opening.text
        assert load_job(store) == previous


@pytest.mark.parametrize('status', ['queued', 'running'])
def test_startup_recovers_interrupted_import_before_home_or_notice_reads(file_backed_store, monkeypatch, status):
    from yt_playlist.rec import account_growth

    store = file_backed_store
    tracks = publish_live_mix_inputs(store)
    track = next(track for track in tracks if track['video_id'].startswith('live-wheelhouse-'))
    returning_listener(store, 'mixes', now=1000)
    client = client_for(store)
    previous = {'status': status, 'account_id': store.accounts.get_accounts()[0].id, 'started_at': 900}
    save_job(store, previous)
    with client:
        client.app.state.ctx.work.coordinator.call(lambda: None, priority=BACKGROUND)
        recovered_job = load_job(store)
        assert recovered_job['status'] == 'error'
        assert recovered_job['started_at'] == 900
        assert recovered_job['finished_at'] == 1000
        opening = client.get('/')
        assert opening.status_code == 200
        assert 'Spotify import is running.' not in opening.text
        assert track['title'] in client.get('/home/cards').text
        assert load_job(store) == recovered_job
        notices = client.get('/?panel=notices&fragment=1')
        assert notices.status_code == 200
        assert 'Spotify import stopped.' in notices.text
        assert load_job(store) == recovered_job
        def full_growth(*args, **kwargs):
            pytest.fail('Import notice polling assembled the Home progress view')
        # The standalone poll must not build Home. The complete Home shell
        # legitimately reads saved progress to render its navigation.
        with monkeypatch.context() as polling:
            polling.setattr(account_growth, 'view', full_growth)
            recovered = client.get('/import/spotify-library/notice')
        assert recovered.status_code == 200
        assert 'Spotify import stopped.' in recovered.text
        assert load_job(store)['status'] == 'error'
        assert load_job(store)['started_at'] == 900
        assert load_job(store)['finished_at'] == 1000
        assert load_job(store) == recovered_job
        following = client.get('/')
        assert following.status_code == 200
        assert following.context['home_default_panel'] == 'directions'
        assert 'Spotify import stopped.' not in following.text
        reopened = client.get('/?panel=notices&fragment=1')
        assert reopened.status_code == 200
        assert 'Spotify import stopped.' in reopened.text
