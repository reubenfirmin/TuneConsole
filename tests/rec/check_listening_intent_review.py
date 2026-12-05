"""Independent acceptance checks for recording identity in listening totals."""
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from yt_playlist.rec import choice_evidence, search_choices
from yt_playlist.web.app import create_app


def search_copies(store):
    main = store.accounts.upsert_account('Main', None, True)
    for video in ('search-copy-one', 'search-copy-two'):
        store.tracks.upsert_track(video, 'Same song', 'Same artist',
                                  duration_s=180, available=True)
    recordings = [store.tracks.recording_for_source(video)
                  for video in ('search-copy-one', 'search-copy-two')]
    assert recordings[0] != recordings[1]
    offers = [search_choices.choose(store, recording, f'review-search-{index}', 100)
              for index, recording in enumerate(recordings)]
    remote = FakeClient()
    clock = [200]
    app = create_app(store, lambda: {main: remote}, now_fn=lambda: clock[0],
                     background_work=False)
    return app, recordings, offers, clock


def confirm_same_recording(store, recordings):
    store.tracks.associate_youtube_item('search-copy-one', recordings[1],
        source='review-fixture', evidence={'same_recording': True},
        now=210, same_recording=True)
    assert store.tracks.recording_for_source('search-copy-one') == recordings[1]
    assert store.tracks.recording_detail(recordings[0])['recording_id'] == recordings[1]


def test_liked_songs_count_canonical_recordings_after_source_matching(store):
    app, recordings, offers, _clock = search_copies(store)
    with TestClient(app, base_url='http://localhost') as client:
        for recording, offer in zip(recordings, offers):
            response = client.post(f'/track/recording/{recording}/rating',
                data={'status': 'LIKE', 'advance': 'false', 'listening_choice': offer})
            assert response.status_code == 200 and response.json()['ok']
        assert choice_evidence.compile_report(store, 205)['intent']['rows']['search']['liked'] == 2
        confirm_same_recording(store, recordings)
        row = choice_evidence.compile_report(store, 220)['intent']['rows']['search']
        assert row == {'chosen': 2, 'played': 0, 'liked': 1}


def test_a_search_heart_survives_matching_before_the_rating_action(store):
    app, recordings, offers, clock = search_copies(store)
    with TestClient(app, base_url='http://localhost') as client:
        confirm_same_recording(store, recordings)
        clock[0] = 220
        response = client.post(f'/track/recording/{recordings[0]}/rating',
            data={'status': 'LIKE', 'advance': 'false', 'listening_choice': offers[0]})
        assert response.status_code == 200 and response.json()['ok']
        assert client.get(f'/track/recording/{recordings[1]}/rating').json()['status'] == 'LIKE'
        row = choice_evidence.compile_report(store, 230)['intent']['rows']['search']
        assert row == {'chosen': 2, 'played': 0, 'liked': 1}
