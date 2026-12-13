"""Startup replay must notice file-only edits to protected recipes."""
import pytest

from tests.core.check_startup_background_actual import protected_fingerprints
from yt_playlist.repos.state_document_files import RECIPES


@pytest.mark.parametrize('part', ['road-trip', 'draft'])
def test_startup_detects_road_trip_selection_changes(file_backed_store, part):
    store = file_backed_store
    store.accounts.upsert_account('Main', None, True)
    recipe = store.road_trip.save_road_trip_recipe(None, 'Trip', 50, [], [], 60, 1)
    store.road_trip.save_road_trip_draft(recipe, {'revision': 'first', 'picks': ['exact-video']}, 2)
    before = protected_fingerprints(store)
    name = f'{part}:{recipe}'
    original = RECIPES.read(store.conn, name)
    changed = {**original, 'artists': [{'label': 'New artist', 'artist_id': None}]} if part == 'road-trip' else []
    assert changed != original
    with store.conn.atomic():
        RECIPES.write(store.conn, name, changed)
    assert protected_fingerprints(store)['road_trip_recipes'] != before['road_trip_recipes']
    with store.conn.atomic():
        RECIPES.write(store.conn, name, original)
    assert protected_fingerprints(store) == before
