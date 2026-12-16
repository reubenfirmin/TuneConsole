"""Replace listening provenance and player JSON with typed facts and memberships."""
import json
import re

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import player_event_fields
from yt_playlist.repos.state_document_files import PLAYBACK
from .drop_dead_schema_columns import _rewrite_table_sql

NAME = 'relational_listening_event_fields'
SCALARS = tuple(
    f'{name} INTEGER CHECK({name} IN (0,1))' if name in player_event_fields.BOOLEANS
    else f'{name} REAL' if name == 'volume' else f'{name} TEXT'
    for name in player_event_fields.COLUMNS
)
SOURCES = ('CREATE TABLE play_event_sources ('
           'event_id INTEGER NOT NULL REFERENCES play_events(id) ON DELETE CASCADE,'
           "source TEXT NOT NULL CHECK(typeof(source)='text'),PRIMARY KEY(event_id,source))")
SEEDS = ('CREATE TABLE player_event_seeds ('
         'event_id INTEGER NOT NULL REFERENCES player_events(id) ON DELETE CASCADE,'
         'position INTEGER NOT NULL CHECK(position>=0),'
         'recording_id INTEGER REFERENCES recordings(id),unresolved_key TEXT,reason TEXT,'
         'PRIMARY KEY(event_id,position),'
         'CHECK((recording_id IS NULL)<>(unresolved_key IS NULL)))')
INDEXES = {
    'ix_play_event_sources_source': 'CREATE INDEX ix_play_event_sources_source ON play_event_sources(source,event_id)',
    'ix_player_event_seed_recording': 'CREATE INDEX ix_player_event_seed_recording ON player_event_seeds(recording_id,event_id) WHERE recording_id IS NOT NULL',
    'ix_player_event_seed_unresolved': 'CREATE INDEX ix_player_event_seed_unresolved ON player_event_seeds(unresolved_key,event_id) WHERE unresolved_key IS NOT NULL',
    'ix_player_event_capture': 'CREATE INDEX ix_player_event_capture ON player_events(account_id,at,capture_id) WHERE capture_id IS NOT NULL',
}
OLD_SOURCES = "sources TEXT NOT NULL DEFAULT '[]' CHECK(json_type(sources)='array')"
OLD_SOURCE_VIEW = ('CREATE VIEW play_event_sources AS SELECT p.id event_id,s.value source\n'
                   '        FROM play_events p JOIN json_each(p.sources) s')
TRIGGERS = {
    f'exact_play_sources_{operation.lower()}':
        f'CREATE TRIGGER exact_play_sources_{operation.lower()} BEFORE {operation}'
        + (' OF sources' if operation == 'UPDATE' else '')
        + ' ON play_events\n'
        "            WHEN EXISTS(SELECT 1 FROM json_each(NEW.sources) GROUP BY value HAVING min(type)<>'text' OR count(*)>1)\n"
        "            BEGIN SELECT RAISE(ABORT,'Play sources must be unique text values'); END"
    for operation in ('INSERT', 'UPDATE')
}
TRIGGERS.update({
    'mood_taste_retains_recordings_delete':
        'CREATE TRIGGER mood_taste_retains_recordings_delete BEFORE DELETE ON recordings\n'
        "                WHEN (EXISTS(SELECT 1 FROM player_events o,json_each(o.payload) f WHERE o.kind='recommendation_sound' AND f.value->>'recording_id'=OLD.id))\n"
        "                BEGIN SELECT RAISE(ABORT,'A saved mood or taste snapshot retains this identity'); END",
    'mood_taste_retains_recordings_rekey':
        'CREATE TRIGGER mood_taste_retains_recordings_rekey BEFORE UPDATE OF id ON recordings\n'
        "                WHEN NEW.id IS NOT OLD.id AND (EXISTS(SELECT 1 FROM player_events o,json_each(o.payload) f WHERE o.kind='recommendation_sound' AND f.value->>'recording_id'=OLD.id))\n"
        "                BEGIN SELECT RAISE(ABORT,'A saved mood or taste snapshot retains this identity'); END",
})
RATING_TYPES = (("json_type(payload,'$.status')='text'", "typeof(rating_status)='text'"),
                ("json_type(payload,'$.source')='text'", "typeof(rating_source)='text'"))
SOURCE_MEMBERSHIP = 'EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id)'


def _evidence(sql, *, reverse=False):
    replacements = (
        ('json_array_length(p.sources)>0', SOURCE_MEMBERSHIP),
        ('CROSS JOIN json_each(pe.sources) s', 'JOIN play_event_sources s ON s.event_id=pe.id'),
        ('s.value', 's.source'),
    )
    for old, new in replacements:
        sql = sql.replace(new, old) if reverse else sql.replace(old, new)
    return sql


def _ratings(sql, *, reverse=False):
    for old, new in (("payload->>'previous_status'", 'previous_rating_status'),
                     ("payload->>'status'", 'rating_status'), ("payload->>'source'", 'rating_source')):
        sql = sql.replace(new, old) if reverse else sql.replace(old, new)
    return sql


def predecessor(statements):
    result = []
    for sql in statements:
        if sql in (SOURCES, SEEDS, *INDEXES.values()):
            continue
        if re.match(r'CREATE TABLE "?player_events"? \(', sql):
            for declaration in SCALARS:
                sql = sql.replace(', ' + declaration, '').replace(',' + declaration, '')
            for old, new in RATING_TYPES:
                sql = sql.replace(new, old)
            start = sql.index('(') + 1
            sql = sql[:start] + 'payload TEXT,' + sql[start:]
        elif re.match(r'CREATE TABLE "?play_events"? \(', sql):
            start = sql.index('(') + 1
            sql = sql[:start] + OLD_SOURCES + ',' + sql[start:]
        elif sql.startswith('CREATE VIEW confirmed_rating_actions '):
            sql = _ratings(sql, reverse=True)
        elif sql.startswith(('CREATE VIEW eligible_listening_evidence ', 'CREATE VIEW listening_evidence ')):
            sql = _evidence(sql, reverse=True)
        result.append(sql)
    return (*result, OLD_SOURCE_VIEW, *TRIGGERS.values())


def install(conn, _context):
    views = dict(conn.execute("SELECT name,sql FROM sqlite_schema WHERE name IN "
                              "('eligible_listening_evidence','listening_evidence','confirmed_rating_actions')"))
    for trigger in TRIGGERS:
        conn.execute(f'DROP TRIGGER {trigger}')
    for name in (*views, 'play_event_sources'):
        conn.execute(f'DROP VIEW {name}')
    for declaration in SCALARS:
        conn.execute('ALTER TABLE player_events ADD COLUMN ' + declaration)
    conn.execute(SOURCES)
    conn.execute(SEEDS)
    conn.execute('INSERT INTO play_event_sources SELECT p.id,s.value FROM play_events p,json_each(p.sources) s')
    cursor = conn.execute('SELECT id,kind,payload FROM player_events WHERE payload IS NOT NULL ORDER BY id')
    while batch := cursor.fetchmany(500):
        for identity, kind, raw in batch:
            value = json.loads(raw)
            if kind == 'recommendation_sound':
                conn.executemany('INSERT INTO player_event_seeds VALUES (?,?,?,?,?)',
                    ((identity, seed['position'], seed['recording_id'], seed['unresolved_key'], seed['reason'])
                     for seed in value))
                continue
            if kind == 'taste_steering':
                PLAYBACK.write(conn, f'steering:{identity}', value)
                continue
            scalars, details = player_event_fields.split(kind, value)
            if scalars:
                columns = ','.join(f'{name}=?' for name in scalars)
                conn.execute(f'UPDATE player_events SET {columns} WHERE id=?', (*scalars.values(), identity))
            player_event_fields.publish_details(conn, identity, details)
            row = conn.execute('SELECT * FROM player_events WHERE id=?', (identity,)).fetchone()
            if player_event_fields.document(conn, row) != value:
                raise MigrationError(f'Player event {identity} was not preserved')
    conn.execute(_evidence(views['eligible_listening_evidence']))
    conn.execute(_evidence(views['listening_evidence']))
    conn.execute(_ratings(views['confirmed_rating_actions']))
    _rewrite_table_sql(conn, 'player_events', RATING_TYPES)
    conn.execute('ALTER TABLE player_events DROP COLUMN payload')
    conn.execute('ALTER TABLE play_events DROP COLUMN sources')
    for sql in INDEXES.values():
        conn.execute(sql)
    if conn.execute('PRAGMA foreign_key_check').fetchone():
        raise MigrationError('Listening event conversion contains a dangling relationship')


def validate(conn):
    for table, retired in (('player_events', 'payload'), ('play_events', 'sources')):
        if retired in {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}:
            raise MigrationError('Listening JSON remains in SQLite')
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND name IN (?,?,?,?)",
                    tuple(TRIGGERS)).fetchone():
        raise MigrationError('Listening JSON triggers remain installed')
