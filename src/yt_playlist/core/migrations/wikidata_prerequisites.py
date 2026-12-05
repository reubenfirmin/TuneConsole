"""Reopen Wikidata skips recorded without the current MusicBrainz identity."""
from yt_playlist.repos.enrichment_sql import WIKIDATA_READY

NAME = 'wikidata_prerequisites'


def install(conn, _context):
    # A no-ID skip was previously stored as no_match. Also retry a miss that
    # predates the current ID, since its query could not have used that ID.
    conn.execute(f'''WITH inputs AS MATERIALIZED (
        SELECT r.id,r.effective_mb_recording_id mb_recording_id,MIN(i.observed_at) first_id_at
        FROM recordings r LEFT JOIN recording_identifiers i
          ON i.recording_id=r.id AND i.scheme='musicbrainz' AND i.entity_type='recording'
          AND i.value=r.effective_mb_recording_id GROUP BY r.id)
        UPDATE enrichment_provider_state AS s SET status='queued',queued=1,failures=0,retry_at=0
        FROM inputs t WHERE t.id=s.recording_id AND s.provider='wikidata'
          AND s.status='no_match' AND (NOT ({WIKIDATA_READY}) OR t.first_id_at>s.at)''')


def validate(_conn):
    # This only reopens operational work; retained provider evidence is unchanged.
    # Later identity changes reopen the lookup through the metadata write path.
    pass
