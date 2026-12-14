"""Replace SQLite JSON enrichment outcomes, artwork retries, DeepSeek access, and musical source keys."""
import json
import math

from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_CLASSIFIER_COLUMNS
from yt_playlist.core.schema_contract import MigrationError
from .drop_dead_schema_columns import _rewrite_table_sql

NAME = 'enrichment_results_and_musical_sources_cutover'

NEW_TABLES = (
    'enrichment_provider_outcomes',
    'paid_description_access',
    'track_source_artwork_releases',
)

PAID_DESCRIPTION_ACCESS_SQL = (
    'CREATE TABLE paid_description_access (\n'
    '    scope TEXT NOT NULL CHECK(length(scope)>0),\n'
    '    credential TEXT NOT NULL,\n'
    '    status TEXT CHECK(status IS NULL OR length(status)>0),\n'
    "    retry_at REAL CHECK(retry_at IS NULL OR (typeof(retry_at) IN ('integer','real') AND abs(retry_at)<=1.7976931348623157e308)),\n"
    "    updated_at REAL CHECK(updated_at IS NULL OR (typeof(updated_at) IN ('integer','real') AND abs(updated_at)<=1.7976931348623157e308)),\n"
    '    evidence_filename TEXT,\n'
    '    evidence_digest TEXT,\n'
    '    CHECK((evidence_filename IS NULL AND evidence_digest IS NULL)\n'
    "       OR (evidence_filename IS NOT NULL AND length(evidence_filename)>0 AND evidence_digest IS NOT NULL\n"
    "           AND length(evidence_digest)=64 AND evidence_digest NOT GLOB '*[^0-9a-f]*')),\n"
    '    CHECK((status IS NOT NULL AND retry_at IS NOT NULL AND updated_at IS NOT NULL)\n'
    '       OR evidence_filename IS NOT NULL),\n'
    '    PRIMARY KEY(scope, credential)\n'
    ') WITHOUT ROWID'
)

TRACK_SOURCE_ARTWORK_RELEASES_SQL = (
    'CREATE TABLE track_source_artwork_releases (\n'
    '    entry_id INTEGER NOT NULL REFERENCES track_sources(id) ON DELETE CASCADE,\n'
    "    position INTEGER NOT NULL CHECK(typeof(position)='integer' AND position>=0),\n"
    '    release_id TEXT NOT NULL CHECK(length(trim(release_id))>0),\n'
    '    PRIMARY KEY(entry_id, position)\n'
    ') WITHOUT ROWID'
)

ENRICHMENT_PROVIDER_OUTCOMES_SQL = (
    'CREATE TABLE enrichment_provider_outcomes (\n'
    '    recording_id INTEGER NOT NULL,\n'
    '    provider TEXT NOT NULL,\n'
    "    position INTEGER NOT NULL CHECK(typeof(position)='integer' AND position>=0),\n"
    "    completed_at REAL NOT NULL CHECK(typeof(completed_at) IN ('integer','real') AND abs(completed_at)<=1.7976931348623157e308),\n"
    '    found INTEGER NOT NULL CHECK(found IN (0,1)),\n'
    '    offered_genre TEXT,\n'
    '    PRIMARY KEY(recording_id, provider, position),\n'
    '    FOREIGN KEY(recording_id, provider) REFERENCES enrichment_provider_state(recording_id, provider) ON DELETE CASCADE\n'
    ') WITHOUT ROWID'
)

OLD_DESCRIPTION_ACCESS_COL = (
    "description_access TEXT CHECK(description_access IS NULL OR\n"
    "    (provider='deepseek' AND json_type(description_access) IS 'object'))"
)
OLD_OUTCOMES_COL = "outcomes TEXT NOT NULL DEFAULT '[]' CHECK(json_type(outcomes) IS 'array')"
OLD_ARTWORK_RELEASE_IDS_COL = 'artwork_release_ids TEXT'

NEW_REC_MUSICAL_SOURCES_SQL = (
    'CREATE TABLE "rec_musical_sources" ('
    "file_receipt_kind TEXT AS ('profile') VIRTUAL,"
    'id INTEGER PRIMARY KEY,'
    'provider TEXT NOT NULL,scope TEXT NOT NULL,entity_id TEXT NOT NULL,'
    'revision INTEGER NOT NULL DEFAULT 1,'
    'accepted_run TEXT,accepted_at REAL CHECK((accepted_run IS NULL)=(accepted_at IS NULL)),'
    "accepted_hash BLOB CHECK(accepted_hash IS NULL OR (accepted_run IS NOT NULL AND typeof(accepted_hash)='blob' AND length(accepted_hash)=32)),"
    'pending_position INTEGER\n'
    "        CHECK(pending_position IS NULL OR (typeof(pending_position)='integer' AND pending_position>=0)),"
    'pending_cursor INTEGER\n'
    "        CHECK(typeof(revision)='integer' AND revision>=1 AND (\n"
    '            (pending_position IS NULL AND pending_cursor IS NULL)\n'
    "            OR (pending_position IS NOT NULL AND typeof(pending_cursor)='integer' AND pending_cursor>=0))),"
    'musical_profile_version TEXT,musical_profile_digest TEXT,musical_profile_prepared_at REAL,'
    'musical_profile_publication BLOB,musical_profile_size INTEGER,musical_profile_file_id INTEGER \n'
    '           CHECK((musical_profile_version IS NULL AND musical_profile_digest IS NULL\n'
    '               AND musical_profile_prepared_at IS NULL AND musical_profile_publication IS NULL\n'
    '               AND musical_profile_size IS NULL AND musical_profile_file_id IS NULL)\n'
    '             OR (musical_profile_version IS NOT NULL AND musical_profile_digest IS NOT NULL\n'
    "               AND musical_profile_prepared_at IS NOT NULL AND typeof(musical_profile_publication)='blob'\n"
    "               AND length(musical_profile_publication)=32 AND typeof(musical_profile_size)='integer'\n"
    '               AND musical_profile_size>0)),'
    'last_queue_position INTEGER\n'
    "        CHECK(last_queue_position IS NULL OR (typeof(last_queue_position)='integer' AND last_queue_position>0)),"
    'UNIQUE(provider,scope,entity_id),'
    'FOREIGN KEY(file_receipt_kind,musical_profile_file_id) REFERENCES collection_file_writes(kind,file_address))'
)

OLD_REC_MUSICAL_SOURCES_SQL = (
    NEW_REC_MUSICAL_SOURCES_SQL
    .replace('id INTEGER PRIMARY KEY,', 'source_key TEXT PRIMARY KEY NOT NULL,', 1)
    .replace('UNIQUE(provider,scope,entity_id),', '', 1)
)

_CLASSIFIER_DEFS = ', '.join(
    f"{col} REAL CHECK({col} IS NULL OR (typeof({col}) IN ('integer','real') AND {col} BETWEEN 0 AND 1))"
    for col in ACOUSTICBRAINZ_CLASSIFIER_COLUMNS
)
_CLASSIFIER_ALL_OR_NONE = 'CHECK(' + ' AND '.join(
    f'({ACOUSTICBRAINZ_CLASSIFIER_COLUMNS[0]} IS NULL)=({col} IS NULL)'
    for col in ACOUSTICBRAINZ_CLASSIFIER_COLUMNS[1:]
) + ')'

NEW_REC_MUSICAL_LINKS_SQL = (
    'CREATE TABLE "rec_musical_links" ('
    'source_id INTEGER NOT NULL REFERENCES rec_musical_sources(id),'
    'recording_id INTEGER NOT NULL REFERENCES recordings(id),'
    f'delivery_id TEXT NOT NULL, {_CLASSIFIER_DEFS}, {_CLASSIFIER_ALL_OR_NONE},'
    'PRIMARY KEY(source_id,recording_id)) WITHOUT ROWID'
)

OLD_REC_MUSICAL_LINKS_SQL = (
    'CREATE TABLE "rec_musical_links" ('
    'source_key TEXT NOT NULL REFERENCES rec_musical_sources(source_key),'
    'recording_id INTEGER NOT NULL REFERENCES recordings(id),'
    f'delivery_id TEXT NOT NULL, {_CLASSIFIER_DEFS}, {_CLASSIFIER_ALL_OR_NONE},'
    'PRIMARY KEY(source_key,recording_id))'
)

SOURCE_INDEXES = (
    'CREATE INDEX ix_musical_source_last_position ON rec_musical_sources(last_queue_position)',
    'CREATE UNIQUE INDEX ix_musical_sources_pending ON rec_musical_sources(pending_position)\n        WHERE pending_position IS NOT NULL',
    'CREATE INDEX ix_rec_musical_sources_musical_profile_file ON rec_musical_sources(musical_profile_file_id) WHERE musical_profile_file_id IS NOT NULL',
    'CREATE INDEX ix_rec_musical_sources_musical_profile_version ON rec_musical_sources(musical_profile_version,id) WHERE musical_profile_version IS NOT NULL',
)
OLD_PROFILE_VERSION_INDEX = (
    'CREATE INDEX ix_rec_musical_sources_musical_profile_version '
    'ON rec_musical_sources(musical_profile_version,source_key) WHERE musical_profile_version IS NOT NULL'
)

LINK_CLASSIFIER_INDEX = (
    'CREATE UNIQUE INDEX ix_musical_links_acousticbrainz_classifiers '
    f'ON rec_musical_links(recording_id) WHERE {ACOUSTICBRAINZ_CLASSIFIER_COLUMNS[0]} IS NOT NULL'
)
NEW_LINK_RECORDING_INDEX = 'CREATE INDEX ix_musical_links_recording ON rec_musical_links(recording_id,source_id)'
OLD_LINK_RECORDING_INDEX = 'CREATE INDEX ix_musical_links_recording ON rec_musical_links(recording_id,source_key)'


def _served_vibe_fits_sql(*, relational_sources):
    join_clause = (
        '    FROM (SELECT l.recording_id,l.source_id,lower(s.entity_id) AS mbid\n'
        '    FROM rec_musical_links l JOIN rec_musical_sources s ON s.id=l.source_id\n'
        if relational_sources else
        '    FROM (SELECT l.recording_id,l.source_key,lower(s.entity_id) AS mbid\n'
        '    FROM rec_musical_links l JOIN rec_musical_sources s USING(source_key)\n'
    )
    branches = []
    for vibe in ('cruise', 'release', 'relax', 'uplift', 'energize', 'concentrate'):
        branches.append(
            f"    SELECT r.id AS recording_id,'{vibe}',r.acousticbrainz_{vibe},1.0,'acousticbrainz_estimate',NULL,NULL,\n"
            '           NULL,NULL,NULL\n'
            + join_clause
            + "    WHERE l.classifier_danceability IS NOT NULL AND s.provider='acousticbrainz' AND s.scope='recording') i JOIN recordings r ON r.id=i.recording_id\n"
            f'    WHERE acousticbrainz_{vibe} IS NOT NULL AND (SELECT MIN(lower(c.mb_recording_id) IS i.mbid)\n'
            '    FROM catalog_tracks c WHERE c.recording_id=r.id)=1 AND EXISTS (\n'
            '    SELECT 1 FROM recording_identifiers identifier INDEXED BY ix_acousticbrainz_musicbrainz_match\n'
            "    WHERE identifier.scheme='musicbrainz' AND identifier.entity_type='recording'\n"
            "      AND identifier.recording_id=r.id AND identifier.source='musicbrainz'\n"
            "      AND identifier.status<>'conflicting' AND identifier.value COLLATE NOCASE=i.mbid)\n"
            '      AND NOT EXISTS (\n'
            '          SELECT 1 FROM recording_vibes rv\n'
            f"          WHERE rv.recording_id=r.id AND rv.vibe='{vibe}'\n"
            "            AND rv.source NOT IN ('provider_measurement','heuristic'))"
        )
    return (
        'CREATE VIEW served_vibe_fits AS\n'
        '    SELECT recording_id,vibe,score,support,source,measurement_id,prediction_id,subgenre_key,recordings,variance\n'
        "    FROM recording_vibes WHERE source NOT IN ('provider_measurement','heuristic')\n"
        '    UNION ALL\n'
        + '    UNION ALL\n'.join(branches)
    )


NEW_SERVED_VIBE_FITS_VIEW = _served_vibe_fits_sql(relational_sources=True)
OLD_SERVED_VIBE_FITS_VIEW = _served_vibe_fits_sql(relational_sources=False)


def predecessor(statements):
    skip_prefixes = tuple(
        prefix
        for table in NEW_TABLES
        for prefix in (f'CREATE TABLE {table} ', f'CREATE TABLE "{table}" ')
    )
    result = []
    for sql in statements:
        if sql.startswith(skip_prefixes):
            continue
        if sql.startswith(('CREATE TABLE enrichment_provider_config ', 'CREATE TABLE "enrichment_provider_config" ')):
            sql = sql.replace(
                'metadata_provider_id INTEGER CHECK(metadata_provider_id IS NULL OR metadata_provider_id>0), ',
                'metadata_provider_id INTEGER CHECK(metadata_provider_id IS NULL OR metadata_provider_id>0), '
                + OLD_DESCRIPTION_ACCESS_COL + ', ',
                1,
            )
        elif sql.startswith(('CREATE TABLE enrichment_provider_state ', 'CREATE TABLE "enrichment_provider_state" ')):
            sql = sql.replace(
                ',PRIMARY KEY(recording_id,provider))',
                ',' + OLD_OUTCOMES_COL + ',PRIMARY KEY(recording_id,provider))',
                1,
            )
        elif sql.startswith(('CREATE TABLE track_sources ', 'CREATE TABLE "track_sources" ')):
            sql = sql.replace(
                ',artwork_status TEXT,',
                ',' + OLD_ARTWORK_RELEASE_IDS_COL + ',artwork_status TEXT,',
                1,
            )
        elif sql.startswith(('CREATE TABLE rec_musical_sources ', 'CREATE TABLE "rec_musical_sources" ')):
            sql = OLD_REC_MUSICAL_SOURCES_SQL
        elif sql.startswith(('CREATE TABLE rec_musical_links ', 'CREATE TABLE "rec_musical_links" ')):
            sql = OLD_REC_MUSICAL_LINKS_SQL
        elif sql.startswith('CREATE INDEX ix_rec_musical_sources_musical_profile_version '):
            sql = OLD_PROFILE_VERSION_INDEX
        elif sql.startswith('CREATE INDEX ix_musical_links_recording '):
            sql = OLD_LINK_RECORDING_INDEX
        elif sql.startswith('CREATE VIEW served_vibe_fits '):
            sql = OLD_SERVED_VIBE_FITS_VIEW
        result.append(sql)
    return tuple(result)


def _decode_json(raw, expected_type, message):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise MigrationError(message) from exc
    if not isinstance(value, expected_type):
        raise MigrationError(message)
    return value


def _is_finite_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _is_sha256_hex(value):
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in '0123456789abcdef' for ch in value)
    )


def _migrate_paid_description_access(conn):
    if conn.execute(
        "SELECT 1 FROM enrichment_provider_config WHERE provider<>'deepseek' AND description_access IS NOT NULL LIMIT 1"
    ).fetchone():
        raise MigrationError('Unexpected paid description access owner')
    conn.execute(PAID_DESCRIPTION_ACCESS_SQL)
    row = conn.execute(
        "SELECT description_access FROM enrichment_provider_config WHERE provider='deepseek' AND description_access IS NOT NULL"
    ).fetchone()
    if row is not None:
        access_map = _decode_json(row[0], dict, 'Invalid stored paid description access')
        rows = []
        allowed_keys = {'status', 'retry_at', 'updated_at', 'evidence_filename', 'evidence_digest'}
        for raw_key, entry in sorted(access_map.items()):
            if not isinstance(raw_key, str) or ':' not in raw_key or not isinstance(entry, dict):
                raise MigrationError('Invalid stored paid description access')
            scope, credential = raw_key.split(':', 1)
            if not scope or set(entry) - allowed_keys:
                raise MigrationError('Invalid stored paid description access')
            status = entry.get('status')
            retry_at = entry.get('retry_at')
            updated_at = entry.get('updated_at')
            filename = entry.get('evidence_filename')
            digest = entry.get('evidence_digest')
            if status is not None and (not isinstance(status, str) or not status):
                raise MigrationError('Invalid stored paid description access')
            if retry_at is not None and not _is_finite_number(retry_at):
                raise MigrationError('Invalid stored paid description access')
            if updated_at is not None and not _is_finite_number(updated_at):
                raise MigrationError('Invalid stored paid description access')
            if (filename is None) != (digest is None):
                raise MigrationError('Invalid stored paid description access')
            if filename is not None and (not isinstance(filename, str) or not filename or not _is_sha256_hex(digest)):
                raise MigrationError('Invalid stored paid description access')
            if not ((status is not None and retry_at is not None and updated_at is not None) or filename is not None):
                raise MigrationError('Invalid stored paid description access')
            rows.append((scope, credential, status, float(retry_at) if retry_at is not None else None,
                         float(updated_at) if updated_at is not None else None, filename, digest))
        if rows:
            conn.executemany(
                'INSERT INTO paid_description_access('
                'scope,credential,status,retry_at,updated_at,evidence_filename,evidence_digest) '
                'VALUES (?,?,?,?,?,?,?)',
                rows,
            )
    _rewrite_table_sql(
        conn,
        'enrichment_provider_config',
        ((OLD_DESCRIPTION_ACCESS_COL, 'description_access TEXT'),),
    )
    conn.execute('ALTER TABLE enrichment_provider_config DROP COLUMN description_access')


def _migrate_artwork_releases(conn):
    conn.execute(TRACK_SOURCE_ARTWORK_RELEASES_SQL)
    cursor = conn.execute('SELECT id,artwork_release_ids FROM track_sources WHERE artwork_release_ids IS NOT NULL')
    expected_total = 0
    while batch := cursor.fetchmany(1000):
        rows = []
        for entry_id, raw in batch:
            items = _decode_json(raw, list, 'Invalid stored artwork release IDs')
            for pos, release_id in enumerate(items):
                if not isinstance(release_id, str) or not release_id.strip():
                    raise MigrationError('Invalid stored artwork release IDs')
                rows.append((entry_id, pos, release_id.strip()))
        if rows:
            expected_total += len(rows)
            conn.executemany(
                'INSERT INTO track_source_artwork_releases(entry_id,position,release_id) VALUES (?,?,?)',
                rows,
            )
    if conn.execute('SELECT count(*) FROM track_source_artwork_releases').fetchone()[0] != expected_total:
        raise MigrationError('Artwork release ID conversion count mismatch')
    conn.execute('ALTER TABLE track_sources DROP COLUMN artwork_release_ids')


def _migrate_provider_outcomes(conn):
    conn.execute(ENRICHMENT_PROVIDER_OUTCOMES_SQL)
    cursor = conn.execute(
        "SELECT recording_id,provider,outcomes FROM enrichment_provider_state WHERE outcomes<>'[]'"
    )
    expected_total = 0
    while batch := cursor.fetchmany(2000):
        rows = []
        for recording_id, provider, raw in batch:
            items = _decode_json(raw, list, 'Invalid stored enrichment provider outcomes')
            if not items:
                raise MigrationError('Invalid stored enrichment provider outcomes')
            for pos, item in enumerate(items):
                if not isinstance(item, list) or len(item) != 3:
                    raise MigrationError('Invalid stored enrichment provider outcomes')
                completed_at, found, genre = item
                if not _is_finite_number(completed_at):
                    raise MigrationError('Invalid stored enrichment provider outcomes')
                if type(found) is bool:
                    found_int = int(found)
                elif type(found) is int and found in (0, 1):
                    found_int = found
                else:
                    raise MigrationError('Invalid stored enrichment provider outcomes')
                if genre is not None and not isinstance(genre, str):
                    raise MigrationError('Invalid stored enrichment provider outcomes')
                rows.append((recording_id, provider, pos, float(completed_at), found_int, genre))
        if rows:
            expected_total += len(rows)
            conn.executemany(
                'INSERT INTO enrichment_provider_outcomes('
                'recording_id,provider,position,completed_at,found,offered_genre) '
                'VALUES (?,?,?,?,?,?)',
                rows,
            )
    if conn.execute('SELECT count(*) FROM enrichment_provider_outcomes').fetchone()[0] != expected_total:
        raise MigrationError('Enrichment provider outcome conversion count mismatch')
    _rewrite_table_sql(
        conn,
        'enrichment_provider_state',
        ((OLD_OUTCOMES_COL, "outcomes TEXT NOT NULL DEFAULT '[]'"),),
    )
    conn.execute('ALTER TABLE enrichment_provider_state DROP COLUMN outcomes')


def _migrate_musical_sources_and_links(conn):
    if conn.execute(
        'SELECT 1 FROM rec_musical_sources GROUP BY provider,scope,entity_id HAVING COUNT(*)>1 LIMIT 1'
    ).fetchone():
        raise MigrationError('Duplicate musical source identity')
    if conn.execute(
        'SELECT 1 FROM rec_musical_links l LEFT JOIN rec_musical_sources s ON s.source_key=l.source_key '
        'WHERE s.source_key IS NULL LIMIT 1'
    ).fetchone():
        raise MigrationError('Orphaned musical source link')

    old_source_count = conn.execute('SELECT count(*) FROM rec_musical_sources').fetchone()[0]
    old_link_count = conn.execute('SELECT count(*) FROM rec_musical_links').fetchone()[0]
    preserve_rowid = conn.execute('SELECT 1 FROM rec_musical_sources WHERE rowid<=0 LIMIT 1').fetchone() is None

    conn.execute('CREATE TEMP TABLE _migrating_musical_source_map(source_key TEXT PRIMARY KEY, source_id INTEGER NOT NULL UNIQUE)')
    if preserve_rowid:
        conn.execute(
            'INSERT INTO temp._migrating_musical_source_map(source_key,source_id) '
            'SELECT source_key,rowid FROM main.rec_musical_sources'
        )
    else:
        conn.execute(
            'INSERT INTO temp._migrating_musical_source_map(source_key,source_id) '
            'SELECT source_key,ROW_NUMBER() OVER (ORDER BY source_key) FROM main.rec_musical_sources'
        )
    conn.execute('CREATE TEMP TABLE _migrating_musical_links AS SELECT * FROM main.rec_musical_links')

    conn.execute('DROP VIEW served_vibe_fits')
    conn.execute('DROP TABLE main.rec_musical_links')

    conn.execute(
        NEW_REC_MUSICAL_SOURCES_SQL.replace(
            'CREATE TABLE "rec_musical_sources" (',
            'CREATE TABLE "__new_rec_musical_sources" (',
            1,
        )
    )
    source_cols = (
        'provider,scope,entity_id,revision,accepted_run,accepted_at,accepted_hash,'
        'pending_position,pending_cursor,musical_profile_version,musical_profile_digest,'
        'musical_profile_prepared_at,musical_profile_publication,musical_profile_size,'
        'musical_profile_file_id,last_queue_position'
    )
    conn.execute(
        f'INSERT INTO main.__new_rec_musical_sources(id,{source_cols}) '
        'SELECT m.source_id,' + ','.join(f's.{c}' for c in source_cols.split(','))
        + ' FROM main.rec_musical_sources s '
        'JOIN temp._migrating_musical_source_map m ON m.source_key=s.source_key'
    )
    if conn.execute('SELECT count(*) FROM main.__new_rec_musical_sources').fetchone()[0] != old_source_count:
        raise MigrationError('Musical source conversion count mismatch')

    conn.execute('DROP TABLE main.rec_musical_sources')
    conn.execute('ALTER TABLE main.__new_rec_musical_sources RENAME TO rec_musical_sources')
    for index_sql in SOURCE_INDEXES:
        conn.execute(index_sql)

    conn.execute(NEW_REC_MUSICAL_LINKS_SQL)
    classifier_cols = ','.join(ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
    conn.execute(
        f'INSERT INTO main.rec_musical_links(source_id,recording_id,delivery_id,{classifier_cols}) '
        'SELECT m.source_id,l.recording_id,l.delivery_id,'
        + ','.join(f'l.{c}' for c in ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
        + ' FROM temp._migrating_musical_links l '
        'JOIN temp._migrating_musical_source_map m ON m.source_key=l.source_key'
    )
    classifier_diff = ' OR '.join(
        f'new.{c} IS NOT old.{c}' for c in ACOUSTICBRAINZ_CLASSIFIER_COLUMNS
    )
    if (
        conn.execute('SELECT count(*) FROM main.rec_musical_links').fetchone()[0] != old_link_count
        or conn.execute(
            'SELECT 1 FROM temp._migrating_musical_links old '
            'JOIN temp._migrating_musical_source_map m ON m.source_key=old.source_key '
            'LEFT JOIN main.rec_musical_links new ON new.source_id=m.source_id AND new.recording_id=old.recording_id '
            f'WHERE new.source_id IS NULL OR new.delivery_id IS NOT old.delivery_id OR {classifier_diff} '
            'LIMIT 1'
        ).fetchone()
    ):
        raise MigrationError('Musical link conversion mismatch')

    conn.execute('DROP TABLE temp._migrating_musical_links')
    conn.execute('DROP TABLE temp._migrating_musical_source_map')
    conn.execute(LINK_CLASSIFIER_INDEX)
    conn.execute(NEW_LINK_RECORDING_INDEX)
    conn.execute(NEW_SERVED_VIBE_FITS_VIEW)


def install(conn, _context):
    _migrate_paid_description_access(conn)
    _migrate_artwork_releases(conn)
    _migrate_provider_outcomes(conn)
    _migrate_musical_sources_and_links(conn)
    if conn.execute('PRAGMA foreign_key_check').fetchone():
        raise MigrationError('Foreign-key violation after enrichment and musical source cutover')


def validate(conn):
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if not set(NEW_TABLES) <= tables:
        raise MigrationError('Missing relational enrichment storage tables')
    for table, retired_col in (
        ('enrichment_provider_config', 'description_access'),
        ('track_sources', 'artwork_release_ids'),
        ('enrichment_provider_state', 'outcomes'),
        ('rec_musical_sources', 'source_key'),
        ('rec_musical_links', 'source_key'),
    ):
        cols = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
        if retired_col in cols:
            raise MigrationError(f'Retired JSON column remains: {table}.{retired_col}')
    if 'id' not in {row[1] for row in conn.execute('PRAGMA table_info(rec_musical_sources)')}:
        raise MigrationError('Missing integer ID on rec_musical_sources')
    if 'source_id' not in {row[1] for row in conn.execute('PRAGMA table_info(rec_musical_links)')}:
        raise MigrationError('Missing integer source_id on rec_musical_links')
