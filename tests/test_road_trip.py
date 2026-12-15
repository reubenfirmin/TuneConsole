"""Road Trip recipe and draft persistence."""
import pytest

from tests.road_trip_support import no_network


def test_road_trip_recipe_crud(store):
    rid = store.road_trip.save_road_trip_recipe(None, "Beach Run", 60, ["Tame Impala"], ["synthpop"],
                                       240, 1000.0, familiarity_pct=80)
    assert isinstance(rid, int)

    recipes = store.road_trip.list_road_trip_recipes()
    assert len(recipes) == 1
    r = recipes[0]
    assert r == {"id": rid, "name": "Beach Run", "own_pct": 60, "artists": ["Tame Impala"],
                "genres": ["Synth-Pop"], "broad_genres": [], "target_minutes": 240,
                "blacklist_genres": [],
                "familiarity_pct": 80, "last_playlist_id": None, "created_at": 1000.0,
                "updated_at": 1000.0}

    got = store.road_trip.get_road_trip_recipe(rid)
    assert got["name"] == "Beach Run"
    assert store.road_trip.get_road_trip_recipe(rid + 1) is None

    store.road_trip.save_road_trip_recipe(rid, "Beach Run 2", 70, ["Tame Impala", "MGMT"], ["synthpop"],
                                300, 2000.0)
    updated = store.road_trip.get_road_trip_recipe(rid)
    assert updated["name"] == "Beach Run 2"
    assert updated["own_pct"] == 70
    assert updated["artists"] == ["Tame Impala", "MGMT"]
    assert updated["target_minutes"] == 300
    assert updated["familiarity_pct"] == 50           # default when the caller doesn't pass one
    assert updated["updated_at"] == 2000.0

    store.road_trip.set_road_trip_last_playlist(rid, "PL_NEW_0")
    assert store.road_trip.get_road_trip_recipe(rid)["last_playlist_id"] == "PL_NEW_0"

    store.road_trip.delete_road_trip_recipe(rid)
    assert store.road_trip.list_road_trip_recipes() == []


def test_road_trip_draft_crud_and_recipe_delete_cascade(store):
    store.accounts.upsert_account('Main',None,True)
    rid = store.road_trip.save_road_trip_recipe(None, "Beach Run", 60, [], [], 60, 1000.0)
    assert store.road_trip.get_road_trip_draft(rid) is None
    assert store.road_trip.latest_road_trip_draft() is None

    state = {"revision":"first","picks":["v1","v2"],"banned":[],"seed":7}
    store.road_trip.save_road_trip_draft(rid,state,1000.0)
    assert store.road_trip.get_road_trip_draft(rid) == state
    assert store.road_trip.latest_road_trip_draft() == {"recipe_id":rid,"state":state}

    store.road_trip.save_road_trip_draft(rid,{"revision":"second","picks":["v3"],"banned":[],"seed":8},2000.0)
    assert store.road_trip.get_road_trip_draft(rid)["picks"] == ["v3"]

    store.road_trip.delete_road_trip_recipe(rid)                # deleting the recipe takes its draft with it
    assert store.road_trip.get_road_trip_draft(rid) is None


def test_draft_capture_uses_registered_source_type_not_id_prefix(store, tmp_path):
    from yt_playlist.library.local_music import file_revision

    store.accounts.upsert_account('Main', None, True)
    path = tmp_path / 'song.mp3'
    path.write_bytes(b'local audio fixture')
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
        'files': {'file-without-prefix': {'root': str(tmp_path), 'file': path.name,
            'revision': file_revision(path.stat()), 'title': 'Song', 'artist': 'Artist',
            'duration': 180, 'tagged': True}}}, 1)
    rid = store.road_trip.save_road_trip_recipe(None, 'Source identity', 50, [], [], 20, 1000)
    store.road_trip.save_road_trip_draft(rid, {'revision': 'first',
        'picks': ['file-without-prefix', 'local-youtube-video'], 'banned': []}, 1000)
    assert store.conn.execute('SELECT COUNT(*) FROM track_sources WHERE video_id=?',
                              ('file-without-prefix',)).fetchone()[0] == 0
    assert store.conn.execute('SELECT source_type FROM track_sources WHERE video_id=?',
                              ('local-youtube-video',)).fetchone()[0] == 'youtube'


def test_road_trip_draws_distinct_local_only_recordings_from_shared_library(store, tmp_path):
    from yt_playlist.library.local_music import file_revision
    from tests import road_trip_support as road_trip

    files = {}
    for index in range(5):
        path = tmp_path / f'song-{index}.mp3'
        path.write_bytes(b'local audio fixture')
        files[f'file-{index}'] = {
            'root': str(tmp_path), 'file': path.name, 'revision': file_revision(path.stat()),
            'title': f'Song {index}', 'artist': f'Artist {index}',
            'duration': 180, 'tagged': True,
        }
    store.tracks.publish_local_music({'folders': {str(tmp_path): {'available': True}},
                                      'files': files}, 1)
    recipe_id = store.road_trip.save_road_trip_recipe(None, 'Local drive', 100, [], [], 15, 1000)

    draft = road_trip.start_draft(store, store.road_trip.get_road_trip_recipe(recipe_id), 1000, seed=1)

    assert {row['local_id'] for row in draft['picked']} == set(files)
    assert all(row['video_id'] is None for row in draft['picked'])


@pytest.mark.parametrize('field,value', [
    ('own_pct', -1), ('own_pct', 101), ('own_pct', True), ('own_pct', 50.5), ('own_pct', '50'),
    ('familiarity_pct', -1), ('familiarity_pct', 101), ('familiarity_pct', False),
    ('familiarity_pct', 50.), ('familiarity_pct', None),
    ('target_minutes', 0), ('target_minutes', 14), ('target_minutes', 721),
    ('target_minutes', True), ('target_minutes', 60.5), ('target_minutes', '60'),
    ('now', float('nan')), ('now', float('inf')), ('now', -float('inf')),
    ('now', True), ('now', '100'), ('now', 10 ** 400),
])
def test_recipe_rejects_invalid_domain_values_before_insert_or_update(store, field, value):
    recipe_id = store.road_trip.save_road_trip_recipe(None, 'Original', 50, [], [], 60, 100)
    original = store.road_trip.get_road_trip_recipe(recipe_id)
    values = dict(own_pct=50, familiarity_pct=50, target_minutes=60, now=200)
    values[field] = value
    changes = store.conn.total_changes
    for target in (None, recipe_id):
        with pytest.raises(ValueError):
            store.road_trip.save_road_trip_recipe(target, 'Invalid replacement', artists=[], genres=[], **values)
        assert store.conn.total_changes == changes
        assert store.road_trip.list_road_trip_recipes() == [original]


@pytest.mark.parametrize('own_pct,familiarity_pct,target_minutes', [(0, 100, 15), (100, 0, 720)])
def test_recipe_supported_boundaries_survive_reload(store, own_pct, familiarity_pct, target_minutes):
    recipe_id = store.road_trip.save_road_trip_recipe(None, 'Boundary', own_pct, [], [], target_minutes, 100,
                                                   familiarity_pct=familiarity_pct)
    stored = store.road_trip.get_road_trip_recipe(recipe_id)
    assert (stored['own_pct'], stored['familiarity_pct'], stored['target_minutes']) == (
        own_pct, familiarity_pct, target_minutes)
