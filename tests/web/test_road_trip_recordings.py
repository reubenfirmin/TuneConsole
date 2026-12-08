"""Road Trip build, replacement and Save use recording identity across sources."""
import pytest

from tests.web.test_road_trip_routes import _app, _recipe, road_trip_http
from yt_playlist.library.local_music import file_revision
from yt_playlist.composition.road_trip_composition import transitions
from yt_playlist.rec import road_trip_candidates as candidates


REFERENCE = 'b6e98506-5896-47ba-8a99-af2dd8cebb18'


@pytest.fixture
def mixed_sources(store, tmp_path, monkeypatch, road_trip_http):
    path = tmp_path / 'Song.mp3'
    path.write_bytes(b'catalog fixture; playback is outside these selection checks')
    store.tracks.publish_local_music({
        'folders': {str(tmp_path): {'available': True}},
        'files': {'local-song': {
            'root': str(tmp_path), 'file': path.name, 'revision': file_revision(path.stat()),
            'title': 'Song', 'artist': 'Artist', 'duration': 180, 'tagged': True,
            'identification': {'verified': True, 'recording_id': REFERENCE,
                               'title': 'Song', 'artist': 'Artist'},
        }},
    }, 1)
    store.tracks.upsert_track('abcdefghijk', 'Song', 'Artist', duration_s=180, available=True)
    before = store.tracks.track_detail('abcdefghijk')
    store.tracks.edit_recording_relationships('abcdefghijk', 'confirm_musicbrainz_recording',
        now=2, reference=REFERENCE, candidate=None, expected_recording=before['recording_id'])
    recording = store.tracks.recording_for_source('local-song')
    assert recording == store.tracks.recording_for_source('abcdefghijk')
    library = store.rec_query.library_songs()
    assert len(library) == 1 and library[0]['local_id'] == 'local-song'
    passenger = [{'video_id': 'abcdefghijk', 'title': 'Song', 'artist': 'Artist', 'album': '',
                  'thumbnail': None, 'duration': 180, 'genre': ''}]
    monkeypatch.setattr(candidates, 'artist_genre', lambda *_: None)
    monkeypatch.setattr(candidates, 'genre_artists', lambda *_, **__: [])
    monkeypatch.setattr(candidates, '_facts', lambda *_: {'duration': 180, 'year': 2000, 'popularity': 500})
    monkeypatch.setattr(candidates, 'other_input_songs', lambda *_, **__: (list(passenger), []))
    client, _ = _app(store, monkeypatch=monkeypatch)
    recipe_id = _recipe(store, artists=['Artist'], own_pct=50, target_minutes=15)
    return client, recipe_id, recording, passenger


def build(store, client, recipe):
    assert client.post(f'/road_trip/recipes/{recipe}/build').status_code == 200
    state = store.road_trip.get_road_trip_draft(recipe)
    assert state['building'] is False
    return state


def save(store, client, recipe, state):
    response = client.post(f'/road_trip/draft/{recipe}/save', data={
        'draft_revision': state['revision'],
        'membership_revision': state['version_policy']['membership_revision'],
    })
    assert response.status_code == 200
    assert "Couldn't save" not in response.text
    saved = store.road_trip.get_road_trip_recipe(recipe)['last_playlist_id']
    assert saved is not None
    return store.charts.playlist_tracks_detail(int(saved.split(':')[1]))


def test_confirmed_local_youtube_pair_builds_and_saves_once(store, mixed_sources):
    client, recipe, recording, _ = mixed_sources
    state = build(store, client, recipe)

    assert len(state['picked']) == 1
    assert state['picked'][0]['local_id'] == 'local-song'
    assert state['stats']['own_count'] == 1
    assert state['stats']['their_count'] == 0
    assert state['stats']['minutes'] == 3
    entries = save(store, client, recipe, state)
    assert len(entries) == 1
    assert entries[0]['recording_id'] == recording


def test_distinct_passenger_recording_is_kept_and_saved(store, mixed_sources):
    client, recipe, recording, passenger = mixed_sources
    passenger[:] = [{**passenger[0], 'video_id': 'lmnopqrstuv', 'title': 'Another Song'}]
    state = build(store, client, recipe)

    assert len(state['picked']) == 2
    entries = save(store, client, recipe, state)
    assert len(entries) == 2
    assert len({row['recording_id'] for row in entries}) == 2
    assert recording in {row['recording_id'] for row in entries}


def test_replacing_passenger_cannot_add_another_copy_of_selected_local_recording(store, mixed_sources):
    client, recipe, _, passenger = mixed_sources
    passenger.append({**passenger[0], 'video_id': 'lmnopqrstuv', 'title': 'Another Song'})
    state = build(store, client, recipe)
    assert len(state['picked']) == 2
    index = next(i for i, row in enumerate(state['picked']) if row['source'] == 'theirs')

    assert client.post(f'/road_trip/draft/{recipe}/slot/{index}').status_code == 200

    state = store.road_trip.get_road_trip_draft(recipe)
    assert len(state['picked']) == 1
    assert state['picked'][0]['local_id'] == 'local-song'
    assert len(save(store, client, recipe, state)) == 1


def test_current_recording_links_are_used_for_redraw(store, mixed_sources):
    client, recipe, recording, passenger = mixed_sources
    passenger[:] = [{**passenger[0], 'video_id': 'lmnopqrstuv', 'title': 'Another Song'}]
    store.tracks.upsert_track('lmnopqrstuv', 'Another Song', 'Artist', duration_s=180, library=False)
    state = build(store, client, recipe)
    assert len(state['picked']) == 2
    before = store.tracks.track_detail('lmnopqrstuv')
    store.tracks.edit_recording_relationships('lmnopqrstuv', 'confirm_musicbrainz_recording',
        now=3, reference=REFERENCE, candidate=None, expected_recording=before['recording_id'])
    assert store.tracks.recording_for_source('lmnopqrstuv') == recording

    assert client.post(f'/road_trip/draft/{recipe}/shuffle').status_code == 200

    state = store.road_trip.get_road_trip_draft(recipe)
    assert len(state['picked']) == 1
    assert len(save(store, client, recipe, state)) == 1


@pytest.mark.parametrize('first_source', ['local', 'youtube'])
def test_crossed_out_recording_stays_out_after_source_loss_and_draft_reload(
        store, mixed_sources, monkeypatch, first_source):
    client, recipe, recording, _ = mixed_sources
    store.tracks.upsert_track('lmnopqrstuv', 'Another Song', 'Another Artist',
                              duration_s=180, available=True)
    if first_source == 'youtube':
        with store.conn:
            store.conn.execute("UPDATE track_sources SET available=0,local_present=0 WHERE local_id='local-song'")
    state = build(store, client, recipe)
    assert len(state['picked']) == 2
    index = next(i for i, row in enumerate(state['picked'])
                 if store.tracks.recording_for_source(row.get('local_id') or row['video_id']) == recording)
    original = 'local-song' if first_source == 'local' else 'abcdefghijk'
    assert (state['picked'][index].get('local_id') or state['picked'][index]['video_id']) == original

    assert client.post(f'/road_trip/draft/{recipe}/slot/{index}').status_code == 200
    crossed = store.road_trip.get_road_trip_draft(recipe)
    assert crossed['banned'] == [original]
    assert [row['video_id'] for row in crossed['picked']] == ['lmnopqrstuv']

    with store.conn:
        if first_source == 'local':
            store.conn.execute("UPDATE track_sources SET available=0,local_present=0 WHERE local_id='local-song'")
        else:
            store.conn.execute("UPDATE track_sources SET available=1,local_present=1 WHERE local_id='local-song'")
            store.conn.execute("UPDATE track_sources SET available=0 WHERE video_id='abcdefghijk'")
    library = store.rec_query.library_songs()
    switched = next(row for row in library if row['key'] == store.tracks.identity_keys_for_sources([original])[original])
    assert (switched.get('local_id') or switched['video_id']) != original

    # A new app context reads the persisted draft; the old selected row is gone.
    client, _ = _app(store, monkeypatch=monkeypatch)
    repaired = transitions(store).normalize({**crossed, 'mix_version': 1}, 1000)
    assert [row['video_id'] for row in repaired['picked']] == ['lmnopqrstuv']
    assert repaired['banned'] == [original]
    for _ in range(2):
        assert client.post(f'/road_trip/draft/{recipe}/shuffle').status_code == 200
        state = store.road_trip.get_road_trip_draft(recipe)
        assert state['banned'] == [original]
        assert [row['video_id'] for row in state['picked']] == ['lmnopqrstuv']
    entries = save(store, client, recipe, state)
    assert len(entries) == 1 and entries[0]['recording_id'] != recording

    # Replacing the remaining, distinct song cannot bring the excluded copy back.
    assert client.post(f'/road_trip/draft/{recipe}/slot/0').status_code == 200
    state = store.road_trip.get_road_trip_draft(recipe)
    assert state['picked'] == []
    assert set(state['banned']) == {original, 'lmnopqrstuv'}
