"""Scoped, structured reads for local music clients; no provider calls."""
from yt_playlist.core.music_api_contract import AUDIO, METRICS, Vibe
from yt_playlist.repos.base import Repo, snapshot_read
from yt_playlist.repos import recording_library
from yt_playlist.repos.playlist_entry_rules import resolved_recording_id_sql
from yt_playlist.core.sql import in_placeholders


def _scope(scope):
    return recording_library.RECORDINGS_SQL if scope == 'library' else recording_library.ENRICHMENT_SQL


def _range(where, params, column, value):
    if value is None:
        return
    for bound, operator in ((value.minimum, '>='), (value.maximum, '<=')):
        if bound is not None:
            where.append(f'{column}{operator}?')
            params.append(bound)


def _contains(where, params, columns, value):
    if value:
        where.append('(' + ' OR '.join(f'instr(lower(coalesce({c},\'\')),lower(?))>0' for c in columns) + ')')
        params.extend([value] * len(columns))


def _source(source, alias='s', availability=None):
    # Local registration owns physical-file availability. The effective catalog
    # field treats all non-YouTube imports as unavailable, including local audio.
    local = f'{alias}.{availability or "available"}=1'
    youtube = f'COALESCE({alias}.{availability or "effective_available"},1)'
    return {'all': '1', 'local': f"({alias}.source_type='local' AND {local})",
            'youtube': f'({alias}.video_id IS NOT NULL AND {youtube})'}[source]


def _members(kind, *, occurrence=False, playlist_count=1):
    if kind == 'album':
        return '''published AS (
            SELECT o.*,t.expected_count,t.order_status,COUNT(*) OVER() actual_count
            FROM albums a JOIN album_tracklists t ON t.id=a.current_tracklist_id
            JOIN album_track_occurrences o ON o.tracklist_id=t.id
            WHERE a.id=? AND t.status='complete'), members AS (
            SELECT o.recording_id,MIN(s.entry_id) source_id,o.id occurrence_id,o.position,
                0 generated,NULL recording_reference,NULL playlist_id,
                NULL playlist_title,0 on_air
            FROM published o LEFT JOIN album_occurrence_sources s ON s.occurrence_id=o.id
            WHERE o.order_status='known' AND o.expected_count=o.actual_count
            GROUP BY o.id)'''
    return (f'''members AS (
        SELECT {resolved_recording_id_sql()} recording_id,i.track_source_id source_id,
            i.id occurrence_id,i.position,p.device_generated generated,i.recording_reference,p.id playlist_id,
            p.title playlist_title,
            EXISTS(SELECT 1 FROM radio_sessions radio WHERE radio.playlist_scope_id=p.playlist_scope_id) on_air
        FROM playlists p JOIN playlist_items i ON i.playlist_id=p.id
        JOIN track_sources s ON s.id=i.track_source_id
        JOIN recordings origin ON origin.id=COALESCE(i.recording_id,s.recording_id)
        JOIN recordings current ON current.id=s.recording_id
        WHERE p.id IN (''' + in_placeholders(playlist_count) + ''') AND p.is_current=1''' +
        (' AND i.id=?' if occurrence else '') + ')')


class MusicAPIRepo(Repo):
    @snapshot_read
    def search(self, request):
        requested = set(request.metrics)
        if request.sort in METRICS:
            requested.add(request.sort)
        invalid = requested - METRICS
        if invalid:
            raise ValueError('Unknown metrics: ' + ', '.join(sorted(invalid)))
        if request.kind != 'tracks' and (requested or request.duration_seconds or request.listening_days
                                          or request.last_listened_at):
            raise ValueError('Audio and listening filters apply to tracks')
        if request.kind != 'tracks':
            return self._search_collections(request)
        availability = "CASE WHEN s.source_type='local' THEN s.available ELSE t.available END"
        ctes = [f'scoped AS MATERIALIZED ({_scope(request.scope)})', '''sources AS (
            SELECT t.*,s.source_ref,s.source_type,s.local_id,s.playback_preferred,''' + availability + ''' AS source_available,
                   ROW_NUMBER() OVER (PARTITION BY t.recording_id ORDER BY
                       (''' + _source(request.source) + ''' ) DESC,
                       COALESCE(''' + availability + ''',1) DESC,
                       s.playback_preferred DESC,t.id) AS source_rank,
                   MAX(s.video_id IS NOT NULL AND COALESCE(t.available,1)) OVER
                       (PARTITION BY t.recording_id) AS youtube_available,
                   MAX(s.source_type='local' AND s.available=1) OVER
                       (PARTITION BY t.recording_id) AS local_available
            FROM scoped p JOIN catalog_tracks t ON t.recording_id=p.recording_id
            JOIN track_sources s ON s.id=t.id)''']
        joins, columns, where, params = [], [], ['t.source_rank=1', _source(request.source, 't', 'source_available')], []
        aliases = {name: 't.' + column for name, column in AUDIO.items()}
        for i, metric in enumerate(sorted(requested - AUDIO.keys())):
            family, vibe = metric.split('.')
            alias = 'v' + str(i)
            ctes.append(f'''{alias} AS (SELECT recording_id,score,
                ROW_NUMBER() OVER (PARTITION BY f.recording_id ORDER BY
                    CASE f.source WHEN 'audio_measurement' THEN 0 WHEN 'acousticbrainz_estimate' THEN 1 ELSE 2 END,
                    f.score DESC) AS preference
                FROM served_vibe_fits f JOIN scoped p USING(recording_id)
                WHERE f.vibe=?
                {'AND f.prediction_id IS NOT NULL' if family == 'prediction' else ''})''')
            params.append(vibe)
            joins.append(f'LEFT JOIN {alias} ON {alias}.recording_id=t.recording_id AND {alias}.preference=1')
            aliases[metric] = alias + '.score'
        if request.listening_days is not None or request.sort == 'listening_days':
            ctes.append('days AS (SELECT * FROM listening_day_counts)')
            joins.append('LEFT JOIN days ON days.identity_key=t.identity_key')
            columns.append('COALESCE(days.plays,0) AS listening_days')
            _range(where, params, 'COALESCE(days.plays,0)', request.listening_days)
        if request.last_listened_at is not None or request.sort == 'last_listened_at':
            ctes.append('recent AS (SELECT recording_id,MAX(last_event_at) last_at FROM listening_days GROUP BY recording_id)')
            joins.append('LEFT JOIN recent ON recent.recording_id=t.recording_id')
            columns.append('recent.last_at AS last_listened_at')
            _range(where, params, 'recent.last_at', request.last_listened_at)
        _contains(where, params, ('t.title', 't.artist', 't.album'), request.query)
        for field in ('artist', 'album', 'genre'):
            _contains(where, params, ('t.' + field,), getattr(request, field))
        _range(where, params, 'CAST(NULLIF(t.mb_year,\'\') AS INTEGER)', request.year)
        _range(where, params, 't.duration_s', request.duration_seconds)
        for i, metric in enumerate(sorted(requested)):
            columns.append(f'{aliases[metric]} AS metric_{i}')
            _range(where, params, aliases[metric], request.metrics.get(metric))
        sort = {**aliases, 'title': 't.title COLLATE NOCASE', 'artist': 't.artist COLLATE NOCASE',
                'year': "CAST(NULLIF(t.mb_year,'') AS INTEGER)", 'duration_seconds': 't.duration_s',
                'listening_days': 'listening_days', 'last_listened_at': 'last_listened_at'}.get(request.sort)
        if sort is None:
            raise ValueError('Unknown sort field')
        query = ('WITH ' + ','.join(ctes) + ' SELECT t.*,COUNT(*) OVER() AS total' +
                 (',' + ','.join(columns) if columns else '') + ' FROM sources t ' + ' '.join(joins) +
                 ' WHERE ' + ' AND '.join(where) + f' ORDER BY {sort} ' +
                 ('DESC' if request.descending else 'ASC') + ' NULLS LAST,t.recording_id LIMIT ? OFFSET ?')
        rows = [dict(r) for r in self.conn.execute(query, (*params, request.limit + 1, request.offset))]
        for row in rows:
            row['metrics'] = {metric: row.pop(f'metric_{i}') for i, metric in enumerate(sorted(requested))}
        return rows

    def _search_collections(self, request):
        where, params = [], []
        if request.kind == 'albums':
            source = '''albums c JOIN album_tracks a ON a.album_id=c.id
                LEFT JOIN track_sources item ON item.id=a.entry_id
                JOIN scoped p ON p.recording_id=COALESCE(item.recording_id,a.recording_id)
                JOIN track_sources s ON s.recording_id=p.recording_id
                LEFT JOIN genre_catalog g ON g.key=c.genre_key
                LEFT JOIN album_provider_ids yt ON yt.album_id=c.id AND yt.provider='youtube'
                    AND yt.is_primary=1
                LEFT JOIN album_provider_ids local ON local.album_id=c.id AND local.provider='local' '''
            where.append('c.canonical_album_id IS NULL')
            select = "c.id,c.title,c.artist,c.year,c.thumbnail,COALESCE(g.name,c.unresolved_genre) genre,COALESCE(yt.provider_id,local.provider_id) browse"
            _contains(where, params, ('c.title', 'c.artist'), request.query)
            _contains(where, params, ('c.artist',), request.artist)
            _contains(where, params, ('c.title',), request.album)
            _contains(where, params, ('g.name', 'c.unresolved_genre'), request.genre)
            _range(where, params, "CAST(NULLIF(c.year,'') AS INTEGER)", request.year)
        else:
            source = '''playlists c JOIN playlist_items a ON a.playlist_id=c.id
                JOIN track_sources item ON item.id=a.track_source_id
                JOIN scoped p ON p.recording_id=COALESCE(a.recording_id,item.recording_id)
                JOIN track_sources s ON s.recording_id=p.recording_id
                JOIN catalog_tracks t ON t.id=s.id'''
            select = 'c.id,c.title,c.track_count,c.thumbnail'
            where.append('c.is_current=1')
            _contains(where, params, ('c.title',), request.query)
            for field in ('artist', 'album', 'genre'):
                _contains(where, params, ('t.' + field,), getattr(request, field))
            _range(where, params, "CAST(NULLIF(t.mb_year,'') AS INTEGER)", request.year)
        if request.sort not in ('title', 'artist', 'year') or (request.kind == 'playlists' and request.sort != 'title'):
            raise ValueError('Collections support title sorting; albums also support artist and year')
        page_sql = (f'''ORDER BY {request.sort} COLLATE NOCASE
            {'DESC' if request.descending else 'ASC'} NULLS LAST,id LIMIT ? OFFSET ?''')
        rows = self.conn.execute(f'''WITH scoped AS ({_scope(request.scope)}), matches AS (
            SELECT {select},
                MAX(s.video_id IS NOT NULL AND COALESCE(s.effective_available,1)) youtube_available,
                MAX(s.source_type='local' AND s.available=1) local_available
            FROM {source} {'WHERE ' + ' AND '.join(where) if where else ''}
            GROUP BY c.id HAVING MAX({_source(request.source)}))
            SELECT *,COUNT(*) OVER() AS total FROM matches {page_sql}''',
            (*params, request.limit + 1, request.offset))
        return [dict(row) for row in rows]

    @snapshot_read
    def sources(self, recording):
        return [dict(r) for r in self.conn.execute('''SELECT t.*,s.source_ref,s.source_type,s.local_id,s.playback_preferred,
            CASE WHEN s.source_type='local' THEN s.available ELSE t.available END source_available
            FROM catalog_tracks t JOIN track_sources s ON s.id=t.id
            WHERE t.recording_id=? ORDER BY COALESCE(source_available,1) DESC,
            s.playback_preferred DESC,t.id''', (recording,))]

    @snapshot_read
    def metadata(self, recording):
        row = self.conn.execute('SELECT id,identity_key FROM recordings WHERE id=? AND redirect_recording_id IS NULL',
                                (recording,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        from yt_playlist.repos.catalog_query import LIBRARY_RECORDINGS_SQL
        queries = {
            'playlists': ('''SELECT p.id,p.title,i.id occurrence_id,i.position
                FROM playlist_items i JOIN playlists p ON p.id=i.playlist_id
                JOIN track_sources s ON s.id=i.track_source_id
                WHERE COALESCE(i.recording_id,s.recording_id)=? AND p.is_current=1
                ORDER BY p.id,i.position''', (recording,)),
            'groups': (f'''SELECT g.id AS group_id,g.external_key,
                g.name AS name
                FROM ({LIBRARY_RECORDINGS_SQL}) l
                JOIN group_members m ON m.recording_id=l.recording_id
                JOIN taste_groups g ON g.id=m.group_id
                WHERE m.recording_id=? AND g.name IS NOT NULL''', (recording,)),
            'identifiers': ('SELECT scheme,entity_type,value,source,status FROM recording_identifiers WHERE recording_id=?', (recording,)),
            'artist_credits': ('''SELECT DISTINCT e.position,e.artist_id,e.credit,e.source FROM entry_artists e
                JOIN track_sources s ON s.id=e.entry_id WHERE s.recording_id=? ORDER BY e.position,e.artist_id''', (recording,)),
            'releases': ('''SELECT DISTINCT a.id,a.title,a.artist,a.year,a.thumbnail FROM album_tracks at
                LEFT JOIN track_sources s ON s.id=at.entry_id JOIN albums a ON a.id=at.album_id
                WHERE COALESCE(s.recording_id,at.recording_id)=?''', (recording,)),
            'history': ('SELECT * FROM recording_metadata_history WHERE recording_id=? ORDER BY id', (recording,)),
            'listens': ('''SELECT played_at AS timestamp,audible_s AS duration_seconds
                FROM play_events WHERE recording_id=? OR (recording_id IS NULL AND unresolved_subject_key=?)
                ORDER BY played_at,id''', (recording, row['identity_key'])),
            'feedback': ('SELECT surface,kind,reason,scope,until,created_at FROM rec_feedback WHERE recording_id=? OR item_key=?',
                         (recording, row['identity_key'])),
            'ratings': ('''SELECT DISTINCT i.account_id,i.status,i.source,i.observed_at,i.video_id
                FROM item_ratings i LEFT JOIN track_sources s ON s.video_id=i.video_id
                WHERE i.recording_id=? OR s.recording_id=?''', (recording, recording)),
            'fits': ('''SELECT f.* FROM served_vibe_fits f WHERE recording_id=?
                ORDER BY CASE source WHEN 'audio_measurement' THEN 0 WHEN 'acousticbrainz_estimate' THEN 1 ELSE 2 END''',
                     (recording,)),
            'personalized_predictions': ('''SELECT (SELECT count(*) FROM recommendation_candidates earlier WHERE earlier.pool_id=c.pool_id
                    AND (earlier.order_key<c.order_key OR (earlier.order_key=c.order_key
                        AND (earlier.recording_id IS NULL OR earlier.recording_id<c.recording_id)))) AS rank,
                    c.score,p.pool_key,p.purpose,p.surface
                FROM recommendation_candidates c JOIN recommendation_pools p ON p.id=c.pool_id
                WHERE c.recording_id=? AND p.purpose<>'ppr'
                ORDER BY p.surface,p.pool_key,rank''', (recording,)),
        }
        for key, (query, parameters) in queries.items():
            result[key] = [dict(r) for r in self.conn.execute(query, parameters)]
        result['listening'] = dict(self.conn.execute('''SELECT COUNT(*) AS account_listening_days,
            MIN(day) first_day,MAX(day) last_day,MAX(last_event_at) last_exact_at
            FROM listening_days WHERE recording_id=?''', (recording,)).fetchone())
        result['listening']['events'] = result.pop('listens')
        result['sources'] = self.sources(recording)
        result['feedback'].extend({'kind': 'rating', **rating} for rating in result.pop('ratings'))
        return result

    @snapshot_read
    def members(self, kind, identity):
        return [dict(r) for r in self.conn.execute(
            'WITH ' + _members(kind) + ' SELECT * FROM members ORDER BY position,occurrence_id', (identity,))]

    @snapshot_read
    def playlist_entries(self, identities):
        """Saved occurrences for copying, including unavailable tracks and exact pins."""
        identities = tuple(dict.fromkeys(identities))
        if not identities:
            raise ValueError('Choose playlists to copy')
        ordering = 'CASE m.playlist_id ' + ' '.join(f'WHEN ? THEN {i}' for i in range(len(identities))) + ' END'
        return [dict(row) for row in self.conn.execute('WITH ' + _members('playlist', playlist_count=len(identities)) +
            ' SELECT m.*,r.identity_key FROM members m '
            'JOIN recordings r ON r.id=m.recording_id ORDER BY ' +
            ordering + ',m.position,m.occurrence_id', (*identities, *identities))]

    @snapshot_read
    def member_sources(self, kind, identity, *, occurrence=None):
        """Join ordered occurrences to source choices without round-tripping their IDs."""
        members = {}
        # An outer join to catalog_tracks materializes the whole joined view.
        # Resolve sources for the requested recordings first, then preserve
        # even occurrences with no remaining source in the final outer join.
        for row in self.conn.execute('WITH ' + _members(kind, occurrence=occurrence is not None) + ''',
            member_rows AS MATERIALIZED (SELECT * FROM members),
            requested AS MATERIALIZED (SELECT DISTINCT recording_id FROM member_rows),
            choices AS MATERIALIZED (
                SELECT e.id,e.recording_id,e.video_id,r.identity_key,r.effective_title AS title,
                    r.effective_artist AS artist,e.effective_orig_title AS orig_title,
                    e.effective_orig_artist AS orig_artist,e.effective_album AS album,
                    e.effective_duration_s AS duration_s,e.effective_available AS available,
                    e.effective_video_type AS video_type,e.effective_artist_browse_id AS artist_browse_id,
                    e.effective_album_browse_id AS album_browse_id,e.effective_thumbnail AS thumbnail,
                    e.effective_mb_year AS mb_year,e.effective_loudness AS loudness,
                    e.effective_dynamic_complexity AS dynamic_complexity,e.effective_popularity AS popularity,
                    e.effective_gain AS gain,e.effective_label AS label,
                    COALESCE(g.name,r.effective_unresolved_genre) AS genre,
                    r.effective_bpm AS bpm,r.effective_danceability AS danceability,
                    r.effective_mb_recording_id AS mb_recording_id,r.effective_music_key AS music_key,
                    r.effective_music_scale AS music_scale,r.effective_mood_happy AS mood_happy,
                    r.effective_mood_sad AS mood_sad,r.effective_mood_relaxed AS mood_relaxed,
                    r.effective_mood_acoustic AS mood_acoustic,r.effective_instrumental AS instrumental,
                    r.created_at,r.first_enriched_at,r.last_enriched_at,
                    e.source_ref,e.source_type,e.local_id,e.playback_preferred,
                    CASE WHEN e.source_type='local' THEN e.available ELSE e.effective_available END source_available
                FROM requested q
                CROSS JOIN track_sources e ON e.recording_id=q.recording_id
                JOIN recordings r ON r.id=e.recording_id
                LEFT JOIN genre_catalog d ON d.key=r.effective_genre_key
                LEFT JOIN genre_catalog g ON g.key=COALESCE(d.redirect_key,r.effective_genre_key))
            SELECT m.recording_id member_recording_id,m.source_id member_source_id,
                m.occurrence_id,m.generated,m.playlist_title,m.on_air,t.*,
                r.title member_title,r.artist member_artist,r.effective_album member_album,
                t.thumbnail member_thumbnail
            FROM member_rows m LEFT JOIN recordings r ON r.id=m.recording_id
            LEFT JOIN choices t ON t.recording_id=m.recording_id
            ORDER BY m.position,m.occurrence_id,
                COALESCE(source_available,1) DESC,t.playback_preferred DESC,t.id''',
                (identity,) if occurrence is None else (identity, occurrence)):
            row = dict(row)
            member = members.setdefault(row['occurrence_id'], {'recording_id': row['member_recording_id'],
                'source_id': row['member_source_id'], 'occurrence_id': row['occurrence_id'],
                'playlist_title': row['playlist_title'],
                'on_air': bool(row['on_air']),
                'generated': bool(row['generated']), 'sources': [],
                'metadata': {key: row['member_' + key] for key in ('title', 'artist', 'album', 'thumbnail')}})
            if row['id'] is not None:
                member['sources'].append(row)
        return list(members.values())

    @snapshot_read
    def sources_for(self, recordings):
        if not recordings:
            return {}
        choices = {}
        for row in self.conn.execute('''SELECT t.*,s.source_ref,s.source_type,s.local_id,s.playback_preferred,
            CASE WHEN s.source_type='local' THEN s.available ELSE t.available END source_available FROM catalog_tracks t
            JOIN track_sources s ON s.id=t.id WHERE t.recording_id IN ('''
            + in_placeholders(recordings) + ''') ORDER BY COALESCE(source_available,1) DESC,
            s.playback_preferred DESC,t.id''', tuple(recordings)):
            choices.setdefault(row['recording_id'], []).append(dict(row))
        return choices

    @snapshot_read
    def recording_references(self, keys, videos):
        """Resolve selected catalog identities without making storage a selection rule."""
        keys, videos = tuple(set(keys)), tuple(set(videos))
        if not keys and not videos:
            return {}, {}
        conditions, parameters = [], []
        if keys:
            conditions.append('r.identity_key IN (' + in_placeholders(keys) + ')')
            parameters.extend(keys)
        if videos:
            conditions.append('s.video_id IN (' + in_placeholders(videos) + ')')
            parameters.extend(videos)
        rows = self.conn.execute('SELECT r.identity_key,s.video_id,COALESCE(r.redirect_recording_id,r.id) recording_id '
            'FROM recordings r JOIN track_sources s ON s.recording_id=r.id WHERE ' + ' OR '.join(conditions), parameters)
        by_key, by_video = {}, {}
        for row in rows:
            by_key[row['identity_key']] = row['recording_id']
            if row['video_id']:
                by_video[row['video_id']] = row['recording_id']
        return by_key, by_video

    @snapshot_read
    def recording_curve_origins(self, recordings):
        """Redirects are flattened on merge. Only earlier IDs of this same recording qualify."""
        origins = {}
        if recordings:
            for target, previous in self.conn.execute(
                'SELECT redirect_recording_id,id FROM recordings WHERE redirect_recording_id IN ('
                + in_placeholders(recordings) + ') ORDER BY redirect_recording_id,id', tuple(recordings)
            ):
                origins.setdefault(target, []).append(previous)
        return origins

    @snapshot_read
    def album_browse(self, identity):
        row = self.conn.execute("SELECT provider_id FROM album_provider_ids WHERE album_id=? AND provider='youtube' ORDER BY is_primary DESC,provider_id LIMIT 1",
                                (identity,)).fetchone()
        return row[0] if row else None

    @snapshot_read
    def album_identity(self, browse):
        row = self.conn.execute("SELECT album_id FROM album_provider_ids WHERE provider IN ('youtube','local') AND provider_id=? ORDER BY provider='youtube' DESC",
                                (browse,)).fetchone()
        return row[0] if row else None
