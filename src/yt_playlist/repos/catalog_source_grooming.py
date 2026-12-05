"""One incomplete YouTube source per resumable catalog-provider pass."""
import json

from yt_playlist.repos import artist_credit_storage, catalog_artist_evidence, catalog_grooming, worker_settings
from yt_playlist.repos.catalog_query import enrichment_recordings_sql

STATE = 'catalog_source_metadata_sweep'
FIELDS = ('album', 'album_browse_id', 'artist_browse_id', 'video_type', 'available', 'duration_s')
# Watch metadata can repair these fields, but its parser supplies no
# availability. Preserve availability when supplied alongside useful evidence;
# an unknown value alone must not cause recurring provider requests.
LOOKUP_FIELDS = tuple(field for field in FIELDS if field != 'available')
YEAR_CAPTURED = """EXISTS (SELECT 1 FROM rec_musical_sources y
    WHERE y.source_key=json_array('youtube','release',s.album_browse_id))"""


def correction_fields(field):
    """Changing the performer also prevents repairing its provider artist ID."""
    return (field, 'artist', 'orig_artist') if field == 'artist_browse_id' else (field,)


def subject(conn, entry):
    row = conn.execute('SELECT id,recording_id,video_id,orig_title,orig_artist,metadata_corrected_fields,'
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
    for evidence in conn.execute("SELECT h.value->>0 AS event_id,h.value->>2 AS field,"
            "h.value->>5 AS value FROM recordings r,json_each(r.metadata_provider_history) h "
            "WHERE r.id=? AND h.value->>1=? AND h.value->>3='youtube' "
            "AND h.value->>4='select' ORDER BY CAST(h.value->>0 AS INTEGER) DESC",
            (row['recording_id'], entry)):
        field = evidence['field']
        if field in FIELDS and field not in result['retained']:
            value = evidence['value']
            if value not in (None, ''):
                result['retained'][field] = (value, {'metadata_history': evidence['event_id']})
    return result


def prepare_subject(conn, now, *, retained_only=False, year_only=False):
    """Select on a reader; return a completed-sweep checkpoint separately."""
    state = json.loads(worker_settings.read(conn, STATE, '{}'))
    previous = state.copy()
    # Disconnected passes may still repair later YouTube sources from retained proof.
    # Their position must not consume an unattempted connected lookup, and
    # their sweep deadline must not postpone that lookup after reconnection.
    cursor_key = 'year_cursor' if year_only else 'retained_cursor' if retained_only else 'cursor'
    next_key = 'year_next_at' if year_only else 'retained_next_at' if retained_only else 'next_at'
    if now < state.get(next_key, 0):
        return None, None
    cursor = 0 if next_key in state else state.get(cursor_key, 0)
    # Check scope only for each incomplete source considered by the ID cursor.
    # Building the whole Library here holds the serving writer for every poll.
    scope = enrichment_recordings_sql(
        'SELECT id,identity_key FROM recordings WHERE id=s.recording_id')
    missing = []
    for field in LOOKUP_FIELDS:
        uncorrected = ' AND '.join(
            f"COALESCE(s.metadata_corrected_fields->>'{key}',0)=0"
            for key in correction_fields(field))
        missing.append(f"((s.{field} IS NULL OR s.{field}='') AND {uncorrected})")
    # A selected MusicBrainz year does not mean YouTube's release date was
    # captured. Groom that missing provider evidence without changing selection.
    # YouTube release-native evidence is owned by its exact album browse ID;
    # completed responses without a year also finish this lookup.
    if year_only:
        missing = [f"(NULLIF(s.album_browse_id,'') IS NOT NULL AND NOT {YEAR_CAPTURED})"]
    row = conn.execute(f'''SELECT s.id FROM track_sources s
        WHERE s.id>? AND s.source_type='youtube' AND s.effective_available IS NOT 0
          AND ({' OR '.join(missing)})
          AND EXISTS (SELECT 1 FROM ({scope}))
        ORDER BY s.id LIMIT 1''', (cursor,)).fetchone()
    if row is None:
        state.pop(cursor_key, None)
        state[next_key] = now + catalog_grooming.REVISIT_SECONDS
        return None, (previous, state)
    return subject(conn, row[0]), None


def publish_checkpoint(conn, checkpoint):
    previous, state = checkpoint
    if json.loads(worker_settings.read(conn, STATE, '{}')) == previous:
        worker_settings.save(conn, STATE, json.dumps(state))


def finish(conn, source, now, *, changed, advance=True, retained_only=False, year_only=False):
    if changed:
        # Both sides need reconsideration. The repaired YouTube source can be newer
        # than a previously scanned mixed counterpart with a smaller ID.
        catalog_grooming.revisit_song(conn, source['recording_id'], source['orig_title'])
        state = catalog_grooming._state(conn)
        # Source labels must also see a newly repaired album title.
        state['source_cursor'] = min(state.get('source_cursor', source['id'] - 1), source['id'] - 1)
        state['sources_done'] = False
        state.pop('next_at', None)
        worker_settings.save(conn, catalog_grooming.STATE, json.dumps(state))
    if advance:
        state = json.loads(worker_settings.read(conn, STATE, '{}'))
        cursor = 'year_cursor' if year_only else 'retained_cursor' if retained_only else 'cursor'
        deadline = 'year_next_at' if year_only else 'retained_next_at' if retained_only else 'next_at'
        state[cursor] = source['id']
        state.pop(deadline, None)
        worker_settings.save(conn, STATE, json.dumps(state))
