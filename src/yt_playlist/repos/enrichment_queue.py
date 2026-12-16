"""SQL selection, current-input admission and completion for enrichment jobs."""
import json
import uuid

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.db_revisions import column_group_reads
from yt_playlist.core.metadata_contract import CAUGHT_UP, clock
from yt_playlist.repos import graph_gap, worker_settings
from yt_playlist.repos.base import Repo, lookup_read, synchronized
from yt_playlist.repos.enrichment_sql import (
    LASTFM_READY, WIKIDATA_READY, QUEUE_PROVIDER, QUEUED_VALUES, SET_QUEUED, TRACKS_CTE,
    actionable_pending_coverage, degraded_provider_sql, pending_coverage,
)
from yt_playlist.repos.catalog_query import enrichment_tracks_sql
from yt_playlist.core.sql import in_placeholders


_QUEUE_FIELDS = ("recording_id", "source", "id", "identity_key", "video_id", "title", "artist",
                 "last_enriched_at", "thumbnail", "mb_recording_id")
_ACTIVE_RUN = 'enrich_active_run_id'


def _eligible_providers(*, coverage=False):
    # An unfinished pass can run when a pending provider is due, or all have answered
    # (e.g. stopping before completion was stamped). Completed providers do not bypass retries.
    pending = """FROM json_each(:providers) p
        LEFT JOIN enrichment_provider_state s ON s.recording_id=t.recording_id
          AND s.provider=p.value AND (s.cycle=COALESCE(t.last_enriched_at,-1) OR s.queued=1)
        LEFT JOIN enrichment_provider_config c ON c.provider=p.value
        LEFT JOIN enrichment_provider_config ca ON ca.provider=p.value || ':auth'
        LEFT JOIN enrichment_provider_config cm ON cm.provider='musicbrainz'
        WHERE (s.recording_id IS NULL OR s.status IN ('queued','retry') OR s.queued=1)"""
    if coverage:
        pending += (" AND (t.first_enriched_at IS NULL OR EXISTS (SELECT 1 FROM "
                    "enrichment_provider_state j WHERE j.recording_id=t.recording_id "
                    "AND j.provider=p.value AND j.queued=1))")
    input_ready = (f"(p.value<>'lastfm' OR ({LASTFM_READY})) "
                   f"AND (p.value<>'wikidata' OR ({WIKIDATA_READY}))")
    mb_cycle = ("(mb.cycle=COALESCE(t.last_enriched_at,-1) OR t.first_enriched_at IS NOT NULL)"
                if coverage else "mb.cycle=COALESCE(t.last_enriched_at,-1)")
    mb_ready = (
        "(COALESCE(cm.cooldown_retry_at,0)<=:now"
        " OR (p.value='acousticbrainz' AND (trim(COALESCE(t.mb_recording_id,''))<>'' OR EXISTS ("
        "SELECT 1 FROM enrichment_provider_state mb WHERE mb.recording_id=t.recording_id "
        "AND mb.provider='musicbrainz' AND mb.status IN ('found','no_match') AND mb.queued=0 "
        f"AND {mb_cycle})))"
        " OR p.value NOT IN ('acousticbrainz','wikidata'))"
    )
    degraded_pred = (
        f"{degraded_provider_sql('p.value', mb_cycle=mb_cycle)} "
        f"AND (p.value<>'wikidata' OR ({WIKIDATA_READY}))"
    )
    stranded_guard = ("t.first_enriched_at IS NULL AND " if coverage
                      else "(t.first_enriched_at IS NULL OR t.last_enriched_at < :stale_before) AND ")
    stranded_degraded = (
        f"({stranded_guard}EXISTS ("
        "SELECT 1 FROM json_each(:providers) p "
        "JOIN enrichment_provider_state s ON s.recording_id=t.recording_id "
        "  AND s.provider=p.value AND s.cycle=COALESCE(t.last_enriched_at,-1) "
        "  AND s.status IN ('found','no_match') AND s.queued=0 "
        f"WHERE {input_ready}) "
        f"AND EXISTS (SELECT 1 {pending} AND {degraded_pred}) "
        f"AND NOT EXISTS (SELECT 1 {pending} AND NOT ({degraded_pred}) "
        f"  AND (p.value<>'wikidata' OR ({WIKIDATA_READY}))) "
        f"AND NOT EXISTS (SELECT 1 FROM json_each(:providers) p WHERE p.value='lastfm' AND NOT ({LASTFM_READY})))"
    )
    return (f"(:providers IS NULL OR EXISTS (SELECT 1 {pending} AND {input_ready}"
            " AND COALESCE(s.retry_at,0)<=:now AND COALESCE(c.cooldown_retry_at,0)<=:now"
            f" AND COALESCE(ca.cooldown_retry_at,0)<=:now AND {mb_ready}) "
            f"OR {stranded_degraded} "
            f"OR (NOT EXISTS (SELECT 1 {pending}) AND EXISTS "
            f"(SELECT 1 FROM json_each(:providers) p WHERE {input_ready})))")


_PRIMARY_ELIGIBILITY = (f"(t.first_enriched_at IS NULL OR {pending_coverage()}) "
                        f"AND {_eligible_providers(coverage=True)}")
_PRIORITY_ELIGIBILITY = ("(genre IS NULL OR genre='' OR mb_year IS NULL OR mb_year='') "
    "AND (first_enriched_at IS NULL OR last_enriched_at<:stale_before OR "
    f"{actionable_pending_coverage()}) AND {_eligible_providers()}")
def _resweep_eligibility(conn):
    return ("t.first_enriched_at IS NOT NULL AND t.last_enriched_at < :stale_before "
        "AND (t.genre IS NULL OR t.genre='' OR t.mb_year IS NULL OR t.mb_year='' "
        f"OR t.bpm IS NULL OR t.danceability IS NULL OR {graph_gap.sql('t', conn=conn)}) "
        f"AND NOT {actionable_pending_coverage()} AND {_eligible_providers()}")


class EnrichmentQueueRepo(Repo):
    def _active_run(self):
        run_id = worker_settings.read(self.conn, _ACTIVE_RUN)
        if run_id is not None:
            return run_id
        run_id = uuid.uuid4().hex
        worker_settings.save(self.conn, _ACTIVE_RUN, run_id)
        return run_id

    @synchronized
    def start_run(self):
        """Keep one generation across batches, pauses, and worker restarts."""
        with self.conn.atomic(join=True):
            return self._active_run()

    @lookup_read
    def active_run_id(self):
        return worker_settings.read(self.conn, _ACTIVE_RUN)

    @synchronized
    def finish_run(self):
        if worker_settings.read(self.conn, _ACTIVE_RUN) is None:
            return
        with self.conn.atomic(join=True):
            worker_settings.save(self.conn, _ACTIVE_RUN, None)

    @lookup_read
    def caught_up_at(self):
        value = worker_settings.read(self.conn, CAUGHT_UP)
        return float(value) if value is not None else None

    @synchronized
    def save_caught_up_at(self, now, *, initialize=False):
        with self.conn.atomic(join=True):
            if initialize and worker_settings.read(self.conn, CAUGHT_UP) is not None:
                return
            worker_settings.save(self.conn, CAUGHT_UP, str(clock(now)))

    @synchronized
    def mark_recordings_enriched(self, recording_ids, now):
        if not recording_ids:
            return
        with self.conn.atomic(join=True):
            run_id = self._active_run()
            for rid in dict.fromkeys(recording_ids):
                row = self.conn.execute(
                    'SELECT first_enriched_at, last_enriched_at FROM recordings WHERE id=?',
                    (rid,),
                ).fetchone()
                if row is None or row['last_enriched_at'] == now:
                    continue
                is_refresh = int(row['first_enriched_at'] is not None)
                next_pos = self.conn.execute(
                    'SELECT COALESCE(MAX(position) + 1, 0) FROM recording_enrichment_runs WHERE recording_id=?',
                    (rid,),
                ).fetchone()[0]
                self.conn.execute(
                    'INSERT INTO recording_enrichment_runs(recording_id,position,run_id,completed_at,is_refresh) '
                    'VALUES (?,?,?,?,?)',
                    (rid, next_pos, run_id, now, is_refresh),
                )
                self.conn.execute(
                    'UPDATE recordings SET first_enriched_at=COALESCE(first_enriched_at,?), last_enriched_at=? '
                    'WHERE id=?',
                    (now, now, rid),
                )

    # Track plays and the play sums of each track's playlist, album and artist containers.
    _QUEUE_CTES = """
        WITH plays AS MATERIALIZED (
            WITH gen_days AS MATERIALIZED (
                SELECT DISTINCT pe.account_id, COALESCE(r.identity_key, pe.unresolved_subject_key) AS identity_key, pe.day
                FROM play_events pe
                LEFT JOIN recordings r ON r.id=pe.recording_id
                WHERE pe.day IS NOT NULL AND pe.is_generated=1
                  AND EXISTS(SELECT 1 FROM play_event_sources s WHERE s.event_id=pe.id)
            )
            SELECT CAST(identity_key AS TEXT) identity_key, COUNT(*) c
            FROM (
                SELECT pe.account_id, COALESCE(r.identity_key, pe.unresolved_subject_key) AS identity_key, pe.day
                FROM play_events pe
                LEFT JOIN recordings r ON r.id=pe.recording_id
                WHERE pe.day IS NOT NULL AND COALESCE(pe.is_generated,0)=0
                  AND EXISTS(SELECT 1 FROM play_event_sources s WHERE s.event_id=pe.id)
                UNION
                SELECT o.account_id, COALESCE(r.identity_key, o.unresolved_subject_key) AS identity_key, o.day
                FROM listening_observations o
                LEFT JOIN recordings r ON r.id=o.recording_id
                WHERE o.day IS NOT NULL AND o.source<>'ytm_history'
                UNION
                SELECT o.account_id, COALESCE(r.identity_key, o.unresolved_subject_key) AS identity_key, o.day
                FROM listening_observations o
                LEFT JOIN recordings r ON r.id=o.recording_id
                LEFT JOIN gen_days g ON g.account_id=o.account_id AND g.day=o.day
                                    AND g.identity_key=COALESCE(r.identity_key, o.unresolved_subject_key)
                WHERE o.day IS NOT NULL AND o.source='ytm_history' AND g.day IS NULL
            )
            GROUP BY identity_key
        ),
        rp AS MATERIALIZED (
            SELECT r.id AS recording_id, r.identity_key, r.effective_artist AS artist, p.c AS sp
            FROM plays p
            JOIN recordings r ON r.identity_key=p.identity_key
        ),
        tp AS MATERIALIZED (
            SELECT e.id, rp.recording_id, rp.sp
            FROM rp
            JOIN track_sources e ON e.recording_id=rp.recording_id
        ),
        album_entries AS MATERIALIZED ({album_entries}),
        pl_plays AS MATERIALIZED (
            SELECT playlist_id, SUM(sp) c FROM (
                SELECT DISTINCT pt.playlist_id, tp.recording_id, tp.sp
                FROM tp
                JOIN playlist_items pt ON pt.track_source_id=tp.id
            ) GROUP BY playlist_id
        ),
        pl_track_plays AS MATERIALIZED (
            SELECT pt.track_source_id AS track_id, MAX(plp.c) c
            FROM pl_plays plp
            JOIN playlist_items pt ON pt.playlist_id=plp.playlist_id
            GROUP BY pt.track_source_id
        ),
        al_plays AS MATERIALIZED (
            SELECT album_id, SUM(sp) c FROM (
                SELECT DISTINCT ae.album_id, tp.recording_id, tp.sp
                FROM tp
                JOIN album_entries ae ON ae.entry_id=tp.id
            ) GROUP BY album_id
        ),
        ar_plays AS MATERIALIZED (
            SELECT artist AS ar, SUM(sp) c
            FROM rp
            WHERE artist IS NOT NULL AND artist<>''
            GROUP BY artist
        ),
        recording_album_plays AS MATERIALIZED (
            SELECT e.recording_id, MAX(ap.c) c
            FROM al_plays ap
            JOIN album_entries ae ON ae.album_id=ap.album_id
            JOIN track_sources e ON e.id=ae.entry_id
            GROUP BY e.recording_id
        )
    """

    _DIRECT_ALBUM_ENTRIES = (
        "SELECT t.album_id, s.entry_id FROM albums a "
        "JOIN album_tracklists t ON t.id=a.current_tracklist_id "
        "JOIN album_track_occurrences o ON o.tracklist_id=t.id "
        "JOIN album_occurrence_sources s ON s.occurrence_id=o.id "
        "WHERE NOT EXISTS (SELECT 1 FROM album_occurrence_sources s2 "
        "WHERE s2.occurrence_id=o.id AND (s2.entry_id<s.entry_id OR (s2.entry_id=s.entry_id AND s2.provider<s.provider))) "
        "UNION "
        "SELECT i.album_id, i.entry_id FROM album_item_observations i WHERE i.entry_id IS NOT NULL"
    )

    @synchronized
    def priority_candidates(self, keys, limit, stale_before, *, providers, now):
        # Restrict subjects before materializing Library membership, rather than
        # rebuilding the whole Library for at most 96 visible recording keys.
        tracks = enrichment_tracks_sql(
            'SELECT id,identity_key FROM recordings WHERE identity_key IN (SELECT value FROM json_each(:keys))')
        rows = self.conn.execute(
            "WITH enrichment_tracks AS (" + tracks + ") SELECT * FROM enrichment_tracks t "
            "WHERE identity_key IN (SELECT value FROM json_each(:keys)) "
            "AND " + _PRIORITY_ELIGIBILITY +
            " ORDER BY (SELECT CAST(key AS INTEGER) FROM json_each(:keys) "
            "WHERE value=t.identity_key), queue_order LIMIT :limit",
            {"keys": json.dumps(keys), "limit": limit,
             "stale_before": stale_before, "providers": json.dumps(providers) if providers is not None else None,
             "now": now}).fetchall()
        return [dict(row) for row in rows]

    @synchronized
    def provider_configuration(self, providers):
        if providers is None:
            return [tuple(row) for row in self.conn.execute(
                "SELECT provider,fingerprint,status FROM enrichment_provider_config "
                "WHERE status IS NOT NULL ORDER BY provider")]
        providers = list(providers)
        if not providers:
            return []
        return [tuple(row) for row in self.conn.execute(
            "SELECT provider,fingerprint,status FROM enrichment_provider_config "
            f"WHERE status IS NOT NULL AND provider IN ({in_placeholders(providers)}) ORDER BY provider",
            providers)]

    @synchronized
    def admit_candidates(self, candidates, configuration, *, providers, now, stale_before=None):
        # A changed configuration can replace the same recording/provider job. Defer it.
        if self.provider_configuration(providers) != configuration:
            return []
        eligibility = _PRIMARY_ELIGIBILITY if stale_before is None else _resweep_eligibility(self.conn)
        rows = self.conn.execute(
            "WITH " + TRACKS_CTE + " SELECT t.* FROM json_each(:candidates) selected "
            # Constrain the view's outer recording PK to avoid scanning all subjects per input.
            "JOIN enrichment_tracks t ON t.queue_order=json_extract(selected.value,'$.recording_id') "
            "AND t.recording_id=t.queue_order "
            "AND t.id IS json_extract(selected.value,'$.id') "
            "AND t.last_enriched_at IS json_extract(selected.value,'$.last_enriched_at') "
            "WHERE " + eligibility + " ORDER BY CAST(selected.key AS INTEGER)",
            {"candidates": json.dumps([{key: track.get(key) for key in
                                        ("recording_id", "id", "last_enriched_at")} for track in candidates]),
             "providers": json.dumps(providers) if providers is not None else None,
             "now": now, "stale_before": stale_before}).fetchall()
        return [dict(row) for row in rows]

    @synchronized
    def priority_order(self, *, caught_up):
        # Completion and provider retry state do not affect this catalog order.
        # New arrivals, direct listening, engaged containers, then the remaining backlog.
        from yt_playlist.repos import recording_library
        album_entries = (self._DIRECT_ALBUM_ENTRIES if self.album_tracks_table == 'album_tracks'
                         else f"SELECT DISTINCT album_id, entry_id FROM {self.album_tracks_table} WHERE entry_id IS NOT NULL")
        with column_group_reads(self._store, "recordings", "catalog"):
            cursor = self.conn.execute(self._QUEUE_CTES.format(album_entries=album_entries) + f""",
          enrichment_subjects AS (
            WITH scope AS ({recording_library.ENRICHMENT_SQL})
            SELECT s.recording_id AS queue_order, s.recording_id, d.identity_key, d.effective_artist AS artist,
                   d.created_at,
                   CASE WHEN s.in_library THEN 'library' ELSE 'discovery' END AS source,
                   CASE WHEN s.in_library
                       THEN (SELECT e.id FROM track_sources e WHERE e.recording_id=s.recording_id
                             ORDER BY (e.library_origin IS NOT NULL) DESC, e.id LIMIT 1)
                       ELSE d.discovery_entry_id END AS id
            FROM scope s
            JOIN recordings d ON d.id=s.recording_id
            WHERE (s.in_library OR d.discovery_entry_id IS NOT NULL)
          ),
          queue AS MATERIALIZED (
            SELECT t.queue_order,t.created_at,t.source,COALESCE(p.c,0) sp,
              MAX(COALESCE(pl.c, 0),
                  COALESCE(ap.c, 0),
                  COALESCE(ar.c, 0)) AS best
            FROM enrichment_subjects t
            LEFT JOIN plays p ON p.identity_key=t.identity_key
            LEFT JOIN pl_track_plays pl ON pl.track_id=t.id
            LEFT JOIN recording_album_plays ap ON ap.recording_id=t.recording_id
            LEFT JOIN ar_plays ar ON ar.ar=t.artist
            WHERE t.id IS NOT NULL
          )
            SELECT queue_order FROM queue
            ORDER BY CASE WHEN created_at IS NOT NULL AND created_at > :caught_up THEN 0
                          WHEN sp > 0 THEN 1
                          WHEN best > 0 THEN 2 ELSE 3 END ASC,
                     CASE WHEN created_at IS NOT NULL AND created_at > :caught_up THEN -created_at
                          WHEN sp > 0 THEN -sp ELSE -best END ASC,
                     created_at DESC, queue_order ASC, source ASC
            """, {"caught_up": caught_up})
            try:
                order = []
                while rows := cursor.fetchmany(512):
                    check_cancellable_work()
                    order.extend(row[0] for row in rows)
            finally:
                cursor.close()
        check_cancellable_work()
        # Reuse encoded IDs; SQL seeks current subjects without hydrating the library.
        return json.dumps(order, separators=(",", ":"))

    @synchronized
    def has_candidates(self, *, providers, now):
        return self.conn.execute("WITH " + TRACKS_CTE + " SELECT 1 FROM enrichment_tracks t WHERE " +
            _PRIMARY_ELIGIBILITY + " LIMIT 1", {"providers": json.dumps(providers) if providers is not None else None,
                                      "now": now}).fetchone() is not None

    @synchronized
    def select_candidates(self, limit, offset, *, priorities, providers, now):
        params = {"limit": limit, "offset": offset, "priorities": priorities,
                  "providers": json.dumps(providers) if providers is not None else None,
                  "now": now}
        scope_rec = (
            "scope_rec AS ("
            "  SELECT r.id AS recording_id, r.id AS queue_order, r.first_enriched_at, r.last_enriched_at,"
            "         r.effective_title AS title, r.effective_artist AS artist,"
            "         r.effective_mb_recording_id AS mb_recording_id"
            "  FROM recordings r"
            "  WHERE r.redirect_recording_id IS NULL"
            "    AND ((r.has_saved_source OR r.has_eligible_listen OR r.in_collection_album)"
            "         OR r.discovery_entry_id IS NOT NULL)"
            "    AND (r.first_enriched_at IS NULL OR EXISTS ("
            "         SELECT 1 FROM enrichment_provider_state j WHERE j.recording_id=r.id AND j.queued=1))"
            "    AND (CASE WHEN (r.has_saved_source OR r.has_eligible_listen OR r.in_collection_album)"
            "              THEN EXISTS (SELECT 1 FROM track_sources e WHERE e.recording_id=r.id)"
            "              ELSE EXISTS (SELECT 1 FROM track_sources e WHERE e.id=r.discovery_entry_id) END)"
            ")"
        )
        queue_cols = ",".join("t." + field for field in _QUEUE_FIELDS)
        # Fast path: unattempted rows preserve priority order without sorting the whole queue.
        if limit > 0:
            fast_rows = self.conn.execute(
                f"WITH {TRACKS_CTE}, {scope_rec}, chosen AS MATERIALIZED ("
                "  SELECT t.queue_order, CAST(priority.key AS INTEGER) AS priority"
                "  FROM json_each(:priorities) priority"
                "  CROSS JOIN scope_rec t ON t.queue_order=priority.value"
                "  WHERE COALESCE((SELECT MAX(s.at) FROM enrichment_provider_state s"
                "    WHERE s.recording_id=t.recording_id AND s.status<>'queued'"
                "      AND s.cycle=COALESCE(t.last_enriched_at,-1)),0)<=0"
                f"    AND ({_PRIMARY_ELIGIBILITY})"
                "  LIMIT :limit OFFSET :offset"
                f") SELECT {queue_cols} FROM chosen"
                " CROSS JOIN enrichment_tracks t ON t.queue_order=chosen.queue_order"
                " AND t.recording_id=t.queue_order"
                " ORDER BY chosen.priority",
                params,
            ).fetchall()
            if len(fast_rows) == limit:
                return [dict(row) for row in fast_rows]

        rows = self.conn.execute(
            f"WITH {TRACKS_CTE}, {scope_rec}, chosen AS MATERIALIZED ("
            "  SELECT t.queue_order, CAST(priority.key AS INTEGER) AS priority,"
            "    COALESCE((SELECT MAX(s.at) FROM enrichment_provider_state s"
            "      WHERE s.recording_id=t.recording_id AND s.status<>'queued'"
            "        AND s.cycle=COALESCE(t.last_enriched_at,-1)),0) AS attempted"
            "  FROM json_each(:priorities) priority"
            "  CROSS JOIN scope_rec t ON t.queue_order=priority.value"
            f"  WHERE {_PRIMARY_ELIGIBILITY}"
            "  ORDER BY attempted, CAST(priority.key AS INTEGER) LIMIT :limit OFFSET :offset"
            f") SELECT {queue_cols} FROM chosen"
            " CROSS JOIN enrichment_tracks t ON t.queue_order=chosen.queue_order"
            " AND t.recording_id=t.queue_order"
            " ORDER BY chosen.attempted, chosen.priority",
            params,
        ).fetchall()
        return [dict(row) for row in rows]

    @synchronized
    def resweep_candidates(self, limit, stale_before, *, providers, now):
        rows = self.conn.execute(
            "WITH " + TRACKS_CTE + " SELECT * FROM enrichment_tracks t "
            "WHERE " + _resweep_eligibility(self.conn) +
            " ORDER BY COALESCE((SELECT MAX(s.at) FROM enrichment_provider_state s "
            "WHERE s.recording_id=t.recording_id AND s.status<>'queued' AND s.cycle=COALESCE(t.last_enriched_at,-1)),0), "
            "last_enriched_at ASC, queue_order ASC, source ASC LIMIT :limit",
            {"stale_before": stale_before, "limit": limit,
             "providers": json.dumps(providers) if providers is not None else None,
             "now": now}).fetchall()
        return [dict(row) for row in rows]

    @synchronized
    def requeue_enrichment(self, track_ids) -> None:
        """Fresh user intent retries incomplete tracks before the slow stale sweep."""
        track_ids = list(dict.fromkeys(track_ids))
        if not track_ids:
            return
        qs = in_placeholders(track_ids)
        with self.conn.atomic():
            # A requested retry adds work; it must not erase completed checks.
            self.conn.execute(QUEUE_PROVIDER +
                'SELECT DISTINCT e.recording_id,c.provider' + QUEUED_VALUES +
                ' FROM track_sources e CROSS JOIN enrichment_provider_config c '
                f"WHERE e.id IN ({qs}) AND c.status='available'" + SET_QUEUED, track_ids)
            self.conn.execute('UPDATE enrichment_provider_state SET cycle=-1 '
                f'WHERE queued=1 AND recording_id IN (SELECT recording_id FROM track_sources WHERE id IN ({qs}))',
                track_ids)
