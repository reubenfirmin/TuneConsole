"""Queries and typed reporting columns for served impressions."""
FIELDS = ('policy_kind', 'ranker', 'video_id', 'artist', 'genre', 'ownership', 'last_played',
          'has_last_played', 'has_coverage', 'genre_covered', 'year_covered', 'audio_covered',
          'comparison_id', 'cluster', 'cohort', 'controlled', 'propensity', 'legacy_policy', 'has_experiment')


def available(conn):
    return any(row[1] == 'policy_kind' for row in conn.execute('PRAGMA main.table_info(rec_served_impressions)'))


def expression(field, legacy, alias=''):
    """Read the original inline trace when the impression has no diagnostic file."""
    prefix = alias + '.' if alias else ''
    return f'CASE WHEN {prefix}policy_kind IS NOT NULL THEN {prefix}{field} ELSE {legacy} END'


def references(conn):
    if available(conn):
        yield from conn.execute('SELECT id,served_at,' + ','.join(FIELDS) + ',diagnostic_expired '
                                'FROM rec_served_impressions WHERE policy_kind IS NOT NULL AND diagnostic_expired=0')
