"""SQLite facts for recommendation training and causal evaluation."""
import datetime as dt
import json

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.repos.catalog_query import LIBRARY_TRACKS_SQL
from yt_playlist.core.listening_calendar import zone
from yt_playlist.repos.base import Repo, synchronized, snapshot_read
from yt_playlist.core.sql import in_placeholders

_EPOCH = dt.date(1970, 1, 1)


class RecEvidenceRepo(Repo):
    @synchronized
    def evaluation_history_bounds(self):
        # Generated plays still establish the clock for the holdout interval.
        return tuple(self.conn.execute(
            'SELECT MIN(at),MAX(at) FROM (SELECT at FROM listening_activity '
            'UNION ALL SELECT played_at FROM play_events WHERE is_generated=1)').fetchone())

    @snapshot_read
    def generated_only_keys_between(self, start_ts, end_ts, group='Generated'):
        rows = self.conn.execute(
            'WITH independent_keys AS MATERIALIZED (SELECT DISTINCT CAST(identity_key AS TEXT) identity_key '
            'FROM listening_days WHERE day_ts>=? AND day_ts<?) '
            'SELECT pe.identity_key k,SUM(CASE WHEN pe.is_generated=1 THEN 0 ELSE 1 END) non_generated '
            'FROM play_event_subjects pe WHERE pe.played_at>=? AND pe.played_at<? GROUP BY pe.identity_key '
            'HAVING NOT EXISTS (SELECT 1 FROM independent_keys d WHERE d.identity_key=pe.identity_key)',
            (start_ts, end_ts, start_ts, end_ts)).fetchall()
        return {row['k'] for row in rows if row['non_generated'] == 0}

    @snapshot_read
    def evaluation_listening(self, end, *, start=None):
        """Organic activity inside a window, with a date bucket for each observation."""
        params = {'start': start, 'end': end}
        rows = [(account, key, day, int(at // 86400)) for account, key, day, at in self.conn.execute(
            'SELECT account_id,identity_key,day,at FROM listening_activity '
            "WHERE precision='exact_timestamp' AND at<:end AND (:start IS NULL OR at>=:start)", params)]
        coarse = self.conn.execute(
            'WITH coarse AS MATERIALIZED ('
            'SELECT account_id,identity_key,recording_id,day FROM listening_activity WHERE event_id IS NULL '
            "AND (:start IS NULL OR day>=date(:start,'unixepoch','-1 day')) "
            "AND day<=date(:end,'unixepoch','+1 day')) "
            'SELECT c.account_id,c.identity_key,c.day,o.source_day,o.timezone FROM coarse c '
            'JOIN listening_observations o ON o.account_id=c.account_id AND o.day=c.day '
            'AND (o.recording_id=c.recording_id OR (o.recording_id IS NULL AND o.unresolved_subject_key=c.identity_key)) '
            "WHERE o.precision='calendar_day' AND o.first_observed_at<:end", params)
        # Ignore a day that straddles a boundary. Local midnights handle 23- and
        # 25-hour days, and the capture time keeps later syncs out of the window.
        buckets = {}
        for account, key, day, source_day, timezone in coarse:
            check_cancellable_work()
            scope = (source_day, timezone)
            if scope not in buckets:
                date, tz = dt.date.fromisoformat(source_day), zone(timezone)
                bucket = None
                if tz is not None:
                    first = dt.datetime.combine(date, dt.time.min, tz).timestamp()
                    last = dt.datetime.combine(date + dt.timedelta(days=1), dt.time.min, tz).timestamp()
                    if (start is None or start <= first) and first < last <= end:
                        bucket = (date - _EPOCH).days
                buckets[scope] = bucket
            if buckets[scope] is not None:
                rows.append((account, key, day, buckets[scope]))
        return rows

    @synchronized
    def eligible_keys(self, *, maximum_duration, excluded_video_types):
        excluded = list(excluded_video_types)
        if excluded:
            type_clause = f'(video_type IS NULL OR video_type NOT IN ({in_placeholders(excluded)})) AND '
        else:
            type_clause = ''
        return {row[0] for row in self.conn.execute(
            f'SELECT DISTINCT identity_key FROM ({LIBRARY_TRACKS_SQL}) '
            f'WHERE {type_clause}(duration_s IS NULL OR duration_s<=?)', (*excluded, maximum_duration))}

    @synchronized
    def playlist_memberships(self, *, excluded=(), included=None):
        return [tuple(row) for row in self.conn.execute(
            'SELECT pt.playlist_id,t.identity_key FROM playlist_tracks pt JOIN catalog_tracks t ON t.id=pt.track_id '
            'WHERE pt.playlist_id NOT IN (SELECT value FROM json_each(:excluded)) '
            'AND (:included IS NULL OR pt.playlist_id IN (SELECT value FROM json_each(:included)))',
            {'excluded': json.dumps(list(excluded)),
             'included': json.dumps(list(included)) if included is not None else None})]

    @synchronized
    def album_memberships(self):
        return [tuple(row) for row in self.conn.execute(
            f'SELECT at.album_id,t.identity_key FROM ({LIBRARY_TRACKS_SQL}) t JOIN {self.album_tracks_table} at ON at.entry_id=t.id')]

    @synchronized
    def artist_memberships(self):
        return [tuple(row) for row in self.conn.execute(
            f'SELECT ta.artist_id,t.identity_key FROM ({LIBRARY_TRACKS_SQL}) t JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id')]

    @synchronized
    def session_memberships(self):
        return [tuple(row) for row in self.conn.execute('SELECT snapshot_id,identity_key FROM listening_daily_items')]

    @synchronized
    def dated_session_memberships(self, cutoff):
        return [tuple(row) for row in self.conn.execute(
            "SELECT DISTINCT account_id||':'||day,identity_key FROM listening_activity WHERE at<?", (cutoff,))]

    @synchronized
    def content_facets(self):
        return [dict(row) for row in self.conn.execute(
            f"SELECT DISTINCT genre,mb_year year,identity_key key FROM ({LIBRARY_TRACKS_SQL}) "
            "WHERE genre<>'' OR mb_year<>''")]

    @snapshot_read
    def catchall_playlist_genres(self, playlist_ids, *, maximum_duration, excluded_video_types, excluded_keys):
        """Return distinct (playlist_id, identity_key, genre) facts for candidate large playlists."""
        if not playlist_ids:
            return []
        params = {
            'playlists': json.dumps(list(playlist_ids)),
            'excluded_types': json.dumps(list(excluded_video_types)),
            'max_duration': maximum_duration,
            'excluded_keys': json.dumps(list(excluded_keys)),
        }
        return [tuple(row) for row in self.conn.execute(
            f'WITH lib AS MATERIALIZED (SELECT identity_key,video_type,duration_s,genre FROM ({LIBRARY_TRACKS_SQL})), '
            'eligible AS MATERIALIZED (SELECT DISTINCT identity_key FROM lib '
            'WHERE (video_type IS NULL OR video_type NOT IN (SELECT value FROM json_each(:excluded_types))) '
            'AND (duration_s IS NULL OR duration_s<=:max_duration) '
            'AND identity_key NOT IN (SELECT value FROM json_each(:excluded_keys))) '
            'SELECT DISTINCT pt.playlist_id,t.identity_key,l.genre '
            'FROM playlist_tracks pt JOIN catalog_tracks t ON t.id=pt.track_id '
            'JOIN eligible e ON e.identity_key=t.identity_key '
            "JOIN lib l ON l.identity_key=t.identity_key "
            "WHERE pt.playlist_id IN (SELECT value FROM json_each(:playlists)) AND l.genre<>'' "
            'ORDER BY pt.playlist_id,t.identity_key,l.genre',
            params).fetchall()]

    @snapshot_read
    def basket_group_summary(self, *, maximum_duration, excluded_video_types, excluded_keys,
                             excluded_playlists, max_album, artist_cap, max_session, unmodeled_keys):
        """Count collaborative baskets and classify unmodeled keys in SQL without building basket lists."""
        params = {
            'excluded_types': json.dumps(list(excluded_video_types)),
            'max_duration': maximum_duration,
            'excluded_keys': json.dumps(list(excluded_keys)),
            'excluded_playlists': json.dumps(list(excluded_playlists)),
            'max_album': max_album,
            'artist_cap': artist_cap,
            'max_session': max_session,
        }
        lib_cte = (
            f'WITH lib AS MATERIALIZED (SELECT id,identity_key,video_type,duration_s,genre,mb_year '
            f'FROM ({LIBRARY_TRACKS_SQL})), '
            'eligible AS MATERIALIZED (SELECT DISTINCT identity_key FROM lib '
            'WHERE (video_type IS NULL OR video_type NOT IN (SELECT value FROM json_each(:excluded_types))) '
            'AND (duration_s IS NULL OR duration_s<=:max_duration) '
            'AND identity_key NOT IN (SELECT value FROM json_each(:excluded_keys))), '
            'pl AS MATERIALIZED (SELECT pt.playlist_id g FROM playlist_tracks pt '
            '  JOIN catalog_tracks t ON t.id=pt.track_id '
            '  JOIN eligible e ON e.identity_key=t.identity_key '
            '  WHERE pt.playlist_id NOT IN (SELECT value FROM json_each(:excluded_playlists)) '
            '  GROUP BY pt.playlist_id HAVING COUNT(DISTINCT t.identity_key)>1), '
            'al AS MATERIALIZED (SELECT at.album_id g, COUNT(DISTINCT t.identity_key) n FROM lib t '
            f'  JOIN {self.album_tracks_table} at ON at.entry_id=t.id '
            '  JOIN eligible e ON e.identity_key=t.identity_key '
            '  GROUP BY at.album_id HAVING COUNT(DISTINCT t.identity_key)>1), '
            'ar AS MATERIALIZED (SELECT ta.artist_id g, COUNT(DISTINCT t.identity_key) n FROM lib t '
            f'  JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id '
            '  JOIN eligible e ON e.identity_key=t.identity_key '
            '  GROUP BY ta.artist_id HAVING COUNT(DISTINCT t.identity_key)>1), '
            'se AS MATERIALIZED (SELECT l.snapshot_id g FROM listening_daily_items l '
            '  JOIN eligible e ON e.identity_key=l.identity_key '
            '  GROUP BY l.snapshot_id HAVING COUNT(DISTINCT l.identity_key)>1 AND COUNT(DISTINCT l.identity_key)<=:max_session)'
        )
        collab_count = self.conn.execute(
            f'{lib_cte} SELECT (SELECT COUNT(*) FROM pl)'
            '+(SELECT COUNT(*) FROM al WHERE n<=:max_album)'
            '+(SELECT COUNT(*) FROM ar WHERE n<=:artist_cap)'
            '+(SELECT COUNT(*) FROM se)',
            params).fetchone()[0]
        oversized_albums = {}
        for row in self.conn.execute(
            f'{lib_cte} SELECT DISTINCT at.album_id, t.identity_key FROM lib t '
            f'JOIN {self.album_tracks_table} at ON at.entry_id=t.id '
            'JOIN al ON al.g=at.album_id AND al.n>:max_album '
            'JOIN eligible e ON e.identity_key=t.identity_key',
            params).fetchall():
            oversized_albums.setdefault(row[0], set()).add(row[1])
        oversized_artists = {}
        for row in self.conn.execute(
            f'{lib_cte} SELECT DISTINCT ta.artist_id, t.identity_key FROM lib t '
            f'JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id '
            'JOIN ar ON ar.g=ta.artist_id AND ar.n>:artist_cap '
            'JOIN eligible e ON e.identity_key=t.identity_key',
            params).fetchall():
            oversized_artists.setdefault(row[0], set()).add(row[1])
        missing_eligible = set()
        missing_grouped = set()
        if unmodeled_keys:
            params['unmodeled'] = json.dumps(list(unmodeled_keys))
            rows = self.conn.execute(
                f'{lib_cte}, '
                'missing AS MATERIALIZED (SELECT e.identity_key FROM eligible e '
                '  WHERE e.identity_key IN (SELECT value FROM json_each(:unmodeled))), '
                'grouped AS ('
                '  SELECT DISTINCT t.identity_key FROM playlist_tracks pt JOIN pl ON pl.g=pt.playlist_id '
                '    JOIN catalog_tracks t ON t.id=pt.track_id JOIN missing m ON m.identity_key=t.identity_key '
                '  UNION '
                f'  SELECT DISTINCT t.identity_key FROM lib t JOIN {self.album_tracks_table} at ON at.entry_id=t.id '
                '    JOIN al ON al.g=at.album_id JOIN missing m ON m.identity_key=t.identity_key '
                '  UNION '
                f'  SELECT DISTINCT t.identity_key FROM lib t JOIN {self.entry_artists_table} ta ON ta.entry_id=t.id '
                '    JOIN ar ON ar.g=ta.artist_id JOIN missing m ON m.identity_key=t.identity_key '
                '  UNION '
                '  SELECT DISTINCT l.identity_key FROM listening_daily_items l JOIN se ON se.g=l.snapshot_id '
                '    JOIN missing m ON m.identity_key=l.identity_key) '
                'SELECT m.identity_key, (g.identity_key IS NOT NULL) grouped '
                'FROM missing m LEFT JOIN grouped g ON g.identity_key=m.identity_key',
                params).fetchall()
            for row in rows:
                missing_eligible.add(row[0])
                if row[1]:
                    missing_grouped.add(row[0])
        facets = [dict(row) for row in self.conn.execute(
            f'WITH lib AS MATERIALIZED (SELECT identity_key,video_type,duration_s,genre,mb_year '
            f'FROM ({LIBRARY_TRACKS_SQL})), '
            'eligible AS MATERIALIZED (SELECT DISTINCT identity_key FROM lib '
            'WHERE (video_type IS NULL OR video_type NOT IN (SELECT value FROM json_each(:excluded_types))) '
            'AND (duration_s IS NULL OR duration_s<=:max_duration) '
            'AND identity_key NOT IN (SELECT value FROM json_each(:excluded_keys))) '
            "SELECT DISTINCT l.genre,l.mb_year year,l.identity_key key FROM lib l "
            "JOIN eligible e ON e.identity_key=l.identity_key WHERE l.genre<>'' OR l.mb_year<>''",
            params)]
        return collab_count, missing_eligible, missing_grouped, facets, oversized_albums, oversized_artists

    @synchronized
    def unchanged_playlists(self, cutoff):
        return {row[0] for row in self.conn.execute(
            'SELECT id FROM active_playlists WHERE first_seen IS NOT NULL AND first_seen<=? '
            'AND last_changed IS NOT NULL AND last_changed<=?', (cutoff, cutoff))}

    @synchronized
    def dated_keys(self, cutoff):
        return {row[0] for row in self.conn.execute(
            f'SELECT DISTINCT identity_key FROM ({LIBRARY_TRACKS_SQL}) WHERE created_at IS NOT NULL AND created_at<=?', (cutoff,))}

    @synchronized
    def known_playlist_count(self, cutoff):
        return self.conn.execute('SELECT COUNT(*) FROM active_playlists WHERE first_seen IS NOT NULL AND first_seen<=?',
                                 (cutoff,)).fetchone()[0]
