"""TrackRepo: track rows and their genre/year enrichment."""
from contextlib import contextmanager
import json
from yt_playlist.core import recording_matching
from yt_playlist.repos import recording_relationships, recording_reviews, recording_versions, version_group_rollout
from yt_playlist.repos import local_document_state, local_sources, metadata_writes as metadata
from yt_playlist.repos import recording_library
from yt_playlist.repos.state_document_files import WORKERS
from yt_playlist.repos import rating_observations
from yt_playlist.repos import association_work, catalog_keys as catalog, content_work
from yt_playlist.repos import track_detail_queries, track_rating_queries, track_sources
from yt_playlist.repos.album_queries import TRACK_LINKS
from yt_playlist.repos.catalog_keys import resolve_recording
from yt_playlist.repos.base import Repo, synchronized, lookup_read, snapshot_read
from yt_playlist.core.sql import chunked, in_placeholders


YOUTUBE_RECORDING_ACTIONS = ('confirm_musicbrainz_recording', 'unlink_musicbrainz_recording', 'undo_musicbrainz_recording')
DUPLICATE_DEDUPE_STATE = 'catalog_duplicate_dedupe_sweep'
_DEFAULT_VERSION_POLICY = recording_versions.policy


class TrackRepo(Repo):
    def _load_version_policy(self):
        loaded = recording_versions.policy(self.conn)
        memberships = tuple((key, tuple(groups)) for key, groups in loaded['confirmed_memberships'].items())
        return memberships, loaded['membership_revision']

    @lookup_read
    def version_revision(self):
        return recording_versions.revision(self.conn)

    @snapshot_read
    def version_policy(self, *, destination=()):
        source = getattr(self._store, '_evidence_source', self._store)
        db_epoch = getattr(source, 'db_epoch', None)
        if (recording_versions.policy is _DEFAULT_VERSION_POLICY
                and getattr(self.conn, '_is_reader', False)
                and db_epoch is not None
                and db_epoch(self.conn) is not None):
            memberships, revision = self._epoch_cached(
                '_recording_version_policy_cache',
                ('recording_relationships', 'recordings', 'state_documents'),
                self._load_version_policy,
            )
            return {
                'confirmed_memberships': {key: list(groups) for key, groups in memberships},
                'destination_recordings': list(destination),
                'membership_revision': revision,
            }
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

    @snapshot_read
    def track_play_ledger_version(self, recording_id, *, limit=2000):
        return track_detail_queries.track_play_ledger_version(self.conn, recording_id, limit=limit)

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

    @snapshot_read
    def recording_matching_aliases(self):
        return track_detail_queries.recording_matching_aliases(self.conn)

    @snapshot_read
    def duplicate_mbid_candidates(self):
        mbids = [row[0] for row in self.conn.execute(
            "SELECT effective_mb_recording_id FROM recordings "
            "WHERE redirect_recording_id IS NULL AND effective_mb_recording_id IS NOT NULL "
            "AND effective_mb_recording_id<>'' "
            "GROUP BY effective_mb_recording_id HAVING COUNT(*)>1 LIMIT 20"
        )]
        if not mbids:
            return []
        marks = in_placeholders(mbids)
        return [dict(row) for row in self.conn.execute(
            f"SELECT s.id, s.recording_id, s.source_type, s.video_id, "
            f"r.effective_mb_recording_id AS mb_recording_id, "
            f"r.effective_title AS title, r.effective_artist AS artist, "
            f"s.effective_album AS album, s.effective_duration_s AS duration_s, "
            f"s.effective_available AS available "
            f"FROM recordings r JOIN track_sources s ON s.recording_id=r.id "
            f"WHERE r.redirect_recording_id IS NULL AND r.effective_mb_recording_id IN ({marks}) "
            f"ORDER BY r.id, s.id", mbids
        )]

    @snapshot_read
    def next_unresolved_spotify_subject(self, revisit_before):
        row = self.conn.execute(
            "SELECT s.id, s.recording_id, s.source_ref, r.effective_title AS title, "
            "r.effective_artist AS artist, s.effective_album AS album, "
            "s.effective_duration_s AS duration_s, s.metadata_checked_at, "
            "(SELECT COUNT(*) FROM play_events pe WHERE pe.recording_id=s.recording_id) AS plays "
            "FROM track_sources s JOIN recordings r ON r.id=s.recording_id "
            "WHERE s.source_type='unresolved' AND s.source_ref LIKE 'spotify:track:%' "
            "AND r.redirect_recording_id IS NULL "
            "AND (s.metadata_checked_at IS NULL OR s.metadata_checked_at < ?) "
            "ORDER BY plays DESC, s.id ASC LIMIT 1",
            (revisit_before,),
        ).fetchone()
        if row is None:
            return None
        subject = dict(row)
        credits = [{'name': credit_row['credit']} for credit_row in self.conn.execute(
            'SELECT credit FROM entry_artists WHERE entry_id=? ORDER BY position', (subject['id'],)
        )]
        if credits:
            subject['credits'] = credits
        return subject

    @snapshot_read
    def unresolved_spotify_subjects(self, limit=200, *, after_id=0):
        return track_sources.unresolved_spotify_subjects(self.conn, limit, after_id=after_id)

    @synchronized
    def mark_unresolved_checked(self, entry_id, now):
        with self.conn.atomic(join=True):
            self.conn.execute(
                "UPDATE track_sources SET metadata_checked_at=? WHERE id=? AND source_type='unresolved'",
                (now, entry_id),
            )

    @synchronized
    def promote_unresolved_entry(self, entry_id, video_id, title, artist, *, now):
        with self.conn.atomic(join=True):
            return track_sources.promote_unresolved(self.conn, entry_id, video_id, title, artist, checked_at=now)

    @synchronized
    def merge_unresolved_recording(self, previous_recording_id, target_recording_id, *, source, evidence_json):
        with self.conn.atomic(join=True):
            return track_sources.merge_unresolved_recording(
                self.conn, previous_recording_id, target_recording_id,
                source=source, evidence_json=evidence_json,
            )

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
        row = self.conn.execute(
            'SELECT id,recording_id,video_id,source_ref,source_type FROM track_sources WHERE ' + column + '=?',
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

    @snapshot_read
    def song_library_memberships(self, videos):
        """Batched YouTube source ownership and retained status by video ID."""
        ordered = list(dict.fromkeys(video for video in videos if video))
        result = {video: {'owned': False, 'retained': False} for video in ordered}
        for batch in chunked(ordered):
            placeholders = in_placeholders(batch)
            seen = set()
            for row in self.conn.execute(
                'SELECT e.video_id, '
                'e.library_origin IS NOT NULL owned, '
                'EXISTS(SELECT 1 FROM playlist_items p WHERE p.track_source_id=e.id) OR '
                f'EXISTS(SELECT 1 FROM {self.album_tracks_table} a '
                'JOIN saved_album_memberships m ON m.album_id=a.album_id '
                f'WHERE a.entry_id=e.id) retained FROM track_sources e WHERE e.video_id IN ({placeholders})',
                batch,
            ):
                vid = row['video_id']
                if vid in seen:
                    continue
                seen.add(vid)
                retained = bool(row['retained'])
                result[vid] = {'owned': bool(row['owned']) or retained, 'retained': retained}
        return result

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
    def identity_keys_for_videos(self, video_ids) -> dict[str, str]:
        unique = [vid for vid in dict.fromkeys(video_ids or ()) if vid]
        if not unique:
            return {}
        result = {}
        for batch in chunked(unique):
            marks = in_placeholders(batch)
            for row in self.conn.execute(
                f"SELECT video_id, identity_key FROM catalog_tracks WHERE video_id IN ({marks})",
                batch,
            ):
                if row['video_id'] not in result and row['identity_key']:
                    result[row['video_id']] = row['identity_key']
        return result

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

    @lookup_read
    def sibling_thumbnail(self, recording_id, *, exclude_entry_id=None):
        """Return a valid cover from another source of the same recording."""
        rows = self.conn.execute(
            "SELECT id,source_type,effective_thumbnail FROM track_sources "
            "WHERE recording_id=? AND id IS NOT ? "
            "AND effective_thumbnail IS NOT NULL AND effective_thumbnail<>'' "
            "ORDER BY (source_type<>'youtube'), id",
            (recording_id, exclude_entry_id),
        ).fetchall()
        from yt_playlist.util.thumbnails import is_placeholder_art
        return next(
            (row['effective_thumbnail'] for row in rows
             if not is_placeholder_art(row['effective_thumbnail'])),
            None,
        )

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

    @lookup_read
    def duplicate_dedupe_state(self) -> dict:
        return dict(WORKERS.read(self.conn, DUPLICATE_DEDUPE_STATE) or {})

    @synchronized
    def save_duplicate_dedupe_state(self, state: dict) -> None:
        with self.conn.atomic(join=True):
            WORKERS.write(self.conn, DUPLICATE_DEDUPE_STATE, state)

    @snapshot_read
    def duplicate_recording_candidates(self, *, after_id=0, bucket_limit=50):
        """Return multi-recording title buckets and safety evidence in shared enrichment scope (#1363)."""
        scope_rows = self.conn.execute(
            f"WITH scope AS ({recording_library.ENRICHMENT_SQL}) "
            "SELECT r.id, r.effective_title, r.effective_artist, "
            "       EXISTS (SELECT 1 FROM track_sources ts "
            "               WHERE ts.recording_id=r.id AND ts.source_type='youtube' "
            "                 AND ts.video_id IS NOT NULL) AS has_youtube "
            "FROM scope JOIN recordings r ON r.id=scope.recording_id "
            "WHERE r.redirect_recording_id IS NULL "
            "  AND trim(COALESCE(r.effective_title, ''))<>'' "
            "  AND trim(COALESCE(r.effective_artist, ''))<>'' "
            "  AND EXISTS ("
            "      SELECT 1 FROM track_sources ts WHERE ts.recording_id=r.id "
            "        AND ((ts.source_type='youtube' AND ts.video_id IS NOT NULL) "
            "             OR (ts.source_type='local' AND ts.local_present=1))"
            "  ) "
            "ORDER BY r.id"
        ).fetchall()
        youtube_ids = {row['id'] for row in scope_rows if row['has_youtube']}
        buckets_by_key = {}
        for row in scope_rows:
            keys = recording_matching.title_keys({
                'title': row['effective_title'],
                'artist': row['effective_artist'],
            })
            for key, _ in keys:
                if key:
                    buckets_by_key.setdefault(key, set()).add(row['id'])
        eligible = [
            (max(rec_ids), min(rec_ids), key, sorted(rec_ids))
            for key, rec_ids in buckets_by_key.items()
            if len(rec_ids) >= 2 and max(rec_ids) > after_id and (rec_ids & youtube_ids)
        ]
        eligible.sort()
        has_more = len(eligible) > bucket_limit
        chosen = eligible[:bucket_limit]
        if not chosen:
            return {'buckets': [], 'recordings': {}, 'excluded_recordings': set(),
                    'unlinked_videos': set(), 'unlinked_recordings': set(), 'has_more': False}

        candidate_ids = sorted({rid for _, _, _, rec_ids in chosen for rid in rec_ids})
        recordings = {}
        entry_to_rec = {}
        unlinked_videos = set()
        unlinked_recordings = set()
        for batch in chunked(candidate_ids):
            marks = in_placeholders(batch)
            for row in self.conn.execute(
                f"SELECT r.id AS rec_id, r.identity_key, r.effective_title, r.effective_artist, "
                f"r.effective_mb_recording_id, r.first_enriched_at, "
                f"s.id AS source_id, s.source_type, s.video_id, s.local_id, s.effective_video_type AS video_type, "
                f"s.effective_orig_title AS orig_title, s.effective_orig_artist AS orig_artist, "
                f"s.effective_album AS album, s.effective_duration_s AS duration_s, "
                f"s.effective_available AS available, s.effective_artist_browse_id AS artist_browse_id, "
                f"s.mix_context, s.corrected_fields_mask, "
                f"{local_document_state.FILE_COLUMNS} "
                f"FROM recordings r JOIN track_sources s ON s.recording_id=r.id "
                f"{local_document_state.FILE_JOIN} "
                f"WHERE r.id IN ({marks}) AND r.redirect_recording_id IS NULL "
                f"  AND (s.source_type<>'local' OR s.local_present=1) "
                f"ORDER BY r.id, s.id",
                batch,
            ):
                if row['source_type'] == 'local' and row['local_id'] and row['local_file_address'] is not None:
                    local_file = local_document_state.file_facts(self.conn, dict(row))['local_file']
                    unlinked = (((local_file or {}).get('details') or {})
                                .get('identity_review') or {}).get('source_association') or {}
                    if unlinked.get('video_id'):
                        unlinked_videos.add((row['rec_id'], unlinked['video_id']))
                    if unlinked.get('recording_id') is not None:
                        unlinked_recordings.add((row['rec_id'], unlinked['recording_id']))
                rec = recordings.setdefault(row['rec_id'], {
                    'recording_id': row['rec_id'],
                    'identity_key': row['identity_key'],
                    'title': row['effective_title'],
                    'artist': row['effective_artist'],
                    'mbids': {row['effective_mb_recording_id'].strip().lower()}
                             if row['effective_mb_recording_id'] and row['effective_mb_recording_id'].strip() else set(),
                    'first_enriched_at': row['first_enriched_at'],
                    'plays': 0,
                    'sources': [],
                })
                entry_to_rec[row['source_id']] = row['rec_id']
                rec['sources'].append({
                    'source_id': row['source_id'],
                    'recording_id': row['rec_id'],
                    'source_type': row['source_type'],
                    'video_id': row['video_id'],
                    'video_type': row['video_type'],
                    'orig_title': row['orig_title'],
                    'orig_artist': row['orig_artist'],
                    'album': row['album'],
                    'duration_s': row['duration_s'],
                    'available': row['available'],
                    'artist_browse_id': row['artist_browse_id'],
                    'mix_context': row['mix_context'],
                    'corrected_fields_mask': row['corrected_fields_mask'],
                    'credits': [],
                    'performer_ids': [],
                    'performer_profiles': (),
                    'in_playlist': False,
                })

        sources_by_id = {
            src['source_id']: src
            for rec in recordings.values()
            for src in rec['sources']
        }
        unresolved_ids = [
            sid for sid, src in sources_by_id.items() if src['source_type'] == 'unresolved'
        ]
        for batch in chunked(unresolved_ids):
            marks = in_placeholders(batch)
            for sid, in self.conn.execute(
                f"SELECT DISTINCT track_source_id FROM playlist_items WHERE track_source_id IN ({marks})",
                batch,
            ):
                sources_by_id[sid]['in_playlist'] = True

        identified_by_source = {sid: True for sid in sources_by_id}
        artist_names_by_id = {}
        for batch in chunked(list(sources_by_id)):
            marks = in_placeholders(batch)
            for row in self.conn.execute(
                f"SELECT ea.entry_id, COALESCE(a.redirect_artist_id, a.id) AS artist_id, ea.credit, "
                f"       COALESCE(ca.name, ea.credit) AS artist_name, "
                f"       EXISTS(SELECT 1 FROM artist_provider_ids p WHERE p.artist_id=COALESCE(a.redirect_artist_id, a.id)) AS identified "
                f"FROM entry_artists ea JOIN artists a ON a.id=ea.artist_id "
                f"LEFT JOIN artists ca ON ca.id=COALESCE(a.redirect_artist_id, a.id) "
                f"WHERE ea.entry_id IN ({marks}) ORDER BY ea.entry_id, ea.position",
                batch,
            ):
                src = sources_by_id[row['entry_id']]
                src['credits'].append({'name': row['credit']})
                if not row['identified']:
                    identified_by_source[row['entry_id']] = False
                elif row['artist_id'] not in src['performer_ids']:
                    src['performer_ids'].append(row['artist_id'])
                    artist_names_by_id.setdefault(row['artist_id'], row['artist_name'])
        providers_by_artist = {}
        for batch in chunked(list(artist_names_by_id)):
            marks = in_placeholders(batch)
            for artist_id, provider in self.conn.execute(
                f"SELECT DISTINCT artist_id, provider FROM artist_provider_ids WHERE artist_id IN ({marks})",
                batch,
            ):
                providers_by_artist.setdefault(artist_id, set()).add(provider)
        for sid, all_identified in identified_by_source.items():
            if not all_identified:
                sources_by_id[sid]['performer_ids'] = []
                sources_by_id[sid]['performer_profiles'] = ()
            else:
                sources_by_id[sid]['performer_profiles'] = tuple(
                    {
                        'artist_id': artist_id,
                        'key': recording_matching.artist_key(artist_names_by_id.get(artist_id) or ''),
                        'providers': frozenset(providers_by_artist.get(artist_id, ())),
                    }
                    for artist_id in sources_by_id[sid]['performer_ids']
                )

        excluded = set()
        for batch in chunked(candidate_ids):
            marks = in_placeholders(batch)
            for rec_id, c in self.conn.execute(
                f"SELECT recording_id, COUNT(*) FROM play_events "
                f"WHERE recording_id IN ({marks}) AND day IS NOT NULL GROUP BY recording_id",
                batch,
            ):
                if rec_id in recordings:
                    recordings[rec_id]['plays'] = c

            for rec_id, val in self.conn.execute(
                f"SELECT recording_id, value FROM recording_identifiers "
                f"WHERE recording_id IN ({marks}) AND scheme='musicbrainz' AND entity_type='recording' "
                f"  AND status IN ('accepted','conflicting')",
                batch,
            ):
                if rec_id in recordings and val and val.strip():
                    recordings[rec_id]['mbids'].add(val.strip().lower())

            latest_ops = {}
            for rec_id, field, operation, rn in self.conn.execute(
                f"SELECT recording_id, field, operation, "
                f"       ROW_NUMBER() OVER (PARTITION BY recording_id, field ORDER BY id DESC) AS rn "
                f"FROM recording_metadata_events "
                f"WHERE recording_id IN ({marks}) "
                f"  AND operation IN ('edit','resolve','reset') "
                f"  AND field IN ('title','artist')",
                batch,
            ):
                if rn == 1:
                    latest_ops.setdefault(rec_id, {})[field] = operation
            for rec_id, ops in latest_ops.items():
                if any(op != 'reset' for op in ops.values()):
                    excluded.add(rec_id)

            for rec_id, in self.conn.execute(
                f"SELECT DISTINCT recording_id FROM recording_identifiers "
                f"WHERE recording_id IN ({marks}) AND source='user' "
                f"  AND review_disposition IN ('confirmed','unlinked')",
                batch,
            ):
                excluded.add(rec_id)

            for rec_id, related_id in self.conn.execute(
                f"SELECT recording_id, related_recording_id FROM recording_relationships "
                f"WHERE (recording_id IN ({marks}) OR related_recording_id IN ({marks})) "
                f"  AND source='user' "
                f"  AND (status IN ('rejected','withdrawn') "
                f"       OR (kind='version_group' AND version_group_id LIKE 'manual:%'))",
                (*batch, *batch),
            ):
                if rec_id in recordings:
                    excluded.add(rec_id)
                if related_id in recordings:
                    excluded.add(related_id)

        for batch in chunked(list(sources_by_id)):
            marks = in_placeholders(batch)
            for rec_id, prev_id in self.conn.execute(
                f"SELECT DISTINCT recording_id, previous_recording_id FROM source_association_events "
                f"WHERE entry_id IN ({marks}) AND source IN ('musicbrainz_upload_review','musicbrainz_upload_review_undo')",
                batch,
            ):
                if rec_id in recordings:
                    excluded.add(rec_id)
                if prev_id in recordings:
                    excluded.add(prev_id)

        return {
            'buckets': [
                {'max_id': max_id, 'key': key, 'recording_ids': rec_ids}
                for max_id, _, key, rec_ids in chosen
            ],
            'recordings': recordings,
            'excluded_recordings': excluded,
            'unlinked_videos': unlinked_videos,
            'unlinked_recordings': unlinked_recordings,
            'has_more': has_more,
        }
