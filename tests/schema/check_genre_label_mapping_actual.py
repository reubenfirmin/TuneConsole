"""Read-only audit of raw provider labels against current Library evidence."""

from collections import Counter, defaultdict
from contextlib import closing
import json
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.repos.catalog_query import LIBRARY_RECORDINGS_SQL
from yt_playlist.repos import metadata_native
from yt_playlist.util import genre_catalog


def test_provider_label_pairs():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    _, labels = genre_catalog.catalog()
    with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        sources = conn.execute(f'''
            WITH library AS MATERIALIZED ({LIBRARY_RECORDINGS_SQL})
            SELECT DISTINCT l.recording_id,s.source_key,s.provider,s.scope
            FROM library l JOIN rec_musical_links lnk ON lnk.recording_id=l.recording_id
            JOIN rec_musical_sources s ON s.source_key=lnk.source_key
            WHERE s.provider IN ('musicbrainz','lastfm','deezer','itunes','wikidata','discogs')
            ORDER BY l.recording_id,s.provider,s.source_key
        ''').fetchall()
        by_recording = defaultdict(list)
        failures = Counter()
        for source in sources:
            try:
                profile = metadata_native.source_values(conn, source['source_key'])
            except (ValueError, OSError) as exc:
                failures[type(exc).__name__] += 1
                continue
            tags = profile.get('tags', {}).get('value', [])
            if isinstance(tags, list):
                by_recording[source['recording_id']].append({
                    'provider': source['provider'], 'scope': source['scope'],
                    'tags': [tag for tag in tags if isinstance(tag, dict) and isinstance(tag.get('name'), str)]})
        recordings = {row['id']: dict(row) for row in conn.execute(f'''
            WITH library AS MATERIALIZED ({LIBRARY_RECORDINGS_SQL})
            SELECT r.id,r.title,r.artist,r.effective_genre_key FROM library l
            JOIN recordings r ON r.id=l.recording_id''')}
        candidates = defaultdict(lambda: {'recordings': set(), 'pairs': Counter(),
            'choices': Counter(), 'examples': []})
        provider_counts = Counter()
        for recording_id, records in by_recording.items():
            for record in records:
                if record['provider'] not in ('itunes', 'wikidata', 'discogs'):
                    continue
                for rank, tag in enumerate(record['tags'], 1):
                    label = tag['name'].strip()
                    key = genre_catalog.normalize(label)
                    if not label:
                        continue
                    provider_counts[(record['provider'], record['scope'], bool(labels.get(key)))] += 1
                    if labels.get(key):
                        continue
                    item = candidates[(record['provider'], record['scope'], label)]
                    item['recordings'].add(recording_id)
                    item['choices'][recordings[recording_id]['effective_genre_key'] or 'unknown'] += 1
                    independent = set()
                    for other in records:
                        if other['provider'] == record['provider'] or other['scope'] != 'recording':
                            continue
                        independent.update(labels[genre_catalog.normalize(t['name'])][0]
                            for t in other['tags'] if genre_catalog.normalize(t['name']) in labels)
                    item['pairs'].update(independent)
                    if len(item['examples']) < 8 and (independent or len(item['examples']) < 2):
                        item['examples'].append({**recordings[recording_id], 'rank': rank,
                            'independent': sorted(independent)})
        report['sources'] = len(sources)
        report['source_read_failures'] = dict(failures)
        report['raw_tag_counts'] = [{'provider': p, 'scope': s, 'mapped': m, 'tags': n}
            for (p, s, m), n in sorted(provider_counts.items())]
        report['unmapped'] = [
            {'provider': p, 'scope': s, 'label': label, 'recordings': len(item['recordings']),
             'independent': item['pairs'].most_common(8), 'choices': item['choices'].most_common(8),
             'examples': item['examples']}
            for (p, s, label), item in candidates.items()]
        report['unmapped'].sort(key=lambda row: (-row['recordings'], row['provider'], row['label']))
        report['faithless'] = [dict(row) for row in conn.execute('''
            SELECT r.id,r.title,r.artist,r.effective_genre_key,r.genre_key
            FROM recordings r WHERE r.artist LIKE '%Faithless%' OR r.title LIKE '%Insomnia%'
            ORDER BY r.id LIMIT 30''')]
        report['insomnia_sources'] = [dict(row) for row in conn.execute(f'''
            WITH library AS MATERIALIZED ({LIBRARY_RECORDINGS_SQL})
            SELECT e.id,e.recording_id,e.title,e.artist,e.library_origin,
                   r.effective_genre_key,l.recording_id IS NOT NULL AS in_library,
                   fs.source AS genre_source
            FROM track_sources e JOIN recordings r ON r.id=e.recording_id
            LEFT JOIN library l ON l.recording_id=r.id
            LEFT JOIN recording_field_sources fs ON fs.recording_id=r.id AND fs.field='genre'
            WHERE e.title LIKE '%Insomnia%' ORDER BY e.id''')]
        report['playlist_902'] = [dict(row) for row in conn.execute('''
            SELECT r.id,r.title,r.artist,r.effective_genre_key,r.genre_key
            FROM playlist_items p JOIN track_sources e ON e.id=p.track_source_id
            JOIN recordings r ON r.id=e.recording_id WHERE p.playlist_id=902
            ORDER BY p.position LIMIT 100''')]
        report['library_coverage'] = dict(conn.execute(f'''
            WITH library AS MATERIALIZED ({LIBRARY_RECORDINGS_SQL})
            SELECT COUNT(*) total,COUNT(r.effective_genre_key) classified
            FROM library l JOIN recordings r ON r.id=l.recording_id''').fetchone())
        report['wikidata_recording_case'] = {
            'sources': by_recording.get(1629, []),
            'selection': [dict(row) for row in conn.execute('''
                SELECT field,source FROM recording_field_sources
                WHERE recording_id=1629 AND field='genre' ''')],
        }
    report_file('genre-label-pairs.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({
        'managed_library': report['managed_library'], 'sources': report['sources'],
        'source_read_failures': report['source_read_failures'],
        'raw_tag_counts': report['raw_tag_counts'],
        'itunes_unmapped': [{'label': row['label'], 'recordings': row['recordings'],
            'independent': row['independent'][:3], 'choices': row['choices'][:3]}
            for row in report['unmapped'] if row['provider'] == 'itunes'],
        'wikidata_recording_case': {
            'sources': [{'provider': row['provider'], 'scope': row['scope'],
                'tags': [tag['name'] for tag in row['tags']]}
                for row in report['wikidata_recording_case']['sources']
                if row['scope'] == 'recording'],
            'selection': report['wikidata_recording_case']['selection'],
        },
        'insomnia_sources': report['insomnia_sources'],
        'playlist_902_genres': dict(Counter(row['effective_genre_key'] or 'unknown'
            for row in report['playlist_902'])),
        'library_coverage': report['library_coverage'],
    }, indent=2))
