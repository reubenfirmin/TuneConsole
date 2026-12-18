"""Listening days, exact plays, and retained source evidence."""
from contextlib import contextmanager
from hashlib import sha256

from yt_playlist.repos import listening_writes as listening
from yt_playlist.repos import rating_actions
from yt_playlist.repos import catalog_keys, listening_repair, worker_settings
from yt_playlist.repos import listening_views, recommendation_invalidation
from yt_playlist.repos import recording_library, track_sources
from yt_playlist.repos.base import Repo, synchronized, snapshot_read
from yt_playlist.core.sql import in_placeholders


# A queue may have a local membership, an app scope or a YouTube mirror.
# Keep one row per occurrence even when several sources confirm the same event.
_RADIO_SCOPES = """
    WITH radio AS (
        SELECT id,provider_playlist_id FROM playlist_scopes
        WHERE radio_origin=1 OR id IN (SELECT playlist_scope_id FROM radio_sessions WHERE playlist_scope_id IS NOT NULL)
    )
"""
_QUEUE = "CASE WHEN substr(playlist_ytm_id,1,6)='RDAMPL' THEN substr(playlist_ytm_id,7) ELSE playlist_ytm_id END"
_LISTENING_PLAYS = _RADIO_SCOPES + f"""
    SELECT e.id,e.account_id,e.identity_key,e.video_id,e.played_at,e.playlist_ytm_id,
           e.membership_ref_id,c.day,c.timezone,e.local_entry_id,e.local_recording_reference,
           e.local_completed_at,e.audible_s,
           -- A video can occur on many releases. Prefer the actual queue.
           -- For legacy sources with no queue mapping, require one uncontradicted release.
           CASE WHEN e.local_entry_id IS NOT NULL THEN coalesce(l.effective_album_browse_id,l.album_browse_id)
                WHEN e.album_start OR e.queue GLOB 'OLAK5uy_*' THEN (
                    SELECT CASE WHEN count(*)=0 THEN (
                        SELECT min(p.provider_id) FROM album_tracks t
                        JOIN album_provider_ids p ON p.album_id=t.album_id AND p.provider='youtube'
                        WHERE t.entry_id=y.id
                        HAVING min(t.album_id)=max(t.album_id) AND count(p.audio_playlist_id)=0)
                    WHEN min(q.album_id)=max(q.album_id) THEN min(q.provider_id) END
                    FROM album_provider_ids q WHERE q.audio_playlist_id=e.queue)
           END release_id,
           coalesce(nullif(y.effective_duration_s,0),nullif(y.duration_s,0),l.duration_s) track_duration,
           e.live, EXISTS (SELECT 1 FROM ({recording_library.ENRICHMENT_SQL}) scope
                           WHERE scope.recording_id=e.recording_id) AS in_scope,
           e.album_start,
           (e.is_generated IS 1 OR EXISTS (
               SELECT 1 FROM playlist_scopes p WHERE p.provider_playlist_id=e.queue
               AND (p.account_id IS NULL OR p.account_id=e.account_id)
               AND p.origin='tuneconsole' AND p.adopted=0)) generated,
           (m.playlist_scope_id IN (SELECT id FROM radio) OR e.queue IN (SELECT id FROM radio)
            OR e.queue IN (SELECT provider_playlist_id FROM radio)) on_air
    FROM (SELECT pe.*,EXISTS (SELECT 1 FROM play_event_sources s WHERE s.event_id=pe.id AND s.source='live') live,
                 EXISTS (SELECT 1 FROM player_events a WHERE a.kind='listen_start' AND a.is_album=1
                         AND a.account_id=pe.account_id AND a.video_id=pe.video_id AND a.at=pe.played_at
                         AND a.playlist_ytm_id IS pe.playlist_ytm_id) album_start,
                 {_QUEUE} queue FROM play_event_subjects pe) e
    JOIN play_event_calendar c ON c.event_id=e.id
    LEFT JOIN playlists m ON m.id=e.membership_ref_id
    LEFT JOIN track_sources y ON y.video_id=e.video_id
    LEFT JOIN track_sources l ON l.id=e.local_entry_id
    WHERE EXISTS (SELECT 1 FROM play_event_sources s WHERE s.event_id=e.id)
    -- A history export can name the requested upload while the browser played a verified alternate.
    -- Match only a resolved recording at the exact same instant. Independent live starts survive.
    AND (e.live OR e.recording_id IS NULL OR e.video_id IS NULL OR NOT EXISTS (
        SELECT 1 FROM play_events other JOIN play_event_sources s ON s.event_id=other.id AND s.source='live'
        WHERE other.account_id=e.account_id AND other.recording_id=e.recording_id
          AND other.played_at=e.played_at AND other.video_id<>e.video_id))
"""
_SPOTIFY_RECONCILE_DEPENDENCIES = frozenset({
    ('recordings', 'group:catalog'),
    ('track_sources', ''),
    ('entry_artists', ''),
    ('artists', 'group:identity'),
    ('artist_aliases', ''),
    ('spotify_history_listens', ''),
    ('collection_file_writes', ''),
})


class HistoryRepo(Repo):
    @synchronized
    def spotify_reconcile_inputs(self):
        captured = self._store.capture_revisions(_SPOTIFY_RECONCILE_DEPENDENCIES)
        if captured is None:
            return None
        rev_id, generation, revisions, external = captured
        return rev_id, generation, tuple(sorted(revisions.items())), external
    @snapshot_read
    def spotify_source_documents(self):
        from yt_playlist.repos import spotify_records
        return [value for _, value in spotify_records.matching(self.conn, spotify_records.HISTORY)]

    @synchronized
    def reserve_spotify_source(self, account, integrity):
        from yt_playlist.repos import collection_file_writes
        with self.conn.atomic():
            return collection_file_writes.reserve(self.conn, 'spotify-import', account, integrity)

    @synchronized
    def save_spotify_source(self, account, identity, reference):
        from yt_playlist.repos import collection_file_writes, spotify_records
        with self.conn.atomic():
            spotify_records.save(self.conn, spotify_records.HISTORY + str(account), {
                'id': account, **dict(zip(spotify_records.REFERENCE, reference))})
            collection_file_writes.complete(self.conn, identity, 'spotify-import', account, reference)

    @snapshot_read
    def unresolved_spotify_listens(self, account):
        return [dict(row) for row in self.conn.execute(
            'SELECT track_uri,ended_at FROM spotify_history_listens WHERE account_id=? AND event_id IS NULL',
            (account,))]

    @contextmanager
    def transaction(self):
        with self._lock, self.conn.atomic(join=True):
            yield

    @synchronized
    def refresh_library(self, keys):
        keys = tuple(keys)
        recording_library.refresh(self.conn, keys=keys, saved=False, collection=False)
        if keys:
            recommendation_invalidation.queue_refresh(self.conn)

    @synchronized
    def record_local_listen(self, media_id, capture, reference, audible, generated, completed, played_at, timezone,
                            *, playlist_id=None):
        from yt_playlist.core.listening_calendar import day_at

        with self.conn.atomic(join=True):
            prior = self.conn.execute('''
                SELECT s.local_id,e.local_recording_reference,e.is_generated,e.membership_ref_id FROM play_events e
                JOIN track_sources s ON s.id=e.local_entry_id WHERE e.local_capture_id=?
            ''', (capture,)).fetchone()
            if prior is not None:
                if tuple(prior) != (media_id, reference, int(generated), playlist_id):
                    return False
                if completed:
                    updated = self.conn.execute('''
                        UPDATE play_events SET local_completed_at=max(played_at,?),audible_s=max(audible_s,?)
                        WHERE local_capture_id=? AND local_completed_at IS NULL
                    ''', (played_at, audible, capture))
                    if updated.rowcount:
                        recommendation_invalidation.queue_refresh(self.conn)
                return True
            if playlist_id is not None and self.conn.execute(
                    'SELECT id FROM playlists WHERE id=?', (playlist_id,)).fetchone() is None:
                return False
            result = self.conn.execute('''
                INSERT INTO play_events(raw_identity_key,recording_id,played_at,is_generated,day,
                    local_entry_id,local_capture_id,local_recording_reference,local_timezone,audible_s,local_completed_at,
                    membership_ref_id)
                SELECT r.identity_key,r.id,?,?,?,s.id,?,?,?,?,?,?
                FROM track_sources s JOIN recordings r ON r.id=s.recording_id
                WHERE s.local_id=? AND s.source_type='local' AND s.library_origin='local_music'
                ON CONFLICT(local_capture_id) WHERE local_capture_id IS NOT NULL DO NOTHING
            ''', (played_at, int(generated), day_at(played_at, timezone), capture, reference,
                  timezone, audible, played_at if completed else None, playlist_id, media_id))
            if result.rowcount:
                listening.add_source(self.conn, result.lastrowid, 'local')
                recording_library.refresh(self.conn, (row[0] for row in self.conn.execute(
                    'SELECT recording_id FROM track_sources WHERE local_id=?', (media_id,))), saved=False, collection=False)
                recommendation_invalidation.queue_refresh(self.conn)
            return result.rowcount == 1

    @synchronized
    def local_listen_event(self, capture):
        row = self.conn.execute('SELECT id,recording_id,played_at FROM play_events WHERE local_capture_id=?',
                                (capture,)).fetchone()
        return dict(row) if row else None

    @synchronized
    def day_count(self, account):
        return listening.day_count(self.conn, account)

    @snapshot_read
    def calendar_events(self, account):
        return [dict(row) for row in self.conn.execute('SELECT id,played_at FROM play_events WHERE account_id=?', (account,))]

    @snapshot_read
    def calendar_accounts(self, account=None):
        return [row[0] for row in self.conn.execute('SELECT id FROM accounts WHERE listening_timezone IS NOT NULL' +
            ('' if account is None else ' AND id=?'), () if account is None else (account,))]

    @synchronized
    def calendar_facts(self, account_id):
        row = self.conn.execute('SELECT listening_timezone AS timezone,listening_timezone_confirmed AS confirmed '
            'FROM accounts WHERE id=? AND listening_timezone IS NOT NULL', (account_id,)).fetchone()
        return dict(row) if row else None

    @snapshot_read
    def listening_calendars(self):
        return dict(self.conn.execute('SELECT id,listening_timezone FROM accounts WHERE listening_timezone IS NOT NULL'))

    @synchronized
    def set_calendar(self, account_id, name, *, confirmed, event_days=None):
        with self.conn.atomic(join=True):
            result = self.conn.execute('UPDATE accounts SET listening_timezone=?,listening_timezone_confirmed=? '
                'WHERE id=?', (name, int(confirmed), account_id))
            if not result.rowcount:
                raise ValueError('Listening calendar requires a recorded account')
            if event_days is not None:
                subjects = recording_library.listening_subjects(self.conn, account=account_id)
                self.conn.executemany('UPDATE play_events SET day=? WHERE id=? AND day IS NOT ?',
                    ((day, event, day) for event, day in event_days))
                self.conn.execute('UPDATE listening_observations SET day=CASE WHEN timezone=? THEN source_day END '
                    "WHERE account_id=? AND precision='calendar_day'", (name, account_id))
                recording_library.refresh_listening(self.conn, subjects)
                if subjects:
                    recommendation_invalidation.queue_refresh(self.conn)

    @synchronized
    def record_days(self, account_id, taken_at, observations, timezone):
        """Persist prepared subjects and calendar-day projections."""
        with self.conn.atomic():
            observations = list(observations)
            self.conn.executemany(
                'INSERT INTO main.listening_observations(account_id,raw_identity_key,unresolved_subject_key,recording_id,'
                'source_day,day,source,timezone,precision,first_observed_at,last_observed_at) '
                "VALUES (?,?,?,?,?,?,?,?,'calendar_day',?,?) "
                'ON CONFLICT(account_id,raw_identity_key,source_day,source,timezone) DO UPDATE SET '
                'first_observed_at=min(first_observed_at,excluded.first_observed_at),'
                'last_observed_at=max(last_observed_at,excluded.last_observed_at)',
                [(account_id, key, None if recording else subject, recording,
                  source_day, day, source, timezone, taken_at, taken_at)
                 for key, subject, recording, source_day, day, source in observations])
            recording_library.refresh_listening(self.conn, ((row[2], row[1]) for row in observations))
            if observations:
                recommendation_invalidation.queue_refresh(self.conn)

    @synchronized
    def reset_play_history(self, account_id=None) -> None:
        """Clear coarse captures for a fresh sync, retaining the exact-event ledger.

        Scoped to one account, or all when None. Exact plays continue to contribute
        listening days; a history-window reset does not delete timestamped evidence.
        """
        with self.conn:
            subjects = recording_library.listening_subjects(self.conn, account=account_id)
            if account_id is None:
                self.conn.execute('DELETE FROM listening_observations')
            else:
                self.conn.execute('DELETE FROM listening_observations WHERE account_id=?',(account_id,))
            recording_library.refresh_listening(self.conn, subjects)
            if subjects:
                recommendation_invalidation.queue_refresh(self.conn)

    @synchronized
    def history_keys_before(self, ts) -> set[str]:
        """Keys strictly before a cutoff, using exact times where known.

        Coarse dates retain their date-key timestamp; an exact event must never
        enter earlier context merely because its account day starts before it.
        """
        rows = self.conn.execute(
            "SELECT DISTINCT identity_key FROM listening_activity WHERE at<?",
            (ts,)).fetchall()
        return {r["identity_key"] for r in rows}

    @synchronized
    def history_keys_between(self, start_ts, end_ts) -> set[str]:
        """Distinct activity keys in the half-open interval [start_ts, end_ts)."""
        rows = self.conn.execute(
            "SELECT DISTINCT identity_key FROM listening_activity "
            "WHERE at>=? AND at<?", (start_ts, end_ts)).fetchall()
        return {r["identity_key"] for r in rows}

    @synchronized
    def play_counts_before(self, ts) -> dict[str, int]:
        """Per-key day-model play counts strictly before an evaluation cutoff."""
        rows = self.conn.execute(
            "SELECT identity_key k,COUNT(*) c FROM ("
            "SELECT DISTINCT account_id,identity_key,day FROM listening_activity WHERE at<?) "
            "GROUP BY identity_key", (ts,)).fetchall()
        return {r["k"]: int(r["c"]) for r in rows}

    @synchronized
    def recent_plays_with_ts(self, limit=None, exclude_list_ids=None) -> list:
        """Newest activity per key, retaining exact times when available.

        Excluded playlist events suppress only their account/day sync shadows.
        Independent and unknown coarse evidence survives; adjacent dates are not guessed.
        """
        prefix, names = listening_views.materialized()
        events = names.get('play_event_subjects', 'play_event_subjects')
        eligible = names.get('eligible_listening_evidence', 'eligible_listening_evidence')
        if exclude_list_ids:
            excl = list(exclude_list_ids)
            ph = in_placeholders(excl)
            q = ("WITH " + (prefix + ',' if prefix else '') +
                 "kept AS MATERIALIZED (SELECT pe.account_id,pe.identity_key,pe.played_at,c.day "
                 f"FROM {events} pe JOIN play_event_calendar c ON c.event_id=pe.id "
                 f"WHERE COALESCE(pe.is_generated,0)=0 AND (pe.playlist_ytm_id IS NULL OR pe.playlist_ytm_id NOT IN ({ph}))"
                 ") "
                 "SELECT k, MAX(ts) ts FROM ("
                 "  SELECT identity_key k, played_at ts FROM kept"
                 "  UNION ALL"
                 "  SELECT e.identity_key k,CAST(strftime('%s',e.day||' 12:00:00') AS REAL) ts"
                 f"  FROM {eligible} e WHERE e.event_id IS NULL"
                 "  AND NOT EXISTS (SELECT 1 FROM kept k WHERE k.account_id=e.account_id "
                 "    AND k.identity_key=e.identity_key AND k.day=e.day)"
                 "  AND (e.source<>'ytm_history' OR NOT EXISTS ("
                 f"    SELECT 1 FROM {events} pe JOIN play_event_calendar c ON c.event_id=pe.id"
                 "    WHERE pe.account_id=e.account_id AND pe.identity_key=e.identity_key"
                 f"    AND pe.playlist_ytm_id IN ({ph})"
                 "    AND c.day=e.day))"
                 ") GROUP BY k ORDER BY ts DESC")
            params: tuple = (*excl, *excl)
        else:
            activity = names.get('listening_activity', 'listening_activity')
            q = (('WITH ' + prefix + ' ' if prefix else '') +
                 f"SELECT identity_key k,MAX(at) ts FROM {activity} GROUP BY identity_key ORDER BY ts DESC")
            params = ()
        rows = self.conn.execute(q + (" LIMIT ?" if limit else ""),
                                 (*params, limit) if limit else params).fetchall()
        return [(r["k"], float(r["ts"])) for r in rows]

    @snapshot_read
    def recent_calendar_evidence(self, first_day, last_day, now, excluded):
        # Resolve exact event shadows once for the requested calendar window.
        # Ordinary and excluded-playlist events suppress every coarse source.
        # Other generated events suppress only YouTube Music history shadows.
        extra = (' OR pe.playlist_ytm_id IN (' + in_placeholders(excluded) + ')') if excluded else ''
        return [dict(row) for row in self.conn.execute(
            'WITH exact AS MATERIALIZED ('
            'SELECT pe.account_id,pe.identity_key,c.day,'
            'MAX(CASE WHEN COALESCE(pe.is_generated,0)=0' + extra + ' THEN 1 ELSE 0 END) suppress_all '
            'FROM play_event_calendar c JOIN play_event_subjects pe ON pe.id=c.event_id '
            'WHERE c.day BETWEEN ? AND ? AND pe.played_at<=? '
            'GROUP BY pe.account_id,pe.identity_key,c.day) '
            'SELECT o.account_id,o.identity_key,o.day,o.timezone,MIN(o.source) AS source '
            'FROM listening_observation_subjects o LEFT JOIN exact e '
            'ON e.account_id=o.account_id AND e.identity_key=o.identity_key AND e.day=o.day '
            'WHERE o.day BETWEEN ? AND ? AND o.first_observed_at<=? '
            "AND o.precision='calendar_day' AND (e.day IS NULL OR (e.suppress_all=0 AND o.source IS NOT 'ytm_history')) "
            'GROUP BY o.account_id,o.identity_key,o.day,o.timezone',
            (*excluded, first_day, last_day, now, first_day, last_day, now))]

    @synchronized
    def last_plays_for(self, keys) -> dict:
        """Immutable serving metadata for just the offered identities."""
        keys = list(dict.fromkeys(keys))
        if not keys:
            return {}
        placeholders = in_placeholders(keys)
        return {r["identity_key"]: float(r["last"]) for r in self.conn.execute(
            f"SELECT identity_key, MAX(at) last FROM listening_activity "
            f"WHERE identity_key IN ({placeholders}) GROUP BY identity_key", keys)}

    @synchronized
    def playlist_quarantined(self, account_id, playlist_ytm_id, group):
        return bool(self.conn.execute(
            "SELECT EXISTS(SELECT 1 FROM quarantined_playlists q "
            "JOIN playlist_scopes s ON s.id=q.playlist_scope_id WHERE q.name=? "
            "AND (s.provider_playlist_id=? OR 'RDAMPL' || s.provider_playlist_id=? OR s.id=?) "
            "AND (s.account_id IS NULL OR s.account_id=?))",
            (group, playlist_ytm_id, playlist_ytm_id, playlist_ytm_id, account_id)).fetchone()[0])

    @snapshot_read
    def subject_facts(self, key, video):
        exact = self.conn.execute('SELECT r.id,r.identity_key FROM track_sources y '
            'JOIN recordings r ON r.id=y.recording_id WHERE y.video_id=?', (video,)).fetchone()
        direct = self.conn.execute('SELECT id,identity_key FROM recordings WHERE identity_key=?', (key,)).fetchone()
        if direct:
            direct = self.conn.execute('SELECT id,identity_key FROM recordings WHERE id=?',
                (catalog_keys.resolve_recording(self.conn, direct['id']),)).fetchone()
        aliases = self.conn.execute('SELECT DISTINCT r.id,r.identity_key FROM recording_aliases a '
            'JOIN recordings r ON r.id=a.recording_id WHERE a.alias=?', (key,)).fetchall()
        return {'exact': dict(exact) if exact else None, 'direct': dict(direct) if direct else None,
                'aliases': [dict(row) for row in aliases]}

    @snapshot_read
    def latest_event(self, account):
        row = self.conn.execute('SELECT p.*,EXISTS(SELECT 1 FROM play_event_sources s '
            "WHERE s.event_id=p.id AND s.source='live') live FROM play_event_subjects p "
            'WHERE account_id=? ORDER BY played_at DESC,id DESC LIMIT 1', (account,)).fetchone()
        return dict(row) if row else None

    @snapshot_read
    def completed_play_between(self, account, video, playlist, after, before):
        """A trusted end of this queue occurrence separates two live starts."""
        return self.conn.execute(
            "SELECT 1 FROM player_events WHERE account_id=? AND video_id=? AND kind='ended' "
            'AND playlist_ytm_id IS ? AND at>=? AND at<=? AND output_ended=1 LIMIT 1',
            (account, video, playlist, after, before)).fetchone() is not None

    @synchronized
    def append_event(self, account, key, timestamp, *, subject, recording, day, source, video_id=None,
                     playlist_ytm_id=None, like_status=None, is_generated=None):
        with self.conn.atomic(join=True):
            membership_ref = listening.membership_reference(self.conn, account, playlist_ytm_id)
            listening.require_event_membership(self.conn, account, playlist_ytm_id, membership_ref)
            identity = self.conn.execute('INSERT INTO play_events(account_id,raw_identity_key,'
                'recording_id,unresolved_subject_key,video_id,played_at,playlist_ytm_id,like_status,is_generated,'
                'membership_ref_id,day) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (account, key, recording, None if recording else subject, video_id, timestamp,
                 playlist_ytm_id, like_status, is_generated, membership_ref,
                 day)).lastrowid
            listening.add_source(self.conn, identity, source)
            return identity

    @synchronized
    def update_event(self, event, account, video, playlist, rating, generated, *, context_choice=False):
        membership_ref = listening.membership_reference(self.conn, account, playlist)
        listening.require_event_membership(self.conn, account, playlist, membership_ref)
        membership_args = (playlist, membership_ref)
        self.conn.execute('UPDATE main.play_events SET like_status=COALESCE(?,like_status),'
            "video_id=COALESCE(NULLIF(trim(video_id),''),?),"
            'membership_ref_id=CASE WHEN playlist_ytm_id IS NULL AND ? IS NOT NULL '
            'THEN ? ELSE membership_ref_id END,'
            'is_generated=CASE WHEN playlist_ytm_id IS NULL AND ? IS NOT NULL THEN ? '
            'WHEN ? AND playlist_ytm_id IS ? THEN 1 ELSE is_generated END,'
            'playlist_ytm_id=COALESCE(playlist_ytm_id,?) WHERE id=?',
            (rating, video, *membership_args, playlist, generated, context_choice, playlist, playlist, event))

    @synchronized
    def bind_browser_listen(self, event, listen_id):
        self.conn.execute('UPDATE play_events SET browser_listen_id=?,browser_audible_s=0 '
                          'WHERE id=? AND browser_listen_id IS NOT ?', (listen_id, event, listen_id))

    @snapshot_read
    def browser_listen_event(self, account, video, listen_id):
        return self.conn.execute(
            'SELECT p.*,s.event_id IS NOT NULL AS live FROM play_event_subjects p '
            "LEFT JOIN play_event_sources s ON s.event_id=p.id AND s.source='live' "
            'WHERE p.account_id=? AND p.browser_listen_id=? AND p.video_id IS ? '
            'ORDER BY p.id LIMIT 1', (account, listen_id, video)).fetchone()

    @synchronized
    def record_browser_duration(self, account, video, listen_id, seconds, *, audible):
        """Consume a cumulative media counter once, including inaudible intervals.

        Persist the consumed counter so reconnects/replayed frames cannot add
        time twice. A browser restart can bind a new counter to the same listen
        without discarding time already measured for it.
        """
        with self.conn.atomic(join=True):
            return self.conn.execute('UPDATE play_events SET '
                'audible_s=CASE WHEN ? AND ?>COALESCE(browser_audible_s,0) '
                'THEN COALESCE(audible_s,0)+?-COALESCE(browser_audible_s,0) ELSE audible_s END,'
                'browser_audible_s=MAX(COALESCE(browser_audible_s,0),?) '
                'WHERE account_id=? AND video_id=? AND browser_listen_id=? '
                'AND (?>COALESCE(browser_audible_s,0) OR (browser_audible_s IS NULL AND ?=0))',
                (audible, seconds, seconds, seconds, account, video, listen_id, seconds, seconds)).rowcount > 0

    @synchronized
    def project_event(self, event, day, source):
        listening.store_event_day(self.conn, event, day, source)

    @snapshot_read
    def matching_event(self, account_id, subject, video_id, timestamp, tolerance, *, verified_playlist=None,
                       selected_at=None):
        recording = self.conn.execute('SELECT id FROM recordings WHERE identity_key=?',(subject,)).fetchone()
        scope,args = ('recording_id=?',(recording[0],)) if recording else (
            'recording_id IS NULL AND unresolved_subject_key=?',(subject,))
        return self.conn.execute(
            'SELECT p.*,EXISTS(SELECT 1 FROM play_event_sources s WHERE s.event_id=p.id '
            f"AND s.source='live') live FROM play_event_subjects p WHERE account_id=? AND {scope} "
            "AND (NULLIF(trim(video_id),'') IS NULL OR NULLIF(trim(?),'') IS NULL OR video_id=?) "
            'AND (? IS NULL OR playlist_ytm_id IS NULL OR playlist_ytm_id=?) '
            'AND (? IS NULL OR played_at>=?) '
            'AND played_at BETWEEN ?-? AND ?+? ORDER BY ABS(played_at-?),id LIMIT 1',
            (account_id,*args,video_id,video_id,verified_playlist,verified_playlist,
             selected_at,selected_at,timestamp,tolerance,timestamp,tolerance,timestamp)).fetchone()

    @synchronized
    def listening_comparison_coverage(self, since, until, *, exclude_list_ids=()) -> dict:
        """Descriptive coverage, including plays excluded from taste learning.

        A dated observation is reported as a date, never converted into a play timestamp.
        Keep the source count independent of content-vector and music-group availability.
        """
        excluded = list(dict.fromkeys(exclude_list_ids))
        eligible = "1"
        if excluded:
            slots = in_placeholders(excluded)
            eligible = f"(playlist_ytm_id IS NULL OR playlist_ytm_id NOT IN ({slots}))"
        row = self.conn.execute(
            "SELECT COUNT(DISTINCT identity_key) tracks,"
            f"COUNT(DISTINCT CASE WHEN {eligible} THEN identity_key END) eligible_tracks "
            "FROM play_event_subjects WHERE played_at>=? AND played_at<=?",
            [*excluded, since, until]).fetchone()
        # Read the descriptive sources directly. The learning projection excludes some generated
        # listening and performs reconciliation work that this coverage explanation doesn't need.
        latest_day = self.conn.execute(
            "SELECT MAX(day) FROM (SELECT MAX(day) day FROM listening_observations "
            "UNION ALL SELECT MAX(day) day FROM play_event_calendar)").fetchone()[0]
        return {"tracks": row["tracks"], "eligible_tracks": row["eligible_tracks"],
                "latest_day": latest_day}

    @snapshot_read
    def latest_dated_listening(self):
        return self.conn.execute('SELECT MAX(day) FROM listening_observations').fetchone()[0]

    @snapshot_read
    def observation_count(self, recording_id, account_id, day, source):
        return self.conn.execute(
            'SELECT COUNT(*) FROM listening_observations WHERE recording_id=? AND account_id=? AND day=? AND source=?',
            (recording_id, account_id, day, source)).fetchone()[0]

    @snapshot_read
    def browse_playback_onset(self, account, video, since, until):
        row = self.conn.execute(
            'SELECT e.played_at,e.playlist_ytm_id,e.is_generated FROM play_events e '
            "WHERE e.account_id=? AND e.video_id=? AND e.played_at BETWEEN ? AND ? "
            "AND EXISTS (SELECT 1 FROM play_event_sources s WHERE s.event_id=e.id AND s.source='live') "
            'ORDER BY e.played_at DESC,e.id DESC LIMIT 1', (account, video, since, until)).fetchone()
        return row['played_at'] if row and row['playlist_ytm_id'] is None and row['is_generated'] else None

    @synchronized
    def play_events_since(self, since_ts, exclude_list_ids=None, *, taste_only=False, include_live=False) -> list[dict]:
        """#75 Play events at/after since_ts, oldest first.

        `exclude_list_ids`, when given, drops rows whose playlist_ytm_id is in that set (#93v2: a
        caller reading recent plays as mood/taste EVIDENCE passes the radio playlists here, so the
        radio's own machine-queued plays cannot feed back into the model that steers the radio - see
        rec/transient.py's radio_list_ids for the loop this closes). Playlist exclusions keep rows
        with a NULL playlist ID. Taste reads additionally apply verified attribution, including
        album playback matched by browse ID alone."""
        # Taste consumers additionally retain generated provenance after a playlist is
        # removed. Descriptive callers keep the complete event stream by default.
        evidence = ("AND COALESCE(is_generated,0)=0 AND NOT EXISTS "
                    "(SELECT 1 FROM quarantined_playlists q JOIN playlist_scopes p ON p.id=q.playlist_scope_id "
                    "WHERE p.provider_playlist_id=e.playlist_ytm_id AND (p.account_id IS NULL OR p.account_id=e.account_id)) "
                    if taste_only else "")
        fields = 'account_id, identity_key, video_id, played_at, playlist_ytm_id, like_status'
        if taste_only or include_live:
            fields += (', EXISTS(SELECT 1 FROM play_event_sources s WHERE s.event_id=e.id '
                       "AND s.source='live') AS live")
        if exclude_list_ids:
            excl = list(exclude_list_ids)
            placeholders = in_placeholders(excl)
            q = (f"SELECT {fields} FROM play_event_subjects e WHERE played_at>=? "
                 f"AND (playlist_ytm_id IS NULL OR playlist_ytm_id NOT IN ({placeholders})) "
                 + evidence + "ORDER BY played_at, id")
            rows = self.conn.execute(q, (since_ts, *excl)).fetchall()
        else:
            rows = self.conn.execute(
                f"SELECT {fields} FROM play_event_subjects e WHERE played_at>=? " + evidence + "ORDER BY played_at, id", (since_ts,)).fetchall()
        return [dict(r) for r in rows]

    @snapshot_read
    def listening_window_plays(self, since, until, *, live_only=False):
        """One row per exact play with the provenance needed for listening layers."""
        live = ' AND live' if live_only else ''
        return [dict(row) for row in self.conn.execute(
            _LISTENING_PLAYS + f' AND e.played_at BETWEEN ? AND ?{live} ORDER BY e.played_at,e.id',
            (since, until))]

    @snapshot_read
    def live_play_activity(self, since, until):
        return [dict(row) for row in self.conn.execute(
            'SELECT e.account_id,e.played_at AS at FROM play_events e '
            'CROSS JOIN play_event_sources s ON s.event_id=e.id '
            "WHERE e.played_at BETWEEN ? AND ? AND s.source='live'", (since, until))]

    @snapshot_read
    def taste_replay_page(self, after, until, *, limit):
        """Original exact observations, ordered by occurrence and a stable tie-breaker."""
        return [dict(row) for row in self.conn.execute(
            _LISTENING_PLAYS + ' AND (e.played_at,e.id)>(?,?) AND e.played_at<=? '
            'ORDER BY e.played_at,e.id LIMIT ?', (*after, until, limit))]

    @snapshot_read
    def taste_rating_page(self, after, until, *, limit, active=False, before=None, timeline=False):
        # The action history remains available to attribution. Only the learning
        # projection replaces a withdrawn vote, scoped to its account and video.
        condition = "a.status='LIKE'"
        extra = ''
        if active or timeline:
            condition = "a.status IN ('LIKE','DISLIKE')"
            later = """SELECT later.at FROM player_events later WHERE later.kind='confirmed_rating'
                AND later.account_id=a.account_id AND later.video_id=a.video_id
                AND later.rating_source IN ('api','action') AND later.at<=?
                AND (later.at,later.rating_action_id)>(a.at,a.id)"""
            if timeline:
                # The next action may be a clear, or lie beyond this page's time range.
                extra = f',({later} ORDER BY later.at,later.rating_action_id LIMIT 1) AS superseded_at '
            else:
                condition += f' AND NOT EXISTS ({later})'
        return [dict(row) for row in self.conn.execute(
            'SELECT a.id,a.account_id,r.identity_key,a.at played_at,a.status,cal.listening_timezone AS timezone '
            f'{extra}'
            f'FROM {rating_actions.VIEW} a JOIN track_sources y USING(video_id) JOIN recordings r ON r.id=y.recording_id '
            'LEFT JOIN accounts cal ON cal.id=a.account_id '
            f"WHERE {condition} AND a.source IN ('api','action') AND (a.at,a.id)>(?,?) "
            'AND a.at<=? ' + ('AND a.at<? ' if before is not None else '') + 'ORDER BY a.at,a.id LIMIT ?',
            (*([until] if active or timeline else []), *after, until, *([before] if before is not None else []), limit))]

    @snapshot_read
    def taste_rating_revision(self, through):
        return self.conn.execute(f'SELECT MAX(id) FROM {rating_actions.VIEW} WHERE at<=?',
                                 (through,)).fetchone()[0]

    @snapshot_read
    def local_completion_added(self, cutoff, now):
        return self.conn.execute(
            'SELECT 1 FROM play_events WHERE local_capture_id IS NOT NULL AND played_at<=? '
            'AND local_completed_at>? AND local_completed_at<=? LIMIT 1', (cutoff, cutoff, now)).fetchone() is not None

    @snapshot_read
    def taste_play_extent(self, through):
        total = self.conn.execute('SELECT COUNT(*) FROM play_events').fetchone()[0]
        later, next_at = self.conn.execute(
            'SELECT COUNT(*),MIN(played_at) FROM play_events WHERE played_at>?', (through,)).fetchone()
        completion = self.conn.execute(
            'SELECT MIN(local_completed_at) FROM play_events WHERE local_capture_id IS NOT NULL '
            'AND played_at<=? AND local_completed_at>?', (through, through)).fetchone()[0]
        if completion is not None and (next_at is None or completion < next_at):
            next_at = completion
        return total, total - later, next_at

    @snapshot_read
    def taste_play_signature(self, through):
        """Keep the advancing audio counter last so only the live window needs to refresh it."""
        row = self.conn.execute(
            'SELECT COUNT(*),COALESCE(MAX(id),0),COALESCE(SUM(id),0),'
            'COALESCE(SUM(CAST(played_at AS INTEGER)),0),COALESCE(SUM(recording_id),0),'
            'COUNT(CASE WHEN local_completed_at<=? THEN 1 END),COALESCE(SUM(is_generated),0),'
            'COUNT(playlist_ytm_id),COUNT(membership_ref_id),COUNT(video_id),'
            # A saved source or Discovery entry can bring an existing
            # generated exposure into calibration without a new play.
            f"SUM(CASE WHEN p.is_generated=1 AND EXISTS (SELECT 1 FROM ({recording_library.ENRICHMENT_SQL}) scope "
            "WHERE scope.recording_id=p.recording_id) THEN p.recording_id END),"
            "(SELECT MAX(id) FROM player_events WHERE kind='listen_start' AND is_album=1 AND at<=?),"
            "(SELECT COUNT(*) FROM play_event_sources s JOIN play_events p ON p.id=s.event_id "
            "WHERE s.source='live' AND p.played_at<=?),"
            # A late correction after an ending can change historical completion.
            # An advancing counter during playback must leave replay cursors alone.
            "SUM(CASE WHEN p.audible_s IS NOT NULL AND EXISTS ("
            "SELECT 1 FROM player_events x WHERE x.account_id=p.account_id "
            "AND x.playlist_ytm_id IS p.playlist_ytm_id AND x.video_id=p.video_id "
            "AND x.at BETWEEN p.played_at AND ? AND x.kind IN ('ended','track_exit','bye','next')) "
            "THEN p.audible_s END),"
            # Only a mapping for a played queue can correct earlier release credit.
            f"SUM((SELECT sum(q.album_id) FROM album_provider_ids q WHERE q.audio_playlist_id=({_QUEUE}))),"
            "SUM(audible_s) "
            'FROM play_events p WHERE played_at<=?',
            (through, through, through, through, through)).fetchone()
        radio = self.conn.execute(_RADIO_SCOPES + 'SELECT id,provider_playlist_id FROM radio ORDER BY id')
        scopes = sha256(repr([tuple(scope) for scope in radio]).encode()).hexdigest()
        return (*tuple(row)[:-1], scopes, row[-1])

    @snapshot_read
    def next_taste_rating(self, after):
        return self.conn.execute(
            f"SELECT MIN(at) FROM {rating_actions.VIEW} WHERE source IN ('api','action') AND at>?",
            (after,)).fetchone()[0]

    @synchronized
    def record_takeout_import(self, fingerprint, account_id, imported_at, observed_start, observed_end, unparsed_dates) -> int:
        """Record each import's observed extent without claiming verified account-wide coverage.

        Watch-history files contain neither account proof nor an authoritative export interval.
        Even a fully parsed file may be filtered or partial; only a separately verified import
        may acquire coverage_start/end, account_verified and complete in a future verification flow.
        """
        cur = self.conn.execute(
            'INSERT INTO takeout_imports(account_id,fingerprint,imported_at,observed_start,'
            "observed_end,unparsed_dates) VALUES (?,?,?,?,?,?)",
            (account_id, fingerprint, imported_at, observed_start, observed_end, unparsed_dates))
        self.conn.commit()
        return cur.lastrowid

    @synchronized
    def listening_day_counts(self, account_id=None):
        """Distinct account/recording/day counts, including independently dated evidence."""
        where,args = ('',()) if account_id is None else (' WHERE account_id=?',(account_id,))
        return {r[0]:r[1] for r in self.conn.execute(
            'SELECT identity_key,COUNT(*) FROM listening_days'+where+' GROUP BY identity_key',args)}

    @synchronized
    def event_play_counts(self, account_id=None):
        """Actual timestamped, non-generated events; coarse observations are excluded."""
        where,args = ('',()) if account_id is None else (' AND account_id=?',(account_id,))
        return {r[0]:r[1] for r in self.conn.execute(
            'SELECT identity_key,COUNT(*) FROM play_event_subjects WHERE COALESCE(is_generated,0)=0'+where+
            ' GROUP BY identity_key',args)}

    @synchronized
    def remove_listening_source(self, source, account_id=None):
        with self.conn:
            listening.delete_source(self.conn, source, account_id)

    @snapshot_read
    def spotify_receipt(self, account, uri, timestamp):
        row = self.conn.execute('SELECT event_id FROM spotify_history_listens '
            'WHERE account_id=? AND track_uri=? AND ended_at=?', (account, uri, timestamp)).fetchone()
        return dict(row) if row else None

    @synchronized
    def spotify_receipt_counts(self):
        return dict(self.conn.execute('SELECT account_id,COUNT(*) FROM spotify_history_listens GROUP BY account_id'))

    @synchronized
    def store_spotify_receipt(self, account, uri, timestamp, event, artist):
        self.conn.execute('INSERT INTO spotify_history_listens VALUES (?,?,?,?,?) '
            'ON CONFLICT(account_id,track_uri,ended_at) DO UPDATE SET '
            'event_id=excluded.event_id,artist_id=COALESCE(spotify_history_listens.artist_id,excluded.artist_id)',
            (account, uri, timestamp, event, artist))

    @synchronized
    def spotify_unmatched_artists(self, account_id):
        return {r['name']: r['plays'] for r in self.conn.execute(
            'SELECT a.name,COUNT(*) plays FROM spotify_history_listens s JOIN artists a ON a.id=s.artist_id '
            'LEFT JOIN play_events pe ON pe.id=s.event_id '
            'WHERE s.account_id=? AND ('
            '  s.event_id IS NULL '
            '  OR (pe.recording_id IS NOT NULL AND NOT EXISTS ('
            '    SELECT 1 FROM track_sources ts WHERE ts.recording_id=pe.recording_id '
            "      AND ts.source_type IN ('youtube','local')))"
            ') GROUP BY a.id', (account_id,))}

    @snapshot_read
    def spotify_history_stats(self):
        """Source attribution, counting shared events once rather than claiming ownership."""
        row = self.conn.execute(
            'SELECT COUNT(*) events,COUNT(DISTINCT pe.identity_key) tracks,MIN(pe.played_at) first_at,'
            'MAX(pe.played_at) last_at FROM play_event_subjects pe WHERE EXISTS ('
            "SELECT 1 FROM play_event_sources s WHERE s.event_id=pe.id AND s.source IN ('spotify','spotify_export'))"
        ).fetchone()
        days = self.conn.execute(
            'SELECT COUNT(*) FROM (SELECT DISTINCT account_id,identity_key,day FROM eligible_listening_evidence '
            "WHERE source IN ('spotify','spotify_export'))").fetchone()[0]
        artists = self.conn.execute(
            'SELECT COUNT(DISTINCT s.artist_id) FROM discovery_artist_sources s '
            "JOIN discovery_origins o ON o.id=s.origin_id WHERE o.kind='spotify_export'").fetchone()[0]
        receipts = self.conn.execute('SELECT COUNT(*) FROM spotify_history_listens').fetchone()[0]
        unresolved = self.conn.execute('SELECT COUNT(*) FROM listening_observations '
            "WHERE day IS NULL AND source IN ('spotify','spotify_export')").fetchone()[0]
        return {**dict(row), 'days': days, 'artists': artists, 'listens': receipts,
                'unresolved_days': unresolved}

    @snapshot_read
    def takeout_history_stats(self):
        """Count matched Takeout events once, including events shared with another source."""
        row = self.conn.execute(
            'SELECT COUNT(*) events FROM play_event_subjects pe WHERE EXISTS ('
            "SELECT 1 FROM play_event_sources s WHERE s.event_id=pe.id AND s.source='takeout')"
        ).fetchone()
        artists = self.conn.execute(
            'SELECT COUNT(DISTINCT s.artist_id) FROM discovery_artist_sources s '
            "JOIN discovery_origins o ON o.id=s.origin_id WHERE o.kind='takeout_export'").fetchone()[0]
        attributed = self.conn.execute(
            "SELECT 1 FROM discovery_origins WHERE kind='takeout_export' LIMIT 1").fetchone() is not None
        return {'events': row['events'], 'artists': artists if attributed else None}

    @synchronized
    def verified_imports(self):
        return [dict(row) for row in listening_repair.verified_imports(self.conn)]

    @synchronized
    def verified_imports_repaired(self):
        from yt_playlist.repos.sync_state import history_progress
        return history_progress(self.conn, 'verified_imports_repaired')

    @synchronized
    def save_verified_imports_repaired(self, fingerprint):
        from yt_playlist.repos.sync_state import save_history_progress
        with self.conn.atomic():
            save_history_progress(self.conn, 'verified_imports_repaired', fingerprint)

    @synchronized
    def contradicted_observations(self, windows, tolerance):
        rows = {}
        for account, lo, hi in windows:
            for row in listening_repair.phantom_rows(self.conn, account, lo, hi, tolerance=tolerance):
                rows[row['id']] = dict(row)
        return list(rows.values())

    @synchronized
    def delete_observations(self, ids):
        with self.conn.atomic():
            listening_repair.delete_observations(self.conn, ids)

    @snapshot_read
    def unresolved_spotify_subjects(self, limit=200, *, after_id=0):
        return track_sources.unresolved_spotify_subjects(self.conn, limit, after_id=after_id)

    @synchronized
    def merge_unresolved_recording(self, previous_recording_id, target_recording_id, *, source, evidence_json):
        with self.conn.atomic(join=True):
            return track_sources.merge_unresolved_recording(
                self.conn, previous_recording_id, target_recording_id,
                source=source, evidence_json=evidence_json,
            )
