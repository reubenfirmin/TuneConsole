"""Radio duration metadata stays attached to its exact source and recording."""
import pytest
from fastapi import FastAPI
from tests.template_support import web_templates
from fastapi.testclient import TestClient

from yt_playlist.controllers.playback_observations import verified_duration
from yt_playlist.web.routes import radio_session as radio_routes
from tests.radio_session_support import (
    uncontended_poc as poc, completed_radio_schema, completed_radio_store, play,
    wait_for_preparation,
)


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """The rendered playlist router has no application background lifecycle."""


def test_startup_prefers_known_duration_within_the_same_rotation_slot():
    from yt_playlist.rec.radio_startup import _pick_startup

    seed = {'key': 'seed', 'video_id': 'seed', 'artist': 'First', '_radio_rotation_slot': 'familiar'}
    unknown = {'key': 'unknown', 'video_id': 'unknown', 'artist': 'Second', '_radio_rotation': 'new'}
    known = {'key': 'known', 'video_id': 'known', 'artist': 'Third',
             '_radio_rotation': 'new', 'duration': 180}
    familiar = {'key': 'familiar', 'video_id': 'familiar', 'artist': 'Fourth',
                '_radio_rotation': 'familiar', 'duration': 180}
    assert _pick_startup([unknown, familiar, known], 1, [seed], bool, .5)[0]['video_id'] == 'known'
    assert _pick_startup([unknown, familiar], 1, [seed], bool, .5)[0]['video_id'] == 'unknown'


def test_initial_and_appended_catalog_times_survive_saved_queue_and_render(poc):
    c, _, _, _, pool = poc
    for video, duration in (('v1', 363), ('v4', 402)):
        c.ctx.store.tracks.learn_youtube_duration(video, duration, now=c.ctx.now_fn())
        next(track for track in pool if track['video_id'] == video)['duration'] = duration
    assert c.start()['ok']
    wait_for_preparation(c)
    assert c.status()['tracks'][0]['duration'] == 363
    play(c, 'v3')
    assert next(track for track in c.status()['tracks'] if track['video_id'] == 'v4')['duration'] == 402
    # GET /radio/playlist reads the catalog, not the in-memory candidate dict.
    c.ctx.templates = web_templates()
    app = FastAPI()
    app.include_router(radio_routes.build(c.ctx))
    play(c, 'v4')
    with TestClient(app) as client:
        response = client.get('/radio/playlist')
    assert response.status_code == 200
    assert '6:03' in response.text and '6:42' in response.text
    assert c.ctx.bridge.now_playing is None


def test_exact_duration_arriving_after_append_updates_catalog_and_session(poc):
    c, *_ = poc
    assert c.start()['ok']
    play(c, 'v3')
    session = c.session
    entries = c.recordings.entries(session)
    before = (session.position, session.furthest, session.transition, list(session.heard))
    c.ctx.store.tracks.learn_youtube_duration('v4', 214, now=c.ctx.now_fn())
    c.learn_duration('v4', 214)
    assert next(track for track in c.status()['tracks'] if track['video_id'] == 'v4')['duration'] == 214
    detail = c.ctx.store.charts.video_tracks_detail(['v4'])
    assert detail[0]['duration'] == 214
    assert (session.position, session.furthest, session.transition, session.heard) == before
    assert [(entry['occurrenceId'], entry['sourceId']) for entry in c.recordings.entries(session)] == [
        (entry['occurrenceId'], entry['sourceId']) for entry in entries]


def test_unknown_duration_does_not_block_growth_or_borrow_another_songs_time(poc):
    c, *_ = poc
    assert c.start()['ok']
    c.ctx.store.tracks.learn_youtube_duration('v1', 300, now=c.ctx.now_fn())
    c.learn_duration('v1', 300)
    play(c, 'v3')
    play(c, 'v3')
    tracks = c.status()['tracks']
    assert next(track for track in tracks if track['video_id'] == 'v4').get('duration') is None
    assert next(track for track in tracks if track['video_id'] == 'v1')['duration'] == 300
    assert len(tracks) >= c.session.position + 3


def test_same_queue_accepts_later_duration_without_resetting_playback(poc):
    c, remote, *_ = poc
    c.start()
    play(c, 'v1')
    session = c.session
    before = session.metadata_revision
    updated = [{**track, 'duration': 242} if track['video_id'] == 'v1' else track
               for track in session.tracks]
    session.accept_tracks(updated, c.ctx.now_fn())
    assert session.tracks[0]['duration'] == 242
    assert session.position == 0 and session.furthest == 0
    assert session.metadata_revision == before + 1


def test_player_duration_refreshes_radio_and_survives_an_old_history_snapshot(poc):
    c, remote, *_ = poc
    c.start()
    play(c, 'v1')
    session = c.session
    before = session.metadata_revision
    state = c.status()
    c.ctx.store.tracks.learn_youtube_duration('v1', 242, now=c.ctx.now_fn())
    c.learn_duration('v1', 242)
    assert session.tracks[0]['duration'] == 242
    assert session.position == 0 and session.furthest == 0
    assert session.metadata_revision == before + 1
    assert c.history_tracks(state)[0]['duration'] == 242
    c.learn_duration('v1', 242)
    assert session.metadata_revision == before + 1


@pytest.mark.parametrize('invalid', [None, '', 0, -1, True, 'nan', float('inf'), {}, 'bad'])
def test_bad_player_durations_cannot_become_exact_source_metadata(invalid):
    assert verified_duration({'videoId': 'exact', 'videoVerified': True,
                              'durationVideoId': 'exact', 'duration': invalid}) is None


@pytest.mark.parametrize('binding', [None, 'different'])
def test_player_duration_is_never_borrowed_from_another_video(binding):
    assert verified_duration({'videoId': 'exact', 'videoVerified': True,
                              'durationVideoId': binding, 'duration': 245}) is None


def test_verified_duration_belongs_to_the_exact_video():
    assert verified_duration({'videoId': 'exact', 'videoVerified': True,
                              'durationVideoId': 'exact', 'duration': 245}) == 245


def test_catalog_duration_survives_rendering_an_older_candidate_snapshot(poc):
    controller, *_ = poc
    assert controller.start()['ok']
    play(controller, 'v1')
    old = controller.status()
    controller.ctx.store.tracks.learn_youtube_duration('v1', 245, now=controller.ctx.now_fn())
    controller.learn_duration('v1', 245)
    assert controller.history_tracks(old)[0]['duration'] == 245
