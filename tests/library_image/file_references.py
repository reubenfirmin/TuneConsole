"""Discover files and reader roots for private test libraries."""
from dataclasses import dataclass
from pathlib import Path
import time

from yt_playlist.core import evidence_ledger, metadata_file_contract
from yt_playlist.core.migrations import metadata_runtime_cutover
from yt_playlist.composition import file_owners
from yt_playlist.repos import metadata_runtime_files, served_facts, served_impression_facts
from yt_playlist.repos import paid_description_access
from yt_playlist.core.metadata_contract import ALTERNATIVE_SECONDS


@dataclass(frozen=True)
class Reference:
    path: Path
    required: bool = True


@dataclass(frozen=True)
class EvidenceReferences:
    root: Path
    owned: frozenset[int]
    before_layout: bool


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def tables(conn):
    return {name for name, in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


_ACCESS_BACKUP_PREFIX = 'album-description:access:'


def description_access_in_provider_row(conn):
    return conn.execute("SELECT 1 FROM pragma_table_info('enrichment_provider_config') "
                        "WHERE name='description_access'").fetchone() is not None


def description_access_receipts(conn, *, provider_row):
    if 'paid_description_access' in tables(conn):
        return ()
    if provider_row:
        return conn.execute('''
            SELECT ? || access.key, json_extract(access.value,'$.evidence_filename'),
                   json_extract(access.value,'$.evidence_digest')
            FROM enrichment_provider_config AS config, json_each(config.description_access) AS access
            WHERE config.provider='deepseek' AND json_extract(access.value,'$.evidence_filename') IS NOT NULL
            ORDER BY access.key
        ''', (_ACCESS_BACKUP_PREFIX,))
    if 'settings' not in tables(conn):
        return ()
    # The capture tool also inventories installed libraries before upgrading them.
    return conn.execute("""
        SELECT key,json_extract(value,'$.evidence_filename'),json_extract(value,'$.evidence_digest')
        FROM settings WHERE key GLOB ? AND json_extract(value,'$.evidence_filename') IS NOT NULL
        ORDER BY key
    """, (_ACCESS_BACKUP_PREFIX + '*',))


def setting_file_references(conn):
    from yt_playlist.core import collection_owners
    from yt_playlist.repos import recommendation_outputs
    from yt_playlist.repos import spotify_records
    from yt_playlist.repos import model_state

    if 'settings' not in tables(conn):
        return
    for owner, (key, _) in recommendation_outputs.SAVED_OUTPUTS.items():
        legacy = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        reference = json.loads(legacy[0]) if legacy and legacy[0] else None
        if reference is not None:
            yield key, '$.filename', Path(reference['filename'])
    from yt_playlist.repos.sync_state import ATTEMPT
    keys = (*model_state.KEYS.values(), *collection_owners.TASTE_CONTROLS.values(), ATTEMPT)
    for key, filename in conn.execute("SELECT key,value->>'recovery_filename' FROM settings WHERE key IN (" +
                                      ','.join('?' for _ in keys) + ')', keys):
        if filename is not None:
            yield key, '$.recovery_filename', Path(filename)
    for prefix in spotify_records.FILE_PREFIXES:
        for key, filename in conn.execute("SELECT key,value->>'recovery_filename' FROM settings WHERE key GLOB ?",
                                           (prefix + '*',)):
            if filename is not None:
                yield key, '$.recovery_filename', Path(filename)
    for key, filename in conn.execute("SELECT key,value->>'$[0]' FROM settings WHERE key GLOB ?",
                                      ('recommendation_policy_body:*',)):
        yield key, '$[0]', Path(filename)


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


def _has_table(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _runtime_choice_relation(conn):
    installed = conn.execute("SELECT 1 FROM sqlite_schema WHERE name='current_runtime_choices'").fetchone()
    return 'current_runtime_choices' if installed else 'metadata_runtime_choices'


def publication_file_references(conn):
    from yt_playlist.repos import publication_files

    for table, prefix in publication_files.PREFIXES.items():
        if _has_table(conn, table):
            if table == publication_files.REPORT_TABLE:
                if _has_table(conn, 'recommendation_report_parts'):
                    for identity, filename in conn.execute('SELECT id,filename FROM recommendation_report_parts'):
                        yield table, identity, Path(filename)
                continue
            if not conn.execute("SELECT 1 FROM pragma_table_info(?) WHERE name='files'", (table,)).fetchone():
                continue
            for identity, filename in conn.execute(
                f'SELECT f.value->>0,f.value->>3 FROM {table} p,json_each(p.files) f'
            ):
                yield table, identity, Path(filename)
            continue
        for identity, _, _, filename, _, _ in publication_files.references(conn, table):
            yield table, identity, Path(filename)
        if 'settings' in tables(conn) and not publication_files.PREPARATION.available(conn):
            relation = ('prepared_display_manifests'
                        if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='view' AND name='prepared_display_manifests'").fetchone()
                        else 'settings')
            if prefix == publication_files.REPORT:
                sql = (f"SELECT f.value->>0,f.value->>1 FROM {relation} p,json_each(p.value,'$.parts') f "
                       "WHERE p.key GLOB ? AND f.type='array'")
            else:
                sql = (f"SELECT f.value->>0,f.value->>3 FROM {relation} p,json_each(p.value,'$.files') f "
                       "WHERE p.key GLOB ? AND f.type='array'")
            for identity, filename in conn.execute(sql, (prefix + '*',)):
                yield table, identity, Path(filename)


def _runtime_revisions(conn, source_tables):
    source_cols = {row[1] for row in conn.execute("PRAGMA table_info('rec_musical_sources')")}
    if 'metadata_runtime_providers' not in source_tables and 'source_key' not in source_cols:
        yield from metadata_runtime_files.active_references(conn, choice_relation=_runtime_choice_relation(conn))
        return
    if 'metadata_runtime_providers' not in source_tables:
        choice_relation = _runtime_choice_relation(conn)
        for recording, code, at in conn.execute(
                'SELECT s.recording_id,p.metadata_provider_id,s.at FROM enrichment_provider_state s '
                'JOIN enrichment_provider_config p ON p.provider=s.provider AND p.metadata_provider_id IS NOT NULL '
                "WHERE s.status<>'queued'"):
            yield 'alternatives', (recording, code), float(at), False
        for key, revision in conn.execute('SELECT source_key,revision FROM rec_musical_sources'):
            yield 'native', (key,), revision, True
        for identity, revision in conn.execute(f'SELECT id,revision FROM {choice_relation}'):
            for number in range(1, revision + 1):
                yield 'choices', (identity,), number, True
        for identity, revision in conn.execute(
                'SELECT runtime_id,runtime_revision FROM metadata_conflicts WHERE runtime_id IS NOT NULL'):
            yield 'conflicts', (identity,), revision, True
        return
    # Capture the installed layout before applying pending migrations in a workspace.
    for recording, provider, at in conn.execute(
            'SELECT s.recording_id,p.id,s.at FROM enrichment_provider_state s '
            "JOIN metadata_runtime_providers p ON p.name=s.provider WHERE s.at>? AND s.status<>'queued'",
            (time.time() - ALTERNATIVE_SECONDS,)):
        yield 'alternatives', (recording, provider), float(at), False
    for key, revision in conn.execute('SELECT source_key,revision FROM rec_musical_sources'):
        yield 'native', (key,), revision, True
    for identity, revision in conn.execute('SELECT id,revision FROM metadata_runtime_choices'):
        for number in range(1, revision + 1):
            yield 'choices', (identity,), number, True
    for identity, revision in conn.execute('SELECT id,revision FROM metadata_runtime_conflicts'):
        yield 'conflicts', (identity,), revision, True


def owners(conn):
    from yt_playlist.core.migrations import audio_file_layout, metadata_file_layout, vibe_file_layout

    source_tables = tables(conn)
    shared_receipts = conn.execute("SELECT 1 FROM pragma_table_xinfo('collection_file_writes') "
                                   "WHERE name='file_address'").fetchone() is not None
    for name, owner in file_owners.owners().items():
        if owner.available(conn) or (name == 'profiles' and 'recording_profile_files' in source_tables):
            references = {'embeddings': audio_file_layout.installed_embedding_paths,
                          'vibe-models': vibe_file_layout.installed_model_paths,
                          'vibe-provenance': vibe_file_layout.installed_provenance_paths,
                          'profiles': metadata_file_layout.installed_profile_paths}.get(name, owner.references)
            yield name, owner, (Reference(Path(path)) for path in references(conn))
    evidence_sql = None
    if 'evidence_file_references' in source_tables:
        evidence_sql = "SELECT r.file_id FROM evidence_file_references r JOIN evidence_file_writes w ON w.id=r.file_id WHERE w.file_status='ready'"
    elif 'evidence_file_writes' in source_tables:
        evidence_sql = 'SELECT id FROM evidence_file_writes WHERE selected=1'
    elif shared_receipts:
        evidence_sql = "SELECT file_address FROM collection_file_writes WHERE kind='listening-evidence' AND selected=1"
    owned = frozenset(row[0] for row in conn.execute(evidence_sql)) if evidence_sql else frozenset()
    from yt_playlist.core.migrations import managed_layout
    current = (conn.execute("SELECT 1 FROM pragma_table_info('schema_changes') WHERE name='name'").fetchone()
               and conn.execute("SELECT 1 FROM schema_changes WHERE name=?", (managed_layout.NAME,)).fetchone())
    evidence = EvidenceReferences(evidence_ledger.directory(conn), owned, not current)
    yield 'choice_evidence', evidence_ledger, (evidence,)
    if served_impression_facts.available(conn):
        root = served_facts.directory(conn)
        yield 'served', served_facts, (Reference(root / served_facts.relative(row['id']))
                                      for row in served_impression_facts.references(conn))
    if (('metadata_runtime_choices' in source_tables or _runtime_choice_relation(conn) == 'current_runtime_choices')
            and metadata_runtime_cutover.runtime_active(conn)):
        revisions = _runtime_revisions(conn, source_tables)
        if 'metadata_file_references' in source_tables:
            root = metadata_runtime_files.directory(conn)
            def installed_metadata_references():
                for kind, owner, revision, required in revisions:
                    row = conn.execute('SELECT file_id FROM metadata_file_references '
                        'WHERE kind=? AND owner_key=? AND revision_key=?',
                        (kind, metadata_file_contract.owner_key(kind, owner),
                         metadata_file_contract.revision_key(revision))).fetchone()
                    path = (metadata_file_contract.record_path(root, row[0]) if row else
                            metadata_file_layout.metadata_path(root, kind, owner, revision))
                    yield Reference(path, required)
            selected = installed_metadata_references()
        elif 'metadata_file_writes' in source_tables:
            root = metadata_runtime_files.directory(conn)
            def installed_selected_metadata():
                for kind, owner, revision, required in revisions:
                    row = conn.execute('SELECT id FROM metadata_file_writes WHERE '
                        'kind=? AND owner_key=? AND revision_key=? AND selected=1',
                        (kind, metadata_file_contract.owner_key(kind, owner),
                         metadata_file_contract.revision_key(revision))).fetchone()
                    path = (metadata_file_contract.record_path(root, row[0]) if row else
                            metadata_file_layout.metadata_path(root, kind, owner, revision))
                    yield Reference(path, required)
            selected = installed_selected_metadata()
        elif shared_receipts:
            selected = (Reference(path, required)
                        for path, required in metadata_file_layout.installed_metadata_paths(conn, revisions))
        else:
            root = metadata_runtime_files.directory(conn)
            selected = (Reference(metadata_file_layout.metadata_path(root, kind, owner, revision), required)
                        for kind, owner, revision, required in revisions)
        yield 'runtime_metadata', metadata_runtime_files, selected


def action_backup_references(conn):
    if any(row[1] == 'backup_inventory' for row in conn.execute('PRAGMA main.table_info(actions)')):
        for action, position, filename in conn.execute("""
                SELECT a.id, item.key, item.value->>'retained_filename'
                FROM actions a JOIN json_each(a.backup_inventory) item
                WHERE item.value->>'retained_filename' IS NOT NULL"""):
            yield action, position, Path(filename)


def inventory(conn):
    """Explicit owner references plus installed absolute SQL locators."""
    for _, _, references in owners(conn):
        yield from references
    source_tables = tables(conn)
    for _, filename, _ in description_access_receipts(conn, provider_row=description_access_in_provider_row(conn)):
        if (path := Path(filename)).is_absolute():
            yield Reference(path)
    for _, _, path in setting_file_references(conn):
        if path.is_absolute():
            yield Reference(path)
    for _, _, document, index, field in document_file_references(conn):
        path = Path((document if index is None else document[index])[field])
        if path.is_absolute():
            yield Reference(path)
    for _, _, path in publication_file_references(conn):
        if path.is_absolute():
            yield Reference(path)
    for _, _, path in action_backup_references(conn):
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
    from yt_playlist.core.migrations import legacy_metadata_delivery_files as metadata_delivery_files
    from yt_playlist.repos import recommendation_output_records
    source_tables = tables(conn)
    database = conn.execute('PRAGMA database_list').fetchone()[2]
    memory_key = getattr(conn, '_policy_memory_key', id(conn))
    yield from (file_paths.root_for_database(database, memory_key, domain) for domain in file_owners.owners())
    yield evidence_ledger.directory(conn)
    if served_impression_facts.available(conn):
        yield served_facts.directory(conn)
    if (conn.execute("SELECT 1 FROM main.sqlite_schema WHERE type='view' AND name='current_runtime_choices'").fetchone() is not None
            or _runtime_choice_relation(conn) == 'current_runtime_choices'):
        yield metadata_runtime_files.directory(conn)
    for table, module in (('sample_attributes', sample_files), ('album_feedback', collection_recovery),
            ('prepared_outputs', recommendation_outputs), ('metadata_deliveries', metadata_delivery_files)):
        if table in source_tables:
            yield module.directory(conn)
    for table, domain in (('recommendation_policies', 'policies'), ('group_versions', 'groups')):
        if table in source_tables:
            yield file_paths.directory(conn, domain)
    if 'recommendation_chunks' in source_tables:
        yield recommendation_outputs.directory(conn)
