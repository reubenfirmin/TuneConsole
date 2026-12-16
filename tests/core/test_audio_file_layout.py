"""Installed audio receipts survive conversion and interrupted upgrades."""
from contextlib import closing
from hashlib import sha256
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.core import album_description_files, destination_schema, fao, file_paths
from yt_playlist.core.migrations import (
    audio_file_layout as migration,
    enrichment_results_and_musical_sources_cutover as enrichment_cutover,
)
from yt_playlist.repos import embedding_files, sample_files


@pytest.fixture
def installed_audio(tmp_path):
    with closing(sqlite3.connect(tmp_path / 'library.db')) as conn:
        conn.row_factory = sqlite3.Row
        for sql in migration.predecessor(enrichment_cutover.predecessor(destination_schema.statements())):
            if sql.startswith(('CREATE TABLE sample_attributes ', 'CREATE TABLE "album_description_requests" ',
                               'CREATE TABLE "enrichment_provider_config" ',
                               'CREATE TABLE "artist_embedding_files" ', 'CREATE TABLE "recording_embedding_files" ',
                               'CREATE INDEX ix_artist_embedding_files_', 'CREATE INDEX ix_recording_embedding_files_')):
                conn.execute(sql)
        yield conn


def _installed_hash(root, encoded):
    digest = sha256(encoded).hexdigest()
    return fao.write(root / digest[:2] / (digest + '.json'), encoded), digest


def test_sample_upgrade_preserves_exact_input_and_validates_before_retiring(installed_audio):
    conn = installed_audio
    root = sample_files.directory(conn)
    value = dict(id='id/1', run_id='run', video_id='v', point='middle')
    data = json.dumps(value, indent=2).encode()
    path, digest = _installed_hash(root, data)
    target = sample_files.record_path(root, value['id'])
    conn.execute("INSERT INTO sample_attributes VALUES ('id/1',1,'v','run','middle',?,42,NULL,'ready')",
                 (str(path),))
    conn.commit()
    retired = set()
    fao.write(path, b'changed')
    with pytest.raises(fao.CorruptFile), conn:
        migration.install(conn, retired)
    assert not retired and path.exists() and not target.exists()
    fao.write(path, data)
    conn.execute('BEGIN IMMEDIATE')
    migration.install(conn, set())
    conn.rollback()
    assert path.exists() and target.exists()
    assert conn.execute('SELECT filename FROM sample_attributes').fetchone()[0] == str(path)
    with conn:
        migration.install(conn, retired)
        migration.validate(conn)
    row = dict(conn.execute('SELECT * FROM sample_attributes').fetchone())
    assert retired == {path}
    assert row['content_digest'] == digest and row['captured_at'] == 42
    assert sample_files.SampleFiles(root).read(row) == value
    assert fao.read(target).bytes == data
    assert fao.read(target).info.mtime_ns == fao.read(path).info.mtime_ns


def test_paid_receipts_keep_separate_owners_and_original_evidence(installed_audio):
    conn = installed_audio
    root = album_description_files.directory(conn)
    raw = '{ "original": true }'
    source, digest = _installed_hash(root, album_description_files.document(raw))
    retained = album_description_files.publish_reserved(root, 1, '{}')
    conn.execute("""INSERT INTO album_description_requests
        (usage_id,reservation_key,provider,period,usage_kind,units,created_at,evidence_filename,evidence_digest)
        VALUES (1,'charge','deepseek',1,'requests',4,42,?,?)""", (str(source), digest))
    conn.execute("""INSERT INTO enrichment_provider_config(provider,description_access)
        VALUES ('deepseek',json_object('a:b',json_object('evidence_filename',?,'evidence_digest',?,'status','auth'),
                                      'a:c',json_object('evidence_filename',?,'evidence_digest',?)))""",
                 (str(source), digest, *retained[:2]))
    retired = set()
    with conn:
        migration.install(conn, retired)
    charge, units = conn.execute('SELECT evidence_filename,units FROM album_description_requests').fetchone()
    raw_access = json.loads(
        conn.execute("SELECT description_access FROM enrichment_provider_config WHERE provider='deepseek'").fetchone()[0]
    )
    access = raw_access['a:b']
    assert units == 4 and access['status'] == 'auth'
    assert raw_access['a:c']['evidence_filename'] == retained[0]
    assert retired == {source}
    assert len({charge, access['evidence_filename'], retained[0]}) == 3
    for filename in (charge, access['evidence_filename']):
        assert album_description_files.read(filename, digest) == raw


@pytest.mark.parametrize('kind', migration.KINDS)
@pytest.mark.parametrize('mixed', [False, True])
def test_embedding_upgrade_preserves_packs_and_positions(installed_audio, kind, mixed):
    conn = installed_audio
    root = embedding_files.directory(conn)
    files = embedding_files.EmbeddingFiles(root)
    rows = files.write(kind, 1, [(1, b'abcd', 1, 1), (2, b'efgh', 2, 2)])
    digest = rows[0][2]
    target = root / embedding_files.relative(kind, digest)
    source = file_paths.sharded_id_path(257, root=root, prefix=(kind, 'by-id'), suffix='.bin')
    fao.write(source, fao.read(target))
    orphan = file_paths.sharded_id_path(258, root=root, prefix=(kind, 'by-id'), suffix='.bin')
    fao.write(orphan, b'abandoned')
    fao.write(source.with_name('other.bin'), b'unrecognized')
    fao.write(root / '.collect.json', b'{"prefix":3,"after_shard":"01"}')
    if not mixed:
        fao.delete(target)
    conn.executemany(f"INSERT INTO {kind}_embedding_files VALUES (?,'collaborative','v',1,?,?,?,?,?)",
                     [(1, digest, 0, 1, 1, None if mixed else 257), (2, digest, 1, 2, 2, 257)])
    assert set(migration.installed_embedding_paths(conn)) == ({source, target} if mixed else {source})
    retired = set()
    with conn:
        migration.install(conn, retired)
        migration.validate(conn)
    assert retired == {source, orphan} and set(embedding_files.references(conn)) == {target}
    with files.garbage(0) as candidates:
        assert not list(candidates)
    assert not conn.execute(f"SELECT 1 FROM pragma_table_info('{kind}_embedding_files') "
                            "WHERE name='file_id'").fetchone()
    heads = conn.execute(f'SELECT {kind}_id,NULL,dimensions,publication,position FROM {kind}_embedding_files '
                         'ORDER BY insertion_order')
    assert files.read_many(kind, heads) == [(1, b'abcd'), (2, b'efgh')]
