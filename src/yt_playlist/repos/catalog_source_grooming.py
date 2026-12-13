"""One incomplete YouTube source per resumable catalog-provider pass."""

from yt_playlist.core.metadata_values import corrected_field_bit
from yt_playlist.util.music_catalog import OWNED_RELEASE_PREFIX
from yt_playlist.repos import artist_credit_storage, catalog_artist_evidence
from yt_playlist.repos.catalog_query import enrichment_recordings_sql

FIELDS = ('album', 'album_browse_id', 'artist_browse_id', 'video_type', 'available', 'duration_s')
# Watch metadata can repair these fields, but its parser supplies no
# availability. Preserve availability when supplied alongside useful evidence;
# an unknown value alone must not cause recurring provider requests.
LOOKUP_FIELDS = tuple(field for field in FIELDS if field != 'available')
YEAR_CAPTURED = """EXISTS (SELECT 1 FROM rec_musical_sources y
    WHERE y.provider='youtube' AND y.scope='release' AND y.entity_id=s.album_browse_id)"""


def correction_fields(field):
    """Changing the performer also prevents repairing its provider artist ID."""
    return (field, 'artist', 'orig_artist') if field == 'artist_browse_id' else (field,)


def subject(conn, entry):
    row = conn.execute('SELECT id,recording_id,video_id,orig_title,orig_artist,corrected_fields_mask,'
                       + ','.join(FIELDS) + ',' + YEAR_CAPTURED + ' AS year_captured '
                       'FROM track_sources s WHERE id=?', (entry,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    result['retained'] = {}
    result['recording_credit'] = catalog_artist_evidence.recording_credit(conn, result)
    credit = conn.execute("SELECT id,credit_id FROM artist_credit_observations WHERE entry_id=? "
                          "AND source='youtube' AND is_capture_head=1 AND retired=0", (entry,)).fetchone()
    if credit:
        members = artist_credit_storage.read(conn, credit['credit_id']).members
        identity = next((m.raw_id or m.raw_browse_id for m in members
                         if m.provider == 'youtube' and (m.raw_id or m.raw_browse_id)), None)
        if identity:
            result['retained']['artist_browse_id'] = (identity, {'artist_credit_observation': credit['id']})
    album = conn.execute("SELECT a.id,a.title FROM albums a JOIN album_provider_ids p ON p.album_id=a.id "
                         "WHERE p.provider='youtube' AND p.provider_id=?", (row['album_browse_id'],)).fetchone()
    if album and album['title']:
        result['retained']['album'] = (album['title'], {'album_id': album['id'], 'browse_id': row['album_browse_id']})
    # A previous selected YouTube value can repair the same entry after its
    # current projection is cleared. Selection history keeps that provenance.
    for evidence in conn.execute(
        'SELECT id AS event_id,field,COALESCE(number_value,text_value) AS value '
        'FROM recording_metadata_events '
        "WHERE recording_id=? AND entry_id=? AND source='youtube' AND operation='select' "
        'ORDER BY id DESC',
        (row['recording_id'], entry),
    ):
        field = evidence['field']
        if field in FIELDS and field not in result['retained']:
            value = evidence['value']
            if value not in (None, ''):
                val = int(value) if isinstance(value, float) and value.is_integer() else value
                result['retained'][field] = (val, {'metadata_history': evidence['event_id']})
    return result


def prepare_subject(conn, cursor, *, retained_only=False, year_only=False):
    """Read the next incomplete source after this worker's in-memory position."""
    # Check scope only for each incomplete source considered by the ID cursor.
    # Building the whole Library here holds the serving writer for every poll.
    scope = enrichment_recordings_sql(
        'SELECT id,identity_key FROM recordings WHERE id=s.recording_id')
    missing = []
    for field in LOOKUP_FIELDS:
        mask = 0
        for key in correction_fields(field):
            mask |= corrected_field_bit(key)
        missing.append(f"((s.{field} IS NULL OR s.{field}='') AND (s.corrected_fields_mask & {mask})=0)")
    # A selected MusicBrainz year does not mean YouTube's release date was
    # captured. Groom that missing provider evidence without changing selection.
    # YouTube release-native evidence is owned by its exact album browse ID;
    # completed responses without a year also finish this lookup.
    if year_only:
        missing = [f"(NULLIF(s.album_browse_id,'') IS NOT NULL "
                   f"AND s.album_browse_id NOT LIKE '{OWNED_RELEASE_PREFIX}%' AND NOT {YEAR_CAPTURED})"]
    # A complete provider answer settles its remaining gaps. Saved evidence
    # costs no request, so the retained pass still considers those sources.
    unchecked = '' if retained_only else 'AND s.metadata_checked_at IS NULL'
    row = conn.execute(f'''SELECT s.id FROM track_sources s
        WHERE s.id>? AND s.source_type='youtube' AND s.effective_available IS NOT 0
          AND ({' OR '.join(missing)}) {unchecked}
          AND EXISTS (SELECT 1 FROM ({scope}))
        ORDER BY s.id LIMIT 1''', (cursor,)).fetchone()
    return subject(conn, row[0]) if row is not None else None
