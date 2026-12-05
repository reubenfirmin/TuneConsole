"""Inspect reported On Air startup failures in an isolated library capture."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest

from tests.library_image.fixtures import managed_database, report_file


def test_reported_startup_events():
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    start = datetime(2026, 12, 2, 13, 40, tzinfo=timezone.utc).timestamp()
    end = start + 300
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        evidence['events'] = []
        for row in conn.execute('SELECT * FROM player_events WHERE at BETWEEN ? AND ? ORDER BY at,id',
                                (start, end)):
            event = dict(row)
            event['utc'] = datetime.fromtimestamp(event['at'], timezone.utc).isoformat()
            if event['payload']:
                event['payload'] = json.loads(event['payload'])
            evidence['events'].append(event)
        evidence['occurrences'] = [dict(row) for row in conn.execute('''
            SELECT i.*,s.source_type,s.video_id,r.title,r.artist
            FROM playlist_items i JOIN track_sources s ON s.id=i.track_source_id
            JOIN recordings r ON r.id=COALESCE(i.recording_id,s.recording_id)
            WHERE i.playlist_id=944 ORDER BY i.position
        ''')]
        evidence['queue'] = [dict(row) for row in conn.execute(
            'SELECT * FROM radio_queue_items WHERE session_id=? ORDER BY position',
            ('b797fada51db4bd18a63d05cc0c4bf21',))]
        assert evidence['events'], 'Capture must include the reported December 2 episode'
    report_file('on-air-startup-events.json').write_text(json.dumps(evidence, indent=2))
