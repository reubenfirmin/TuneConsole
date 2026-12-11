"""Remove the refresh marker and select one served fit per recording and Vibe."""
from .. import destination_schema
from ..schema_contract import MigrationError, tokens
from yt_playlist.repos.schema_inspection import definitions
SERVED = 'served_vibe_fits'
FIT_COLUMNS = ('recording_id,vibe,score,support,source,measurement_id,prediction_id,'
               'inputs_version,artist_key,subgenre_key,recordings,variance')


NAME = 'vibe_score_storage'


def install(conn, _context):
    released = next(sql for sql in destination_schema.release_definition()['statements']
                    if sql.startswith(f'CREATE VIEW {SERVED} AS'))
    if tokens(definitions(conn, (SERVED,))[SERVED]) != tokens(released):
        raise MigrationError('Unexpected served Vibe fit view')
    source = released.partition(' AS\n')[2]
    if not source:
        raise MigrationError('Missing released Vibe fit definition')
    conn.execute(f'DROP VIEW {SERVED}')
    conn.execute(f'''CREATE VIEW {SERVED} AS
        SELECT {FIT_COLUMNS} FROM (
            SELECT candidate.*,ROW_NUMBER() OVER (
                PARTITION BY recording_id,vibe ORDER BY
                    CASE source WHEN 'audio_measurement' THEN 0
                                WHEN 'acousticbrainz_estimate' THEN 1 ELSE 2 END,
                    inputs_version DESC,score DESC
            ) AS preference FROM ({source}) AS candidate
        ) WHERE preference=1''')
    conn.execute('ALTER TABLE rec_vibe_pending DROP COLUMN rebuild_policy')


def validate(conn):
    columns = {row[1] for row in conn.execute('PRAGMA main.table_info(rec_vibe_pending)')}
    if 'rebuild_policy' in columns or 'evidence_revision' not in columns:
        raise MigrationError('Retired Vibe refresh marker remains')
    if conn.execute("SELECT 1 FROM schema_changes WHERE name='optimize_schema_views'").fetchone():
        return
    view = definitions(conn, (SERVED,)).get(SERVED, '')
    if 'ROW_NUMBER() OVER' not in view or 'PARTITION BY recording_id,vibe' not in view:
        raise MigrationError('Served Vibe scores lack source precedence')
