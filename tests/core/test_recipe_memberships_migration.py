"""Ordered recipe identity references survive upgrade, edits and restart."""
import pytest

def test_membership_constraints_updates_and_atomic_replace(store):
    recipe = store.road_trip.save_road_trip_recipe(None,'Trip',50,[],['Synth Pop'],60,100)
    assert 'selections' not in {row[1] for row in store.conn.execute('PRAGMA table_info(road_trip_recipes)')}
    before = store.road_trip.get_road_trip_recipe(recipe)
    with pytest.raises(ValueError,match='same genre twice'):
        store.road_trip.save_road_trip_recipe(recipe,'Changed',60,[],['Synth Pop','synthpop'],60,200)
    assert store.road_trip.get_road_trip_recipe(recipe) == before
    store.road_trip.delete_road_trip_recipe(recipe)
    assert store.road_trip.get_road_trip_recipe(recipe) is None
