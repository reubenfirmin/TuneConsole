"""Discovery expiry follows actual exposure across playback and recommendation views."""
from types import SimpleNamespace
import time
from uuid import uuid4
import json

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.web.test_recording_ratings import identified_local
from yt_playlist.composition import playback_feedback
from yt_playlist.library import live_plays
from yt_playlist.web.app import create_app


def wait_feedback(store):
    deadline = time.monotonic() + 5
    while store.playback_feedback.pending() and time.monotonic() < deadline:
        if not playback_feedback.drain(store, limit=128):
            time.sleep(0.01)
    assert not store.playback_feedback.pending()


def discovery_track(store, video='discovery-song', title='New song'):
    key = store.discovery.upsert_discovered_track(
        title.lower() + '|artist', video, title, 'Artist', '', None, None, None, 'discovery', 10)
    return key, store.tracks.recording_for_source(video)


def presentation(store, recording):
    return dict(store.conn.execute('SELECT discovery_first_shown,discovery_last_shown,discovery_offered_count '
                                   'FROM recordings WHERE id=?', (recording,)).fetchone())


@pytest.mark.parametrize('playlist,generated', [(None, False), ('on-air', True), ('fresh-mix', True)])
def test_confirmed_play_is_counted_as_a_play_not_a_recommendation(store, playlist, generated):
    store.accounts.upsert_account('Main', None, True)
    key, recording = discovery_track(store)
    body = {'title': 'New song', 'artist': 'Artist', 'videoId': 'discovery-song',
            'brandKnown': True, 'brandId': '', 'playlist': playlist,
            'generatedSelection': generated, 'videoVerified': True, 'outputReady': True,
            'listeningId': 'document-listen-1'}
    ctx = SimpleNamespace(store=store)
    live_plays.handle_play_event(ctx, body, 100)
    live_plays.handle_play_event(ctx, body, 120)
    wait_feedback(store)
    assert presentation(store, recording) == {
        'discovery_first_shown': 100, 'discovery_last_shown': 100, 'discovery_offered_count': 0}
    assert store.discovery.discovery_track_view(120, 30)[0]['plays'] == 1
    store.discovery.record_discovery_impressions('track', [key], 'later-visible-view', 200)
    assert presentation(store, recording) == {
        'discovery_first_shown': 100, 'discovery_last_shown': 200, 'discovery_offered_count': 1}
    assert store.discovery.discovery_track_view(200, 30)[0]['gc_at'] == 100 + 30 * 86400


@pytest.mark.parametrize('override', [
    {'paused': True}, {'muted': True}, {'tabMuted': True}, {'volume': 0},
    {'brandKnown': False}, {'brandId': 'unrecognized'},
])
def test_rejected_playback_is_not_a_presentation(store, override):
    store.accounts.upsert_account('Main', None, True)
    _, recording = discovery_track(store)
    body = {'title': 'New song', 'artist': 'Artist', 'videoId': 'discovery-song',
            'brandKnown': True, 'brandId': '', **override}
    assert not live_plays.handle_play_event(SimpleNamespace(store=store), body, 100)
    assert presentation(store, recording)['discovery_first_shown'] is None


def test_history_import_does_not_claim_a_presentation_and_live_merge_does(store):
    account = store.accounts.upsert_account('Main', None, True)
    key, recording = discovery_track(store)
    store.history.import_play_events(account, [(key, 'discovery-song', 100)])
    assert presentation(store, recording)['discovery_first_shown'] is None
    store.history.record_play_event(account, key, 'discovery-song', 100)
    store.history.record_play_event(account, key, 'discovery-song', 101)
    assert presentation(store, recording) == {
        'discovery_first_shown': 100, 'discovery_last_shown': 100, 'discovery_offered_count': 0}
    assert store.discovery.discovery_track_view(101, 30)[0]['plays'] == 1


def test_confirmed_source_cannot_present_a_different_recording_with_the_same_title(store):
    account = store.accounts.upsert_account('Main', None, True)
    key, recording = discovery_track(store)
    _, other = discovery_track(store, 'another-song', 'Different recording')
    store.history.record_play_event(account, key, 'another-song', 100)
    assert presentation(store, recording)['discovery_first_shown'] is None
    assert presentation(store, other)['discovery_first_shown'] == 100


def test_listen_and_presentation_roll_back_together_before_a_retry(store, monkeypatch):
    account = store.accounts.upsert_account('Main', None, True)
    key, recording = discovery_track(store)
    record = store.discovery.record_track_played

    def interrupted(*args):
        record(*args)
        raise RuntimeError('Interrupted presentation transaction')

    monkeypatch.setattr(store.discovery, 'record_track_played', interrupted)
    with pytest.raises(RuntimeError, match='Interrupted presentation'):
        store.history.record_play_event(account, key, 'discovery-song', 100)
    assert presentation(store, recording)['discovery_first_shown'] is None
    assert store.conn.execute('SELECT count(*) FROM play_events').fetchone()[0] == 0
    monkeypatch.setattr(store.discovery, 'record_track_played', record)
    store.history.record_play_event(account, key, 'discovery-song', 100)
    assert presentation(store, recording) == {
        'discovery_first_shown': 100, 'discovery_last_shown': 100, 'discovery_offered_count': 0}


@pytest.mark.parametrize('surface', [None, 'home-discover', 'playlist',
                                    'on-air-starter', 'on-air-stream'])
def test_visible_recording_endpoint_persists_and_logs_exact_subject_once(store, caplog, surface):
    _, recording = discovery_track(store)
    account = store.accounts.upsert_account('Main', None, True)
    app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 100, background_work=False)
    payload = {'kind': 'track', 'recording_ids': [recording, recording, 999999], 'view_id': str(uuid4()),
               'offer_id': 'on-air-stream:one'}
    if surface is not None:
        payload['surface'] = surface
    with TestClient(app, base_url='http://localhost') as client, caplog.at_level('INFO'):
        assert client.post('/discovery/impressions', json=payload).status_code == 204
        assert client.post('/discovery/impressions', json=payload).status_code == 204
        assert client.post('/discovery/impressions', json={**payload, 'view_id': str(uuid4())}).status_code == 204
        wait_feedback(store)
    assert presentation(store, recording)['discovery_offered_count'] == 1
    assert f'view={payload["view_id"]}' in caplog.text
    assert f'surface={surface}' in caplog.text
    assert 'added=1' in caplog.text and 'added=0' in caplog.text


def test_local_listen_uses_the_same_presentation_and_retains_its_original_clock(store, tmp_path, monkeypatch):
    from yt_playlist.library.local_music import LocalMusic

    monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
    recording = identified_local(store, tmp_path)
    entry = store.conn.execute('SELECT id FROM track_sources WHERE local_id=?', ('local-song',)).fetchone()[0]
    store.discovery.repository.add_track_membership(recording, entry, 20)
    now = [100]
    app = create_app(store, dict, now_fn=lambda: now[0], background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        track = app.state.local_music.catalog['tracks']['local-song']
        payload = {'capture': str(uuid4()), 'recording': track['recordingReference'],
                   'audible': 32, 'timezone': 'UTC'}
        url = '/playback/local-listen/local-song'
        assert client.post(url, json={**payload, 'audible': 1}).status_code == 409
        assert presentation(store, recording)['discovery_first_shown'] is None
        assert client.post(url, json=payload).status_code == 204
        wait_feedback(store)
        now[0] = 200
        assert client.post(url, json=payload).status_code == 204
        wait_feedback(store)
    assert presentation(store, recording) == {
        'discovery_first_shown': 100, 'discovery_last_shown': 100, 'discovery_offered_count': 0}
    assert store.discovery.discovery_track_view(200, 30)[0]['plays'] == 1


def test_on_air_preview_playback_and_history_count_one_recommendation(store):
    account = store.accounts.upsert_account('Main', None, True)
    key, recording = discovery_track(store)
    app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 200, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        payload = {'kind': 'track', 'recording_ids': [recording], 'view_id': str(uuid4()),
                   'surface': 'on-air-stream', 'offer_id': 'on-air-stream:one'}
        assert client.post('/discovery/impressions', json=payload).status_code == 204
        wait_feedback(store)
        store.history.record_play_event(account, key, 'discovery-song', 300,
                                        playlist_ytm_id='on-air', context_choice=True)
        assert client.post('/discovery/impressions', json={
            **payload, 'view_id': str(uuid4()), 'surface': 'on-air-history'}).status_code == 422
    assert presentation(store, recording) == {
        'discovery_first_shown': 200, 'discovery_last_shown': 300, 'discovery_offered_count': 1}
    row = store.discovery.discovery_track_view(400, 30)[0]
    assert row['plays'] == row['offered_count'] == 1
    assert row['gc_at'] == 200 + 30 * 86400


@pytest.mark.parametrize('surface', ['on-air-history', 'mix-tape-card'])
def test_non_recommendation_surfaces_do_not_start_discovery_expiry(store, surface):
    account = store.accounts.upsert_account('Main', None, True)
    _, recording = discovery_track(store)
    app = create_app(store, lambda: {account: FakeClient()}, now_fn=lambda: 100, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/discovery/impressions', json={
            'kind': 'track', 'recording_ids': [recording], 'view_id': str(uuid4()),
            'surface': surface, 'offer_id': 'not-a-recommendation'}).status_code == 422
    assert presentation(store, recording) == {
        'discovery_first_shown': None, 'discovery_last_shown': None, 'discovery_offered_count': 0}


def test_same_offer_survives_page_changes_but_a_new_offer_can_count_again(store):
    _, recording = discovery_track(store)
    now = [100]
    app = create_app(store, dict, now_fn=lambda: now[0], background_work=False)
    payload = {'kind': 'track', 'recording_ids': [recording], 'surface': 'on-air-stream',
               'view_id': str(uuid4()), 'offer_id': 'on-air-stream:first'}
    with TestClient(app, base_url='http://localhost') as client:
        assert client.post('/discovery/impressions', json=payload).status_code == 204
        wait_feedback(store)
        now[0] = 200
        assert client.post('/discovery/impressions', json={**payload, 'view_id': str(uuid4())}).status_code == 204
        wait_feedback(store)
        assert presentation(store, recording) == {
            'discovery_first_shown': 100, 'discovery_last_shown': 100, 'discovery_offered_count': 1}
        # A stream replacement offers the song anew even on the same page.
        assert client.post('/discovery/impressions', json={
            **payload, 'offer_id': 'on-air-stream:replacement'}).status_code == 204
        wait_feedback(store)
        assert presentation(store, recording) == {
            'discovery_first_shown': 100, 'discovery_last_shown': 200, 'discovery_offered_count': 2}
        assert client.post('/discovery/impressions', json={
            key: value for key, value in payload.items() if key != 'offer_id'}).status_code == 422
    assert store.discovery.discovery_track_view(200, 30)[0]['gc_at'] == 100 + 30 * 86400


def test_count_upgrade_preserves_exposure_and_removes_only_known_playback_counts(tmp_path, monkeypatch):
    from contextlib import closing
    from tests.genre_catalog_support import bound_catalog
    from yt_playlist.composition.store import Store
    from yt_playlist.core.migrations import (
        discovery_exposure_cutover,
        discovery_shown_counts,
        migrate,
        regular,
        schema_bootstrap,
    )

    bound_catalog(monkeypatch)
    boundary = next(
        i for i, change in enumerate(regular.CHANGES)
        if change.name == discovery_exposure_cutover.NAME
    )
    path = tmp_path / 'state.db'
    store = Store(path)
    with closing(store.conn) as conn:
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.0)
        with monkeypatch.context() as prior:
            prior.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, clock=lambda: 1.0)
        entry = conn.execute(
            "INSERT INTO recordings(identity_key,title,artist,provisional) VALUES ('new song|artist','New song','Artist',0)"
        ).lastrowid
        source_id = conn.execute(
            "INSERT INTO track_sources(recording_id,video_id,title,artist,source_type) "
            "VALUES (?,'discovery-song','New song','Artist','youtube')",
            (entry,),
        ).lastrowid
        views = json.dumps({'browser-view': 100, 'play:123': 200, 'play:124': 300})
        conn.execute(
            'UPDATE recordings SET discovery_entry_id=?,discovery_found_at=10,discovery_views=?,discovery_offered_count=3,'
            'discovery_first_shown=100,discovery_last_shown=300 WHERE id=?',
            (source_id, views, entry),
        )
        discovery_shown_counts.install(conn, None)
        assert presentation(store, entry) == {
            'discovery_first_shown': 100, 'discovery_last_shown': 300, 'discovery_offered_count': 1}
        assert conn.execute('SELECT discovery_views FROM recordings WHERE id=?', (entry,)).fetchone()[0] == views
        conn.commit()
        store.init_schema()
        assert presentation(store, entry) == {
            'discovery_first_shown': 100, 'discovery_last_shown': 300, 'discovery_offered_count': 1}
        assert dict(conn.execute(
            "SELECT view_id,shown_at FROM discovery_impressions WHERE kind='track' AND subject_id=?",
            (entry,),
        )) == {'browser-view': 100.0, 'play:123': 200.0, 'play:124': 300.0}
