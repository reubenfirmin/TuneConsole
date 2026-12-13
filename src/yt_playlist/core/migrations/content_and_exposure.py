"""Unify pending identities and move per-subject exposure out of settings."""
from yt_playlist.core import destination_schema
from yt_playlist.core.schema_contract import MigrationError

NAME = 'content_and_exposure'
PREVIOUS = ('CREATE VIEW content_refreshes(', 'CREATE INDEX ix_content_pending_order ',
            'CREATE INDEX ix_recording_pending_content ', 'CREATE TRIGGER enqueue_content_refresh ',
            'CREATE TRIGGER rec_content_recordings_delete ', 'CREATE TRIGGER rec_content_recordings_update ')
TABLES = ('CREATE TABLE content_refresh_queue ', 'CREATE TABLE recommendation_exposure_counts ',
          'CREATE INDEX ix_exposure_subject ')


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith(PREVIOUS + TABLES):
            continue
        if sql.startswith('CREATE TABLE recordings ('):
            sql = sql.replace(', metadata_selections TEXT', ', content_pending_position INTEGER, '
                              'content_pending_revision INTEGER, metadata_selections TEXT')
        result.append(sql)
    result.extend(sql for sql in destination_schema.release_definition()['statements'] if sql.startswith(PREVIOUS))
    return tuple(result)


def install(conn, _context):
    conn.execute("""CREATE TABLE content_refresh_queue (
        position INTEGER PRIMARY KEY AUTOINCREMENT,
        identity_key TEXT NOT NULL UNIQUE,
        revision INTEGER
    )""")
    conn.execute("""INSERT INTO content_refresh_queue(position,identity_key,revision)
                    SELECT position,identity_key,revision FROM content_refreshes""")
    # A new request must never reuse a revision held by an unfinished reader.
    conn.execute("""UPDATE sqlite_sequence SET seq=max(seq,coalesce(
                    (SELECT max(revision) FROM content_refresh_queue),0))
                    WHERE name='content_refresh_queue'""")
    headers = {}
    for event in ('delete', 'update'):
        name = 'rec_content_recordings_' + event
        sql, = conn.execute("SELECT sql FROM sqlite_schema WHERE name=?", (name,)).fetchone()
        headers[event] = sql.partition(' BEGIN ')[0]
        conn.execute(f'DROP TRIGGER {name}')
    conn.execute('DROP VIEW content_refreshes')
    conn.execute('DROP INDEX ix_content_pending_order')
    conn.execute('DROP INDEX ix_recording_pending_content')
    conn.execute("DELETE FROM settings WHERE key GLOB 'content_pending:*' OR key='content_pending_serial'")
    conn.execute("""CREATE VIEW content_refreshes(identity_key,position,revision,bump) AS
                    SELECT identity_key,position,coalesce(revision,position),NULL FROM content_refresh_queue""")
    conn.execute("""CREATE TRIGGER enqueue_content_refresh INSTEAD OF INSERT ON content_refreshes BEGIN
        INSERT INTO content_refresh_queue(identity_key) VALUES(NEW.identity_key)
        ON CONFLICT(identity_key) DO UPDATE SET revision=excluded.position WHERE NEW.bump;
    END""")
    for column in ('content_pending_position', 'content_pending_revision'):
        conn.execute(f'ALTER TABLE recordings DROP COLUMN {column}')
    conn.execute(headers['delete'] + """ BEGIN
        INSERT INTO content_refreshes(identity_key,bump) SELECT OLD.identity_key,1 WHERE OLD.identity_key IS NOT NULL;
    END""")
    conn.execute(headers['update'] + """ BEGIN
        INSERT INTO content_refreshes(identity_key,bump) SELECT OLD.identity_key,1
            WHERE OLD.identity_key IS NOT NULL AND OLD.identity_key IS NOT NEW.identity_key;
        INSERT INTO content_refreshes(identity_key,bump) SELECT NEW.identity_key,1 WHERE NEW.identity_key IS NOT NULL;
    END""")

    conn.execute("""CREATE TABLE recommendation_exposure_counts (
        surface TEXT NOT NULL, subject TEXT NOT NULL, views INTEGER NOT NULL,
        first_shown INTEGER, last_shown INTEGER, PRIMARY KEY(surface,subject)
    ) WITHOUT ROWID""")
    conn.execute('CREATE INDEX ix_exposure_subject ON recommendation_exposure_counts(subject)')
    conn.execute("""INSERT INTO recommendation_exposure_counts(surface,subject,views,first_shown,last_shown)
        SELECT substr(s.key,length('recommendation_impression_counts:')+1),j.key,j.value->>0,
               CASE WHEN j.value->>0=1 THEN j.value->>1 END,j.value->>1
        FROM settings s,json_each(s.value) j WHERE s.key GLOB 'recommendation_impression_counts:*'""")
    conn.execute("DELETE FROM settings WHERE key GLOB 'recommendation_impression_counts:*'")

    # Preserve the exact order of existing lists on the same scale as new
    # scores. Otherwise even the weakest new score would precede every old rank.
    pools = conn.execute("""SELECT DISTINCT p.id,p.eligible_count FROM recommendation_pools p
        JOIN recommendation_surface_pools m ON m.pool_id=p.id
        JOIN recommendation_generation_surfaces h USING(generation_id,surface)
        WHERE h.selected=1 AND h.surface IN ('home','fresh') AND m.mode_key='all'
        AND m.purpose IN ('wheelhouse','explore','comfort','fresh') AND p.live=0""").fetchall()
    for pool, size in pools:
        conn.execute('UPDATE recommendation_pools SET live=1 WHERE id=?', (pool,))
        if size:
            conn.execute('UPDATE recommendation_candidates SET order_key=order_key/? - 1.0 WHERE pool_id=?',
                         (size, pool))


def validate(conn):
    if conn.execute("""SELECT 1 FROM settings WHERE key GLOB 'content_pending:*'
                       OR key='content_pending_serial' OR key GLOB 'recommendation_impression_counts:*'""").fetchone():
        raise MigrationError('Content refreshes or exposure counts remain in settings')
