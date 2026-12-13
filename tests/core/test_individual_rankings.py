"""Preserve populated menus and the explanations for each historical selection."""
from contextlib import closing
from dataclasses import replace
import json

import pytest

from tests.core.test_publication_guard_removal_2249 import publish_predecessor
from tests.core.test_repository_publication_guards_2249 import install_publication_predecessor
from tests.publication_support import plan
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import individual_rankings, migrate, regular
from yt_playlist.repos import mix_choices


def test_interrupted_upgrade_preserves_old_menu_and_shared_rank_explanations(tmp_path, monkeypatch):
    store = Store(tmp_path / 'ranks.db')
    boundary = next(i for i, change in enumerate(regular.CHANGES) if change.name == individual_rankings.NAME)
    with closing(store.conn) as conn:
        install_publication_predecessor(store, boundary)
        prepared = plan(store, 'old-pool')
        recording = prepared.slots[0].pool.candidates[1].recording_id
        rows = [[1, ['recording', recording], {'reason': 'Played often', 'lane': 'comfort'}]]
        build = publish_predecessor(store, plan(store, 'prior', value={'rows': rows}))
        with conn.atomic():
            pool = conn.execute('SELECT pool_id FROM recommendation_surface_pools WHERE generation_id=? LIMIT 1',
                                (build.generation_id,)).fetchone()[0]
            conn.execute('UPDATE collection_file_writes SET chunk_pool_id=?,chunk_first_rank=1,chunk_last_rank=1 '
                         'WHERE chunk_generation_id=?', (pool, build.generation_id))
            conn.executemany('INSERT INTO mix_choice_descriptors VALUES (?,?,?,?,?)',
                [(11, 'mix', 'Sunday', 'Same text', '["blues","jazz"]'), (12, 'mix', 'Sunday', 'Same text', '[]')])
            conn.execute('INSERT INTO mix_choice_menus VALUES (?,?,?,?,?,?)',
                         ('menu', 'captured', 'source', b'x'*32, 5., json.dumps([
                             ['b', 1, 12, 0, 'legacy_tracks'], ['a', 2, 11, 1, 'rendered']])))
        change = regular.CHANGES[boundary]

        def interrupt(connection, context):
            change.apply(connection, context)
            raise RuntimeError('interrupted conversion')

        with monkeypatch.context() as trial:
            trial.setattr(regular, 'CHANGES', (*regular.CHANGES[:boundary], replace(change, apply=interrupt)))
            with pytest.raises(RuntimeError, match='interrupted conversion'):
                migrate(conn)
        assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == boundary
        assert conn.execute('SELECT options FROM mix_choice_menus').fetchone()[0]
        assert conn.execute('SELECT pool_id FROM recommendation_chunks').fetchone()[0] == pool
        store.init_schema()
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='recommendation_chunks'").fetchone()
        assert store.recommendations.display('home', 'all', 'wheelhouse', [1]) == {
            1: {'owner': ['recording', recording], 'reason': 'Played often', 'lane': 'comfort'}}
        assert store.recommendations.display('fresh', 'all', 'fresh', [1]) == {}
        facts = mix_choices.projection_facts(conn, 'menu', None, mixes=True)['options']
        assert list(facts) == ['b', 'a']
        assert facts['b']['origin'] == 'legacy_tracks' and not facts['b']['genres_complete']
        assert mix_choices.expand(conn, facts['a'])['genres'] == ['blues', 'jazz']
        with conn.atomic():
            option = dict(intent='mix', label='Sunday', note='Same text')
            assert mix_choices.descriptor(conn, dict(option, genres=['jazz', 'blues', 'jazz'])) == 11
            assert mix_choices.descriptor(conn, dict(option, genres=[])) == 12
            assert mix_choices.descriptor(conn, dict(option, genres=['rock'])) not in (11, 12)
            assert mix_choices.collect_dictionary(conn) == 1
            mix_choices.retire(conn, ['menu'])
            assert mix_choices.collect_dictionary(conn) == 2
        assert not conn.execute('SELECT 1 FROM mix_choice_options').fetchone()
        assert not conn.execute('SELECT 1 FROM mix_choice_descriptor_genres').fetchone()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
