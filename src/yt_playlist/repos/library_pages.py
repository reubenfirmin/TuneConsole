"""Complete Library list reads, with recording counts kept apart from memberships."""
from yt_playlist.repos.album_queries import PRIMARY_IDS
from yt_playlist.repos.catalog_query import playable_source_sql
from yt_playlist.repos.recording_library import IN_LIBRARY_SQL, RECORDINGS_SQL


def source_memberships(kind, *, album_tracks='album_tracks'):
    """The album and playlist variants share source and recording identities."""
    if kind == 'album':
        entries = f'SELECT album_id owner_id,CAST(entry_id AS INTEGER) entry_id FROM {album_tracks}'
    elif kind == 'playlist':
        entries = 'SELECT playlist_id owner_id,track_id entry_id FROM playlist_tracks'
    else:
        raise ValueError(kind)
    return (f'SELECT DISTINCT e.owner_id,s.id entry_id,s.recording_id FROM ({entries}) e '
            'JOIN track_sources s ON s.id=e.entry_id')


def album_rows(conn, *, album_tracks, playable_only=False):
    """Albums qualify through the Library; songs and plays cover the whole album."""
    playable = f'AND {playable_source_sql("s")}' if playable_only else ''
    song_playable = ('AND EXISTS(SELECT 1 FROM track_sources s WHERE s.id=m.entry_id '
                     f'{playable})') if playable_only else ''
    rows = conn.execute(f'''
        WITH track_rows AS MATERIALIZED (
            SELECT m.id,m.album_id owner_id,m.is_full,source.id entry_id,
                   source.recording_id source_recording_id,
                   COALESCE(source.recording_id,m.recording_id) recording_id
            FROM {album_tracks} m LEFT JOIN track_sources source ON source.id=CAST(m.entry_id AS INTEGER)
        ), members AS MATERIALIZED (
            SELECT DISTINCT owner_id,entry_id,source_recording_id recording_id
            FROM track_rows WHERE entry_id IS NOT NULL
        ),
        library AS MATERIALIZED ({RECORDINGS_SQL}),
        anchors AS MATERIALIZED (
            SELECT m.* FROM members m JOIN library r ON r.recording_id=m.recording_id
            JOIN track_sources s ON s.id=m.entry_id JOIN albums a ON a.id=m.owner_id
            WHERE NULLIF(a.title,'') IS NOT NULL AND a.canonical_album_id IS NULL
              AND EXISTS(SELECT 1 FROM album_provider_ids p WHERE p.album_id=a.id
                         AND (p.provider='youtube' AND p.is_primary=1 OR p.provider='local'))
              AND (EXISTS(SELECT 1 FROM playlist_tracks pt WHERE pt.track_id=s.id)
                   OR EXISTS(SELECT 1 FROM album_provider_ids p WHERE p.album_id=a.id AND p.provider='local'))
              {playable}
        ), listed AS MATERIALIZED (SELECT DISTINCT owner_id FROM anchors),
        contents AS MATERIALIZED (
            SELECT m.* FROM listed JOIN track_rows m ON m.owner_id=listed.owner_id
            WHERE 1=1 {song_playable}
        ), published AS MATERIALIZED (
            SELECT a.id owner_id FROM listed JOIN albums a ON a.id=listed.owner_id
            JOIN album_tracklists t ON t.id=a.current_tracklist_id WHERE t.provider='youtube'
        ), album_songs AS MATERIALIZED (
            -- A published release tracklist is the album, one song per position.
            -- Otherwise every observed recording counts: a list of owned files
            -- does not shorten the album.
            SELECT m.owner_id,CASE WHEN p.owner_id IS NOT NULL THEN 'position:'||m.id
                   ELSE COALESCE('recording:'||m.recording_id,'observation:'||m.id) END song,m.recording_id
            FROM contents m LEFT JOIN published p ON p.owner_id=m.owner_id
            WHERE m.is_full OR p.owner_id IS NULL
        ), covers AS MATERIALIZED (
            SELECT m.owner_id,r.identity_key,MIN(t.effective_thumbnail) thumbnail FROM anchors m
            JOIN track_sources t ON t.id=m.entry_id JOIN recordings r ON r.id=m.recording_id
            GROUP BY m.owner_id,m.recording_id
        ), album_thumbs AS (
            SELECT owner_id,thumbnail FROM (
                SELECT owner_id,thumbnail,ROW_NUMBER() OVER (PARTITION BY owner_id ORDER BY identity_key) rn
                FROM covers WHERE NULLIF(thumbnail,'') IS NOT NULL
            ) WHERE rn=1
        ), song_totals AS (
            SELECT owner_id,COUNT(DISTINCT song) songs FROM album_songs GROUP BY owner_id
        ), day_counts AS MATERIALIZED (
            SELECT CAST(identity_key AS TEXT) identity_key,plays FROM listening_day_counts
        ), play_totals AS (
            SELECT s.owner_id,SUM(p.plays) plays
            FROM (SELECT DISTINCT owner_id,recording_id FROM album_songs) s
            JOIN recordings r ON r.id=s.recording_id
            JOIN day_counts p ON p.identity_key=r.identity_key GROUP BY s.owner_id
        ), playlists AS (
            SELECT m.owner_id,COUNT(DISTINCT p.playlist_id) n_pls FROM listed
            JOIN members m ON m.owner_id=listed.owner_id
            JOIN playlist_tracks p ON p.track_id=m.entry_id GROUP BY m.owner_id
        )
        SELECT a.id album_id,a.title album,a.artist,COALESCE(p.provider_id,
            (SELECT MIN(provider_id) FROM album_provider_ids WHERE album_id=a.id AND provider='local')) browse,
            song_totals.songs,COALESCE(play_totals.plays,0) plays,COALESCE(playlists.n_pls,0) n_pls,
            album_thumbs.thumbnail thumb,
            aa.position credit_position,aa.artist_id,aa.credit,artist.name credit_name
        FROM song_totals JOIN albums a ON a.id=song_totals.owner_id
        LEFT JOIN {PRIMARY_IDS} p ON p.album_id=a.id AND p.provider='youtube'
        LEFT JOIN play_totals ON play_totals.owner_id=a.id
        LEFT JOIN playlists ON playlists.owner_id=a.id
        LEFT JOIN album_thumbs ON album_thumbs.owner_id=a.id
        LEFT JOIN album_artists aa ON aa.album_id=a.id LEFT JOIN artists artist ON artist.id=aa.artist_id
        ORDER BY a.id,aa.position
    ''')
    albums = {}
    for row in rows:
        album = albums.setdefault(row['album_id'], {key: row[key] for key in
            ('album_id', 'album', 'artist', 'browse', 'songs', 'plays', 'n_pls', 'thumb')})
        credits = album.setdefault('artist_credits', [])
        if row['artist_id'] is not None:
            credits.append(dict(artist_id=row['artist_id'], credit=row['credit'], name=row['credit_name']))
    return sorted(albums.values(), key=lambda row: (-row['plays'], row['album'].casefold()))


def artist_rows(conn, *, album_tracks, entry_artists, playable_only=False):
    playable = f'AND {playable_source_sql("s")}' if playable_only else ''
    saved_filter = 'WHERE 0' if playable_only else ''
    rows = conn.execute(f'''
        WITH album_members AS MATERIALIZED ({source_memberships('album', album_tracks=album_tracks)}),
        playlist_members AS MATERIALIZED ({source_memberships('playlist')}),
        library AS MATERIALIZED (
            SELECT s.id,s.recording_id,r.identity_key,r.effective_artist artist,s.effective_thumbnail thumbnail
            FROM recordings r JOIN track_sources s ON s.recording_id=r.id
            WHERE r.redirect_recording_id IS NULL AND {IN_LIBRARY_SQL} {playable}
        ), representatives AS (SELECT recording_id,MIN(id) id FROM library GROUP BY recording_id),
        credits AS (SELECT entry_id,COUNT(*) n FROM {entry_artists} GROUP BY entry_id),
        artist_tracks AS MATERIALIZED (
            SELECT ta.artist_id,t.recording_id,t.identity_key,
                CASE WHEN credits.n=1 THEN t.artist ELSE ta.credit END artist,t.thumbnail
            FROM representatives rep JOIN library t ON t.id=rep.id
            JOIN {entry_artists} ta ON ta.entry_id=t.id JOIN credits ON credits.entry_id=t.id
            WHERE t.artist<>'' AND (EXISTS(SELECT 1 FROM track_sources s WHERE s.recording_id=t.recording_id
                AND (s.source_type='local' OR EXISTS(SELECT 1 FROM playlist_tracks p WHERE p.track_id=s.id)))
                OR EXISTS(SELECT 1 FROM album_members m JOIN saved_album_memberships saved ON saved.album_id=m.owner_id
                          WHERE m.recording_id=t.recording_id))
            GROUP BY ta.artist_id,t.recording_id
        ), saved_artists AS MATERIALIZED (
            SELECT DISTINCT a.id album_id,a.thumbnail,aa.artist_id,aa.credit artist FROM albums a
            JOIN saved_album_memberships m ON m.album_id=a.id JOIN album_artists aa ON aa.album_id=a.id
            {saved_filter}
        ), album_memberships AS (
            SELECT t.artist_id,m.owner_id album_id FROM artist_tracks t
            JOIN album_members m ON m.recording_id=t.recording_id JOIN track_sources s ON s.id=m.entry_id
            WHERE EXISTS(SELECT 1 FROM album_provider_ids p WHERE p.album_id=m.owner_id
                         AND (p.provider='youtube' AND p.is_primary=1 OR p.provider='local'))
              AND (s.source_type='local' OR EXISTS(SELECT 1 FROM playlist_tracks p WHERE p.track_id=s.id)
                   OR EXISTS(SELECT 1 FROM saved_album_memberships saved WHERE saved.album_id=m.owner_id))
            UNION SELECT artist_id,album_id FROM saved_artists
        ), album_counts AS (SELECT artist_id,COUNT(*) n_albums FROM album_memberships GROUP BY artist_id),
        playlist_counts AS (
            SELECT t.artist_id,COUNT(DISTINCT m.owner_id) n_pls FROM artist_tracks t
            JOIN playlist_members m ON m.recording_id=t.recording_id GROUP BY t.artist_id
        ), day_counts AS MATERIALIZED (
            SELECT CAST(identity_key AS TEXT) identity_key,plays FROM listening_day_counts
        ), song_counts AS (
            SELECT t.artist_id,COUNT(*) songs,SUM(COALESCE(p.plays,0)) plays FROM artist_tracks t
            LEFT JOIN day_counts p ON p.identity_key=t.identity_key GROUP BY t.artist_id
        ), selected_artists AS (SELECT artist_id FROM artist_tracks UNION SELECT artist_id FROM saved_artists),
        track_artist_names AS (
            SELECT artist_id,artist FROM (
                SELECT artist_id,artist,ROW_NUMBER() OVER (PARTITION BY artist_id ORDER BY identity_key) rn
                FROM artist_tracks
            ) WHERE rn=1
        ),
        saved_artist_names AS (
            SELECT artist_id,artist FROM (
                SELECT artist_id,artist,ROW_NUMBER() OVER (PARTITION BY artist_id ORDER BY album_id,artist) rn
                FROM saved_artists
            ) WHERE rn=1
        ),
        track_artist_thumbs AS (
            SELECT artist_id,thumbnail FROM (
                SELECT artist_id,thumbnail,ROW_NUMBER() OVER (PARTITION BY artist_id ORDER BY identity_key) rn
                FROM artist_tracks WHERE NULLIF(thumbnail,'') IS NOT NULL
            ) WHERE rn=1
        ),
        saved_artist_thumbs AS (
            SELECT artist_id,thumbnail FROM (
                SELECT artist_id,thumbnail,ROW_NUMBER() OVER (PARTITION BY artist_id ORDER BY album_id,thumbnail) rn
                FROM saved_artists WHERE NULLIF(thumbnail,'') IS NOT NULL
            ) WHERE rn=1
        )
        SELECT a.artist_id,COALESCE(tan.artist,san.artist) artist,
            (SELECT provider_id FROM artist_provider_ids WHERE artist_id=a.artist_id AND provider='youtube') browse,
            COALESCE(s.songs,0) songs,COALESCE(s.plays,0) plays,COALESCE(al.n_albums,0) n_albums,
            COALESCE(pl.n_pls,0) n_pls,COALESCE(tat.thumbnail,sat.thumbnail) thumbnail
        FROM selected_artists a LEFT JOIN song_counts s ON s.artist_id=a.artist_id
        LEFT JOIN album_counts al ON al.artist_id=a.artist_id LEFT JOIN playlist_counts pl ON pl.artist_id=a.artist_id
        LEFT JOIN track_artist_names tan ON tan.artist_id=a.artist_id
        LEFT JOIN saved_artist_names san ON san.artist_id=a.artist_id
        LEFT JOIN track_artist_thumbs tat ON tat.artist_id=a.artist_id
        LEFT JOIN saved_artist_thumbs sat ON sat.artist_id=a.artist_id
    ''')
    return sorted((dict(row) for row in rows), key=lambda row: (-row['plays'], row['artist'].casefold()))


def _playlist_observation_bounds(conn, marks, parameters):
    return conn.execute(f"""
        WITH selected_playlists AS MATERIALIZED (
            SELECT id, provider_playlist_id, playlist_scope_id FROM active_playlists WHERE id IN ({marks})
        ), contexts AS MATERIALIZED (
            SELECT CAST(provider_playlist_id AS TEXT) context FROM selected_playlists WHERE provider_playlist_id IS NOT NULL
            UNION
            SELECT CAST(playlist_scope_id AS TEXT) context FROM selected_playlists WHERE playlist_scope_id IS NOT NULL
        ), matched_at AS (
            SELECT pe.played_at at FROM play_events pe
            WHERE (pe.playlist_ytm_id IS NOT NULL AND CASE
                WHEN pe.playlist_ytm_id LIKE 'RDAMPL%' THEN substr(pe.playlist_ytm_id, 7)
                WHEN pe.playlist_ytm_id LIKE 'VL%' THEN substr(pe.playlist_ytm_id, 3)
                ELSE pe.playlist_ytm_id END IN (SELECT context FROM contexts))
               OR (pe.membership_ref_id IS NOT NULL AND EXISTS (
                   SELECT 1 FROM playlists saved
                   JOIN selected_playlists sp ON sp.playlist_scope_id=saved.playlist_scope_id
                   WHERE saved.id=pe.membership_ref_id))
            UNION ALL
            SELECT ev.at at FROM player_events ev INDEXED BY ix_player_event_audible_playback
            WHERE ev.video_id IS NOT NULL
              AND COALESCE(ev.muted,0)=0 AND COALESCE(ev.tab_muted,0)=0 AND COALESCE(ev.paused,0)=0 AND COALESCE(ev.volume,1)>0
              AND ((ev.kind='tick' AND ev.position>0) OR (ev.kind='state' AND ev.playback_state='playing'))
              AND ev.playlist_ytm_id IS NOT NULL
              AND CASE
                WHEN ev.playlist_ytm_id LIKE 'RDAMPL%' THEN substr(ev.playlist_ytm_id, 7)
                WHEN ev.playlist_ytm_id LIKE 'VL%' THEN substr(ev.playlist_ytm_id, 3)
                ELSE ev.playlist_ytm_id END IN (SELECT context FROM contexts)
        )
        SELECT MIN(at), MAX(at) FROM matched_at
    """, parameters).fetchone()


def playlist_rows(conn, *, gap_seconds, playlist_ids=None):
    from yt_playlist.repos.charts import _playlist_session_ctes

    parameters = {'gap_seconds': gap_seconds}
    selected = ''
    playlist_filter = ''
    has_playback = True
    obs_since = False
    obs_until = False
    if playlist_ids is not None:
        identities = tuple(dict.fromkeys(playlist_ids))
        if not identities:
            groups = [row[0] for row in conn.execute(
                "SELECT group_name FROM playlist_scopes "
                "WHERE NULLIF(group_name,'') IS NOT NULL GROUP BY group_name"
            )]
            groups.sort(key=str.lower)
            return {'rows': [], 'group_names': groups}
        parameters.update({f'pid_{i}': identity for i, identity in enumerate(identities)})
        marks = ','.join(f':pid_{i}' for i in range(len(identities)))
        selected = f'AND p.id IN ({marks})'
        playlist_filter = f'WHERE id IN ({marks})'
        min_at, max_at = _playlist_observation_bounds(conn, marks, parameters)
        if min_at is None:
            has_playback = False
        else:
            parameters['obs_since'] = min_at
            parameters['obs_until'] = float(max_at) + 1.0
            obs_since = True
            obs_until = True
    session_ctes = (
        f'{_playlist_session_ctes(playlist_filter=playlist_filter, obs_since=obs_since, obs_until=obs_until)},'
        if has_playback else ''
    )
    with_prefix = '' if session_ctes else 'WITH '
    playback_cte = (
        ', playback AS (SELECT pid,MAX(at) last,SUM(session_start) listens FROM marked WHERE pid IS NOT NULL GROUP BY pid)'
        if has_playback else ''
    )
    playback_cols = 'playback.last,COALESCE(playback.listens,0) listens' if has_playback else 'NULL last,0 listens'
    playback_join = 'LEFT JOIN playback ON playback.pid=p.id' if has_playback else ''
    rows = conn.execute(f'''
        {with_prefix}{session_ctes}
        page_playlists AS MATERIALIZED (
            SELECT p.*,a.label identity,s.group_name,s.recipe_media,s.recipe_created_at,s.recipe_revision,
                   q.playlist_scope_id IS NOT NULL is_generated
            FROM active_playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
            LEFT JOIN accounts a ON a.id=p.account_id
            LEFT JOIN quarantined_playlists q ON q.playlist_scope_id=p.playlist_scope_id
            WHERE s.hidden=0 {selected}
        ), songs AS MATERIALIZED (
            SELECT DISTINCT p.id owner_id,t.video_type,t.thumbnail,pt.position,pt.track_id entry_id
            FROM page_playlists p
            JOIN playlist_tracks pt ON pt.playlist_id=p.id
            JOIN catalog_tracks t ON t.id=pt.track_id
        ), media AS (
            SELECT owner_id,COUNT(*) n,MAX(video_type='MUSIC_VIDEO_TYPE_ATV') audio,
                   MAX(video_type<>'MUSIC_VIDEO_TYPE_ATV') video FROM songs GROUP BY owner_id
        ), fallback_thumbs AS (
            SELECT owner_id, thumbnail FROM (
                SELECT owner_id, thumbnail,
                       ROW_NUMBER() OVER (PARTITION BY owner_id ORDER BY position, entry_id) rn
                FROM songs WHERE NULLIF(thumbnail,'') IS NOT NULL
            ) WHERE rn=1
        ){playback_cte}, page_rows AS (
            SELECT p.id,p.provider_playlist_id ytm,p.title,COALESCE(p.identity,'') identity,
                COALESCE(NULLIF(p.thumbnail,''), ft.thumbnail) thumbnail,
                p.track_count count,CASE WHEN m.audio AND m.video THEN 'mixed' WHEN m.audio THEN 'audio'
                    WHEN m.video THEN 'video' WHEN m.n>0 THEN 'mix' ELSE '' END kind,
                COALESCE(p.recipe_revision IS NOT NULL AND p.recipe_media='video',0) is_video,
                COALESCE(p.group_name,'') "group",p.is_generated,{playback_cols},
                p.created_at created,p.recipe_created_at generated_created
            FROM page_playlists p LEFT JOIN media m ON m.owner_id=p.id LEFT JOIN fallback_thumbs ft ON ft.owner_id=p.id {playback_join}
        )
        SELECT *,NULL available_group FROM page_rows
        UNION ALL
        SELECT NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,NULL,group_name
        FROM playlist_scopes WHERE NULLIF(group_name,'') IS NOT NULL GROUP BY group_name
    ''', parameters)
    result = {'rows': [], 'group_names': []}
    for row in rows:
        if row['available_group'] is not None:
            result['group_names'].append(row['available_group'])
        else:
            result['rows'].append({key: row[key] for key in row.keys() if key != 'available_group'})
    result['group_names'].sort(key=str.lower)
    return result
