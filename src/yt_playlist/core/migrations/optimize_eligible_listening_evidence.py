"""Index listening observation days and eliminate OR-probe scans in eligible_listening_evidence."""
import re

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.schema_inspection import definitions
from . import optimize_listening_and_playback_queries as _listening_opt

NAME = 'optimize_eligible_listening_evidence'
_OBJECT = re.compile(r'CREATE (?:UNIQUE )?(?:TABLE|VIEW|TRIGGER|INDEX) ["`]?([^\s("`]+)')

INDEXES = {
    'ix_listening_observation_day': (
        'CREATE INDEX ix_listening_observation_day '
        'ON listening_observations(day) WHERE day IS NOT NULL'
    ),
}

OBS_REC_EXPR = 'coalesce(o.recording_id,(SELECT id FROM recordings WHERE identity_key=o.identity_key))'
OBS_ELIGIBLE_SQL = _listening_opt._obs_eligible_sql('o', OBS_REC_EXPR, 'o.identity_key', include_real_pe=True)

ELIGIBLE_LISTENING_EVIDENCE_SQL = (
    'CREATE VIEW eligible_listening_evidence AS\n'
    "    SELECT CASE WHEN o.capture_item_id IS NOT NULL THEN 'capture:'||o.capture_item_id\n"
    "        ELSE 'day:'||o.id END evidence_id,o.account_id,o.identity_key,o.recording_id,o.day,o.source,o.timezone,\n"
    '        o.precision,o.last_observed_at observed_at,NULL event_id,0 is_generated\n'
    '    FROM listening_observation_subjects o\n'
    '    WHERE o.day IS NOT NULL\n'
    f'      AND ({OBS_ELIGIBLE_SQL})\n'
    '    UNION ALL\n'
    "    SELECT 'event:'||pe.id||':'||s.source,pe.account_id,pe.identity_key,pe.recording_id,pe.day,\n"
    "        s.source,coalesce(a.listening_timezone,pe.local_timezone),'exact_timestamp',pe.played_at,pe.id,coalesce(pe.is_generated,0)\n"
    '    FROM play_event_subjects pe LEFT JOIN accounts a ON a.id=pe.account_id\n'
    '    JOIN play_event_sources s ON s.event_id=pe.id\n'
    '    WHERE pe.day IS NOT NULL AND coalesce(pe.is_generated,0)=0'
)

LEGACY_ELIGIBLE_LISTENING_EVIDENCE_SQL = (
    "CREATE VIEW eligible_listening_evidence AS SELECT CASE WHEN o.capture_item_id IS NOT NULL THEN 'capture:'||o.capture_item_id\n"
    "        ELSE 'day:'||o.id END evidence_id,o.account_id,o.identity_key,o.recording_id,o.day,o.source,o.timezone,\n"
    "        o.precision,o.last_observed_at observed_at,NULL event_id,0 is_generated\n"
    "        FROM listening_observation_subjects o WHERE o.day IS NOT NULL AND (\n"
    "        o.source<>'ytm_history'\n"
    "        OR NOT EXISTS (SELECT 1 FROM play_events p WHERE p.account_id=o.account_id AND p.day=o.day AND (p.recording_id=coalesce(o.recording_id,\n"
    "        (SELECT id FROM recordings WHERE identity_key=o.identity_key))\n"
    "        OR (p.recording_id IS NULL AND p.unresolved_subject_key=o.identity_key)) AND EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id) AND p.is_generated=1)\n"
    "        OR EXISTS (SELECT 1 FROM play_events p WHERE p.account_id=o.account_id AND p.day=o.day AND (p.recording_id=coalesce(o.recording_id,\n"
    "        (SELECT id FROM recordings WHERE identity_key=o.identity_key))\n"
    "        OR (p.recording_id IS NULL AND p.unresolved_subject_key=o.identity_key)) AND EXISTS (SELECT 1 FROM play_event_sources ps WHERE ps.event_id=p.id) AND coalesce(p.is_generated,0)=0)\n"
    "        OR EXISTS (SELECT 1 FROM listening_observations i WHERE i.account_id=o.account_id\n"
    "            AND i.day=o.day AND i.source<>'ytm_history' AND (i.recording_id=coalesce(o.recording_id,\n"
    "        (SELECT id FROM recordings WHERE identity_key=o.identity_key))\n"
    "        OR (i.recording_id IS NULL AND i.unresolved_subject_key=o.identity_key))))\n"
    "        UNION ALL SELECT 'event:'||pe.id||':'||s.source,pe.account_id,pe.identity_key,pe.recording_id,pe.day,\n"
    "        s.source,coalesce(a.listening_timezone,pe.local_timezone),'exact_timestamp',pe.played_at,pe.id,coalesce(pe.is_generated,0)\n"
    "        FROM play_event_subjects pe LEFT JOIN accounts a ON a.id=pe.account_id\n"
    "        JOIN play_event_sources s ON s.event_id=pe.id WHERE pe.day IS NOT NULL AND coalesce(pe.is_generated,0)=0"
)

VIEWS = {
    'eligible_listening_evidence': ELIGIBLE_LISTENING_EVIDENCE_SQL,
}


def predecessor(statements):
    """Restore pre-C381 eligible_listening_evidence view and omit the added day index."""
    result = []
    for sql in statements:
        match = _OBJECT.match(sql)
        name = match.group(1) if match else ''
        if name in INDEXES:
            continue
        if name == 'eligible_listening_evidence':
            result.append(LEGACY_ELIGIBLE_LISTENING_EVIDENCE_SQL)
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
        raise MigrationError('Eligible listening optimization index is missing: ' + missing_indexes[0])
    sql = installed.get('eligible_listening_evidence', '').lower()
    if not sql or 'or (p.recording_id is null' in sql or 'or (i.recording_id is null' in sql:
        raise MigrationError('eligible_listening_evidence still uses unindexed OR probes')
