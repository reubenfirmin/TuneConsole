"""Inspect installed local/YouTube associations through a managed read-only image."""

import json
import re
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file


def test_current_local_links():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a managed library image')
    with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        local = conn.execute('''
            SELECT l.local_id, l.local_path, l.recording_id, l.local_present,
                   r.title AS title, r.artist AS artist
            FROM track_sources l JOIN recordings r ON r.id=l.recording_id
            WHERE l.source_type='local'
            ORDER BY l.local_path
        ''').fetchall()
        rows = []
        for source in local:
            youtube_sources = conn.execute('''
                SELECT video_id, COALESCE(orig_title,title) AS title,
                       COALESCE(orig_artist,artist) AS artist, thumbnail
                FROM track_sources
                WHERE source_type='youtube' AND recording_id=?
                ORDER BY video_id
            ''', (source['recording_id'],)).fetchall()
            bracketed = re.search(r'\[([A-Za-z0-9_-]{11})\]', source['local_path'])
            named_video = conn.execute('''
                SELECT recording_id, video_id, COALESCE(orig_title,title) AS title,
                       COALESCE(orig_artist,artist) AS artist
                FROM track_sources WHERE source_type='youtube' AND video_id=?
            ''', (bracketed.group(1),)).fetchone() if bracketed else None
            rows.append({**dict(source), 'youtube_sources': [dict(video) for video in youtube_sources],
                         'filename_video_id': bracketed.group(1) if bracketed else None,
                         'filename_video': dict(named_video) if named_video else None})
    report = {'local_sources': len(rows), 'linked_sources': sum(bool(row['youtube_sources']) for row in rows),
              'named_videos_unlinked': [row['local_path'] for row in rows if row['filename_video']
                                         and row['filename_video']['recording_id'] != row['recording_id']],
              'rows': rows}
    report_file('current-local-links.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({'local_sources': report['local_sources'],
                      'linked_sources': report['linked_sources'],
                      'named_videos_unlinked': report['named_videos_unlinked']}, indent=2))
    assert rows
