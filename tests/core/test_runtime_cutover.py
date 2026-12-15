"""Upgrade retained preparation, description and Road Trip inputs in place."""
from contextlib import closing
import hashlib
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, runtime_cutover, schema_bootstrap
from yt_playlist.repos import album_catalog, content_preparation_state, recommendation_requests
from yt_playlist.repos.album_descriptions import AlbumDescriptionsRepo
from yt_playlist.repos.state_document_files import PREPARATION, PROVIDERS


def test_preparation_and_paid_results_survive_installed_upgrade(tmp_path, monkeypatch):
    with closing(sqlite3.connect(tmp_path / 'state.db')) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN IMMEDIATE')
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:304])
            migrate(conn)
        checkpoint = {'at': 3, 'content': 10, 'evidence': 8, 'rows': 26,
                      'config': ['method', '12', None, 'run', None, None, None]}
        request = {'epoch': 4, 'include_genres': ['jazz'], 'suspended_by_vibe': True, 'updated_at': 2}
        ready = {'status': 'ready', 'description': 'Saved text', 'model': 'original'}
        with conn:
            conn.executemany('INSERT INTO settings(key,value) VALUES (?,?)', [
                ('content_preparation_full', json.dumps(checkpoint)), ('home_genre_request', json.dumps(request))])
            album = album_catalog.observe(conn, 'one', title='Only', artist='Artist')
            album_catalog.observe(conn, 'two', title='Shared', artist='Artist')
            album_catalog.observe(conn, 'three', title='Shared', artist='Artist')
            for title in ('only', 'shared'):
                key = hashlib.sha256(json.dumps(['artist', title]).encode()).hexdigest()
                conn.execute("""INSERT INTO album_description_requests(request_key,resolution_status,legacy_identity,
                    status,created_at,updated_at,outcome_json,result_created_at,result_order)
                    VALUES (?,'legacy_unresolved',?,'ready',10,10,?,10,1)""", (title, key, json.dumps(ready)))
        migrate(conn)
        migrate(conn)
        del checkpoint['evidence']
        assert json.loads(content_preparation_state.get(conn, 'rec_preparation_full')) == {
            **checkpoint, 'config': checkpoint['config'][:4]}
        assert recommendation_requests.read(conn, 'home_genre_request') == {
            'epoch': 4, 'include_genres': ['jazz'], 'held_by_vibe': True}
        assert PREPARATION.read(conn, 'home_genre_request')['updated_at'] == 2
        assert [(row[1], row[2], PROVIDERS.read(conn, f'description:{row[0]}')) for row in conn.execute(
            'SELECT id,album_id,resolution_status FROM album_description_requests ORDER BY id')] == [
                (album, 'resolved', ready), (None, 'legacy_unresolved', ready)]
        identity = conn.execute("SELECT id FROM album_description_requests WHERE request_key='only'").fetchone()[0]
        retained = Store.open_current(str(tmp_path / 'state.db'))
        try:
            repo = AlbumDescriptionsRepo(retained)
            with pytest.raises(ValueError, match='cannot be replaced'), repo.transaction():
                repo.expire_request(identity, 'pending', False, 11.)
            assert repo.request(identity)['request_key'] == 'only'
            assert repo.request(identity)['outcome_json'] == json.dumps(ready)
        finally:
            retained.conn.close()
        with pytest.raises(ValueError, match='four scalar settings'):
            content_preparation_state.put(conn, {'rec_preparation_full': json.dumps(checkpoint)})
        with pytest.raises(ValueError, match='genre demand'):
            recommendation_requests.parse('home_genre_request', request, 2)


def test_dated_genre_reset_survives_upgrade_and_is_replaced_by_a_request(store):
    conn = store.conn
    surface = recommendation_requests.HOME_GENRE
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('INSERT INTO settings(key,value) VALUES (?,?)', (surface, json.dumps({'updated_at': 2})))
        runtime_cutover.install(conn, None)
    assert recommendation_requests.read(conn, surface) == {}
    assert not recommendation_requests.present(conn, surface)
    assert PREPARATION.read(conn, recommendation_requests.GENRE_RESET) == {'updated_at': 2}
    with conn:
        conn.execute('BEGIN IMMEDIATE')
        recommendation_requests.write(conn, surface, {'epoch': 3}, 4)
    assert recommendation_requests.present(conn, surface)
    assert recommendation_requests.read(conn, surface) == {'epoch': 3}
    assert PREPARATION.reference(conn, recommendation_requests.GENRE_RESET) is None


def test_road_trip_cutover_preserves_order_and_rolls_back_with_the_receipt(store):
    store.accounts.upsert_account('Account', None, True)
    recipe = store.road_trip.save_road_trip_recipe(None, 'Trip', 50, [], [], 60, 1)
    state = {'revision': 'original',
             'pool': [{'source': 'mine', 'video_id': 'a'}, {'source': 'theirs', 'video_id': 'b'}],
             'picks': ['b', 'a', 'b'], 'banned': ['c'], 'mix_version': 1, 'saved_playlist_id': 'saved'}
    store.road_trip.save_road_trip_draft(recipe, state, 10)
    before = store.road_trip.get_road_trip_draft(recipe)
    store.conn.execute('BEGIN IMMEDIATE')
    runtime_cutover.install(store.conn, None)
    store.conn.rollback()
    assert store.road_trip.get_road_trip_draft(recipe) == before
    with store.conn:
        store.conn.execute('BEGIN IMMEDIATE')
        runtime_cutover.install(store.conn, None)
    after = store.road_trip.get_road_trip_draft(recipe)
    assert after['revision'] != before['revision']
    assert after['pool'] == [{'source': 'theirs', 'video_id': 'b', 'cluster_genre': ''}]
    assert after['axes'] == {'mine': [], 'theirs': []}
    assert 'mix_version' not in after
    for key in ('picks', 'banned', 'saved_playlist_id'):
        assert after[key] == before[key]
