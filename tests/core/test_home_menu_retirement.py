"""Installed menu retirement preserves live inputs and durable choice evidence."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import pytest

from tests.genre_catalog_support import bound_catalog
from yt_playlist.core import fao, proposal_codec
from yt_playlist.core.migrations import migrate
from yt_playlist.core.migrations import home_menu_retirement as retirement
from yt_playlist.core.migrations import regular, schema_bootstrap
from yt_playlist.composition.store import Store
from yt_playlist.repos import publication_files, recommendation_outputs


RETIREMENT_VERSION = next(change.version for change in regular.CHANGES if change.name == retirement.NAME)


def _legacy_publish_output(conn, owner, surface, key, encoded):
    files = recommendation_outputs.RecommendationFiles(recommendation_outputs.directory(conn))
    integrity = files.describe(encoded)
    identity = conn.execute(
        'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status) '
        "VALUES ('recommendation-output',json_array(COALESCE((SELECT seq FROM sqlite_sequence "
        "WHERE name='collection_file_writes'),0)+1,?,?,?),?,?,'pending') "
        "RETURNING json_extract(owner_id,'$[0]')",
        (owner, surface, key, *integrity),
    ).fetchone()[0]
    reference = files.publish_reserved(identity, encoded, expected=integrity)
    conn.execute(
        "UPDATE collection_file_writes SET file_status='ready' "
        "WHERE kind='recommendation-output' AND json_extract(owner_id,'$[0]')=?",
        (identity,),
    )
    return reference


def _legacy_save_display(conn, key, manifest):
    raw = json.dumps(manifest, separators=(',', ':'))
    part = manifest['files'][0]
    identity = recommendation_outputs.record_id(part[3])
    changed = conn.execute(
        'UPDATE collection_file_writes SET display_key=?,display_manifest=? '
        "WHERE kind='recommendation-output' AND json_extract(owner_id,'$[0]')=? AND file_status='ready'",
        (key, raw, identity),
    ).rowcount
    assert changed == 1


@pytest.fixture
def pre_retirement_recommendations(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'before-home-menu-retirement.db')
    with closing(store.conn):
        with store.conn.atomic():
            schema_bootstrap.install_release(store.conn, 1)
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:RETIREMENT_VERSION - 1])
            migrate(store.conn, clock=lambda: 1)
        assert store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == RETIREMENT_VERSION - 1
        yield store


def test_startup_retires_only_complete_menus_without_opening_their_files(pre_retirement_recommendations, monkeypatch):
    store = pre_retirement_recommendations
    context = {'at': 10, 'group_generation': 'second',
               'musical_groups': [{'version': 'second-leaf'}]}
    kept_payloads = {
        'album_prepared': {'context': context, 'items': []},
        'adaptive_group_preview': {'context': context, 'groups': []},
        'home_discovery': {'discovery_tracks': []},
        'home_revisit': {'rediscover_tracks': []},
    }
    old_files = set()
    with store.conn.atomic():
        store.conn.execute('''INSERT INTO recommendation_policies
            (version,configuration_filename,content_digest,byte_size,configuration_offset,created_at)
            VALUES (?,?,?,?,?,?)''', ('retirement-policy', 'unused', 'b' * 64, 1, 0, 10))
        trigger = store.conn.execute("SELECT sql FROM sqlite_schema WHERE name='new_recommendation_generation'").fetchone()[0]
        store.conn.execute('DROP TRIGGER new_recommendation_generation')
        generation = store.conn.execute('''INSERT INTO recommendation_generations
            (external_key,policy_version,output_digest,input_revision,status,created_at,published_at)
            VALUES (?,?,?,?,?,?,?) RETURNING id''',
            ('retirement-input', 'retirement-policy', 'a' * 64, 1, 'published', 10, 10)).fetchone()[0]
        store.conn.execute(trigger)

        for idx, (surface, payload) in enumerate(kept_payloads.items(), start=1):
            raw = proposal_codec.encode_proposals(surface, payload)
            encoded = recommendation_outputs.encode(surface, '0', raw)
            ref = _legacy_publish_output(store.conn, 'home_display_files', surface, '0', encoded)
            _legacy_save_display(store.conn, publication_files.HOME + surface, {
                'id': idx,
                'surface': surface,
                'built_at': 10,
                'schema_version': None,
                'generation_key': None,
                'mix_regions': 0,
                'content_digest': hashlib.sha256(raw.encode()).hexdigest(),
                'total_bytes': len(raw.encode()),
                'part_count': 1,
                'input_revision': None,
                'revision_reason': 'publisher_not_recorded',
                'has_content': 1,
                'files': [[idx, surface, '0', *ref]],
            })

        # Schema 239 kept complete menus behind file-backed display heads.
        for index, surface in enumerate(retirement.SURFACES):
            identity = f'home-output:{700 + index}:context'
            legacy = 'proposal:' + surface + ':context'
            store.conn.execute("""UPDATE recommendation_generations SET evidence_roots=json_insert(
                evidence_roots,'$[#]',json_array('prepared',?)) WHERE id=?""", (legacy, generation))
            store.conn.execute("""UPDATE recommendation_generations SET evidence_roots=json_insert(
                evidence_roots,'$[#]',json_array('prepared',?)) WHERE id=?""", (identity, generation))
            reference = _legacy_publish_output(
                store.conn, 'home_display_files', surface, '0',
                recommendation_outputs.encode(surface, '0', '{"menus":[]}'),
            )
            old_files.add(Path(reference[0]).name)
            _legacy_save_display(store.conn, publication_files.HOME + surface, {
                'id': 700 + index, 'digest': 'a' * 64, 'size': 5, 'at': 10,
                'files': [[700 + index, surface, '0', *reference]],
                'group_roots': [[700 + index, 'prepared', identity, []]],
                'recommendation_roots': [[700 + index, 'prepared', identity, generation]]})
    group_count = store.conn.execute('SELECT count(*) FROM group_generations').fetchone()[0]
    history = list(map(tuple, store.conn.execute('SELECT * FROM schema_changes ORDER BY version')))
    original = fao.read

    def no_old_menu_read(path, *args, **kwargs):
        assert Path(path).name not in old_files, 'Retiring a menu must not decode its tracks'
        return original(path, *args, **kwargs)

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
    for surface in retirement.SURFACES:
        assert store.conn.execute(
            "SELECT value FROM settings WHERE key=?",
            ('musical_group_evidence:prepared:proposal:' + surface + ':context',),
        ).fetchone() is None
        assert not store.conn.execute("""SELECT 1 FROM recommendation_generations,json_each(evidence_roots)
            WHERE value=json_array('prepared',?)""", ('proposal:' + surface + ':context',)).fetchone()
    for index in range(len(retirement.SURFACES)):
        identity = f'home-output:{700 + index}:context'
        assert store.conn.execute(
            "SELECT value FROM settings WHERE key=?",
            ('musical_group_evidence:prepared:' + identity,),
        ).fetchone() is None
        assert not store.conn.execute("""SELECT 1 FROM recommendation_generations,json_each(evidence_roots)
            WHERE value=json_array('prepared',?)""", (identity,)).fetchone()
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()

    # Complete upgrade to current tip and verify kept Home surfaces remain readable.
    store.init_schema()
    retirement.validate(store.conn)
    assert {surface: store.rec_proposals.get_proposals(surface) for surface in kept_payloads} == kept_payloads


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
