"""Migration and post-cutover storage tests for non-JSON file receipts and publication manifests (#2098)."""
from contextlib import closing
import hashlib
import json
import shutil
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.genre_catalog_support import bound_catalog
from yt_playlist.composition.store import Store
from yt_playlist.core import metadata_file_contract as contract
from yt_playlist.core import recommendation_content
from yt_playlist.core.migrations import (
    MigrationError,
    file_receipt_and_publication_cutover,
    migrate,
    regular,
    schema_bootstrap,
)
from yt_playlist.repos import (
    evidence_file_writes,
    evidence_maintenance,
    home_outputs,
    listening_outputs,
    metadata_file_writes,
    playback_bindings,
    publication_files,
    recommendation_outputs,
    recommendation_reports,
)
from yt_playlist.repos.state_document_files import PREPARATION


@pytest.fixture(scope='module')
def pre_2098_db(tmp_path_factory):
    path = tmp_path_factory.mktemp('pre-2098') / 'state.db'
    boundary = next(
        i for i, change in enumerate(regular.CHANGES)
        if change.name == file_receipt_and_publication_cutover.NAME
    )
    with pytest.MonkeyPatch.context() as patch:
        bound_catalog(patch)
        with closing(sqlite3.connect(path)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA foreign_keys=ON')
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                schema_bootstrap.install_release(conn, 1.0)
            patch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, clock=lambda: 1.0)
    return path


def _legacy_insert_rec_part(conn, owner, surface, chunk_key, raw):
    files = recommendation_outputs.RecommendationFiles(recommendation_outputs.directory(conn))
    encoded = recommendation_outputs.encode(surface, chunk_key, raw)
    digest, size = files.describe(encoded)
    file_id = conn.execute(
        'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status) '
        "VALUES ('recommendation-output',json_array(COALESCE((SELECT seq FROM sqlite_sequence "
        "WHERE name='collection_file_writes'),0)+1,?,?,?),?,?,'pending') "
        "RETURNING json_extract(owner_id,'$[0]')",
        (owner, surface, chunk_key, digest, size),
    ).fetchone()[0]
    ref = files.publish_reserved(file_id, encoded, expected=(digest, size))
    conn.execute(
        "UPDATE collection_file_writes SET file_status='ready' "
        "WHERE kind='recommendation-output' AND json_extract(owner_id,'$[0]')=?",
        (file_id,),
    )
    return file_id, ref


def test_file_receipts_and_publications_migrate_losslessly_without_sqlite_json(
    tmp_path, pre_2098_db, monkeypatch
):
    bound_catalog(monkeypatch)
    db_path = tmp_path / 'state.db'
    shutil.copyfile(pre_2098_db, db_path)

    native_triple = json.dumps(['musicbrainz', 'recording', 'mbid-2098'])
    alt_rev = contract.revision_key(100.5)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute("INSERT INTO accounts(id,label,is_master) VALUES (1,'Main',1)")
            conn.execute(
                "INSERT INTO playlist_scopes(id,kind,account_id,provider_playlist_id,origin,adopted) "
                "VALUES ('@account:1:LM','account',1,'LM','ordinary',1)"
            )
            rec_id = conn.execute(
                "INSERT INTO recordings(identity_key,title,artist,provisional) VALUES ('s|a','S','A',0)"
            ).lastrowid
            conn.execute(
                "INSERT INTO track_sources(recording_id,video_id,title,artist,source_type) "
                "VALUES (?,'vid-2098','S','A','youtube')",
                (rec_id,),
            )
            conn.execute(
                'UPDATE collection_file_writes SET evidence_maintenance=? WHERE id=0',
                (json.dumps({'pending': 1, 'phase': 'checkpoint', 'checkpoint_after': 'response/abc'}),),
            )

            # Seed runtime-metadata (all 5 subkinds, including triple-encoded native + plain native)
            alt_old_id = conn.execute(
                'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status,selected) '
                "VALUES ('runtime-metadata',?,?,12,'ready',0)",
                (json.dumps(['alternatives', '[42,3]', contract.revision_key(90.0), 42]), '1' * 64),
            ).lastrowid
            alt_cur_id = conn.execute(
                'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status,selected) '
                "VALUES ('runtime-metadata',?,?,14,'ready',1)",
                (json.dumps(['alternatives', '[42,3]', alt_rev, 42]), '2' * 64),
            ).lastrowid
            nat_triple_id = conn.execute(
                'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status,selected) '
                "VALUES ('runtime-metadata',?,?,16,'ready',1)",
                (json.dumps(['native', json.dumps([native_triple]), '3', None]), '3' * 64),
            ).lastrowid
            nat_plain_id = conn.execute(
                'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status,selected) '
                "VALUES ('runtime-metadata',?,?,18,'ready',1)",
                (json.dumps(['native', '["custom-source"]', '1', None]), '4' * 64),
            ).lastrowid
            choice_id = conn.execute(
                'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status,selected) '
                "VALUES ('runtime-metadata',?,?,20,'ready',1)",
                (json.dumps(['choices', '[11]', '2', 11]), '5' * 64),
            ).lastrowid
            conflict_id = conn.execute(
                'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status,selected) '
                "VALUES ('runtime-metadata',?,?,22,'ready',1)",
                (json.dumps(['conflicts', '[19]', '1', 19]), '6' * 64),
            ).lastrowid
            history_id = conn.execute(
                'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status,selected) '
                "VALUES ('runtime-metadata',?,?,24,'ready',1)",
                (json.dumps(['history', '[77]', '1', 77]), '7' * 64),
            ).lastrowid

            # Seed listening-evidence (opportunity + playback-bound response)
            opp_id = conn.execute(
                'INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status,selected) '
                "VALUES ('listening-evidence',?,?,30,'ready',1)",
                (json.dumps(['opportunity', 'opp-2098']), '8' * 64),
            ).lastrowid
            resp_id = conn.execute(
                'INSERT INTO collection_file_writes('
                'kind,owner_id,content_digest,byte_size,file_status,selected,'
                'playback_account_id,playback_scope_id,playback_video_id,playback_at'
                ") VALUES ('listening-evidence',?,?,32,'ready',1,1,'@account:1:LM','vid-2098',500.0)",
                (json.dumps(['response', 'resp-2098']), '9' * 64),
            ).lastrowid

            # Seed multi-part Home manifest (2 parts)
            home_raw = '{"menus":{"wheelhouse":[{"id":"m1"}]}}'
            part0_raw, part1_raw = home_raw[:18], home_raw[18:]
            h0_id, h0_ref = _legacy_insert_rec_part(
                conn, 'home_display_files', 'adaptive_group_preview', '0', part0_raw
            )
            h1_id, h1_ref = _legacy_insert_rec_part(
                conn, 'home_display_files', 'adaptive_group_preview', '1', part1_raw
            )
            home_manifest = {
                'id': 900,
                'surface': 'adaptive_group_preview',
                'built_at': 120.0,
                'schema_version': 4,
                'generation_key': 'gen-2098',
                'mix_regions': 1,
                'content_digest': hashlib.sha256(home_raw.encode()).hexdigest(),
                'total_bytes': len(home_raw.encode()),
                'part_count': 2,
                'input_revision': 12,
                'revision_reason': None,
                'has_content': 1,
                'files': [
                    [50001, 'adaptive_group_preview', '0', *h0_ref],
                    [50002, 'adaptive_group_preview', '1', *h1_ref],
                ],
            }
            conn.execute(
                'UPDATE collection_file_writes SET display_key=?,display_manifest=? WHERE id=?',
                ('prepared_home:adaptive_group_preview', json.dumps(home_manifest), h0_id),
            )

            # Seed previous & current listening manifests sharing chunk_shared + empty listening setting
            shared_raw = json.dumps({'columns': ['day'], 'rows': [['2026-10-01']], 'catalog': {}})
            shared_key = hashlib.sha256(shared_raw.encode()).hexdigest()[:24]
            only_prev_raw = json.dumps({'columns': ['day'], 'rows': [['2026-09-30']], 'catalog': {}})
            only_prev_key = hashlib.sha256(only_prev_raw.encode()).hexdigest()[:24]
            sh_id, sh_ref = _legacy_insert_rec_part(
                conn, 'listening_output_files', 'listening_chunk', shared_key, shared_raw
            )
            pr_id, pr_ref = _legacy_insert_rec_part(
                conn, 'listening_output_files', 'listening_chunk', only_prev_key, only_prev_raw
            )
            cur_ed_id, cur_ed_ref = _legacy_insert_rec_part(
                conn, 'listening_output_files', 'listening_edition', '', '{"available":true}'
            )
            prev_manifest = {
                'id': 40,
                'schema_version': 2,
                'generation_key': 'a' * 24,
                'timezone': 'UTC',
                'built_at': 100.0,
                'input_revision': 1,
                'revision_reason': None,
                'output_count': 2,
                'chunk_count': 2,
                'files': [
                    [60001, 'listening_chunk', only_prev_key, *pr_ref, 100.0, 0, '2026-09-30', '2026-09-30', len(only_prev_raw)],
                    [60002, 'listening_chunk', shared_key, *sh_ref, 100.0, 1, '2026-10-01', '2026-10-01', len(shared_raw)],
                ],
            }
            cur_manifest = {
                'id': 41,
                'schema_version': 2,
                'generation_key': 'b' * 24,
                'timezone': 'UTC',
                'built_at': 110.0,
                'input_revision': 2,
                'revision_reason': None,
                'output_count': 2,
                'chunk_count': 1,
                'files': [
                    [60003, 'listening_chunk', shared_key, *sh_ref, 110.0, 0, '2026-10-01', '2026-10-01', len(shared_raw)],
                    [60004, 'listening_edition', '', *cur_ed_ref, 110.0, None, None, None, None],
                ],
            }
            conn.execute(
                'UPDATE collection_file_writes SET display_key=?,display_manifest=? WHERE id=?',
                ('prepared_listening:previous', json.dumps(prev_manifest), pr_id),
            )
            conn.execute(
                'UPDATE collection_file_writes SET display_key=?,display_manifest=? WHERE id=?',
                ('prepared_listening:current', json.dumps(cur_manifest), cur_ed_id),
            )
            conn.execute(
                "INSERT OR REPLACE INTO settings(key,value) VALUES ('empty_listening_display:empty_slot',?)",
                (json.dumps({'id': 42, 'output_count': 0, 'chunk_count': 0, 'files': []}),),
            )

            # Seed report manifest
            rep_raw = json.dumps({'schema': 1, 'at': 99.0, 'home_format': {'scores': {'mixes': 1.5}, 'vibe_episodes': 4}})
            rep_id, rep_ref = _legacy_insert_rec_part(
                conn, 'recommendation_report_files', 'listening_choices', '0', rep_raw
            )
            rep_manifest = {
                'id': 70,
                'surface': 'listening_choices',
                'built_at': 105.0,
                'observed_at': 99.0,
                'schema_version': 1,
                'watermark': None,
                'report_key': None,
                'evidence_generation': None,
                'inputs_key': None,
                'next_at': None,
                'vibe_episodes': 4,
                'half_life_days': None,
                'content_digest': hashlib.sha256(rep_raw.encode()).hexdigest(),
                'total_bytes': len(rep_raw.encode()),
                'has_content': 1,
                'part_count': 1,
                'parts': [[70 * 64, *rep_ref]],
                'format_usage': [['mixes', 'scores', 1.5]],
            }
            conn.execute(
                'UPDATE collection_file_writes SET display_key=?,display_manifest=? WHERE id=?',
                ('prepared_report:listening_choices', json.dumps(rep_manifest), rep_id),
            )

            conn.executemany(
                'INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',
                [
                    ('home_display_files_id_high_water', '50002'),
                    ('listening_output_files_id_high_water', '60004'),
                    ('prepared_home_id_high_water', '900'),
                    ('prepared_listening_id_high_water', '42'),
                    ('prepared_report_id_high_water', '70'),
                ],
            )

    store = Store(db_path)
    with closing(store.conn) as conn:
        store.init_schema()

        # 1. Retired view, columns, and settings are completely gone, with zero JSON in SQLite
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='prepared_display_manifests'").fetchone()
        cols = {row[1] for row in conn.execute('PRAGMA table_xinfo(collection_file_writes)')}
        assert 'evidence_maintenance' not in cols
        assert 'display_manifest' not in cols
        assert not conn.execute(
            "SELECT key FROM settings WHERE key GLOB 'empty_listening_display:*' "
            "OR key IN ('home_display_files_id_high_water','listening_output_files_id_high_water',"
            "'prepared_home_id_high_water','prepared_listening_id_high_water','prepared_report_id_high_water')"
        ).fetchall()
        assert not conn.execute(
            "SELECT id,kind,owner_id FROM collection_file_writes "
            "WHERE id>0 AND (substr(ltrim(owner_id),1,1) IN ('[','{'))"
        ).fetchall()

        # 2. Row-0 evidence_maintenance migrated losslessly and updates cleanly
        assert evidence_maintenance.state(conn) == {
            'pending': 1,
            'phase': 'checkpoint',
            'checkpoint_after': 'response/abc',
        }
        with conn.atomic():
            evidence_maintenance.update(conn, {'pending': 0, 'phase': 'inventory', 'checkpoint_after': ''})
        assert evidence_maintenance.state(conn) == {
            'pending': 0,
            'phase': 'inventory',
            'checkpoint_after': '',
        }

        # 3. Runtime-metadata lookups match exact migrated rows without JSON
        assert metadata_file_writes.reference(conn, 'alternatives', (42, 3), 100.5) == (alt_cur_id, '2' * 64, 14)
        assert metadata_file_writes.reference(conn, 'alternatives', (42, 3), 90.0) is None
        assert metadata_file_writes.reference(conn, 'native', (native_triple,), 3) == (nat_triple_id, '3' * 64, 16)
        triple_row = conn.execute(
            'SELECT receipt_subkind,owner_provider,owner_scope,owner_id,owner_revision,subject_id '
            'FROM collection_file_writes WHERE id=?',
            (nat_triple_id,),
        ).fetchone()
        assert tuple(triple_row) == ('native', 'musicbrainz', 'recording', 'mbid-2098', '3', None)
        assert metadata_file_writes.reference(conn, 'native', ('custom-source',), 1) == (nat_plain_id, '4' * 64, 18)
        assert metadata_file_writes.reference(conn, 'choices', (11,), 2) == (choice_id, '5' * 64, 20)
        assert metadata_file_writes.reference(conn, 'conflicts', (19,), 1) == (conflict_id, '6' * 64, 22)
        assert metadata_file_writes.reference(conn, 'history', (77,), 1) == (history_id, '7' * 64, 24)
        assert metadata_file_writes.next_conflict_id(conn) >= 20

        # 4. Listening-evidence & playback_bindings lookups match exact migrated rows
        assert evidence_file_writes.references(conn, [('opportunity', 'opp-2098'), ('response', 'resp-2098')]) == {
            ('opportunity', 'opp-2098'): (opp_id, '8' * 64, 30),
            ('response', 'resp-2098'): (resp_id, '9' * 64, 32),
        }
        assert playback_bindings.lookup(
            conn, 1, 'LM', 'vid-2098', before=490.0, through=510.0
        ) == {
            'account_id': 1,
            'playlist': 'LM',
            'video': 'vid-2098',
            'response_id': 'resp-2098',
            'at': 500.0,
        }

        # 5. Migrated multi-part Home, shared-chunk Listening, empty Listening, and Report publications read cleanly
        assert json.loads(home_outputs.encoded(conn, 'adaptive_group_preview')) == {
            'menus': {'wheelhouse': [{'id': 'm1'}]}
        }
        assert home_outputs.checkpoint(conn) == {
            'schema': 4,
            'generation': 'gen-2098',
            'mix_regions': 1,
            'publication_id': 900,
        }
        # Both parts of the 2-part Home manifest carry display_key
        stamped_home = [
            row[0]
            for row in conn.execute(
                "SELECT subject_id FROM collection_file_writes "
                "WHERE display_key='prepared_home:adaptive_group_preview' ORDER BY subject_id"
            )
        ]
        assert stamped_home == [h0_id, h1_id]

        assert listening_outputs.encoded(conn, 'listening_edition') == '{"available":true}'
        assert listening_outputs.encoded(conn, 'listening_chunk:' + shared_key) == shared_raw
        assert listening_outputs.encoded(conn, 'listening_chunk:' + only_prev_key) == only_prev_raw
        assert PREPARATION.read(conn, 'prepared_listening:empty_slot') == {
            'id': 42,
            'output_count': 0,
            'chunk_count': 0,
            'files': [],
        }
        assert dict(
            conn.execute(
                'SELECT subject_id,display_key FROM collection_file_writes WHERE subject_id IN (?,?,?)',
                (pr_id, sh_id, cur_ed_id),
            ).fetchall()
        ) == {
            pr_id: 'prepared_listening:previous',
            sh_id: 'prepared_listening:current',
            cur_ed_id: 'prepared_listening:current',
        }
        assert recommendation_reports.choice_usage(conn) == {
            'scores': {'mixes': 1.5},
            'episodes': {},
            'days': {},
            'vibe_episodes': 4,
        }

        # 6. New post-cutover Home publication allocates monotonic ID > 900 & part IDs > 50002
        store.rec_proposals.put_proposals('home_discovery', {'discovery_tracks': [{'id': 't1'}]}, 200.0)
        new_home_doc = PREPARATION.read(conn, 'prepared_home:home_discovery')
        assert new_home_doc['id'] > 900
        assert new_home_doc['files'][0][0] > 60004
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()

    # Reopen and verify persistence
    reopened = Store(db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        assert reopened.rec_proposals.get_proposals('home_discovery') == {'discovery_tracks': [{'id': 't1'}]}


@pytest.mark.parametrize(
    'corrupt_sql,expected_match',
    [
        (
            'UPDATE collection_file_writes SET evidence_maintenance=\'{"unexpected":1}\' WHERE id=0',
            'Unexpected evidence_maintenance keys',
        ),
        (
            "INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status) "
            "VALUES ('runtime-metadata','[\"unknown\", \"[1]\", \"1\", 1]'," + "'" + 'a' * 64 + "',10,'ready')",
            'Invalid runtime-metadata owner_id JSON',
        ),
        (
            "INSERT INTO collection_file_writes(kind,owner_id,content_digest,byte_size,file_status) "
            "VALUES ('listening-evidence','[\"bad_kind\", \"x\"]'," + "'" + 'b' * 64 + "',10,'ready')",
            'Invalid listening-evidence owner_id JSON',
        ),
    ],
)
def test_file_receipt_cutover_rejects_malformed_predecessor_json_atomically(
    tmp_path, pre_2098_db, monkeypatch, corrupt_sql, expected_match
):
    bound_catalog(monkeypatch)
    db_path = tmp_path / 'corrupt.db'
    shutil.copyfile(pre_2098_db, db_path)
    with closing(sqlite3.connect(db_path)) as conn:
        with conn:
            conn.execute(corrupt_sql)
        before_version = conn.execute('SELECT MAX(version) FROM schema_changes').fetchone()[0]

    store = Store(db_path)
    with pytest.raises(MigrationError, match=expected_match):
        store.init_schema()

    with closing(sqlite3.connect(db_path)) as check_conn:
        assert check_conn.execute('SELECT MAX(version) FROM schema_changes').fetchone()[0] == before_version
        cols = {row[1] for row in check_conn.execute('PRAGMA table_xinfo(collection_file_writes)')}
        assert 'evidence_maintenance' in cols
        assert 'display_manifest' in cols
