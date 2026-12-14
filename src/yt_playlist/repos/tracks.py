"""TrackRepo: track rows and their genre/year enrichment."""
from contextlib import contextmanager
from yt_playlist.repos import recording_relationships, recording_reviews, recording_versions, version_group_rollout
from yt_playlist.repos import local_sources, metadata_writes as metadata
from yt_playlist.repos import recording_library
from yt_playlist.repos import rating_observations
from yt_playlist.repos import association_work, catalog_keys as catalog, content_work
from yt_playlist.repos import track_detail_queries, track_rating_queries, track_sources
from yt_playlist.repos.album_queries import TRACK_LINKS
from yt_playlist.repos.catalog_keys import resolve_recording
from yt_playlist.repos.base import Repo, synchronized, lookup_read, snapshot_read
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
        return track_detail_queries.recording_review_metadata(self.conn, references)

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
        return track_detail_queries.youtube_imports(self.conn, videos)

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
        return track_detail_queries.preferred_playback_sources(self.conn, video_ids)

    @snapshot_read
    def track_detail(self, video_id):
        """Read the exact YouTube source, with the catalog's effective metadata choices."""
        return track_detail_queries.track_detail(
            self.conn, video_id, album_tracks_table=self.album_tracks_table,
        )

    @lookup_read
    def resolve_recording(self, recording_id):
        return resolve_recording(self.conn, recording_id)

    @lookup_read
    def recording_for_source(self, identity):
        """Resolve a source link without making its storage kind a page identity."""
        return track_detail_queries.recording_for_source(self.conn, identity)

    @snapshot_read
    def playback_context_recordings(self, recording_id):
        """Song relationships for one observed recording, without a catalog scan.

        Only accepted current whole-song relationships can credit another
        performance to a queue. Samples and references are not the same song.
        This read never associates the recordings or changes source selection.
        """
        return track_detail_queries.playback_context_recordings(self.conn, recording_id)

    @lookup_read
    def recording_for_entry(self, source_id):
        """Find a source after an Unlink moved it away from its previous page."""
        return track_detail_queries.recording_for_entry(self.conn, source_id)

    @snapshot_read
    def recording_detail(self, recording_id):
        """One Track Info projection, independent of the source link used to open it."""
        return track_detail_queries.recording_detail(
            self.conn, recording_id, album_tracks_table=self.album_tracks_table,
        )

    @snapshot_read
    def recording_variant_inputs(self, recording_ids):
        """Every source, retaining each file's own identification evidence."""
        return track_detail_queries.recording_variant_inputs(self.conn, recording_ids)

    @snapshot_read
    def recording_albums(self, recording_ids):
        """Exact releases, with artwork from the release or its own member sources.

        Another YouTube source of the same recording may belong to a different release;
        its cover must not fill this release's missing artwork.
        """
        return track_detail_queries.recording_albums(self.conn, recording_ids)

    @snapshot_read
    def track_play_ledger(self, recording_id, *, page=0, limit=None):
        """Read a recording's timestamped plays and history observations.

        Confirmed YouTube sources share history. Group repeated observations by source date,
        account, source, precision and timezone. Hide YouTube Music calendar-day rows
        covered by an exact play in the account's listening calendar.
        """
        return track_detail_queries.track_play_ledger(self.conn, recording_id, page=page, limit=limit)

    @synchronized
    def resolve_identity_key(self, key, video_id=None):
        return catalog.resolve_key(self.conn, key, video_id)

    @snapshot_read
    def recording_matching_inputs(self):
        """One operation-wide catalog read, including recordings outside Library.

        Attribution does not require prior ownership. Source descriptions retain
        their own release/duration; artist credits are fetched once, not per song.
        """
        return track_detail_queries.recording_matching_inputs(self.conn)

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
        return track_rating_queries.item_rating_inputs(self.conn, account_id, video_ids)

    @synchronized
    def write_item_ratings(self, observations, action_rows, *, playlist=None, capture_id=None):
        track_rating_queries.write_item_ratings(
            self.conn, observations, action_rows, playlist=playlist, capture_id=capture_id,
        )

    @lookup_read
    def device_rating(self, media_id):
        return rating_observations.device_rating(self.conn, media_id)

    @synchronized
    def rate_local_recording(self, media_id, reference, status, now):
        return rating_observations.rate_local_recording(self.conn, media_id, reference, status, now)

    @snapshot_read
    def recording_rating_statuses(self, recording_id, account_id):
        return track_rating_queries.recording_rating_statuses(self.conn, recording_id, account_id)

    @lookup_read
    def recording_rating_status(self, recording_id):
        return track_rating_queries.recording_rating_status(self.conn, recording_id)

    @synchronized
    def rate_recording(self, recording_id, status, now):
        return rating_observations.rate_recording(self.conn, recording_id, status, now)

    @lookup_read
    def recording_rating_time(self, recording_id):
        return track_rating_queries.recording_rating_time(self.conn, recording_id)

    @lookup_read
    def recording_device_rating(self, recording_id):
        return track_rating_queries.recording_device_rating(self.conn, recording_id)

    @synchronized
    def retained_rating_statuses(self, account_id, video_ids, *, newer_than=None):
        """Read winning exact-source ratings, including actions absent from an older snapshot."""
        return track_rating_queries.retained_rating_statuses(
            self.conn, account_id, video_ids, newer_than=newer_than,
        )

    @lookup_read
    def item_rating(self, account_id, video_id):
        return track_rating_queries.item_rating(self.conn, account_id, video_id)

    @snapshot_read
    def rating_rows(self, keys):
        return track_rating_queries.rating_rows(self.conn, keys)

    @snapshot_read
    def action_rating_rows(self, account_id):
        return track_rating_queries.action_rating_rows(self.conn, account_id)

    @snapshot_read
    def rating_feedback_rows(self, keys):
        return track_rating_queries.rating_feedback_rows(self.conn, keys)

    @lookup_read
    def has_youtube_rating(self, video_id):
        return track_rating_queries.has_youtube_rating(self.conn, video_id)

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
