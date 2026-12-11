"""Saved Radio offers and requested starts follow current video eligibility."""
from copy import deepcopy
from contextlib import closing
from tests.enrichment_support import complete_entries
from tests.derived_rating_support import seed_dislike
from tests.home_fixture_support import home_routes_only, without_metadata_providers
from tests.recommendation_support import mark_video_unavailable
from tests.store_fixture_support import bounded_consumer_schema, initialize_consumer, reuse_reporting_reader
from datetime import datetime, timezone
import json

import pytest

from tests.conftest import seed_catalog_track
from tests.test_onboarding_routes import _client
from yt_playlist.repos import catalog_writes as catalog
from yt_playlist.composition.store import Store
from yt_playlist.rec import account_growth, rec_params
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_startup import eligible_seeds, starter_tracks


pytestmark = pytest.mark.usefixtures('home_routes_only', 'without_metadata_providers')


@pytest.fixture(scope='module')
def eligibility_schema():
    # Eligibility consumes current catalog rows; schema and vocabulary curation
    # have independent admission/upgrade owners.
    with bounded_consumer_schema((('jazz', 'Jazz'), ('rock', 'Rock'))) as schema:
        yield schema


@pytest.fixture
def store(tmp_path, eligibility_schema, monkeypatch):
    database = Store(tmp_path / 'radio-eligibility.db')
    with closing(database.conn):
        initialize_consumer(database, eligibility_schema)
        database.conn.execute('PRAGMA wal_autocheckpoint=0')
        with reuse_reporting_reader(database, monkeypatch):
            yield database


def seeds(store):
    rec_params.set_param(store, 'max_track_minutes', 5)
    tracks = []
    for index in range(4):
        track = {'key': f'current radio {index}|artist {index}', 'video_id': f'current-radio-{index}',
                 'title': f'Current Radio {index}', 'artist': f'Artist {index}',
                 'duration': 180, 'genre': 'Jazz', 'option_id': f'original-choice-{index}'}
        seed_catalog_track(store, track['key'], track['title'], track['artist'],
                           video_id=track['video_id'], duration_s=180, genre='Jazz')
        tracks.append(track)
    return tracks


def invalidate(store, tracks, condition):
    with store.conn:
        for track in tracks:
            if condition == 'unavailable':
                mark_video_unavailable(store, track['video_id'], now=1000)
            elif condition == 'overlong':
                entry = store.tracks.track_detail(track['video_id'])['id']
                catalog.choose_field(store.conn, entry, 'duration_s', 9000)
            elif condition == 'feedback':
                seed_dislike(store, track['key'], until=None, now=1000)
            elif condition == 'artist':
                store.rec_model.record_feedback('for_you', 'artist:' + track['artist'], 'mute', now=1000)
            elif condition == 'genre':
                store.rec_model.set_weight('genre:' + store.genres.feature_axes(['Jazz'])['Jazz'][0], 0, lo=0, now=1000)
            elif condition == 'session genre':
                store.rec_model.set_session_weight('genre:jazz', 0, lo=0, now=1000)
            elif condition == 'identity':
                track['key'] = 'missing|source identity'


@pytest.mark.parametrize('condition', ['unavailable', 'overlong'])
def test_cached_radio_offer_filters_current_seeds_without_revoking_earned_access(store, condition):
    # Completed preparation is controlled evidence. Current source eligibility
    # remains real and must change the requested seeds without erasing unlocks.
    store.onboarding_progress.record(1000, usable=(
        'first', 'foundation', 'albums', 'discover', 'listening', 'radio', 'tv'))
    _, client = _client(store)
    tracks = seeds(store)
    # First sounds remains playable when every old offer becomes ineligible.
    # Its admission must not accidentally become the reason Radio is blocked.
    seed_catalog_track(store, 'keeper|artist', 'Keeper', 'Artist', video_id='keeper', duration_s=180)
    videos = ['keeper', *(track['video_id'] for track in tracks)]
    complete_entries(store, list(store.tracks.track_ids_for_videos(videos).values()), 1000)
    offer = {'menu_id': 'original-radio-menu', 'tracks': tracks}
    encoded = json.dumps(offer)
    store.settings.set_setting('radio_seed_offer', encoded)
    controller = client.app.state.ctx.radio
    initial = client.get('/home/growth').json()
    assert initial['ready_formats']['radio'] and initial['ready_areas']['tv']
    assert len(controller.bootstrap()['seeds']) == 4
    invalidate(store, tracks[:1], condition)
    assert len(controller.bootstrap()['seeds']) == 3
    assert client.get('/home/growth').json()['ready_formats']['radio']
    invalidate(store, tracks, condition)
    state = client.get('/home/growth').json()
    direct = account_growth.view(store, 1000)
    node = next(node for node in state['nodes'] if node['id'] == 'radio')
    assert node['unlocked'] and state['ready_formats']['radio']
    assert direct['ready_formats']['radio']
    assert state['ready_areas']['tv'] and direct['ready_areas']['tv']
    assert controller.bootstrap()['seeds'] == []
    assert controller.bootstrap()['seedMenu'] == offer['menu_id']
    assert store.settings.get_setting('radio_seed_offer') == encoded


@pytest.mark.parametrize('condition', ['feedback', 'artist', 'genre', 'session genre', 'identity'])
def test_cached_radio_offer_applies_current_exclusions_and_requires_source_identity(store, condition):
    tracks = seeds(store)
    original = deepcopy(tracks)
    assert [track['option_id'] for track in eligible_seeds(store, tracks, 1000)] == [track['option_id'] for track in tracks]
    invalidate(store, tracks, condition)
    assert not eligible_seeds(store, tracks, 1000)
    if condition != 'identity':
        assert tracks == original


@pytest.mark.parametrize('evidence', ['radio_start', 'generated_play', 'calendar', 'adopted', 'unknown'])
def test_cached_offer_refreshes_novelty_without_replacing_issued_choices(store, evidence):
    tracks = seeds(store)
    account = store.accounts.upsert_account('listener', None, True)
    for track in tracks:
        assert store.tracks.remove_song_library_membership(track['video_id'])
    candidates = RadioCandidates(store, 1000)
    offered = [{**track, '_radio_fresh': True, '_radio_rotation': 'new'} for track in tracks]
    candidates.retain(offered)
    assert all(track['_radio_fresh'] for track in offered)
    first = tracks[0]
    if evidence == 'radio_start':
        store.rec_ledger.record_recommendation_outcomes('radio-start', 'start', [tracks[0]['key']], 1001, generated=True)
    elif evidence == 'generated_play':
        store.history.record_play_event(account, first['key'], first['video_id'], 1001, context_choice=True)
    elif evidence == 'calendar':
        entry = store.tracks.track_detail(first['video_id'])
        day = '2026-11-10'
        store.history.repository.record_days(account, 1001, [
            (first['key'], None, entry['recording_id'], day, day, 'fixture')], 'UTC')
    elif evidence == 'adopted':
        entry = store.tracks.track_detail(first['video_id'])
        store.tracks.repository.add_library_membership(entry['id'], 1001)
    else:
        offered[0]['key'] = 'missing-current-identity'
    try:
        if evidence == 'unknown':
            candidates.retain(offered)
            assert not offered[0]['_radio_fresh']
        else:
            assert candidates.refresh_metadata(offered)
            current = eligible_seeds(store, offered, 1002)
            assert [t['option_id'] for t in current] == [t['option_id'] for t in offered]
            assert [t['video_id'] for t in current] == [t['video_id'] for t in offered]
            expected = 'unplayed' if evidence == 'adopted' else 'familiar'
            assert offered[0]['_radio_rotation'] == current[0]['_radio_rotation'] == expected
            assert not offered[0]['_radio_fresh'] and not current[0]['_radio_fresh']
            assert all(t['_radio_fresh'] for t in current[1:])
            # No new evidence or enrichment: a repeated metadata refresh must
            # leave the issued choices and their current novelty alone.
            assert not candidates.refresh_metadata(offered)
    finally:
        candidates.close()


@pytest.mark.parametrize('condition', ['eligible', 'unavailable', 'overlong', 'replayed'])
@pytest.mark.parametrize('cached', [False, True])
def test_requested_seed_rechecks_current_eligibility_even_when_already_loaded(store, monkeypatch, condition, cached):
    from fastapi.testclient import TestClient
    from yt_playlist.web.app import create_app
    from yt_playlist.web import radio_recording_playback

    identity = store.accounts.upsert_account('Main', None, True)
    tracks = seeds(store)
    candidates = RadioCandidates(store, 1000)
    try:
        if not cached:
            candidates.by_video.pop(tracks[0]['video_id'], None)
        if condition == 'replayed':
            store.history.import_listening_events(identity, [
                (tracks[0]['key'], tracks[0]['video_id'], 1000 - days * 86400) for days in (1, 2)
            ], source_timezone='UTC')
        elif condition != 'eligible':
            invalidate(store, tracks[:1], condition)
        # A loaded model may retain old source metadata. The installed launch
        # still reads the selected recording's current source eligibility and
        # saves it through ordinary MusicAPI, without native adoption.
        monkeypatch.setattr(radio_recording_playback, 'RadioCandidates', lambda *a, **kw: candidates)
        app = create_app(store, dict, now_fn=lambda: 1000, background_work=False)
        with TestClient(app, base_url='http://localhost'):
            radio = app.state.ctx.radio
            launched = radio.work.start_worker(
                lambda: radio.recordings.start(video_id=tracks[0]['video_id']), worker='radio_launch')
            if condition in ('eligible', 'replayed'):
                session = launched.result(timeout=10)
                assert session.tracks[0]['video_id'] == tracks[0]['video_id']
                assert radio.recordings.entries(session)[0]['recordingId'] == session.tracks[0]['recording_id']
                assert store.playlists.device_playlist(session.local_id)['entries']
                session.candidates.close()
            else:
                with pytest.raises(ValueError, match='currently playable'):
                    launched.result(timeout=10)
    finally:
        candidates.close()


def test_replayed_recordings_rest_in_fresh_and_saved_offers_but_remain_explicitly_playable(store):
    tracks = seeds(store)
    account = store.accounts.upsert_account('listener', None, True)
    now = datetime(2026, 12, 3, 12, tzinfo=timezone.utc).timestamp()
    assert {row['key'] for row in starter_tracks(store, now)[0]} == {row['key'] for row in tracks}
    store.history.import_listening_events(account, [
        (tracks[0]['key'], tracks[0]['video_id'], now - 86400),
        (tracks[0]['key'], tracks[0]['video_id'], now - 3 * 86400),
        (tracks[1]['key'], tracks[1]['video_id'], now - 86400),
        *[(tracks[2]['key'], tracks[2]['video_id'], now - days * 86400) for days in range(8, 28)],
    ], source_timezone='UTC')
    store.rec_ledger.record_recommendation_outcomes('only-launched', 'start', [tracks[3]['key']],
                                                  now - 3600, generated=True)

    expected = [track['key'] for track in tracks[1:]]
    assert {row['key'] for row in starter_tracks(store, now)[0]} == set(expected)
    current = eligible_seeds(store, tracks, now, automatic=True)
    assert [row['key'] for row in current] == expected
    assert [row['option_id'] for row in current] == [track['option_id'] for track in tracks[1:]]
    assert len(eligible_seeds(store, tracks, now)) == 4

    # Further actual listening invalidates an already issued card too. Merely
    # launching the fourth song has not removed it from suggestions.
    store.history.record_play_event(account, tracks[1]['key'], tracks[1]['video_id'], now - 3600,
                                    source_timezone='UTC', context_choice=True)
    assert [row['key'] for row in eligible_seeds(store, tracks, now, automatic=True)] == expected[1:]
    assert {row['key'] for row in starter_tracks(store, now)[0]} == set(expected[1:])
    assert len(eligible_seeds(store, tracks, now + 7 * 86400, automatic=True)) == 4


def test_seed_rest_uses_dated_evidence_without_counting_duplicate_observations_as_replays(store):
    tracks = seeds(store)
    account = store.accounts.upsert_account('listener', None, True)
    now = datetime(2026, 12, 3, 12, tzinfo=timezone.utc).timestamp()
    first = tracks[0]
    recording = store.tracks.track_detail(first['video_id'])['recording_id']

    def observe(day, source):
        store.history.repository.record_days(account, now, [
            (first['key'], None, recording, day, day, source)], 'UTC')

    observe('2026-12-02', 'ytm-sync')
    observe('2026-12-02', 'takeout')
    store.history.import_listening_events(account, [
        (first['key'], first['video_id'], now - 86400)], source_timezone='UTC')
    counts = store.radio_catalog.seed_listening_counts([first['key']], now, days=7)
    assert counts == {first['key']: 1}
    assert len(eligible_seeds(store, tracks, now, automatic=True)) == 4

    observe('2026-12-01', 'ytm-sync')
    observe('2026-12-01', 'takeout')
    observe('2026-11-01', 'ytm-sync')
    observe('2026-12-04', 'ytm-sync')
    assert store.radio_catalog.seed_listening_counts([first['key']], now, days=7) == {first['key']: 2}
    assert [row['key'] for row in eligible_seeds(store, tracks, now, automatic=True)] == [
        track['key'] for track in tracks[1:]]


def test_seed_rest_respects_each_observations_calendar_and_exact_rolling_cutoff(store):
    tracks = seeds(store)
    account = store.accounts.upsert_account('listener', None, True)
    now = datetime(2026, 12, 3, 0, 30, tzinfo=timezone.utc).timestamp()
    first, second, third, _ = tracks
    recording = store.tracks.track_detail(first['video_id'])['recording_id']
    store.history.repository.record_days(account, now, [
        (first['key'], None, recording, day, day, 'ytm-sync')
        for day in ('2026-11-25', '2026-11-26', '2026-12-02', '2026-12-03')], 'America/Costa_Rica')
    store.history.import_listening_events(account, [
        (second['key'], second['video_id'], now - 8 * 86400),
        (second['key'], second['video_id'], now - 7 * 86400),
        (third['key'], third['video_id'], now + 3600),
    ], source_timezone='UTC')
    assert store.radio_catalog.seed_listening_counts((track['key'] for track in tracks), now, days=7) == {
        first['key']: 2, second['key']: 1}


def test_saved_offer_rechecks_listening_through_bootstrap_and_http(store, monkeypatch):
    from yt_playlist.web.routes import radio_session

    _, client = _client(store)
    client.app.include_router(radio_session.build(client.app.state.ctx))
    tracks = seeds(store)
    now = datetime(2026, 12, 3, 12, tzinfo=timezone.utc).timestamp()
    controller = client.app.state.ctx.radio
    monkeypatch.setattr(controller.ctx, 'now_fn', lambda: now)
    offer = {'menu_id': 'original-radio-menu', 'tracks': tracks}
    store.settings.set_setting('radio_seed_offer', json.dumps(offer))
    assert len(controller.bootstrap()['seeds']) == 4
    account = store.accounts.upsert_account('listener', None, False)
    store.history.import_listening_events(account, [
        (tracks[0]['key'], tracks[0]['video_id'], now - days * 86400) for days in (1, 2)
    ], source_timezone='UTC')
    expected = [track['key'] for track in tracks[1:]]
    assert [row['key'] for row in controller.bootstrap()['seeds']] == expected
    response = client.get('/radio/seeds')
    assert response.status_code == 200
    refreshed = response.json()
    assert refreshed['menu_id'] == offer['menu_id']
    assert [row['key'] for row in refreshed['tracks']] == expected
    assert [row['option_id'] for row in refreshed['tracks']] == [track['option_id'] for track in tracks[1:]]
    assert json.loads(store.settings.get_setting('radio_seed_offer')) == offer
