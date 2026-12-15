"""Reads of frozen listening history for offline recommendation comparisons."""


def episode_evidence(conn, account):
    plays = conn.execute('''SELECT e.id,e.account_id,e.played_at at,e.identity_key,e.video_id,
        c.timezone, COALESCE(e.is_generated,0)=1 OR EXISTS(
            SELECT 1 FROM quarantined_playlists q JOIN playlist_scopes p ON p.id=q.playlist_scope_id
            WHERE p.provider_playlist_id=e.playlist_ytm_id AND (p.account_id IS NULL OR p.account_id=e.account_id)
        ) generated
        FROM play_event_subjects e LEFT JOIN play_event_calendar c ON c.event_id=e.id
        WHERE e.account_id=? AND EXISTS(SELECT 1 FROM play_event_sources s
          WHERE s.event_id=e.id AND s.source='live')''', (account,))
    playback = conn.execute('''SELECT account_id,at,kind,playback_state,paused,muted,tab_muted,volume,continuation FROM player_events
        WHERE account_id=? AND (kind='bye' OR (video_id IS NOT NULL AND kind IN ('tick','state')))''',
        (account,))
    return [*plays, *playback]


def generation_group_versions(conn, generation):
    return conn.execute('''SELECT x.external_version,t.external_key,p.external_key FROM generation_groups x
        JOIN group_generations g ON g.id=x.generation_id JOIN group_versions v ON v.id=x.group_version_id
        JOIN taste_groups t ON t.id=x.group_id LEFT JOIN taste_groups p ON p.id=v.parent_group_id
        WHERE g.external_key=? AND v.legacy=0''', (generation,)).fetchall()


def accounts_by_live_plays(conn):
    return conn.execute('''SELECT p.account_id,count(*) n FROM play_events p
        JOIN play_event_sources s ON s.event_id=p.id AND s.source='live'
        GROUP BY p.account_id ORDER BY n DESC,p.account_id''').fetchall()


def confirmed_calendars(conn, account):
    return {row[0] for row in conn.execute(
        'SELECT timezone FROM listening_calendars WHERE account_id=? AND confirmed=1', (account,))}


def generation_publications(conn):
    return conn.execute('''SELECT g.external_key,p.published_at FROM group_generations g
        JOIN group_publications p ON p.generation_id=g.id ORDER BY p.published_at''').fetchall()


def published_generation(conn):
    return conn.execute('SELECT g.external_key FROM group_head h '
                        'JOIN group_generations g ON g.id=h.generation_id').fetchone()[0]


def mood_event_count(conn):
    return conn.execute("SELECT count(*) FROM player_events WHERE kind='recommendation_sound'").fetchone()[0]


def comparison_settings(conn, keys):
    return dict(conn.execute('SELECT key,value FROM settings WHERE key IN (?,?)', keys))


def account_timezones(conn):
    return {row[0] for row in conn.execute('SELECT DISTINCT listening_timezone FROM accounts '
                                         'WHERE listening_timezone IS NOT NULL')}
