"""Inspect real album-label evidence without running the classifier or worker."""

from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.repos.catalog_query import enrichment_recordings_sql


def test_current_scoped_album_labels_and_saved_classifications():
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    before = path.stat()
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        rows = [dict(row) for row in conn.execute(f'''
            WITH scope AS ({enrichment_recordings_sql()})
            SELECT s.id source_id,s.recording_id,s.source_type,s.video_id,
                   s.orig_title,s.orig_artist,s.album,s.album_browse_id,
                   s.mix_context,s.metadata_corrected_fields,
                   scope.in_library,scope.in_discovery
            FROM scope JOIN track_sources s ON s.recording_id=scope.recording_id
            WHERE lower(s.album) LIKE '%mixed%'
               OR lower(s.album) LIKE '%dj mix%'
               OR s.mix_context IS NOT NULL
            ORDER BY s.album,s.orig_title,s.id
        ''')]
        assert rows, 'The actual baseline must contain relevant positive evidence'
        albums = {}
        for row in rows:
            row['metadata_corrected_fields'] = json.loads(row['metadata_corrected_fields'] or '{}')
            assert row['in_library'] or row['in_discovery']
            albums.setdefault(row['album'], []).append(row)
        evidence.update(
            observed_at=datetime.now(timezone.utc).isoformat(),
            access='read-only SQLite transaction; no Store, schema initialization, worker or provider',
            scope='catalog_query.enrichment_recordings_sql before source collection and grouping',
            source_count=len(rows), distinct_album_count=len(albums),
            albums=[{'album': album, 'sources': sources} for album, sources in albums.items()],
            saved_catalog_settings=dict(conn.execute(
                "SELECT key,value FROM settings WHERE key LIKE 'catalog_%' ORDER BY key")),
        )
        conn.rollback()
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    evidence['database_size_and_mtime_unchanged'] = True
    report_file('scoped-album-label-evidence.json').write_text(json.dumps(evidence, indent=2))
