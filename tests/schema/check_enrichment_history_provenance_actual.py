"""Inspect retained enrichment dates without migrating or changing the library."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.enrich.reporting import processed_timeline
from yt_playlist.repos.recording_library import ENRICHMENT_SQL


def stamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat() if value is not None else None


def dates(rows, field):
    values = [row[field] for row in rows if row[field] is not None]
    return {'count': len(values), 'first': stamp(min(values)) if values else None,
            'last': stamp(max(values)) if values else None,
            'days': dict(sorted(Counter(stamp(value)[:10] for value in values).items()))}


def test_retained_enrichment_provenance():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        rows = [dict(row) for row in conn.execute(
            f'WITH scope AS ({ENRICHMENT_SQL}) SELECT r.*,scope.in_library,scope.in_discovery '
            'FROM scope JOIN recordings r ON r.id=scope.recording_id ORDER BY r.first_enriched_at')]
        report['scope_count'] = len(rows)
        report['timestamps'] = {field: dates(rows, field) for field in
                                ('created_at', 'first_enriched_at', 'last_enriched_at')}
        first = [row for row in rows if row['first_enriched_at'] is not None]
        timeline = processed_timeline([{'first': row['first_enriched_at'], 'last': row['last_enriched_at']}
                                       for row in first], 40)
        report['chart_first_point'] = {**timeline[0], 'date': stamp(timeline[0]['t'])} if timeline else None
        report['earliest_recordings'] = [
            {**{key: row[key] for key in ('id', 'title', 'artist', 'identity_key', 'in_library', 'in_discovery')},
             **{key: stamp(row[key]) for key in ('created_at', 'first_enriched_at', 'last_enriched_at')}}
            for row in first[:12]]
        report['common_first_stamps'] = [
            {'date': stamp(at), 'count': count} for at, count in
            Counter(row['first_enriched_at'] for row in first).most_common(15)]
        report['common_last_stamps'] = [
            {'date': stamp(at), 'count': count} for at, count in
            Counter(row['last_enriched_at'] for row in first if row['last_enriched_at'] is not None).most_common(15)]
        report['first_equals_created'] = sum(row['first_enriched_at'] == row['created_at'] for row in first)
        events = defaultdict(list)
        for row in rows:
            for run, at, refresh in json.loads(row['enrichment_run_history']):
                events[run].append((row['id'], at, refresh))
        report['runs'] = [{'id': run, 'count': len(items), 'repeat': sum(bool(item[2]) for item in items),
                           'start': stamp(min(item[1] for item in items)),
                           'end': stamp(max(item[1] for item in items))} for run, items in events.items()]
        report['first_before_july'] = sum(row['first_enriched_at'] < 1782864000 for row in first)
        report['earlier_repeats'] = sum(row['last_enriched_at'] is not None and
            row['last_enriched_at'] > row['first_enriched_at'] and row['enrichment_run_history'] == '[]'
            for row in first)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        report['related_tables'] = sorted(name for name in tables if any(
            part in name for part in ('enrich', 'provider', 'metadata', 'migration', 'schema')))
        report['provider_state'] = {}
        for table in ('provider_attempts', 'enrichment_log', 'enrichment_provider_state', 'metadata_deliveries'):
            if table not in tables:
                report['provider_state'][table] = {'exists': False}
                continue
            columns = [row[1] for row in conn.execute(f'PRAGMA table_info({table})')]
            item = {'columns': columns, 'count': conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]}
            for column in ('at', 'created_at', 'completed_at'):
                if column in columns:
                    values = conn.execute(f'SELECT MIN({column}),MAX({column}) FROM {table}').fetchone()
                    item[column] = {'first': stamp(values[0]), 'last': stamp(values[1])}
            if table == 'enrichment_provider_state':
                item['providers'] = [dict(row) for row in conn.execute(
                    'SELECT provider,status,COUNT(*) count,MIN(at) first_at,MAX(at) last_at '
                    'FROM enrichment_provider_state GROUP BY provider,status')]
            report['provider_state'][table] = item
        report['migration_history'] = [dict(row) for row in conn.execute(
            'SELECT version,name,applied_at FROM schema_changes WHERE version IN (1,135,136,241)')]
        allowed = ('enrich_ts_backfilled', 'enrich_caught_up_at', 'enrich_active_run_id')
        report['enrichment_settings'] = [dict(row) for row in conn.execute(
            'SELECT key,value FROM settings WHERE key IN (?,?,?)', allowed)]
        report['metadata_history_samples'] = []
        for row in first[:4]:
            item = {'recording_id': row['id']}
            for column in ('metadata_provider_history', 'metadata_corrections'):
                entries = json.loads(row[column])
                item[column] = {'count': len(entries), 'first': entries[:2]}
            report['metadata_history_samples'].append(item)
    report_file('enrichment-provenance.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({key: report[key] for key in ('scope_count', 'chart_first_point', 'runs',
                    'common_first_stamps', 'earliest_recordings', 'provider_state')}, indent=2))


def test_retained_backup_provenance():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed database snapshot')
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        report['tables'] = sorted(tables)
        report['timestamps'] = {}
        for table in ('tracks', 'recordings', 'enrichment_log', 'provider_attempts'):
            if table not in tables:
                continue
            columns = {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
            item = {'count': conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0],
                    'columns': sorted(columns)}
            for field in ('first_enriched_at', 'last_enriched_at', 'created_at', 'at'):
                if field in columns:
                    values = [{field: row[0]} for row in conn.execute(f'SELECT {field} FROM {table}')]
                    item[field] = dates(values, field)
            report['timestamps'][table] = item
        if 'settings' in tables:
            allowed = ('enrich_ts_backfilled', 'enrich_caught_up_at', 'enrich_active_run_id')
            report['enrichment_settings'] = [dict(row) for row in conn.execute(
                'SELECT key,value FROM settings WHERE key IN (?,?,?)', allowed)]
        if {'tracks', 'enrichment_log'} <= tables:
            report['oldest_track_log_matches'] = [
                {**dict(row), 'first_date': stamp(row['first_enriched_at']),
                 'log_date': stamp(row['first_log'])}
                for row in conn.execute(
                    'SELECT t.id,t.title,t.artist,t.first_enriched_at,MIN(l.created_at) first_log '
                    'FROM tracks t JOIN enrichment_log l ON l.track_id=t.id '
                    'GROUP BY t.id ORDER BY t.first_enriched_at LIMIT 6')]
    report_file('enrichment-backup-provenance.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report['timestamps'], indent=2))


def test_retained_compaction_archives_readonly():
    """Inspect closed retained originals too large for the local snapshot volume."""
    root = Path.home() / '.local/share/yt-playlist'
    archives = sorted(root.glob('.state.db.compaction-*/original.db'))
    if not archives:
        pytest.skip('No retained original database archives')
    report = []
    for path in archives:
        item = {'path': str(path), 'bytes': path.stat().st_size}
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA query_only=ON')
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            item['related_schema'] = [dict(row) for row in conn.execute(
                "SELECT name,type,sql FROM sqlite_master WHERE name LIKE '%enrich%' "
                "OR name LIKE '%provider%' OR name LIKE '%membership%' "
                "OR name LIKE '%legacy%' OR name LIKE '%archive%' "
                "OR name LIKE '%deliver%' ORDER BY name")]
            if 'recordings' not in tables:
                item['recordings'] = None
                report.append(item)
                continue
            columns = {row[1] for row in conn.execute('PRAGMA table_info(recordings)')}
            item['records'] = conn.execute('SELECT COUNT(*) FROM recordings').fetchone()[0]
            item['timestamps'] = {}
            for field in ('first_enriched_at', 'last_enriched_at'):
                rows = [{field: row[0]} for row in conn.execute(f'SELECT {field} FROM recordings')]
                item['timestamps'][field] = dates(rows, field)
            item['rechecked_recordings'] = conn.execute(
                'SELECT COUNT(*) FROM recordings WHERE last_enriched_at>first_enriched_at').fetchone()[0]
            view_columns = {row[1] for row in conn.execute('PRAGMA table_info(catalog_enrichment_tracks)')}
            if 'recording_id' in view_columns:
                scope = 'SELECT DISTINCT recording_id FROM catalog_enrichment_tracks'
                scoped = [dict(row) for row in conn.execute(
                    f'WITH scope AS ({scope}) SELECT r.id,r.first_enriched_at,r.last_enriched_at '
                    'FROM scope JOIN recordings r ON r.id=scope.recording_id')]
                repeats = [row for row in scoped if row['first_enriched_at'] is not None and
                           row['last_enriched_at'] is not None and
                           row['last_enriched_at'] > row['first_enriched_at']]
                item['then_enrichment_scope'] = {'count': len(scoped), 'rechecked': len(repeats),
                    'latest_repeat_dates': dates(repeats, 'last_enriched_at')}
            if 'settings' in tables:
                allowed = ('enrich_ts_backfilled', 'enrich_caught_up_at', 'enrich_active_run_id')
                item['enrichment_settings'] = [dict(row) for row in conn.execute(
                    'SELECT key,value FROM settings WHERE key IN (?,?,?)', allowed)]
            if 'enrichment_run_history' in columns:
                item['history_recordings'] = conn.execute(
                    "SELECT COUNT(*) FROM recordings WHERE enrichment_run_history<>'[]'").fetchone()[0]
            item['providers'] = {}
            for table, field in (('provider_attempts', 'at'), ('enrichment_log', 'created_at')):
                if table in tables:
                    row = conn.execute(f'SELECT COUNT(*),MIN({field}),MAX({field}) FROM {table}').fetchone()
                    item['providers'][table] = {'count': row[0], 'first': stamp(row[1]), 'last': stamp(row[2])}
            if 'provider_attempts' in tables:
                item['attempts_by_status'] = [dict(row) for row in conn.execute(
                    'SELECT provider,status,COUNT(*) count,COUNT(DISTINCT recording_id) recordings '
                    'FROM provider_attempts GROUP BY provider,status')]
            if 'schema_changes' in tables:
                item['schema'] = conn.execute('SELECT MAX(version) FROM schema_changes').fetchone()[0]
        report.append(item)
    Path('/tmp/1703-retained-originals.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps([{key: value for key, value in item.items() if key not in ('timestamps', 'related_schema')}
                      for item in report], indent=2))
