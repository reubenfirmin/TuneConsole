"""Discover files and reader roots for private test libraries."""
from dataclasses import dataclass
from pathlib import Path

from yt_playlist.core import evidence_ledger, metadata_file_contract
from yt_playlist.composition import file_owners
from yt_playlist.repos import metadata_runtime_files, served_facts, served_impression_facts


@dataclass(frozen=True)
class Reference:
    path: Path
    required: bool = True


@dataclass(frozen=True)
class EvidenceReferences:
    root: Path
    owned: frozenset[int]


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def tables(conn):
    return {name for name, in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def document_file_references(conn):
    """Recovery locators embedded in the current whole-document file owners."""
    from yt_playlist.repos.state_document_files import MODEL_STATE, TASTE, SYNC, SPOTIFY, ACTION_BACKUPS, PLAYBACK

    if not conn.execute("SELECT 1 FROM pragma_table_xinfo('collection_file_writes') "
                        "WHERE name='file_address'").fetchone():
        return
    for owner in (MODEL_STATE, TASTE, SYNC, SPOTIFY, ACTION_BACKUPS, PLAYBACK):
        for name, document in owner.entries(conn, ''):
            if isinstance(document, dict) and document.get('recovery_filename'):
                yield owner, name, document, None, 'recovery_filename'
            elif isinstance(document, dict) and owner == PLAYBACK and document.get('filename'):
                yield owner, name, document, None, 'filename'
            elif owner == ACTION_BACKUPS:
                for index, item in enumerate(document):
                    if item.get('retained_filename'):
                        yield owner, name, document, index, 'retained_filename'


def publication_file_references(conn):
    from yt_playlist.repos import publication_files

    for table in publication_files.PREFIXES:
        for identity, _, _, filename, _, _ in publication_files.references(conn, table):
            yield table, identity, Path(filename)


def owners(conn):
    source_tables = tables(conn)
    shared_receipts = conn.execute("SELECT 1 FROM pragma_table_xinfo('collection_file_writes') "
                                   "WHERE name='file_address'").fetchone() is not None
    for name, owner in file_owners.owners().items():
        if owner.available(conn):
            yield name, owner, (Reference(Path(path)) for path in owner.references(conn))
    evidence_sql = None
    if 'evidence_file_references' in source_tables:
        evidence_sql = "SELECT r.file_id FROM evidence_file_references r JOIN evidence_file_writes w ON w.id=r.file_id WHERE w.file_status='ready'"
    elif 'evidence_file_writes' in source_tables:
        evidence_sql = 'SELECT id FROM evidence_file_writes WHERE selected=1'
    elif shared_receipts:
        evidence_sql = "SELECT file_address FROM collection_file_writes WHERE kind='listening-evidence' AND selected=1"
    owned = frozenset(row[0] for row in conn.execute(evidence_sql)) if evidence_sql else frozenset()
    evidence = EvidenceReferences(evidence_ledger.directory(conn), owned)
    yield 'choice_evidence', evidence_ledger, (evidence,)
    if served_impression_facts.available(conn):
        root = served_facts.directory(conn)
        yield 'served', served_facts, (Reference(root / served_facts.relative(row['id']))
                                      for row in served_impression_facts.references(conn))
    if shared_receipts:
        root = metadata_runtime_files.directory(conn)
        addresses = conn.execute(
            "SELECT DISTINCT coalesce(pack_file_id,file_address) FROM collection_file_writes "
            "WHERE kind='runtime-metadata' AND selected=1")
        yield 'runtime_metadata', metadata_runtime_files, (
            Reference(metadata_file_contract.record_path(root, address)) for address, in addresses)


def inventory(conn):
    """Explicit owner references plus installed absolute SQL locators."""
    for _, _, references in owners(conn):
        yield from references
    source_tables = tables(conn)
    for _, _, document, index, field in document_file_references(conn):
        path = Path((document if index is None else document[index])[field])
        if path.is_absolute():
            yield Reference(path)
    for _, _, path in publication_file_references(conn):
        if path.is_absolute():
            yield Reference(path)
    for table in source_tables:
        declared = [row[1] for row in conn.execute('PRAGMA main.table_info(' + quote(table) + ')')]
        columns = [name for name in declared if (name == 'filename' or name.endswith('_filename'))
                   and (table, name) != ('action_backups', 'filename')]
        ready = " AND file_status='ready'" if table == 'sample_attributes' and 'file_status' in declared else ''
        for column in columns:
            for row in conn.execute('SELECT DISTINCT ' + quote(column) + ' FROM ' + quote(table)
                    + ' WHERE ' + quote(column) + ' IS NOT NULL' + ready):
                path = Path(row[0])
                if path.is_absolute():
                    yield Reference(path)


def reader_roots(conn):
    from yt_playlist.core import collection_recovery, file_paths
    from yt_playlist.repos import recommendation_outputs, sample_files
    source_tables = tables(conn)
    database = conn.execute('PRAGMA database_list').fetchone()[2]
    memory_key = getattr(conn, '_policy_memory_key', id(conn))
    yield from (file_paths.root_for_database(database, memory_key, domain) for domain in file_owners.owners())
    yield evidence_ledger.directory(conn)
    if served_impression_facts.available(conn):
        yield served_facts.directory(conn)
    if 'collection_file_writes' in source_tables:
        yield metadata_runtime_files.directory(conn)
    for table, module in (('sample_attributes', sample_files), ('album_feedback', collection_recovery),
            ('prepared_outputs', recommendation_outputs)):
        if table in source_tables:
            yield module.directory(conn)
    for table, domain in (('recommendation_policies', 'policies'), ('group_versions', 'groups')):
        if table in source_tables:
            yield file_paths.directory(conn, domain)
    if 'recommendation_chunks' in source_tables:
        yield recommendation_outputs.directory(conn)
