"""Listening projections for ordinary history and recommendation reads."""


DERIVED = ('listening_evidence', 'eligible_listening_evidence', 'listening_days',
    'listening_daily_items', 'listening_daily_snapshots', 'listening_activity', 'listening_day_counts')


def materialized(keys=None, *, key_query=None, needed=None):
    """Capture listening subjects once, optionally restricting them by identity key.

    Scoped reads use the indexed recording ID and unresolved key lookup paths.
    Materialized inputs also let SQLite index the resolved keys for the evidence
    eligibility and calendar rules.
    """
    names = {name: 'recent_' + name for name in
             ('play_event_subjects', 'listening_observation_subjects', *DERIVED)}
    names.update(sources='play_event_sources', calendar='play_event_calendar')
    inputs = []
    subjects = ('play_event_subjects', 'listening_observation_subjects')
    if keys is None and key_query is None:
        inputs.extend(f'{names[name]} AS MATERIALIZED (SELECT * FROM {name})' for name in subjects)
    else:
        requested = key_query if key_query is not None else 'VALUES ' + ','.join('(?)' for _ in keys)
        inputs.append(f'requested_listening_keys(identity_key) AS MATERIALIZED ({requested})')
        inputs.append('''requested_listening_subjects AS MATERIALIZED (
            SELECT k.identity_key,r.id AS recording_id FROM requested_listening_keys k
            LEFT JOIN recordings r ON r.identity_key=k.identity_key
        )''')
        for name, table in zip(subjects, ('play_events', 'listening_observations'), strict=True):
            inputs.append(f'''{names[name]} AS MATERIALIZED (
                SELECT event.*,wanted.identity_key FROM requested_listening_subjects wanted
                CROSS JOIN {table} event ON event.recording_id=wanted.recording_id
                    OR (event.recording_id IS NULL AND event.unresolved_subject_key=wanted.identity_key)
            )''')
    wanted_derived = set(needed) if needed is not None else None
    inputs.extend(f'{names[name]} AS MATERIALIZED ({query})'
                  for name, query in definitions(names.__getitem__)
                  if wanted_derived is None or name in wanted_derived)
    return ','.join(inputs), names


def definitions(relation, *, staged=False):
    """Generate our finite projection family; never rewrite installed SQL."""
    events, observations, sources, calendar = (relation(name) for name in
        ('play_event_subjects', 'listening_observation_subjects', 'sources', 'calendar'))
    evidence, eligible, days = (relation(name) for name in DERIVED[:3])
    field = lambda alias: alias+'.stage,' if staged else ''
    same = lambda left, right: f'{left}.stage={right}.stage AND ' if staged else ''
    group = 'stage,' if staged else ''
    coarse = (f"SELECT {field('o')}CASE WHEN o.capture_item_id IS NOT NULL THEN 'capture:'||o.capture_item_id "
        "ELSE 'day:'||o.id END evidence_id,o.account_id,o.identity_key,o.recording_id,o.day,o.source,o.timezone,"
        f'o.precision,o.last_observed_at observed_at,NULL event_id,0 is_generated FROM {observations} o ')
    exact = (f"SELECT {field('pe')}'event:'||pe.id||':'||s.source,pe.account_id,pe.identity_key,pe.recording_id,c.day,"
        "s.source,c.timezone,'exact_timestamp',pe.played_at,pe.id,coalesce(pe.is_generated,0) "
        f'FROM {events} pe JOIN {calendar} c ON {same("pe", "c")}c.event_id=pe.id '
        f'JOIN {sources} s ON {same("pe", "s")}s.event_id=pe.id')
    yield 'listening_evidence', coarse+'WHERE o.day IS NOT NULL UNION ALL '+exact
    yield 'eligible_listening_evidence', coarse+f'''WHERE o.day IS NOT NULL AND (
        o.source<>'ytm_history' OR NOT EXISTS (
            SELECT 1 FROM {events} pe JOIN {calendar} c ON {same('pe', 'c')}c.event_id=pe.id
            JOIN {sources} s ON {same('pe', 's')}s.event_id=pe.id
            WHERE {same('pe', 'o')}pe.account_id=o.account_id AND pe.identity_key=o.identity_key
              AND c.day=o.day AND pe.is_generated=1)
        OR EXISTS (
            SELECT 1 FROM {events} pe JOIN {calendar} c ON {same('pe', 'c')}c.event_id=pe.id
            JOIN {sources} s ON {same('pe', 's')}s.event_id=pe.id
            WHERE {same('pe', 'o')}pe.account_id=o.account_id AND pe.identity_key=o.identity_key
              AND c.day=o.day AND coalesce(pe.is_generated,0)=0)
        OR EXISTS (
            SELECT 1 FROM {observations} independent WHERE {same('independent', 'o')}
            independent.account_id=o.account_id AND independent.identity_key=o.identity_key
            AND independent.day=o.day AND independent.source<>'ytm_history'))
        UNION ALL '''+exact+' WHERE coalesce(pe.is_generated,0)=0'
    yield 'listening_days', f'''SELECT {group}account_id,identity_key,min(recording_id) recording_id,day,
        CAST(strftime('%s',day||' 12:00:00') AS REAL) day_ts,
        max(CASE WHEN event_id IS NOT NULL THEN observed_at END) last_event_at,
        max(observed_at) last_observed_at,
        CASE WHEN min(source)=max(source) THEN min(source) ELSE 'multiple' END source
        FROM {eligible} GROUP BY {group}account_id,identity_key,day'''
    yield 'listening_daily_items', f'''SELECT {group}account_id||':'||day||':'||identity_key rowid,
        account_id||':'||day snapshot_id,identity_key,recording_id,source,day,account_id,last_event_at,last_observed_at
        FROM {days}'''
    yield 'listening_daily_snapshots', f'''SELECT {group}account_id||':'||day id,account_id,day_ts taken_at,day
        FROM {days} GROUP BY {group}account_id,day'''
    yield 'listening_activity', f'''SELECT {field('pe')}pe.account_id,pe.identity_key,pe.recording_id,c.day,pe.played_at at,
        'exact_timestamp' precision,pe.id event_id FROM {events} pe JOIN {calendar} c
        ON {same('pe', 'c')}c.event_id=pe.id WHERE coalesce(pe.is_generated,0)=0
        UNION ALL SELECT {group}account_id,identity_key,min(recording_id),day,
        CAST(strftime('%s',day||' 12:00:00') AS REAL),
        CASE WHEN max(CASE WHEN precision='calendar_day' THEN 1 ELSE 0 END)=1
        THEN 'calendar_day' ELSE 'legacy_unknown' END,NULL FROM {eligible}
        GROUP BY {group}account_id,identity_key,day
        HAVING max(CASE WHEN event_id IS NOT NULL THEN 1 ELSE 0 END)=0'''
    yield 'listening_day_counts', f'''SELECT {group}CAST(identity_key AS TEXT) identity_key,count(*) plays FROM (
        SELECT DISTINCT {group}account_id,identity_key,day FROM {eligible}) GROUP BY {group}identity_key'''


def first_play(relation):
    recordings, artists, activity = (relation(name) for name in
        ('recording_listening_summary', 'artist_listening_summary', 'listening_activity'))
    return f'''SELECT 'track' kind,r.identity_key id_key,
        CAST(julianday(min(s.day))-julianday('1970-01-01') AS INTEGER) first_day,
        min(s.exact_at) first_ts,'canonical_listening' source
        FROM (SELECT recording_id,first_exact_day day,first_exact_play_at exact_at FROM {recordings}
            UNION ALL SELECT recording_id,first_observed_day,NULL FROM {recordings}
            UNION ALL SELECT recording_id,first_legacy_unknown_day,NULL FROM {recordings}) s
        JOIN main.recordings r ON r.id=s.recording_id WHERE s.day IS NOT NULL GROUP BY s.recording_id
        UNION ALL SELECT 'artist','@artist:'||s.artist_id,
        CAST(julianday(min(s.day))-julianday('1970-01-01') AS INTEGER),min(s.exact_at),'canonical_listening'
        FROM (SELECT artist_id,first_exact_day day,first_exact_play_at exact_at FROM {artists}
            UNION ALL SELECT artist_id,first_observed_day,NULL FROM {artists}
            UNION ALL SELECT artist_id,first_legacy_unknown_day,NULL FROM {artists}) s
        WHERE s.day IS NOT NULL GROUP BY s.artist_id
        UNION ALL SELECT 'track',identity_key,CAST(julianday(min(day))-julianday('1970-01-01') AS INTEGER),
        min(CASE WHEN precision='exact_timestamp' THEN at END),'unresolved_listening'
        FROM {activity} WHERE recording_id IS NULL AND day IS NOT NULL GROUP BY identity_key'''
