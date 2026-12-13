"""TrackRepo: track rows and their genre/year enrichment."""
from contextlib import contextmanager
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.repos import recording_relationships, recording_reviews, recording_versions, version_group_rollout
from yt_playlist.repos import local_sources, metadata_writes as metadata
from yt_playlist.repos import recording_library
from yt_playlist.repos import rating_actions, rating_observations
from yt_playlist.repos.rating_queries import LIKED, RATING_CTE, RATING_JOIN, rating_cte
from yt_playlist.repos import association_work, catalog_keys as catalog, content_work
from yt_playlist.repos import track_sources
from yt_playlist.repos.album_queries import TRACK_LINKS
from yt_playlist.repos.catalog_keys import resolve_recording
from yt_playlist.repos.catalog_query import playable_source_sql
from yt_playlist.repos.recording_selection import MIX_CONTEXT_ORDER
from yt_playlist.repos.base import Repo, synchronized, lookup_read, snapshot_read
from yt_playlist.repos.album_navigation import track_album_browse_ids
from yt_playlist.util.thumbnails import is_placeholder_art
from yt_playlist.core.sql import chunked, in_placeholders


YOUTUBE_RECORDING_ACTIONS = ('confirm_musicbrainz_recording', 'unlink_musicbrainz_recording', 'undo_musicbrainz_recording')


class TrackRepo(Repo):
    @snapshot_read
    def version_policy(self, *, destination=()):
        policy = self._store.memoized_read('recording-version-policy',
            lambda: recording_versions.policy(self.conn))
        return {**policy, 'destination_recordings': list(destination)}

    @snapshot_read
    def version_exclusion_videos(self, selected, versions):
        return recording_versions.exclusion_videos(self.conn, selected, versions)

    @synchronized
    def import_catalog_version_links(self, links, *, now):
        with self.conn.atomic():
            return version_group_rollout.apply(self.conn, links, now=now)

    @snapshot_read
    def recording_relationships(self, video, *, include_musicbrainz=False, include_works=True, local=False, now=None):
        return recording_relationships.detail(self.conn, video, local_id=video if local else None,
                                              include_musicbrainz=include_musicbrainz,
                                              include_works=include_works, now=now)

    @lookup_read
    def work_identifiers(self, recording_id):
        return [tuple(row) for row in self.conn.execute(
            "SELECT scheme,value,work_id,status FROM recording_identifiers "
            "WHERE recording_id=? AND entity_type='work' ORDER BY id", (recording_id,))]

    @snapshot_read
    def musicbrainz_sources(self, recording_reference, work_reference):
        return recording_reviews.musicbrainz_sources(self.conn, recording_reference, work_reference)

    @snapshot_read
    def recording_review_metadata(self, references):
        """Known presentation for independently confirmed candidate identities."""
        targets = recording_reviews.musicbrainz_targets_for_sources(self.conn, references)
        if not targets:
            return {}
        placeholders = in_placeholders(targets.values())
        displays = {}
        for row in self.conn.execute(f'''
            SELECT recording_id,album,mb_year AS year,thumbnail,video_id FROM catalog_tracks
            WHERE recording_id IN ({placeholders}) ORDER BY id
        ''', tuple(targets.values())):
            display = displays.setdefault(row['recording_id'], {})
            for field in ('album', 'year', 'thumbnail', 'video_id'):
                if row[field] and (field != 'thumbnail' or not is_placeholder_art(row[field])):
                    display.setdefault(field, row[field])
        return {reference: displays.get(target, {}) for reference, target in targets.items()}

    @snapshot_read
    def musicbrainz_recordings_for_videos(self, videos):
        return recording_reviews.musicbrainz_recordings_for_videos(self.conn, videos)

    @snapshot_read
    def available_musicbrainz_sources(self, references):
        return recording_reviews.available_musicbrainz_sources(self.conn, references)

    @synchronized
    def edit_recording_relationships(self, video, action, *, now, associate, local=False, **options):
        with self.conn.atomic(join=True):
            recording = recording_relationships.recording_for_video(self.conn, video, local_id=video if local else None)
            if local and action in ('mix_context', *YOUTUBE_RECORDING_ACTIONS):
                raise ValueError('Review this recording in Library > Local.')
            if action == 'link':
                other_video = options.pop('other_video', None)
                other_recording = options.pop('other_recording', None)
                other = recording_relationships.recording_for_video(self.conn, other_video) if other_video else None
                if other_recording is not None:
                    if other is not None or not self.conn.execute(
                            'SELECT 1 FROM track_sources WHERE recording_id=?', (other_recording,)).fetchone():
                        raise ValueError('Choose a track in your catalog.')
                    other = resolve_recording(self.conn, other_recording)
                recording_relationships.link(self.conn, recording, now=now, other=other, **options)
            elif action == 'undo':
                recording_relationships.undo(self.conn, recording, options['batch'], now=now)
            elif action == 'mix_context':
                recording_relationships.set_mix_context(self.conn, video, options['mix_context'])
            elif action in YOUTUBE_RECORDING_ACTIONS:
                if recording != options['expected_recording']:
                    raise ValueError('This YouTube source’s recording changed during the lookup. Refresh and try again.')
                # Review rows and the shared correction commit together. A failed
                # confirmation or undo must not leave a reviewed, unmoved source.
                confirmed = recording_reviews.review_musicbrainz_recording(
                    self.conn, recording, video, action, now=now, reference=options.get('reference'),
                    expected_review=options.get('expected_review'), associate=associate)
                if confirmed is not None and options.get('candidate') is not None:
                    recording_relationships.offer_musicbrainz_composition(self.conn, confirmed, options['candidate'], now)
                local_sources.refresh(self.conn, now)
            else:
                recording_relationships.revise(self.conn, recording, options['relationship'], action,
                                               now=now, reason=options.get('reason'))

    @snapshot_read
    def youtube_imports(self, videos):
        """Read existing source facts and any listening work admission would repair."""
        result = {}
        for batch in chunked(list(videos)):
            for row in self.conn.execute(f"""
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
                for cid, name, provider, raw_id, raw_browse_id, role, presence in self.conn.execute(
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
            for recording, scope, entity, digest in self.conn.execute(f"""
                    SELECT l.recording_id,s.scope,s.entity_id,s.accepted_hash
                    FROM rec_musical_links l JOIN rec_musical_sources s ON s.id=l.source_id
                    WHERE l.recording_id IN ({in_placeholders(batch)}) AND s.provider='youtube'
                    AND s.scope IN ('item','release')""", batch):
                for row in by_recording[recording]:
                    row['years'][scope, entity] = digest
            for recording, alias, direct, pending in self.conn.execute(f"""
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
                target = catalog.resolve_key(self.conn, alias) if pending else None
                for row in by_recording[recording]:
                    if not direct:
                        row['aliases'].add(alias)
                    if target == row['identity_key']:
                        row['pending'] = True
        return result

    @finalizer
    @synchronized
    def prefer_playback_source(self, original, actual):
        with self.conn.atomic(join=True):
            recording = self.conn.execute(
                'SELECT r.id,r.identity_key FROM track_sources q JOIN recordings r ON r.id=q.recording_id '
                'JOIN track_sources p ON p.recording_id=r.id WHERE q.video_id=? AND p.video_id=?',
                (original, actual)).fetchone()
            if recording is not None:
                track_sources.prefer_playback(self.conn, recording['id'], actual)
                return recording['identity_key']

    @lookup_read
    def preferred_playback_sources(self, video_ids):
        videos = tuple(dict.fromkeys(video_ids))
        if not videos:
            return {}
        result = {}
        slots = in_placeholders(videos)
        requested = MIX_CONTEXT_ORDER.format(source='q')
        alternate = MIX_CONTEXT_ORDER.format(source='p')
        rows = self.conn.execute(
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

    @snapshot_read
    def track_detail(self, video_id):
        """Read the exact YouTube source, with the catalog's effective metadata choices."""
        row = self.conn.execute('SELECT * FROM catalog_tracks WHERE video_id=?',
                                (video_id,)).fetchone()
        if row is None:
            return None
        track = dict(row)
        track['album_browse'] = track.get('album_browse_id')
        if not track['album_browse'] and track.get('album'):
            track['album_browse'] = track_album_browse_ids(
                self.conn, self.album_tracks_table, [track['id']]).get(track['id'])
        track['duration'] = track.get('duration_s')
        track['year'] = track.get('mb_year')
        track['playlists'] = [dict(p) for p in self.conn.execute(
            'SELECT p.id,p.title,i.label identity FROM playlist_items pi '
            'JOIN active_playlists p ON p.id=pi.playlist_id JOIN accounts i ON i.id=p.account_id '
            'WHERE pi.track_source_id=(SELECT id FROM track_sources WHERE video_id=?) '
            'ORDER BY p.title COLLATE NOCASE,p.id', (video_id,))]
        source = self.preferred_playback_sources([video_id]).get(video_id)
        if source:
            track['playback_source'] = {field: source[field] for field in ('video_id', 'title', 'artist')}
        return track

    @lookup_read
    def resolve_recording(self, recording_id):
        return resolve_recording(self.conn, recording_id)

    @lookup_read
    def recording_for_source(self, identity):
        """Resolve a source link without making its storage kind a page identity."""
        row = self.conn.execute('''
            SELECT COALESCE(r.redirect_recording_id,r.id)
            FROM (
                SELECT recording_id FROM track_sources WHERE video_id=?
                UNION ALL
                SELECT recording_id FROM track_sources WHERE source_type='local' AND local_id=?
            ) s JOIN recordings r ON r.id=s.recording_id
            LIMIT 1
        ''', (identity, identity)).fetchone()
        return row[0] if row else None

    @snapshot_read
    def playback_context_recordings(self, recording_id):
        """Song relationships for one observed recording, without a catalog scan.

        Only accepted current whole-song relationships can credit another
        performance to a queue. Samples and references are not the same song.
        This read never associates the recordings or changes source selection.
        """
        recording_id = resolve_recording(self.conn, recording_id)
        current = 'NOT EXISTS (SELECT 1 FROM recording_relationships n WHERE n.previous_id=l.id)'
        links = [dict(row) for row in self.conn.execute(f'''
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
                    result.add(resolve_recording(self.conn, link['related_recording_id']))
            field = {'version_group': 'version_group_id', 'performance_of': 'work_id'}.get(link['kind'])
            if field and link[field] is not None:
                result.update(row[0] for row in self.conn.execute(f'''
                    SELECT COALESCE(r.redirect_recording_id,r.id)
                    FROM recording_relationships l JOIN recordings r ON r.id=l.recording_id
                    WHERE l.kind=? AND l.{field}=? AND l.status='accepted' AND {current}
                ''', (link['kind'], link[field])))
        result.update(row[0] for row in self.conn.execute(f'''
            SELECT COALESCE(r.redirect_recording_id,r.id)
            FROM recording_relationships l JOIN recordings r ON r.id=l.recording_id
            WHERE l.related_recording_id=? AND l.status='accepted' AND {current}
              AND l.kind IN ('live_of','remix_of','edit_of','alternate_take_of','cover_of')
        ''', (recording_id,)))
        return result

    @lookup_read
    def recording_for_entry(self, source_id):
        """Find a source after an Unlink moved it away from its previous page."""
        row = self.conn.execute('''SELECT COALESCE(r.redirect_recording_id,r.id)
            FROM track_sources s JOIN recordings r ON r.id=s.recording_id
            WHERE s.id=?''', (source_id,)).fetchone()
        return row[0] if row else None

    @snapshot_read
    def recording_detail(self, recording_id):
        """One Track Info projection, independent of the source link used to open it."""
        recording_id = resolve_recording(self.conn, recording_id)
        rows = self.conn.execute(f'''SELECT t.*,s.source_type,s.local_id,s.playback_preferred,s.library_origin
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
            albums = track_album_browse_ids(self.conn, self.album_tracks_table, [row['id'] for row in rows])
            track['album_browse'] = next(iter(albums.values()), None)
        for field in ('album', 'duration_s', 'mb_year', 'thumbnail'):
            supplying = next((row for row in rows if row[field] not in (None, '')), None)
            track[field] = supplying[field] if supplying else None
            track['_metadata_entries'][field] = supplying['id'] if supplying else track['id']
        track['duration'], track['year'] = track['duration_s'], track['mb_year']
        track['playlists'] = [dict(row) for row in self.conn.execute('''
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

    @snapshot_read
    def recording_variant_inputs(self, recording_ids):
        """Every source, retaining each file's own identification evidence."""
        ids = tuple(dict.fromkeys(recording_ids))
        if not ids:
            return {'sources': []}
        placeholders = in_placeholders(ids)
        from yt_playlist.repos import local_document_state
        sources = [dict(row) for row in self.conn.execute(f'''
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
        return {'sources': [local_document_state.file_facts(self.conn, row) for row in sources]}

    @snapshot_read
    def recording_albums(self, recording_ids):
        """Exact releases, with artwork from the release or its own member sources.

        Another YouTube source of the same recording may belong to a different release;
        its cover must not fill this release's missing artwork.
        """
        ids = tuple(dict.fromkeys(recording_ids))
        if not ids:
            return []
        placeholders = in_placeholders(ids)
        return [dict(row) for row in self.conn.execute(f'''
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

    @snapshot_read
    def track_play_ledger(self, recording_id, *, page=0, limit=None):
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
        rows = self.conn.execute(query, params).fetchall()
        return [dict(row) for row in rows[:limit]], limit is not None and len(rows) > limit

    @synchronized
    def resolve_identity_key(self, key, video_id=None):
        return catalog.resolve_key(self.conn, key, video_id)

    @snapshot_read
    def recording_matching_inputs(self):
        """One operation-wide catalog read, including recordings outside Library.

        Attribution does not require prior ownership. Source descriptions retain
        their own release/duration; artist credits are fetched once, not per song.
        """
        rows = [dict(row) for row in self.conn.execute(
            'SELECT e.id,e.recording_id,r.identity_key,e.video_id,r.effective_title AS title,'
            'r.effective_artist AS artist,e.effective_orig_title AS orig_title,'
            'e.effective_orig_artist AS orig_artist,e.effective_album AS album,'
            'e.effective_duration_s AS duration_s,e.effective_available AS available,'
            'e.effective_thumbnail AS thumbnail,e.effective_album_browse_id AS album_browse_id,'
            'r.effective_mb_recording_id AS mb_recording_id FROM track_sources e '
            'JOIN recordings r ON r.id=e.recording_id WHERE r.redirect_recording_id IS NULL')]
        credits = {}
        for row in self.conn.execute('SELECT entry_id,credit FROM entry_artists ORDER BY entry_id,position'):
            credits.setdefault(row['entry_id'], []).append({'name': row['credit']})
        for row in rows:
            if row['id'] in credits:
                row['credits'] = credits[row['id']]
        aliases = [dict(row) for row in self.conn.execute(
            'SELECT a.id,a.name,l.alias FROM artists a LEFT JOIN artist_aliases l ON l.artist_id=a.id '
            'WHERE a.redirect_artist_id IS NULL')]
        return rows, aliases

    @synchronized
    def catalog_subject(self, track_id):
        return self.track_for_waterfall(track_id)

    @synchronized
    def source_count(self):
        return self.conn.execute('SELECT COUNT(*) FROM track_sources').fetchone()[0]

    @contextmanager
    def catalog_transaction(self):
        with self._lock, self.conn.atomic(join=True):
            self.conn.execute('UPDATE recordings SET identity_key=identity_key WHERE 0')
            yield

    @synchronized
    def entry_for_source(self, video_id, source_ref):
        column = 'video_id' if video_id else 'source_ref'
        row = self.conn.execute('SELECT id,recording_id,video_id,source_ref FROM track_sources WHERE ' + column + '=?',
                                (video_id or source_ref,)).fetchone()
        return dict(row) if row else None

    @synchronized
    def alias_exists(self, alias):
        return self.conn.execute('SELECT 1 FROM recording_aliases WHERE alias=? LIMIT 1', (alias,)).fetchone() is not None

    @lookup_read
    def alias_binding_exists(self, alias, recording):
        return self.conn.execute('SELECT 1 FROM recording_aliases WHERE alias=? AND recording_id=?',
            (alias, recording)).fetchone() is not None

    @synchronized
    def create_recording(self, temporary_key, title, artist, now):
        recording = self.conn.execute('INSERT INTO recordings(identity_key,title,artist,created_at) VALUES (?,?,?,?)',
            (temporary_key, title, artist, now)).lastrowid
        from yt_playlist.repos import recommendation_invalidation, recording_metadata
        recording_metadata.refresh_recordings(self.conn, (recording,))
        recommendation_invalidation.recordings_changed(self.conn, (recording,))
        return recording

    @synchronized
    def create_entry(self, recording, key, video_id, source_ref, title, artist):
        prior = self.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (recording,)).fetchone()
        old_key = prior[0] if prior else None
        self.conn.execute('UPDATE recordings SET identity_key=? WHERE id=?', (key, recording))
        if old_key is not None and old_key != key:
            content_work.enqueue(self.conn, (old_key,))
        return track_sources.create(self.conn, recording, video_id, source_ref, title, artist)

    @synchronized
    def reconcile_admission(self, recording, video_id, now):
        with self.conn.atomic(join=True):
            key = self.conn.execute('SELECT identity_key FROM recordings WHERE id=?', (recording,)).fetchone()[0]
            subjects = self.conn.execute('SELECT recording_id,unresolved_subject_key FROM play_events '
                'WHERE recording_id IS NULL AND (video_id=? OR unresolved_subject_key=?)', (video_id, key)).fetchall()
            if video_id:
                association_work.admit(self.conn, video_id, recording, now)
                self.conn.execute('UPDATE main.play_events SET recording_id=?,unresolved_subject_key=NULL '
                    'WHERE video_id=? AND recording_id IS NULL', (recording, video_id))
            self.conn.execute("UPDATE main.play_events SET unresolved_subject_key='@unresolved-video:'||video_id "
                "WHERE recording_id IS NULL AND unresolved_subject_key=? AND NULLIF(trim(video_id),'') IS NOT NULL "
                'AND NOT EXISTS(SELECT 1 FROM track_sources y WHERE y.video_id=play_events.video_id)', (key,))
            from yt_playlist.repos import recording_library
            recording_library.refresh_listening(self.conn, [*subjects, (recording, None)], keys=(key,))
            if subjects:
                from yt_playlist.repos import recommendation_invalidation
                recommendation_invalidation.queue_refresh(self.conn)

    @lookup_read
    def catalog_metadata_inputs(self, entry, fields):
        return {'sources': metadata.selected_sources(self.conn, entry, fields)}

    @synchronized
    def add_library_membership(self, entry, now):
        with self.conn.atomic(join=True):
            track_sources.save_to_library(self.conn, (entry,), now)

    @synchronized
    def remove_song_library_membership(self, video):
        """Release a standalone save, preserving playlist and saved-album ownership."""
        with self.conn.atomic(join=True):
            if self.song_library_membership(video)['retained']:
                return False
            track_sources.remove_from_library(self.conn, video)
            self.conn.execute('UPDATE track_sources SET starter_selected_at=NULL '
                              'WHERE video_id=? AND starter_selected_at IS NOT NULL', (video,))
            return True

    @lookup_read
    def song_library_membership(self, video):
        """Exact YouTube source ownership and owners a standalone removal cannot release."""
        row = self.conn.execute(
            'SELECT e.library_origin IS NOT NULL owned, '
            'EXISTS(SELECT 1 FROM playlist_items p WHERE p.track_source_id=e.id) OR '
            f'EXISTS(SELECT 1 FROM {self.album_tracks_table} a '
            'JOIN saved_album_memberships m ON m.album_id=a.album_id '
            'WHERE a.entry_id=e.id) retained FROM track_sources e WHERE e.video_id=?', (video,)).fetchone()
        retained = bool(row and row['retained'])
        return {'owned': bool(row and row['owned']) or retained, 'retained': retained}

    @lookup_read
    def entry_key(self, entry):
        return self.conn.execute('SELECT identity_key FROM catalog_tracks WHERE id=?', (entry,)).fetchone()[0]

    @contextmanager
    def rating_transaction(self):
        """Keep the rating read and its prepared writes in this repository's unit of work."""
        with self._lock:
            with self.conn.atomic(join=True):
                yield

    @snapshot_read
    def item_rating_inputs(self, account_id, video_ids):
        previous, unbanned = {}, {}
        video_ids = list(dict.fromkeys(video_ids))
        for batch in chunked(video_ids):
            slots = in_placeholders(batch)
            previous.update((row['video_id'], dict(row)) for row in self.conn.execute(
                f'SELECT video_id,status,source,observed_at FROM item_ratings '
                f'WHERE account_id=? AND video_id IN ({slots})', (account_id, *batch)))
            for row in self.conn.execute(
                    'SELECT y.video_id,f.created_at FROM rec_feedback f JOIN track_sources y '
                    'ON y.recording_id=f.recording_id '
                    f"WHERE y.video_id IN ({slots}) AND f.surface='rating_override' AND f.kind='unban'", batch):
                unbanned.setdefault(row['video_id'], row['created_at'])
        return previous, unbanned

    @synchronized
    def write_item_ratings(self, observations, action_rows, *, playlist=None, capture_id=None):
        with self.conn.atomic(join=True):
            rating_actions.append(self.conn, action_rows, playlist=playlist, capture_id=capture_id)
            self.conn.executemany(
                'INSERT INTO item_ratings(account_id,video_id,status,source,observed_at) VALUES (?,?,?,?,?) '
                'ON CONFLICT(account_id,video_id) DO UPDATE SET '
                'source=excluded.source,observed_at=excluded.observed_at,status=excluded.status',
                observations)

    @lookup_read
    def device_rating(self, media_id):
        return rating_observations.device_rating(self.conn, media_id)

    @synchronized
    def rate_local_recording(self, media_id, reference, status, now):
        return rating_observations.rate_local_recording(self.conn, media_id, reference, status, now)

    @snapshot_read
    def recording_rating_statuses(self, recording_id, account_id):
        return dict(self.conn.execute('''
            WITH target_recordings(id) AS (
                SELECT id FROM recordings WHERE id=? AND redirect_recording_id IS NULL
                UNION ALL
                SELECT id FROM recordings WHERE redirect_recording_id=?
            )
            SELECT ir.video_id,ir.status FROM target_recordings r
            JOIN track_sources s ON s.recording_id=r.id
            JOIN item_ratings ir ON ir.video_id=s.video_id
            WHERE ir.account_id=? AND ir.status IN ('LIKE','DISLIKE')
            ORDER BY s.id
        ''', (recording_id, recording_id, account_id)))

    @lookup_read
    def recording_rating_status(self, recording_id):
        row = self.conn.execute(f'WITH requested_recordings(recording_id) AS (VALUES (?)), '
                                f'{rating_cte(selected=True)} SELECT status FROM recording_ratings',
                                (recording_id,)).fetchone()
        return row['status'] if row else 'INDIFFERENT'

    @synchronized
    def rate_recording(self, recording_id, status, now):
        return rating_observations.rate_recording(self.conn, recording_id, status, now)

    @lookup_read
    def recording_rating_time(self, recording_id):
        row = self.conn.execute('''
            WITH target_recordings(id) AS (
                SELECT id FROM recordings WHERE id=? AND redirect_recording_id IS NULL
                UNION ALL
                SELECT id FROM recordings WHERE redirect_recording_id=?
            )
            SELECT MAX(observed_at) FROM (
                SELECT ir.observed_at FROM target_recordings r
                JOIN item_ratings ir ON ir.recording_id=r.id
                UNION ALL
                SELECT ir.observed_at FROM target_recordings r
                JOIN track_sources s ON s.recording_id=r.id
                JOIN item_ratings ir ON ir.video_id=s.video_id AND ir.recording_id IS NULL
            )
        ''', (recording_id, recording_id)).fetchone()
        return row[0] or 0

    @lookup_read
    def recording_device_rating(self, recording_id):
        row = rating_observations._device_rating(self.conn, recording_id)
        return dict(row) if row is not None else None

    @synchronized
    def retained_rating_statuses(self, account_id, video_ids, *, newer_than=None):
        """Read winning exact-source ratings, including actions absent from an older snapshot."""
        video_ids = list(video_ids)
        retained = {}
        for batch in chunked(video_ids):
            retained.update(self.conn.execute('SELECT video_id,status FROM item_ratings '
                'WHERE account_id=? AND video_id IN (' + in_placeholders(batch) + ')',
                (account_id,*batch)))
        if newer_than is not None:
            retained.update(self.conn.execute('SELECT video_id,status FROM item_ratings '
                'WHERE account_id=? AND observed_at>=?', (account_id,newer_than)))
        return retained

    @lookup_read
    def item_rating(self, account_id, video_id):
        row = self.conn.execute(
            "SELECT status,source,observed_at FROM item_ratings WHERE account_id=? AND video_id=?",
            (account_id, video_id)).fetchone()
        return dict(row) if row else None

    @snapshot_read
    def rating_rows(self, keys):
        from yt_playlist.repos.rating_observations import rating_rows

        return rating_rows(self.conn, keys)

    @snapshot_read
    def action_rating_rows(self, account_id):
        return [dict(row) for row in self.conn.execute(
            "SELECT ir.video_id,ir.status,ir.observed_at,r.identity_key FROM item_ratings ir "
            "LEFT JOIN track_sources y ON y.video_id=ir.video_id "
            "LEFT JOIN recordings r ON r.id=y.recording_id "
            "WHERE ir.account_id=? AND ir.source IN ('api','action') "
            "ORDER BY ir.observed_at,ir.video_id", (account_id,))]

    @snapshot_read
    def rating_feedback_rows(self, keys):
        from yt_playlist.repos.rating_observations import feedback_rows

        return feedback_rows(self.conn, keys)

    @lookup_read
    def has_youtube_rating(self, video_id):
        from yt_playlist.repos.rating_observations import has_youtube_rating

        return has_youtube_rating(self.conn, video_id)

    @lookup_read
    def identity_key_for_video(self, video_id) -> str | None:
        """Resolve an observed YouTube source in the catalog, independently of library membership."""
        row = self.conn.execute(
            "SELECT identity_key FROM catalog_tracks WHERE video_id=? LIMIT 1", (video_id,)).fetchone()
        return row["identity_key"] if row else None

    @lookup_read
    def library_identity_key_for_video(self, video_id) -> str | None:
        """Resolve a Library YouTube source without treating cached observations as membership."""
        library = recording_library.TRACKS_SQL
        row = self.conn.execute(
            f'SELECT identity_key FROM ({library}) WHERE video_id=? LIMIT 1', (video_id,)).fetchone()
        return row['identity_key'] if row else None

    def identity_keys_for_videos(self, video_ids) -> dict:
        """Resolve a bounded set of YouTube sources without reopening the catalog per video."""
        return {video: key for video, (key, _available) in self.video_identity_and_availability(video_ids).items()}

    @snapshot_read
    def identity_keys_for_sources(self, source_ids) -> dict:
        """Resolve exact local or YouTube sources even when their audio is unavailable."""
        requested = list(dict.fromkeys(source_ids))
        if not requested:
            return {}
        result = {}
        for page in chunked(requested):
            placeholders = in_placeholders(page)
            for row in self.conn.execute(f'''
                SELECT s.source,r.identity_key
                FROM (
                    SELECT local_id AS source,recording_id FROM track_sources
                    WHERE source_type='local' AND local_id IN ({placeholders})
                    UNION ALL
                    SELECT video_id AS source,recording_id FROM track_sources WHERE video_id IN ({placeholders})
                ) s
                JOIN recordings original ON original.id=s.recording_id
                JOIN recordings r ON r.id=COALESCE(original.redirect_recording_id,original.id)
            ''', (*page, *page)):
                result[row['source']] = row['identity_key']
        return result

    @snapshot_read
    def video_identity_and_availability(self, video_ids):
        requested = list(dict.fromkeys(video_ids))
        result = {}
        for page in chunked(requested):
            placeholders = in_placeholders(page)
            for row in self.conn.execute(
                    f'SELECT video_id,identity_key,available FROM catalog_tracks WHERE video_id IN ({placeholders})',
                    page):
                result.setdefault(row['video_id'], (row['identity_key'], row['available']))
        return result

    @lookup_read
    def thumbnail_for_video(self, video_id) -> str | None:
        """Cached artwork for this exact YouTube source, including tracks outside the library."""
        row = self.conn.execute(
            "SELECT thumbnail FROM catalog_tracks WHERE video_id=? "
            "AND thumbnail IS NOT NULL AND thumbnail != '' ORDER BY id DESC LIMIT 1",
            (video_id,)).fetchone()
        return row["thumbnail"] if row else None

    @lookup_read
    def duration_for_video(self, video_id):
        """Stored length of this exact YouTube source, including tracks outside the library."""
        row = self.conn.execute(
            "SELECT duration_s FROM catalog_tracks WHERE video_id=? AND duration_s>0 "
            "ORDER BY id DESC LIMIT 1", (video_id,)).fetchone()
        return row["duration_s"] if row else None

    @lookup_read
    def duration_observation_inputs(self, video_id):
        row = self.conn.execute(
            'SELECT id,effective_duration_s AS duration_s FROM track_sources '
            "WHERE source_type='youtube' AND video_id=? ORDER BY id DESC LIMIT 1", (video_id,)).fetchone()
        return {**row, 'chosen': metadata.has_choice(self.conn, row['id'], 'duration_s')} if row else None

    @snapshot_read
    def durations_for_videos(self, videos):
        if not videos:
            return {}
        return {row['video_id']: row['effective_duration_s'] for row in self.conn.execute(
            'SELECT video_id,effective_duration_s FROM track_sources WHERE video_id IN ('
            + in_placeholders(videos) + ')', tuple(videos))}

    @snapshot_read
    def duration_match_rows(self, alias):
        return [dict(row) for row in self.conn.execute(
            "SELECT DISTINCT recording_id,duration_s,title,artist FROM catalog_tracks "
            "WHERE identity_key=?", (catalog.resolve_key(self.conn, alias),))]

    # A track still has work when anything is missing, INCLUDING its cover: YouTube serves a generic
    # grey disc rather than nothing when it has no art, so a track can be complete on genre/year/audio
    # and still have no real cover. Without these clauses the waterfall would never revisit it and the
    # cover could never arrive. `_` is a LIKE wildcard, hence the ESCAPE.
    _NO_ART = (r"t.thumbnail IS NULL OR t.thumbnail='' "
               r"OR t.thumbnail LIKE '%cover\_track\_default%' ESCAPE '\' "
               r"OR t.thumbnail LIKE '%cover\_album\_default%' ESCAPE '\'")
    _NEEDS = ("t.genre IS NULL OR t.genre='' OR t.mb_year IS NULL OR t.mb_year='' "
              "OR t.bpm IS NULL OR t.danceability IS NULL "
              "OR " + _NO_ART)

    @synchronized
    def tracks_for_waterfall(self, playlist_id) -> list:
        """Playlist tracks the waterfall still has work for (missing genre, year, or any of the
        core audio features) in playlist order. Carries mb_recording_id so AcousticBrainz can key
        off an already-resolved MBID."""
        rows = self.conn.execute(
            "SELECT t.id, t.video_id, t.title, t.artist, t.album, t.duration_s, "
            "t.mb_recording_id, t.thumbnail FROM playlist_tracks pt "
            f"JOIN catalog_tracks t ON t.id=pt.track_id WHERE pt.playlist_id=? AND ({self._NEEDS}) "
            "ORDER BY pt.position", (playlist_id,)).fetchall()
        return [dict(r) for r in rows]

    @synchronized
    def track_for_waterfall(self, track_id) -> dict | None:
        """One track for an explicit user-requested lookup, even if other metadata is complete."""
        row = self.conn.execute(
            "SELECT id, recording_id, identity_key, video_id, title, artist, album, "
            "mb_recording_id, thumbnail, duration_s FROM catalog_tracks WHERE id=?",
            (track_id,)).fetchone()
        return dict(row) if row is not None else None

    @snapshot_read
    def entries_for_waterfall(self, entries):
        entries = list(dict.fromkeys(entries))
        if not entries:
            return []
        rows = self.conn.execute('''SELECT id,recording_id,identity_key,video_id,title,artist,album,
            mb_recording_id,thumbnail,duration_s FROM catalog_tracks t WHERE id IN ('''
            + in_placeholders(entries) + f') AND ({self._NEEDS})', tuple(entries))
        pending = {row['id']: dict(row) for row in rows}
        return [pending[entry] for entry in entries if entry in pending]

    @lookup_read
    def artwork_inputs(self, track_id):
        row = self.conn.execute(
            'SELECT id,thumbnail FROM catalog_tracks WHERE id=?', (track_id,)).fetchone()
        return {**row, 'chosen': metadata.has_choice(self.conn, track_id, 'thumbnail')} if row is not None else None

    @synchronized
    def artwork_source(self, track_id):
        """Current artwork origin; an explicit choice always belongs to the user."""
        if metadata.has_choice(self.conn, track_id, 'thumbnail'):
            return 'user'
        return metadata.selected_source(self.conn, track_id, 'thumbnail')

    @synchronized
    def metadata_for_video(self, video_id) -> dict | None:
        row = self.conn.execute(
            "SELECT id track_id, title, artist, COALESCE(genre, '') genre, "
            "COALESCE(mb_year, '') year, orig_title, orig_artist "
            "FROM catalog_tracks WHERE video_id=?", (video_id,)).fetchone()
        return dict(row) if row else None

    @lookup_read
    def effective_genre_key(self, track_id):
        row = self.conn.execute(
            'SELECT COALESCE(g.redirect_key,r.effective_genre_key) FROM track_sources t '
            'JOIN recordings r ON r.id=t.recording_id '
            'LEFT JOIN genre_catalog g ON g.key=r.effective_genre_key WHERE t.id=?', (track_id,)).fetchone()
        return row[0] if row else None

    @lookup_read
    def original_metadata(self, track_id):
        row = self.conn.execute('SELECT id,orig_title,orig_artist FROM catalog_tracks WHERE id=?', (track_id,)).fetchone()
        return dict(row) if row is not None else None

    @synchronized
    def get_track_enrichment(self, track_id):
        """Current (genre, year) for a track, used to report the effective value after a fill."""
        row = self.conn.execute("SELECT genre, mb_year FROM catalog_tracks WHERE id=?", (track_id,)).fetchone()
        if row is None:
            return ("", "")
        return (row["genre"] or "", row["mb_year"] or "")

    @synchronized
    def get_track_audio(self, track_id):
        """Current tempo and danceability for a track."""
        row = self.conn.execute(
            "SELECT bpm, danceability FROM catalog_tracks WHERE id=?", (track_id,)).fetchone()
        if row is None:
            return (None, None)
        return (row["bpm"], row["danceability"])

    @synchronized
    def track_ids_for_videos(self, video_ids) -> dict:
        """Map video_id -> track_id for tracks already in the store (latest row wins)."""
        unique = list(dict.fromkeys(video_ids))
        out = {}
        for page in chunked(unique):
            marks = in_placeholders(page)
            for row in self.conn.execute(
                    f'SELECT video_id, MAX(id) AS id FROM catalog_tracks WHERE video_id IN ({marks}) '
                    'GROUP BY video_id', page):
                out[row['video_id']] = row['id']
        return out

    @synchronized
    def materialized_album_ids(self) -> set:
        """Releases with any library track. This does not prove full materialization."""
        return {r["browse_id"] for r in self.conn.execute(
            f"SELECT DISTINCT a.browse_id FROM {TRACK_LINKS} a "
            "JOIN track_sources e ON e.id=a.entry_id AND e.library_origin IS NOT NULL")}
