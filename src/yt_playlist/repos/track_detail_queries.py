"""SQL queries for track details, variants, playback alternates, albums, and play history."""
from yt_playlist.core.sql import chunked, in_placeholders
from yt_playlist.repos import catalog_keys as catalog, local_document_state, recording_reviews
from yt_playlist.repos.album_navigation import track_album_browse_ids
from yt_playlist.repos.catalog_keys import resolve_recording
from yt_playlist.repos.catalog_query import playable_source_sql
from yt_playlist.repos.rating_queries import LIKED, RATING_CTE, RATING_JOIN
from yt_playlist.repos.recording_selection import MIX_CONTEXT_ORDER
from yt_playlist.util.thumbnails import is_placeholder_art


def recording_review_metadata(conn, references):
    """Known presentation for independently confirmed candidate identities."""
    targets = recording_reviews.musicbrainz_targets_for_sources(conn, references)
    if not targets:
        return {}
    placeholders = in_placeholders(targets.values())
    displays = {}
    for row in conn.execute(f'''
        SELECT recording_id,album,mb_year AS year,thumbnail,video_id FROM catalog_tracks
        WHERE recording_id IN ({placeholders}) ORDER BY id
    ''', tuple(targets.values())):
        display = displays.setdefault(row['recording_id'], {})
        for field in ('album', 'year', 'thumbnail', 'video_id'):
            if row[field] and (field != 'thumbnail' or not is_placeholder_art(row[field])):
                display.setdefault(field, row[field])
    return {reference: displays.get(target, {}) for reference, target in targets.items()}


def youtube_imports(conn, videos):
    """Read existing source facts and any listening work admission would repair."""
    result = {}
    for batch in chunked(list(videos)):
        for row in conn.execute(f"""
                SELECT c.id,c.video_id,c.recording_id,c.identity_key,c.title,c.artist,c.album,c.duration_s,
                       c.available,c.video_type,c.album_browse_id,c.artist_browse_id,c.thumbnail,
                        EXISTS (SELECT 1 FROM source_association_events ae WHERE ae.entry_id=s.id) admitted,
                        cr.id AS credit_id,cr.display_credit,
                       (SELECT count(*) FROM entry_artists e WHERE e.entry_id=c.id) performers,
                       (c.album_browse_id IS NULL OR EXISTS (
                           SELECT 1 FROM album_provider_ids p JOIN album_item_observations a ON a.album_id=p.album_id
                           WHERE p.provider='youtube' AND p.provider_id=c.album_browse_id
                             AND a.entry_id=c.id AND a.provider='youtube')) linked,
                       EXISTS (SELECT 1 FROM play_events e WHERE e.recording_id IS NULL
                               AND (e.video_id=c.video_id OR (e.unresolved_subject_key=c.identity_key
                                    AND NULLIF(trim(e.video_id),'') IS NOT NULL
                                    AND NOT EXISTS (SELECT 1 FROM track_sources y WHERE y.video_id=e.video_id)))) pending
                FROM track_sources s JOIN catalog_tracks c ON c.id=s.id
                LEFT JOIN artist_credit_observations o ON o.entry_id=s.id AND o.source='youtube'
                    AND o.is_capture_head=1 AND o.retired=0
                LEFT JOIN artist_credits cr ON cr.id=o.credit_id
                WHERE s.video_id IN ({in_placeholders(batch)})""", batch):
            result[row['video_id']] = dict(row, aliases=set(), years={}, credit_members=None)
    credit_ids = sorted({row['credit_id'] for row in result.values() if row['credit_id'] is not None})
    if credit_ids:
        members_by_credit = {cid: [] for cid in credit_ids}
        for batch in chunked(credit_ids):
            for cid, name, provider, raw_id, raw_browse_id, role, presence in conn.execute(
                f'SELECT credit_id,name,provider,raw_id,raw_browse_id,role,presence '
                f'FROM artist_credit_members WHERE credit_id IN ({in_placeholders(batch)}) '
                f'ORDER BY credit_id,position',
                batch,
            ):
                members_by_credit[cid].append([name, provider, raw_id, raw_browse_id, role, presence])
        for row in result.values():
            if row['credit_id'] is not None:
                row['credit_members'] = members_by_credit[row['credit_id']]
    by_recording = {}
    for row in result.values():
        by_recording.setdefault(row['recording_id'], []).append(row)
    for batch in chunked(list(by_recording)):
        for recording, scope, entity, digest in conn.execute(f"""
                SELECT l.recording_id,s.scope,s.entity_id,s.accepted_hash
                FROM rec_musical_links l JOIN rec_musical_sources s ON s.id=l.source_id
                WHERE l.recording_id IN ({in_placeholders(batch)}) AND s.provider='youtube'
                AND s.scope IN ('item','release')""", batch):
            for row in by_recording[recording]:
                row['years'][scope, entity] = digest
        for recording, alias, direct, pending in conn.execute(f"""
                WITH keys(recording_id,alias,direct) AS (
                    SELECT recording_id,alias,0 FROM recording_aliases WHERE recording_id IN ({in_placeholders(batch)})
                    UNION ALL SELECT id,identity_key,1 FROM recordings WHERE id IN ({in_placeholders(batch)}))
                SELECT a.recording_id,a.alias,a.direct,
                       EXISTS (SELECT 1 FROM play_events WHERE recording_id IS NULL AND raw_identity_key=a.alias
                               AND NULLIF(trim(video_id),'') IS NULL)
                    OR EXISTS (SELECT 1 FROM listening_observations WHERE recording_id IS NULL AND raw_identity_key=a.alias)
                FROM keys a""", (*batch, *batch)):
            # An ambiguous title cannot repair a listen. Use the same
            # recording lookup as playback before scheduling a write.
            target = catalog.resolve_key(conn, alias) if pending else None
            for row in by_recording[recording]:
                if not direct:
                    row['aliases'].add(alias)
                if target == row['identity_key']:
                    row['pending'] = True
    return result


def preferred_playback_sources(conn, video_ids):
    videos = tuple(dict.fromkeys(video_ids))
    if not videos:
        return {}
    result = {}
    slots = in_placeholders(videos)
    requested = MIX_CONTEXT_ORDER.format(source='q')
    alternate = MIX_CONTEXT_ORDER.format(source='p')
    rows = conn.execute(
        'SELECT q.video_id AS requested_video_id,c.*,c.identity_key AS key,c.duration_s AS duration '
        'FROM track_sources q JOIN track_sources p ON p.recording_id=q.recording_id '
        'JOIN catalog_tracks c ON c.id=p.id '
        f'WHERE q.video_id IN ({slots}) AND p.id<>q.id AND p.video_id IS NOT NULL '
        'AND p.effective_available IS NOT 0 '
        f'AND (q.effective_available=0 OR ({alternate})<({requested}) '
        f'OR (({alternate})=({requested}) '
        'AND p.playback_preferred=1 AND q.playback_preferred=0)) '
        f'ORDER BY {alternate},p.playback_preferred DESC,p.library_origin IS NULL,p.id', videos)
    for row in rows:
        result.setdefault(row['requested_video_id'], dict(row))
    return result


def track_detail(conn, video_id, *, album_tracks_table):
    """Read the exact YouTube source, with the catalog's effective metadata choices."""
    row = conn.execute('SELECT * FROM catalog_tracks WHERE video_id=?',
                       (video_id,)).fetchone()
    if row is None:
        return None
    track = dict(row)
    track['album_browse'] = track.get('album_browse_id')
    if not track['album_browse'] and track.get('album'):
        track['album_browse'] = track_album_browse_ids(
            conn, album_tracks_table, [track['id']]).get(track['id'])
    track['duration'] = track.get('duration_s')
    track['year'] = track.get('mb_year')
    track['playlists'] = [dict(p) for p in conn.execute(
        'SELECT p.id,p.title,i.label identity FROM playlist_items pi '
        'JOIN active_playlists p ON p.id=pi.playlist_id JOIN accounts i ON i.id=p.account_id '
        'WHERE pi.track_source_id=(SELECT id FROM track_sources WHERE video_id=?) '
        'ORDER BY p.title COLLATE NOCASE,p.id', (video_id,))]
    source = preferred_playback_sources(conn, [video_id]).get(video_id)
    if source:
        track['playback_source'] = {field: source[field] for field in ('video_id', 'title', 'artist')}
    return track


def recording_for_source(conn, identity):
    """Resolve a source link without making its storage kind a page identity."""
    row = conn.execute('''
        SELECT COALESCE(r.redirect_recording_id,r.id)
        FROM (
            SELECT recording_id FROM track_sources WHERE video_id=?
            UNION ALL
            SELECT recording_id FROM track_sources WHERE source_type='local' AND local_id=?
        ) s JOIN recordings r ON r.id=s.recording_id
        LIMIT 1
    ''', (identity, identity)).fetchone()
    return row[0] if row else None


def playback_context_recordings(conn, recording_id):
    """Song relationships for one observed recording, without a catalog scan.

    Only accepted current whole-song relationships can credit another
    performance to a queue. Samples and references are not the same song.
    This read never associates the recordings or changes source selection.
    """
    recording_id = resolve_recording(conn, recording_id)
    current = 'NOT EXISTS (SELECT 1 FROM recording_relationships n WHERE n.previous_id=l.id)'
    links = [dict(row) for row in conn.execute(f'''
        WITH target_recordings(id) AS (
            SELECT id FROM recordings WHERE id=? AND redirect_recording_id IS NULL
            UNION ALL
            SELECT id FROM recordings WHERE redirect_recording_id=?
        )
        SELECT l.kind,l.work_id,l.version_group_id,l.related_recording_id
        FROM target_recordings r JOIN recording_relationships l ON l.recording_id=r.id
        WHERE l.status='accepted' AND {current}
    ''', (recording_id, recording_id))]
    result = {recording_id}
    for link in links:
        if link['kind'] in ('live_of', 'remix_of', 'edit_of', 'alternate_take_of', 'cover_of'):
            if link['related_recording_id'] is not None:
                result.add(resolve_recording(conn, link['related_recording_id']))
        field = {'version_group': 'version_group_id', 'performance_of': 'work_id'}.get(link['kind'])
        if field and link[field] is not None:
            result.update(row[0] for row in conn.execute(f'''
                SELECT COALESCE(r.redirect_recording_id,r.id)
                FROM recording_relationships l JOIN recordings r ON r.id=l.recording_id
                WHERE l.kind=? AND l.{field}=? AND l.status='accepted' AND {current}
            ''', (link['kind'], link[field])))
    result.update(row[0] for row in conn.execute(f'''
        SELECT COALESCE(r.redirect_recording_id,r.id)
        FROM recording_relationships l JOIN recordings r ON r.id=l.recording_id
        WHERE l.related_recording_id=? AND l.status='accepted' AND {current}
          AND l.kind IN ('live_of','remix_of','edit_of','alternate_take_of','cover_of')
    ''', (recording_id,)))
    return result


def recording_for_entry(conn, source_id):
    """Find a source after an Unlink moved it away from its previous page."""
    row = conn.execute('''SELECT COALESCE(r.redirect_recording_id,r.id)
        FROM track_sources s JOIN recordings r ON r.id=s.recording_id
        WHERE s.id=?''', (source_id,)).fetchone()
    return row[0] if row else None


def recording_detail(conn, recording_id, *, album_tracks_table):
    """One Track Info projection, independent of the source link used to open it."""
    recording_id = resolve_recording(conn, recording_id)
    rows = conn.execute(f'''SELECT t.*,s.source_type,s.local_id,s.playback_preferred,s.library_origin
        FROM catalog_tracks t JOIN track_sources s ON s.id=t.id
        WHERE t.recording_id=? ORDER BY ({playable_source_sql('s')}) DESC,
        s.playback_preferred DESC,s.id''', (recording_id,)).fetchall()
    if not rows:
        return None
    track = dict(rows[0])
    # Track Info may fill release fields from another source. Keep the
    # supplying entry so provenance follows the displayed value.
    track['_metadata_entries'] = {'title': min(row['id'] for row in rows),
                                  'artist': min(row['id'] for row in rows)}
    track['album_browse'] = next((row['album_browse_id'] for row in rows if row['album_browse_id']), None)
    if not track['album_browse']:
        albums = track_album_browse_ids(conn, album_tracks_table, [row['id'] for row in rows])
        track['album_browse'] = next(iter(albums.values()), None)
    for field in ('album', 'duration_s', 'mb_year', 'thumbnail'):
        supplying = next((row for row in rows if row[field] not in (None, '')), None)
        track[field] = supplying[field] if supplying else None
        track['_metadata_entries'][field] = supplying['id'] if supplying else track['id']
    track['duration'], track['year'] = track['duration_s'], track['mb_year']
    track['playlists'] = [dict(row) for row in conn.execute('''
        SELECT DISTINCT p.id,p.title,COALESCE(a.label,'This device') identity
        FROM playlist_items item JOIN active_playlists p ON p.id=item.playlist_id
        JOIN track_sources s ON s.id=item.track_source_id
        JOIN recordings origin ON origin.id=COALESCE(item.recording_id,s.recording_id)
        LEFT JOIN accounts a ON a.id=p.account_id
        WHERE COALESCE(origin.redirect_recording_id,origin.id)=? ORDER BY p.title COLLATE NOCASE,p.id
    ''', (recording_id,))]
    track['rating_local_id'] = next((row['local_id'] for row in rows
                                    if row['local_id'] and row['library_origin'] == 'local_music'), None)
    track['rating_video_id'] = next((row['video_id'] for row in rows if row['video_id']), None)
    track['source_key'] = track['video_id'] or track['local_id']
    return track


def recording_variant_inputs(conn, recording_ids):
    """Every source, retaining each file's own identification evidence."""
    ids = tuple(dict.fromkeys(recording_ids))
    if not ids:
        return {'sources': []}
    placeholders = in_placeholders(ids)
    sources = [dict(row) for row in conn.execute(f'''
        WITH {RATING_CTE}, reviews AS (
            SELECT i.*,ROW_NUMBER() OVER (PARTITION BY i.input_video_id ORDER BY i.id DESC) latest
            FROM recording_identifiers i JOIN track_sources s ON s.video_id=i.input_video_id
            WHERE s.recording_id IN ({placeholders})
              AND i.scheme='musicbrainz' AND i.entity_type='recording'
              AND i.source IN ('user','audio_verified')
              AND (i.review_disposition IN ('confirmed','unlinked')
                   OR (i.review_disposition IS NULL AND i.status='accepted'))
        )
        SELECT t.*,s.source_type,s.local_id,s.local_path,s.local_root,s.local_present,
            s.available source_available,s.mix_context,{local_document_state.FILE_COLUMNS},
            COALESCE(rr.status,'INDIFFERENT') rating_status,
            {LIKED} AS liked, review.id AS source_review_id,
            COALESCE(review.review_disposition,'confirmed') AS source_review_disposition
        FROM catalog_tracks t {RATING_JOIN} JOIN track_sources s ON s.id=t.id
        {local_document_state.FILE_JOIN}
        LEFT JOIN reviews review ON review.input_video_id=s.video_id AND review.latest=1
        WHERE t.recording_id IN ({placeholders}) ORDER BY t.recording_id,s.id
    ''', (*ids, *ids))]
    return {'sources': [local_document_state.file_facts(conn, row) for row in sources]}


def recording_albums(conn, recording_ids):
    """Exact releases, with artwork from the release or its own member sources.

    Another YouTube source of the same recording may belong to a different release;
    its cover must not fill this release's missing artwork.
    """
    ids = tuple(dict.fromkeys(recording_ids))
    if not ids:
        return []
    placeholders = in_placeholders(ids)
    return [dict(row) for row in conn.execute(f'''
        WITH releases AS (
            SELECT album_id FROM album_tracks WHERE recording_id IN ({placeholders})
            UNION
            SELECT at.album_id FROM track_sources s JOIN album_tracks at ON at.entry_id=s.id
            WHERE s.recording_id IN ({placeholders})
        ), members AS (
            SELECT at.album_id,r.id recording_id,
                   COALESCE(r.identity_key,at.legacy_track_key) identity_key,
                   MIN(NULLIF(s.effective_thumbnail,'')) thumbnail,
                   COALESCE(MIN(NULLIF(s.effective_mb_year,'')),
                            MIN(NULLIF(r.effective_mb_year,''))) year
            FROM releases a JOIN album_tracks at ON at.album_id=a.album_id
            LEFT JOIN track_sources s ON s.id=at.entry_id
            LEFT JOIN recordings r ON r.id=COALESCE(at.recording_id,s.recording_id)
            GROUP BY at.album_id,r.id,COALESCE(r.identity_key,at.legacy_track_key)
        ), totals AS (
            SELECT m.album_id,COUNT(*) songs,SUM(COALESCE(d.plays,0)) plays,
                   MIN(NULLIF(m.thumbnail,'')) thumb,MIN(m.year) year
            FROM members m LEFT JOIN listening_day_counts d ON d.identity_key=m.identity_key
            GROUP BY m.album_id
        ), playlists AS (
            SELECT m.album_id,COUNT(DISTINCT pt.playlist_id) n_pls
            FROM members m JOIN track_sources s ON s.recording_id=m.recording_id
            JOIN playlist_tracks pt ON pt.track_id=s.id GROUP BY m.album_id
        ), providers AS (
            SELECT p.album_id,
                   MIN(CASE WHEN p.provider='youtube' AND p.is_primary=1 THEN p.provider_id END) youtube,
                   MIN(CASE WHEN p.provider='local' THEN p.provider_id END) local
            FROM releases a JOIN album_provider_ids p ON p.album_id=a.album_id GROUP BY p.album_id
        ), saved AS (
            SELECT m.album_id FROM releases a JOIN saved_album_memberships m ON m.album_id=a.album_id
            GROUP BY m.album_id
        )
        SELECT a.id,a.title album,COALESCE(NULLIF(a.year,''),t.year) year,
               COALESCE(NULLIF(a.thumbnail,''),t.thumb) thumb,
               COALESCE(p.youtube,p.local) browse,t.songs,t.plays,COALESCE(pl.n_pls,0) n_pls,
               saved.album_id IS NOT NULL saved,(p.youtube IS NULL AND p.local IS NOT NULL) owned
        FROM releases chosen JOIN albums a ON a.id=chosen.album_id
        JOIN totals t ON t.album_id=a.id LEFT JOIN playlists pl ON pl.album_id=a.id
        LEFT JOIN providers p ON p.album_id=a.id LEFT JOIN saved ON saved.album_id=a.id
        ORDER BY year DESC,a.title COLLATE NOCASE,a.id
    ''', (*ids, *ids))]


def track_play_ledger(conn, recording_id, *, page=0, limit=None):
    """Read a recording's timestamped plays and history observations.

    Confirmed YouTube sources share history. Group repeated observations by source date,
    account, source, precision and timezone. Hide YouTube Music calendar-day rows
    covered by an exact play in the account's listening calendar.
    """
    query = (
        "SELECT 'play' kind,pe.id evidence_id,pe.played_at sort_at,pe.played_at,"
        "NULL day,NULL timezone,'exact_timestamp' precision,COALESCE(i.label,'This device') identity,"
        "(SELECT group_concat(source, ', ') FROM play_event_sources s "
        "WHERE s.event_id=pe.id) source,pe.video_id,pe.playlist_ytm_id,"
        "pe.is_generated FROM play_event_subjects pe LEFT JOIN accounts i ON i.id=pe.account_id "
        "WHERE pe.recording_id=? UNION ALL "
        "SELECT 'observation',MIN(o.id),MAX(o.last_observed_at),NULL,o.source_day,o.timezone,"
        "o.precision,i.label,o.source,NULL,NULL,0 "
        "FROM listening_observation_subjects o JOIN accounts i ON i.id=o.account_id "
        "WHERE o.recording_id=? "
        "AND NOT (o.source='ytm_history' AND o.precision='calendar_day' AND EXISTS ("
        "SELECT 1 FROM play_event_subjects pe JOIN play_event_calendar c ON c.event_id=pe.id "
        "WHERE pe.recording_id=o.recording_id AND pe.account_id=o.account_id AND c.day=o.day)) "
        "GROUP BY o.account_id,o.source_day,o.precision,o.source,o.timezone "
        "ORDER BY sort_at DESC,kind,evidence_id DESC")
    params = (recording_id, recording_id)
    if limit is not None:
        query += ' LIMIT ? OFFSET ?'
        params += (limit + 1, page * limit)
    rows = conn.execute(query, params).fetchall()
    return [dict(row) for row in rows[:limit]], limit is not None and len(rows) > limit


def track_play_ledger_version(conn, recording_id, *, limit=2000):
    """Lightweight version key matching track_play_ledger without account joins or source lists."""
    resolved = catalog.resolve_recording(conn, recording_id)
    if conn.execute('SELECT 1 FROM recordings WHERE id=?', (resolved,)).fetchone() is None:
        return None
    rows = conn.execute(
        "SELECT sort_at FROM ("
        "  SELECT pe.played_at sort_at, 'play' kind, pe.id evidence_id "
        "  FROM play_event_subjects pe WHERE pe.recording_id=? "
        "  UNION ALL "
        "  SELECT MAX(o.last_observed_at) sort_at, 'observation' kind, MIN(o.id) evidence_id "
        "  FROM listening_observation_subjects o "
        "  WHERE o.recording_id=? "
        "    AND NOT (o.source='ytm_history' AND o.precision='calendar_day' AND EXISTS ("
        "      SELECT 1 FROM play_event_subjects pe JOIN play_event_calendar c ON c.event_id=pe.id "
        "      WHERE pe.recording_id=o.recording_id AND pe.account_id=o.account_id AND c.day=o.day)) "
        "  GROUP BY o.account_id, o.source_day, o.precision, o.source, o.timezone"
        ") ORDER BY sort_at DESC, kind, evidence_id DESC LIMIT ?",
        (resolved, resolved, limit),
    ).fetchall()
    return f'{len(rows)}:{rows[-1][0] if rows else 0}'


def recording_matching_aliases(conn):
    return [dict(row) for row in conn.execute(
        'SELECT a.id,a.name,l.alias FROM artists a LEFT JOIN artist_aliases l ON l.artist_id=a.id '
        'WHERE a.redirect_artist_id IS NULL')]


def recording_matching_inputs(conn):
    """One operation-wide catalog read, including recordings outside Library.

    Attribution does not require prior ownership. Source descriptions retain
    their own release/duration; artist credits are fetched once, not per song.
    """
    rows = [dict(row) for row in conn.execute(
        'SELECT e.id,e.recording_id,r.identity_key,e.video_id,e.source_type,r.effective_title AS title,'
        'r.effective_artist AS artist,e.effective_orig_title AS orig_title,'
        'e.effective_orig_artist AS orig_artist,e.effective_album AS album,'
        'e.effective_duration_s AS duration_s,e.effective_available AS available,'
        'e.effective_thumbnail AS thumbnail,e.effective_album_browse_id AS album_browse_id,'
        'r.effective_mb_recording_id AS mb_recording_id FROM track_sources e '
        'JOIN recordings r ON r.id=e.recording_id WHERE r.redirect_recording_id IS NULL')]
    credits = {}
    for row in conn.execute('SELECT entry_id,credit FROM entry_artists ORDER BY entry_id,position'):
        credits.setdefault(row['entry_id'], []).append({'name': row['credit']})
    for row in rows:
        if row['id'] in credits:
            row['credits'] = credits[row['id']]
    aliases = recording_matching_aliases(conn)
    return rows, aliases
