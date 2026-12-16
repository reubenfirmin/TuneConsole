"""Eliminate full eligible_listening_evidence scans across listening summary views (issues 2385 and 2361)."""
import re

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions

NAME = 'optimize_listening_and_playback_queries'
_OBJECT = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|VIEW|TRIGGER|INDEX) ["`]?([^\s("`]+)')

INDEXES = {
    'ix_play_event_account_recording_day': (
        'CREATE INDEX ix_play_event_account_recording_day '
        'ON play_events(account_id,recording_id,day,is_generated,played_at) '
        'WHERE day IS NOT NULL'
    ),
    'ix_play_event_account_unresolved_day': (
        'CREATE INDEX ix_play_event_account_unresolved_day '
        'ON play_events(account_id,unresolved_subject_key,day,is_generated,played_at) '
        'WHERE recording_id IS NULL AND day IS NOT NULL'
    ),
    'ix_listening_observation_account_recording_day': (
        'CREATE INDEX ix_listening_observation_account_recording_day '
        'ON listening_observations(account_id,recording_id,day,source,precision) '
        'WHERE day IS NOT NULL'
    ),
    'ix_rec_feedback_like_action': (
        'CREATE INDEX ix_rec_feedback_like_action '
        'ON rec_feedback(item_key,created_at DESC) '
        "WHERE kind='like' AND reason='action' AND created_at IS NOT NULL"
    ),
}

_RESOLVED_OBS_KEY = '(SELECT r.identity_key FROM recordings r WHERE r.id=o.recording_id)'

_ARTIST_RECORDINGS = (
    'SELECT ts.recording_id FROM entry_artists ea '
    'JOIN artists ar ON ar.id=ea.artist_id '
    'JOIN track_sources ts ON ts.id=ea.entry_id '
    'WHERE ar.id=s.artist_id AND ar.redirect_artist_id IS NULL '
    'UNION '
    'SELECT ts.recording_id FROM artists ar '
    'JOIN entry_artists ea ON ea.artist_id=ar.id '
    'JOIN track_sources ts ON ts.id=ea.entry_id '
    'WHERE ar.redirect_artist_id=s.artist_id'
)


def _play_event_probe_sql(obs, rec_expr, key_expr, predicate):
    return (
        f'SELECT 1 FROM play_events p '
        f'WHERE p.account_id={obs}.account_id AND p.recording_id={rec_expr} '
        f'AND p.day={obs}.day AND {predicate} '
        'AND EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id) '
        'UNION ALL '
        f'SELECT 1 FROM play_events p '
        f'WHERE p.account_id={obs}.account_id AND p.recording_id IS NULL '
        f'AND p.unresolved_subject_key={key_expr} '
        f'AND p.day={obs}.day AND {predicate} '
        'AND EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id)'
    )


def _independent_observation_probe_sql(obs, rec_expr, key_expr):
    return (
        f'SELECT 1 FROM listening_observations i '
        f'WHERE i.account_id={obs}.account_id AND i.recording_id={rec_expr} '
        f"AND i.day={obs}.day AND i.source<>'ytm_history' "
        'UNION ALL '
        f'SELECT 1 FROM listening_observations i '
        f'WHERE i.account_id={obs}.account_id AND i.recording_id IS NULL '
        f'AND i.unresolved_subject_key={key_expr} '
        f"AND i.day={obs}.day AND i.source<>'ytm_history'"
    )


def _obs_eligible_sql(obs, rec_expr, key_expr, *, include_real_pe=True):
    gen_pe = _play_event_probe_sql(obs, rec_expr, key_expr, 'p.is_generated=1')
    indep_obs = _independent_observation_probe_sql(obs, rec_expr, key_expr)
    parts = [
        f"{obs}.source<>'ytm_history'",
        f'NOT EXISTS ({gen_pe})',
    ]
    if include_real_pe:
        real_pe = _play_event_probe_sql(obs, rec_expr, key_expr, 'coalesce(p.is_generated,0)=0')
        parts.append(f'EXISTS ({real_pe})')
    parts.append(f'EXISTS ({indep_obs})')
    return ' OR '.join(parts)


_ACTIVITY_REC = "coalesce(o.recording_id,(SELECT id FROM recordings WHERE identity_key=o.identity_key))"
_LISTENING_ACTIVITY_SQL = (
    'CREATE VIEW listening_activity AS\n'
    "    SELECT pe.account_id,pe.identity_key,pe.recording_id,pe.day,pe.played_at at,"
    "'exact_timestamp' precision,pe.id event_id\n"
    '    FROM play_event_subjects pe WHERE pe.day IS NOT NULL AND coalesce(pe.is_generated,0)=0\n'
    '    UNION ALL\n'
    '    SELECT o.account_id,o.identity_key,min(o.recording_id),o.day,'
    "CAST(strftime('%s',o.day||' 12:00:00') AS REAL),\n"
    "        CASE WHEN max(CASE WHEN o.precision='calendar_day' THEN 1 ELSE 0 END)=1 "
    "THEN 'calendar_day' ELSE 'legacy_unknown' END,NULL\n"
    '    FROM listening_observation_subjects o\n'
    '    WHERE o.day IS NOT NULL\n'
    f"      AND NOT EXISTS ({_play_event_probe_sql('o', _ACTIVITY_REC, 'o.identity_key', 'coalesce(p.is_generated,0)=0')})\n"
    f"      AND ({_obs_eligible_sql('o', _ACTIVITY_REC, 'o.identity_key', include_real_pe=False)})\n"
    '    GROUP BY o.account_id,o.identity_key,o.day'
)

_RESOLVED_OBS_ELIGIBLE = _obs_eligible_sql('o', 'o.recording_id', _RESOLVED_OBS_KEY, include_real_pe=True)

_RECORDING_LISTENING_SUMMARY_SQL = (
    'CREATE VIEW recording_listening_summary AS\n'
    '    SELECT s.account_id,s.recording_id,\n'
    '        (SELECT min(p.played_at) FROM play_events p\n'
    '         WHERE p.account_id IS s.account_id AND p.recording_id=s.recording_id AND p.day IS NOT NULL\n'
    '           AND coalesce(p.is_generated,0)=0\n'
    '           AND EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id)) first_exact_play_at,\n'
    '        (SELECT p.day FROM play_events p\n'
    '         WHERE p.account_id IS s.account_id AND p.recording_id=s.recording_id AND p.day IS NOT NULL\n'
    '           AND p.played_at IS NOT NULL AND coalesce(p.is_generated,0)=0\n'
    '           AND EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id)\n'
    '         ORDER BY p.played_at,p.day LIMIT 1) first_exact_day,\n'
    '        CASE WHEN s.account_id IS NULL THEN NULL ELSE (\n'
    '            SELECT min(o.day) FROM listening_observations o\n'
    '            WHERE o.account_id=s.account_id AND o.recording_id=s.recording_id AND o.day IS NOT NULL\n'
    "              AND o.precision='calendar_day'\n"
    f'              AND ({_RESOLVED_OBS_ELIGIBLE})\n'
    '        ) END first_observed_day,\n'
    '        CASE WHEN s.account_id IS NULL THEN NULL ELSE (\n'
    '            SELECT min(o.day) FROM listening_observations o\n'
    '            WHERE o.account_id=s.account_id AND o.recording_id=s.recording_id AND o.day IS NOT NULL\n'
    "              AND o.precision='legacy_unknown'\n"
    f'              AND ({_RESOLVED_OBS_ELIGIBLE})\n'
    '        ) END first_legacy_unknown_day\n'
    '    FROM (\n'
    '        SELECT p.account_id,p.recording_id\n'
    '        FROM play_events p\n'
    '        WHERE p.recording_id IS NOT NULL AND p.day IS NOT NULL AND coalesce(p.is_generated,0)=0\n'
    '          AND EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id)\n'
    '        UNION\n'
    '        SELECT o.account_id,o.recording_id\n'
    '        FROM listening_observations o\n'
    '        WHERE o.recording_id IS NOT NULL AND o.day IS NOT NULL\n'
    f'          AND ({_RESOLVED_OBS_ELIGIBLE})\n'
    '    ) s'
)

_ARTIST_LISTENING_SUMMARY_SQL = (
    'CREATE VIEW artist_listening_summary AS\n'
    '    SELECT s.account_id,s.artist_id,\n'
    f'        (SELECT min(p.played_at) FROM ({_ARTIST_RECORDINGS}) recs\n'
    '         CROSS JOIN play_events p ON p.recording_id=recs.recording_id\n'
    '         WHERE p.account_id IS s.account_id AND p.day IS NOT NULL AND coalesce(p.is_generated,0)=0\n'
    '           AND EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id)) first_exact_play_at,\n'
    f'        (SELECT p.day FROM ({_ARTIST_RECORDINGS}) recs\n'
    '         CROSS JOIN play_events p ON p.recording_id=recs.recording_id\n'
    '         WHERE p.account_id IS s.account_id AND p.day IS NOT NULL AND p.played_at IS NOT NULL\n'
    '           AND coalesce(p.is_generated,0)=0\n'
    '           AND EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id)\n'
    '         ORDER BY p.played_at,p.recording_id,p.day LIMIT 1) first_exact_day,\n'
    '        CASE WHEN s.account_id IS NULL THEN NULL ELSE (\n'
    f'            SELECT min(o.day) FROM ({_ARTIST_RECORDINGS}) recs\n'
    '            CROSS JOIN listening_observations o ON o.recording_id=recs.recording_id\n'
    "            WHERE o.account_id=s.account_id AND o.day IS NOT NULL AND o.precision='calendar_day'\n"
    f'              AND ({_RESOLVED_OBS_ELIGIBLE})\n'
    '        ) END first_observed_day,\n'
    '        CASE WHEN s.account_id IS NULL THEN NULL ELSE (\n'
    f'            SELECT min(o.day) FROM ({_ARTIST_RECORDINGS}) recs\n'
    '            CROSS JOIN listening_observations o ON o.recording_id=recs.recording_id\n'
    "            WHERE o.account_id=s.account_id AND o.day IS NOT NULL AND o.precision='legacy_unknown'\n"
    f'              AND ({_RESOLVED_OBS_ELIGIBLE})\n'
    '        ) END first_legacy_unknown_day\n'
    '    FROM (\n'
    '        SELECT p.account_id,ea.artist_id\n'
    '        FROM entry_artists ea\n'
    '        JOIN artists ar ON ar.id=ea.artist_id AND ar.redirect_artist_id IS NULL\n'
    '        JOIN track_sources ts ON ts.id=ea.entry_id\n'
    '        JOIN play_events p ON p.recording_id=ts.recording_id\n'
    '        WHERE p.day IS NOT NULL AND coalesce(p.is_generated,0)=0\n'
    '          AND EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id)\n'
    '        UNION\n'
    '        SELECT p.account_id,ar.redirect_artist_id\n'
    '        FROM artists ar\n'
    '        JOIN entry_artists ea ON ea.artist_id=ar.id\n'
    '        JOIN track_sources ts ON ts.id=ea.entry_id\n'
    '        JOIN play_events p ON p.recording_id=ts.recording_id\n'
    '        WHERE ar.redirect_artist_id IS NOT NULL AND p.day IS NOT NULL AND coalesce(p.is_generated,0)=0\n'
    '          AND EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id)\n'
    '        UNION\n'
    '        SELECT o.account_id,ea.artist_id\n'
    '        FROM entry_artists ea\n'
    '        JOIN artists ar ON ar.id=ea.artist_id AND ar.redirect_artist_id IS NULL\n'
    '        JOIN track_sources ts ON ts.id=ea.entry_id\n'
    '        JOIN listening_observations o ON o.recording_id=ts.recording_id\n'
    '        WHERE o.day IS NOT NULL\n'
    f'          AND ({_RESOLVED_OBS_ELIGIBLE})\n'
    '        UNION\n'
    '        SELECT o.account_id,ar.redirect_artist_id\n'
    '        FROM artists ar\n'
    '        JOIN entry_artists ea ON ea.artist_id=ar.id\n'
    '        JOIN track_sources ts ON ts.id=ea.entry_id\n'
    '        JOIN listening_observations o ON o.recording_id=ts.recording_id\n'
    '        WHERE ar.redirect_artist_id IS NOT NULL AND o.day IS NOT NULL\n'
    f'          AND ({_RESOLVED_OBS_ELIGIBLE})\n'
    '    ) s'
)

_UNRESOLVED_OBS_REC = '(SELECT r.id FROM recordings r WHERE r.identity_key=o.unresolved_subject_key)'
_UNRESOLVED_ELIGIBLE = _obs_eligible_sql(
    'o', _UNRESOLVED_OBS_REC, 'o.unresolved_subject_key', include_real_pe=False)

_RESOLVED_SAME_DAY_EXISTS = (
    'SELECT 1 FROM listening_observations ro '
    'JOIN recordings r ON r.id=ro.recording_id '
    'WHERE ro.account_id=o.account_id AND ro.day=o.day '
    'AND r.identity_key=o.unresolved_subject_key '
    f"AND ({_obs_eligible_sql('ro', 'ro.recording_id', 'o.unresolved_subject_key', include_real_pe=True)})"
)

TRACK_FIRST_PLAY_BRANCH_SQL = (
    "    SELECT 'track' kind,r.identity_key id_key,\n"
    "        CAST(julianday(min(min(coalesce(s.first_exact_day,'9999'),"
    "coalesce(s.first_observed_day,'9999'),coalesce(s.first_legacy_unknown_day,'9999'))))"
    "-julianday('1970-01-01') AS INTEGER) first_day,\n"
    "        min(s.first_exact_play_at) first_ts,'canonical_listening' source\n"
    '        FROM recording_listening_summary s\n'
    '        JOIN main.recordings r ON r.id=s.recording_id\n'
    '        WHERE s.first_exact_day IS NOT NULL OR s.first_observed_day IS NOT NULL '
    'OR s.first_legacy_unknown_day IS NOT NULL\n'
    '        GROUP BY s.recording_id\n'
    '    UNION ALL\n'
    "    SELECT 'track',s.identity_key,\n"
    "        CAST(julianday(min(s.day))-julianday('1970-01-01') AS INTEGER),\n"
    "        min(s.exact_at),'unresolved_listening'\n"
    '        FROM (\n'
    '            SELECT pe.unresolved_subject_key identity_key,pe.day,pe.played_at exact_at\n'
    '            FROM play_events pe\n'
    '            WHERE pe.recording_id IS NULL AND pe.day IS NOT NULL AND coalesce(pe.is_generated,0)=0\n'
    '            UNION ALL\n'
    '            SELECT o.unresolved_subject_key identity_key,o.day,NULL exact_at\n'
    '            FROM listening_observations o\n'
    '            WHERE o.recording_id IS NULL AND o.day IS NOT NULL\n'
    f"              AND NOT EXISTS ({_play_event_probe_sql('o', _UNRESOLVED_OBS_REC, 'o.unresolved_subject_key', 'coalesce(p.is_generated,0)=0')})\n"
    f'              AND NOT EXISTS ({_RESOLVED_SAME_DAY_EXISTS})\n'
    f'              AND ({_UNRESOLVED_ELIGIBLE})\n'
    '        ) s\n'
    '        GROUP BY s.identity_key'
)

ARTIST_FIRST_PLAY_BRANCH_SQL = (
    "    SELECT 'artist' kind,'@artist:'||s.artist_id id_key,\n"
    "        CAST(julianday(min(min(coalesce(s.first_exact_day,'9999'),"
    "coalesce(s.first_observed_day,'9999'),coalesce(s.first_legacy_unknown_day,'9999'))))"
    "-julianday('1970-01-01') AS INTEGER) first_day,\n"
    "        min(s.first_exact_play_at) first_ts,'canonical_listening' source\n"
    '        FROM artist_listening_summary s\n'
    '        WHERE s.first_exact_day IS NOT NULL OR s.first_observed_day IS NOT NULL '
    'OR s.first_legacy_unknown_day IS NOT NULL\n'
    '        GROUP BY s.artist_id'
)

_TREND_FIRST_PLAY_SQL = (
    'CREATE VIEW trend_first_play AS\n'
    + TRACK_FIRST_PLAY_BRANCH_SQL
    + '\n    UNION ALL\n'
    + ARTIST_FIRST_PLAY_BRANCH_SQL
)

VIEWS = {
    'listening_activity': _LISTENING_ACTIVITY_SQL,
    'recording_listening_summary': _RECORDING_LISTENING_SUMMARY_SQL,
    'artist_listening_summary': _ARTIST_LISTENING_SUMMARY_SQL,
    'trend_first_play': _TREND_FIRST_PLAY_SQL,
}


def predecessor(statements):
    """Restore pre-C380 listening views and omit added indexes before C380."""
    from . import optimize_schema_views

    result = []
    for sql in statements:
        match = _OBJECT.match(sql)
        name = match.group(1) if match else ''
        if name in INDEXES:
            continue
        if name in VIEWS:
            result.append(optimize_schema_views.VIEWS[name])
        else:
            result.append(sql)
    return tuple(result)


def install(conn, _context):
    slots = ','.join('?' for _ in VIEWS)
    triggers = conn.execute(
        f"SELECT sql FROM sqlite_schema WHERE type='trigger' AND sql IS NOT NULL AND tbl_name IN ({slots}) "
        'ORDER BY name',
        tuple(VIEWS),
    ).fetchall()
    for sql in INDEXES.values():
        conn.execute(sql)
    for name in VIEWS:
        conn.execute(f'DROP VIEW IF EXISTS "{name}"')
    for sql in VIEWS.values():
        conn.execute(sql)
    for (sql,) in triggers:
        conn.execute(sql)


def validate(conn):
    installed = definitions(conn, (*INDEXES, *VIEWS))
    missing_indexes = [name for name in INDEXES if name not in installed]
    if missing_indexes:
        raise MigrationError('Listening/playback optimization index is missing: ' + missing_indexes[0])
    for name in VIEWS:
        sql = installed.get(name, '')
        if not sql or 'eligible_listening_evidence' in sql.lower():
            raise MigrationError(f'View still references eligible_listening_evidence: {name}')
