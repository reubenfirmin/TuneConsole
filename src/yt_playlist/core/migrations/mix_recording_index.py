"""Cover the current recording facts read when choosing live Mix Tapes."""
from yt_playlist.repos.recording_selection import MARKED_MIX_SOURCE_INDEX, MIX_RECORDING_INDEX

from ..schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions


NAME = 'mix_recording_index'
INDEXES = (MIX_RECORDING_INDEX, MARKED_MIX_SOURCE_INDEX)


def install(conn, _context):
    conn.execute(f'''CREATE INDEX {MIX_RECORDING_INDEX} ON recordings(
        id,identity_key,effective_artist,effective_album,effective_genre_key,effective_unresolved_genre,
        effective_duration_s,effective_mb_year,is_discovery,has_eligible_listen,primary_credit_artist_id,
        redirect_recording_id,has_playable_source,has_saved_source,in_collection_album)
        WHERE redirect_recording_id IS NULL AND has_playable_source
          AND (has_saved_source OR has_eligible_listen OR in_collection_album OR is_discovery)''')
    conn.execute(f'''CREATE INDEX {MARKED_MIX_SOURCE_INDEX} ON track_sources(recording_id)
        WHERE mix_context IS NOT NULL''')


def validate(conn):
    if set(INDEXES) != definitions(conn, INDEXES).keys():
        raise MigrationError('Mix recording selection index is missing')
