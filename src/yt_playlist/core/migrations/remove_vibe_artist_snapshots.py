"""Use existing recording credits and retire JSON cohort jobs."""
import json

from ..schema_contract import MigrationError
from .acousticbrainz_score_columns import view_sql as previous_view_sql

NAME = 'remove_vibe_artist_snapshots'
INDEX = 'CREATE INDEX idx_vibe_artist_genre ON recording_vibes(artist_key,subgenre_key,recording_id,vibe)'
TRIGGER = "CREATE TRIGGER vibe_sample_reassociation AFTER UPDATE OF recording_id ON track_sources WHEN NEW.video_id IS NOT NULL AND (NEW.recording_id<>OLD.recording_id) BEGIN INSERT INTO rec_vibe_pending(group_key) SELECT DISTINCT json_array('artist_genre',artist_key,subgenre_key) FROM recording_vibes WHERE recording_id=OLD.recording_id AND artist_key IS NOT NULL AND subgenre_key IS NOT NULL ON CONFLICT(group_key) DO UPDATE SET revision=revision+1,cursor='';INSERT INTO rec_vibe_pending(group_key) SELECT DISTINCT json_array('artist',artist_key,NULL) FROM recording_vibes WHERE recording_id=OLD.recording_id AND artist_key IS NOT NULL ON CONFLICT(group_key) DO UPDATE SET revision=revision+1,cursor='';INSERT INTO rec_vibe_pending(group_key) SELECT DISTINCT json_array('genre',NULL,subgenre_key) FROM recording_vibes WHERE recording_id=OLD.recording_id AND subgenre_key IS NOT NULL ON CONFLICT(group_key) DO UPDATE SET revision=revision+1,cursor='';DELETE FROM recording_vibes WHERE recording_id=OLD.recording_id;DELETE FROM measurement_samples WHERE sample_id IN (SELECT id FROM sample_attributes WHERE video_id=NEW.video_id);UPDATE sample_attributes SET recording_id=NEW.recording_id WHERE video_id=NEW.video_id;INSERT INTO content_refreshes(identity_key,bump) SELECT subject,1 FROM (WITH subjects(subject) AS (SELECT identity_key FROM recordings WHERE id IN (OLD.recording_id,NEW.recording_id)) SELECT subject FROM subjects) WHERE subject IS NOT NULL; END"


def view_sql():
    return previous_view_sql().replace('prediction_id,artist_key,subgenre_key', 'prediction_id,subgenre_key').replace(
        'NULL,NULL,NULL,NULL\n', 'NULL,NULL,NULL\n')


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith('CREATE TABLE "recording_vibes" ('):
            sql = sql.replace('prediction_id INTEGER,subgenre_key', 'prediction_id INTEGER,artist_key TEXT,subgenre_key')
        elif sql.startswith('CREATE VIEW served_vibe_fits AS'):
            sql = previous_view_sql()
        result.append(sql)
    return (*result, INDEX, TRIGGER)


def install(conn, _context):
    # These obsolete jobs are discarded, without translating or replaying them.
    conn.execute("DELETE FROM rec_vibe_pending WHERE ltrim(group_key) GLOB '[[]*' OR ltrim(group_key) GLOB '{*'")
    changed = False
    cursor = conn.execute("SELECT recording_id,vibe,artist_key FROM recording_vibes WHERE source='audio_measurement'")
    while batch := cursor.fetchmany(128):
        for recording, vibe, raw in batch:
            previous = json.loads(raw) if raw is not None else []
            if not isinstance(previous, list) or any(type(artist) is not int or artist < 1 for artist in previous):
                raise MigrationError('Invalid saved Vibe artist credits')
            current = {row[0] for row in conn.execute(
                'SELECT DISTINCT c.artist_id FROM track_sources e JOIN entry_artists c ON c.entry_id=e.id '
                'WHERE e.recording_id=?', (recording,))}
            admitted = current if 0 < len(current) <= 16 else set()
            if set(previous) != admitted:
                changed = True
                conn.executemany('INSERT INTO rec_vibe_pending(group_key) VALUES (?) '
                    "ON CONFLICT(group_key) DO UPDATE SET revision=revision+1,cursor=''",
                    ((f'@joint-artist:{vibe}:{artist}',) for artist in sorted(set(previous) | current)))
    if changed:
        conn.execute('UPDATE rec_vibe_pending SET evidence_revision=evidence_revision+1 WHERE position=0')
    conn.execute('DROP TRIGGER vibe_sample_reassociation')
    conn.execute('DROP VIEW served_vibe_fits')
    conn.execute('DROP INDEX idx_vibe_artist_genre')
    conn.execute('ALTER TABLE recording_vibes DROP COLUMN artist_key')
    conn.execute(view_sql())


def validate(conn):
    if any(row[1] == 'artist_key' for row in conn.execute('PRAGMA table_info(recording_vibes)')):
        raise MigrationError('Duplicated Vibe artist credits still exist')
    if conn.execute("SELECT 1 FROM sqlite_schema WHERE name IN ('vibe_sample_reassociation','idx_vibe_artist_genre')").fetchone():
        raise MigrationError('Retired Vibe artist storage still exists')
    if conn.execute("SELECT 1 FROM rec_vibe_pending WHERE ltrim(group_key) GLOB '[[]*' OR ltrim(group_key) GLOB '{*'").fetchone():
        raise MigrationError('Obsolete JSON Vibe jobs still exist')
