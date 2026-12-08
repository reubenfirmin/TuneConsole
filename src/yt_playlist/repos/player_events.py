"""#91 PlayerEventsRepo: the raw player/curation event stream. Append-only; every judgment about
these rows (skip vs completion, sessions) is a read-time derivation, never persisted here."""
import json

from yt_playlist.repos import mood, taste_axes
from yt_playlist.core.db_revisions import keyed_reads
from yt_playlist.repos.base import Repo, lookup_read, snapshot_read, synchronized
from yt_playlist.core.sql import fetch_in_chunks, in_placeholders


_PLAYBACK_ACTIVITY = "(kind='bye' OR (video_id IS NOT NULL AND kind IN ('tick','state')))"
_STEERING_EVENT = 'taste_steering'
_RECOMMENDATION_VOTE = 'recommendation_vote'
_FEEDBACK_EVENTS = (mood.PLAYER_EVENT, _RECOMMENDATION_VOTE)


# The next command and the browser exit are separate observations of one
# playback. Keep both in the event log and exclude them from skip inference.
_RATING_ADVANCE_WINDOW = 45
_RATING_ADVANCE_MATCH = f"""
    advance.at BETWEEN pe.at - {_RATING_ADVANCE_WINDOW} AND pe.at
    AND advance.account_id = pe.account_id AND advance.video_id = pe.video_id
    AND advance.playlist_ytm_id IS pe.playlist_ytm_id
    AND (advance.position IS NULL OR pe.position IS NULL
        OR abs((pe.at - pe.position) - (advance.at - advance.position)) <= 3
        OR (pe.at - advance.at <= 5 AND abs(pe.position - advance.position) <= 5))
"""
_RATING_ADVANCE_OF_EXIT = f"""EXISTS (
    SELECT 1 FROM player_events advance
    WHERE advance.kind = 'next' AND {_RATING_ADVANCE_MATCH}
    AND CASE WHEN json_valid(advance.payload)
        THEN json_extract(advance.payload, '$.rating_advance') = 1 ELSE 0 END
)"""
_UNMARKED_EXIT = """CASE WHEN json_valid(pe.payload)
    THEN json_extract(pe.payload, '$.rating_advance') IS NOT 1 ELSE 1 END"""
_LISTENING_EXIT = f"""
    AND {_UNMARKED_EXIT}
    AND (pe.kind = 'next' OR NOT {_RATING_ADVANCE_OF_EXIT})
"""


class PlayerEventsRepo(Repo):
    @synchronized
    def record_sound_feedback(self, keys, source, direction, at, account, started_at):
        with self.conn.atomic(join=True):
            self.conn.execute(
                'INSERT INTO player_events(kind,account_id,at,payload,feedback_source,'
                'feedback_direction,session_started_at) VALUES (?,?,?,?,?,?,?)',
                (mood.PLAYER_EVENT, account, at, mood.encode_seeds(self.conn, keys),
                 source, direction, started_at))

    @synchronized
    def record_recommendation_vote(self, axis, source, direction, at, account, started_at, playlist=None):
        with self.conn.atomic(join=True):
            axis_id = taste_axes.identity(self.conn, axis, create=True)
            self.conn.execute(
                'INSERT INTO player_events(kind,account_id,at,taste_axis_id,feedback_source,'
                'feedback_direction,session_started_at,playlist_ytm_id) VALUES (?,?,?,?,?,?,?,?)',
                (_RECOMMENDATION_VOTE, account, at, axis_id, source, direction, started_at, playlist))

    @snapshot_read
    def recommendation_feedback(self, start, end, *, playlist=None):
        with keyed_reads(self._store, 'player_events', _FEEDBACK_EVENTS):
            where = '' if playlist is None else ' AND e.playlist_ytm_id=?'
            args = () if playlist is None else (playlist,)
            rows = self.conn.execute(
                f'SELECT {taste_axes.token_expression()} AS axis,e.id,e.at,e.account_id,'
                'e.session_started_at,e.playlist_ytm_id,e.feedback_source AS source,'
                "e.feedback_direction AS direction,coalesce(target.identity_key,r.identity_key,"
                "s.value->>'unresolved_key') AS key FROM player_events e "
                'LEFT JOIN taste_axes a ON a.id=e.taste_axis_id '
                'LEFT JOIN json_each(CASE WHEN e.kind=? THEN e.payload END) s '
                "LEFT JOIN recordings r ON r.id=s.value->>'recording_id' "
                'LEFT JOIN recordings target ON target.id=r.redirect_recording_id '
                'WHERE e.kind IN (?,?) AND e.feedback_source IS NOT NULL AND e.at BETWEEN ? AND ?' + where + ' ORDER BY e.at,e.id,s.key',
                (mood.PLAYER_EVENT, *_FEEDBACK_EVENTS, start, end, *args))
            events = {}
            for row in rows:
                event = events.setdefault(row['id'], {**dict(row), 'keys': []})
                if row['key'] is not None:
                    event['keys'].append(row['key'])
            return list(events.values())

    @lookup_read
    def recommendation_feedback_revision(self, through=float('inf')):
        with keyed_reads(self._store, 'player_events', _FEEDBACK_EVENTS):
            return self.conn.execute(
                'SELECT MAX(id) FROM player_events WHERE kind IN (?,?) AND feedback_source IS NOT NULL AND at<=?',
                (*_FEEDBACK_EVENTS, through)).fetchone()[0]

    @lookup_read
    def next_recommendation_feedback(self, after):
        with keyed_reads(self._store, 'player_events', _FEEDBACK_EVENTS):
            return self.conn.execute(
                'SELECT MIN(at) FROM player_events WHERE kind IN (?,?) AND feedback_source IS NOT NULL AND at>?',
                (*_FEEDBACK_EVENTS, after)).fetchone()[0]

    @synchronized
    def record_steering(self, axis, source, direction, at, account, started_at, *, context=None):
        with self.conn.atomic(join=True):
            axis_id = taste_axes.identity(self.conn, axis, create=True)
            self.conn.execute(
                'INSERT INTO player_events(kind, account_id, at, taste_axis_id, feedback_source, '
                'feedback_direction, session_started_at, payload) VALUES (?,?,?,?,?,?,?,?)',
                (_STEERING_EVENT, account, at, axis_id, source, direction, started_at,
                 json.dumps(context, sort_keys=True) if context is not None else None))

    @snapshot_read
    def steering_observations(self, start, end):
        with keyed_reads(self._store, 'player_events', (_STEERING_EVENT,)):
            return self.conn.execute(
                f'SELECT {taste_axes.token_expression()} AS axis, e.id, e.feedback_source AS source, '
                'e.feedback_direction AS direction, e.at, e.account_id, e.session_started_at, e.payload '
                'FROM player_events e JOIN taste_axes a ON a.id=e.taste_axis_id '
                'WHERE e.kind=? AND e.at BETWEEN ? AND ? ORDER BY e.at,e.id',
                (_STEERING_EVENT, start, end)).fetchall()

    @lookup_read
    def steering_revision(self, through=float('inf')):
        with keyed_reads(self._store, 'player_events', (_STEERING_EVENT,)):
            return self.conn.execute('SELECT MAX(id) FROM player_events WHERE kind=? AND at<=?',
                                     (_STEERING_EVENT, through)).fetchone()[0]

    @lookup_read
    def next_steering_observation(self, after):
        with keyed_reads(self._store, 'player_events', (_STEERING_EVENT,)):
            return self.conn.execute('SELECT MIN(at) FROM player_events WHERE kind=? AND at>?',
                                     (_STEERING_EVENT, after)).fetchone()[0]

    @synchronized
    def event_for_capture(self, account_id, at, capture_id):
        row = self.conn.execute(
            'SELECT id FROM player_events WHERE account_id=? AND at=? '
            "AND CASE WHEN json_valid(payload) THEN json_extract(payload,'$.capture_id') END=? LIMIT 1",
            (account_id, at, capture_id)).fetchone()
        return row[0] if row is not None else None

    @synchronized
    def record_player_event(self, account_id, kind, video_id, position, duration,
                            playlist_ytm_id, payload, at, *, capture_id=None) -> int:
        if capture_id is not None:
            existing = self.event_for_capture(account_id, at, capture_id)
            if existing is not None:
                return existing
        cur = self.conn.execute(
            'INSERT INTO player_events(account_id, kind, video_id, position, duration, '
            "playlist_ytm_id, payload, at) VALUES (?,?,?,?,?,?,?,?)",
            (account_id, kind, video_id, position, duration, playlist_ytm_id, payload, at))
        self.conn.commit()
        return cur.lastrowid

    @synchronized
    def player_events_since(self, since_ts, kind=None) -> list[dict]:
        """Events at/after since_ts, oldest first; optionally one kind."""
        q = ("SELECT account_id, kind, video_id, position, duration, playlist_ytm_id, payload, at "
             "FROM player_events WHERE at>=?")
        args = [since_ts]
        if kind is not None:
            q += " AND kind=?"
            args.append(kind)
        rows = self.conn.execute(q + " ORDER BY at, id", args).fetchall()
        return [dict(r) for r in rows]

    @synchronized
    def playback_activity(self, since, until):
        # Walk the requested time range in order. The kind indexes can scan
        # the full history for each event kind, then sort the matches.
        with keyed_reads(self._store, 'player_events', ('tick', 'state', 'bye')):
            return [dict(row) for row in self.conn.execute(
                'SELECT account_id,at,kind,payload FROM player_events INDEXED BY ix_player_event_recent '
                f'WHERE at BETWEEN ? AND ? AND {_PLAYBACK_ACTIVITY} ORDER BY at,id', (since, until))]

    @synchronized
    def latest_id(self):
        return self.conn.execute('SELECT COALESCE(MAX(id),0) FROM player_events').fetchone()[0]

    @synchronized
    def completion_events(self, since, until):
        with keyed_reads(self._store, 'player_events', ('tick', 'state', 'ended', 'track_exit', 'bye')):
            return [dict(row) for row in self.conn.execute(
                'SELECT account_id,video_id,playlist_ytm_id,kind,position,duration,payload,at '
                'FROM player_events INDEXED BY ix_player_event_recent '
                "WHERE at BETWEEN ? AND ? AND kind IN ('tick','state','ended','track_exit','bye') "
                'AND video_id IS NOT NULL AND position IS NOT NULL '
                'ORDER BY at,id', (since, until))]

    @synchronized
    def activity_added_before(self, after_id, through):
        return self.conn.execute(
            f'SELECT 1 FROM player_events WHERE id>? AND at<=? AND {_PLAYBACK_ACTIVITY} LIMIT 1',
            (after_id, through)).fetchone() is not None

    @snapshot_read
    def completion_evidence_added(self, after_id, through, now):
        """Delays can add an ending after the start or recover earlier progress."""
        return self.conn.execute(
            'SELECT 1 FROM player_events WHERE at<=? AND video_id IS NOT NULL AND position IS NOT NULL '
            "AND (((id>? OR at>?) AND kind IN ('ended','track_exit','bye')) "
            "OR (id>? AND at<=? AND kind IN ('tick','state'))) LIMIT 1",
            (now, after_id, through, after_id, through)).fetchone() is not None

    @synchronized
    def library_exits(self, since_ts):
        """Listening exits with library identity, newest first."""
        with keyed_reads(self._store, 'player_events', ('track_exit', 'bye', 'next')):
            rows = self.conn.execute(
                "SELECT (SELECT identity_key FROM catalog_tracks WHERE video_id = pe.video_id LIMIT 1) AS key, "
                "pe.position AS position, pe.duration AS duration, pe.at AS at "
                "FROM player_events pe WHERE pe.kind IN ('track_exit', 'bye') AND pe.at >= ? " + _LISTENING_EXIT +
                "ORDER BY pe.at DESC", (since_ts,)).fetchall()
        return [dict(row) for row in rows]

    @synchronized
    def listening_exits(self, since_ts):
        with keyed_reads(self._store, 'player_events', ('track_exit', 'next')):
            return [dict(row) for row in self.conn.execute(
                "SELECT pe.* FROM player_events pe WHERE pe.kind='track_exit' AND pe.at>=? "
                + _LISTENING_EXIT + ' ORDER BY pe.at,pe.id', (since_ts,))]

    @synchronized
    def rating_advance_exit_ids(self, event_ids):
        if not event_ids:
            return set()
        with keyed_reads(self._store, 'player_events', ('track_exit', 'next')):
            return {row[0] for row in fetch_in_chunks(
                self.conn,
                "SELECT pe.id FROM player_events pe WHERE pe.id IN ({}) "
                "AND pe.kind='track_exit' AND " + _RATING_ADVANCE_OF_EXIT,
                list(event_ids),
            )}

    @synchronized
    def recording_skip_candidates(self, since_ts, until_ts, *, minimum_position, maximum_position,
                                  maximum_ratio, keys=None):
        """Read explicit advances and measured exits that could count as skips."""
        if keys == []:
            return []
        clause = (' AND r.identity_key IN (' + in_placeholders(keys) + ')') if keys is not None else ''
        with keyed_reads(self._store, 'player_events', ('track_exit', 'bye', 'next')):
            rows = self.conn.execute(f"""
                WITH advances AS MATERIALIZED (
                    SELECT id, at, account_id, video_id, playlist_ytm_id, position
                    FROM player_events WHERE kind='next' AND at BETWEEN ? AND ?
                    AND CASE WHEN json_valid(payload)
                        THEN json_extract(payload, '$.rating_advance') = 1 ELSE 0 END
                )
                SELECT r.identity_key AS key, pe.account_id, pe.kind, pe.position, pe.duration, pe.at
                FROM player_events pe JOIN track_sources y ON y.video_id=pe.video_id
                JOIN recordings r ON r.id=y.recording_id
                LEFT JOIN advances advance ON pe.kind<>'next' AND {_RATING_ADVANCE_MATCH}
                WHERE pe.kind IN ('track_exit','bye','next')
                AND (pe.kind='next' OR (pe.position BETWEEN ? AND ?
                    AND pe.duration>0 AND CAST(pe.position AS REAL)/pe.duration<=?))
                AND pe.at BETWEEN ? AND ?
                AND advance.id IS NULL AND {_UNMARKED_EXIT}{clause}
                ORDER BY pe.at,pe.id
            """, (since_ts - _RATING_ADVANCE_WINDOW, until_ts, minimum_position, maximum_position,
                  maximum_ratio, since_ts, until_ts, *(keys or []))).fetchall()
        return [dict(row) for row in rows]
