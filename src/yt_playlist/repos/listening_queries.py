"""Indexed listening evidence probes shared by charts and trends."""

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

OBS_REC_EXPR = 'coalesce(o.recording_id,(SELECT id FROM recordings WHERE identity_key=o.identity_key))'
OBS_ELIGIBLE_SQL = _obs_eligible_sql('o', OBS_REC_EXPR, 'o.identity_key')
