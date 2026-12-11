"""Installed menu retirement preserves live inputs and durable choice evidence."""
from contextlib import closing
import pytest

from tests.genre_catalog_support import bound_catalog
from yt_playlist.core import fao
from yt_playlist.core.migrations import migrate
from yt_playlist.core.migrations import home_menu_retirement as retirement
from yt_playlist.core.migrations import regular, schema_bootstrap
from yt_playlist.composition.store import Store
from yt_playlist.rec import choice_evidence
from yt_playlist.repos import publication_files, recommendation_custody


RETIREMENT_VERSION = next(change.version for change in regular.CHANGES if change.name == retirement.NAME)


@pytest.fixture
def pre_retirement_recommendations(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'before-home-menu-retirement.db')
    with closing(store.conn):
        with store.conn.atomic():
            schema_bootstrap.install_release(store.conn, 1)
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:RETIREMENT_VERSION - 1])
            store.init_schema()
        assert store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == RETIREMENT_VERSION - 1
        yield store


def test_startup_retires_only_complete_menus_without_opening_their_files(pre_retirement_recommendations, monkeypatch):
    store = pre_retirement_recommendations
    with store.conn.atomic():
        store.conn.execute('''INSERT INTO recommendation_policies
            (version,configuration_filename,content_digest,byte_size,configuration_offset,created_at)
            VALUES (?,?,?,?,?,?)''', ('retirement-policy', 'unused', 'b' * 64, 1, 0, 10))
        # The historical setup needs a published reference target; bypass only
        # its creation guard, then restore the exact trigger before migration.
        trigger = store.conn.execute("SELECT sql FROM sqlite_schema WHERE name='new_recommendation_generation'").fetchone()[0]
        store.conn.execute('DROP TRIGGER new_recommendation_generation')
        generation = store.conn.execute('''INSERT INTO recommendation_generations
            (external_key,policy_version,output_digest,input_revision,status,created_at,published_at)
            VALUES (?,?,?,?,?,?,?) RETURNING id''',
            ('retirement-input', 'retirement-policy', 'a' * 64, 1, 'published', 10, 10)).fetchone()[0]
        store.conn.execute(trigger)
    context = {'at': 10, 'group_generation': 'second',
               'musical_groups': [{'version': 'second-leaf'}]}
    store.rec_proposals.put_proposals('album_prepared', {'context': context, 'items': []}, 10)
    store.rec_proposals.put_proposals('adaptive_group_preview', {'context': context, 'groups': []}, 10)
    store.rec_proposals.put_proposals('home_discovery', {'discovery_tracks': []}, 10)
    store.rec_proposals.put_proposals('home_revisit', {'rediscover_tracks': []}, 10)
    choice_evidence.issue(store, 'mixes', [{'id': 'one', 'label': 'A mix', 'genres': ['House']}],
                          10, context=context, opportunity_id='issued-before-retirement')
    choice_evidence.respond(store, 'issued-before-retirement', 'choice', 11, option_id='one')
    evidence = list(store.rec_ledger.evidence().records('opportunity'))
    responses = list(store.rec_ledger.evidence().records('response'))
    kept = {surface: store.rec_proposals.get_proposals(surface) for surface in
            ('album_prepared', 'adaptive_group_preview', 'home_discovery', 'home_revisit')}
    group_count = store.conn.execute('SELECT count(*) FROM group_generations').fetchone()[0]
    old_files = set()
    with store.conn.atomic():
        # Schema 239 kept complete menus behind file-backed display heads.
        for index, surface in enumerate(retirement.SURFACES):
            identity = f'home-output:{700 + index}:context'
            legacy = 'proposal:' + surface + ':context'
            recommendation_custody.retain(store.conn, 'prepared', legacy, generation)
            recommendation_custody.retain(store.conn, 'prepared', identity, generation)
            filename = f'obsolete-{index}'
            old_files.add(filename)
            publication_files.save(store.conn, publication_files.HOME + surface, {
                'id': 700 + index, 'digest': 'a' * 64, 'size': 5, 'at': 10,
                'files': [[700 + index, surface, '0', filename, 'a' * 64, 5]],
                'group_roots': [[700 + index, 'prepared', identity, []]],
                'recommendation_roots': [[700 + index, 'prepared', identity, generation]]})
    history = list(map(tuple, store.conn.execute('SELECT * FROM schema_changes ORDER BY version')))
    original = fao.read

    def no_old_menu_read(path):
        assert path.name not in old_files, 'Retiring a menu must not decode its tracks'
        return original(path)

    with monkeypatch.context() as patch:
        patch.setattr(fao, 'read', no_old_menu_read)
        patch.setattr(regular, 'CHANGES', regular.CHANGES[:RETIREMENT_VERSION])
        migrate(store.conn, clock=lambda: 12)
        migrate(store.conn, clock=lambda: 13)
    assert list(map(tuple, store.conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == (
        history + [(RETIREMENT_VERSION, retirement.NAME, 12)])
    retirement.validate(store.conn)
    assert store.conn.execute('SELECT status FROM recommendation_generations WHERE id=?',
                              (generation,)).fetchone()[0] == 'published'
    assert store.conn.execute('SELECT count(*) FROM group_generations').fetchone()[0] == group_count
    assert {surface: store.rec_proposals.get_proposals(surface) for surface in kept} == kept
    assert list(store.rec_ledger.evidence().records('opportunity')) == evidence
    assert list(store.rec_ledger.evidence().records('response')) == responses
    for surface in retirement.SURFACES:
        assert store.settings.get_setting('musical_group_evidence:prepared:proposal:' + surface + ':context') is None
        assert recommendation_custody.retainers(store.conn, 'prepared', 'proposal:' + surface + ':context') == []
    for index in range(len(retirement.SURFACES)):
        identity = f'home-output:{700 + index}:context'
        assert store.settings.get_setting('musical_group_evidence:prepared:' + identity) is None
        assert recommendation_custody.retainers(store.conn, 'prepared', identity) == []
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()


@pytest.mark.parametrize('surface', retirement.SURFACES)
def test_retired_menu_cannot_be_published_again(store, surface):
    with pytest.raises(ValueError, match='Retired'):
        store.rec_proposals.put_proposals(surface, {'menus': []}, 10)
    with pytest.raises(ValueError, match='Retired'):
        store.rec_proposals.publish_prepared_home('{}', 10, surface=surface)
    with pytest.raises(ValueError):
        with store.rec_proposals.prepare_home('{}', 10, surface=surface):
            pytest.fail('Retired output admitted')
    assert store.rec_proposals.get_proposals(surface) is None
