"""Read the retained evidence behind the two reopened Spotify comparisons."""
from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store


def test_retained_recording_and_artist_evidence():
    evidence = {}
    path = managed_database(report=evidence)
    if path is None:
        pytest.skip('Requires a managed private actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        store.conn.execute('PRAGMA query_only=ON')
        before = store.conn.total_changes
        evidence['sources'] = [dict(row) for row in store.conn.execute(
            'SELECT * FROM catalog_tracks WHERE recording_id IN (1833,2504)')]
        evidence['recordings'] = [dict(row) for row in store.conn.execute(
            'SELECT * FROM recordings WHERE id IN (1833,2504)')]
        evidence['recording_aliases'] = [dict(row) for row in store.conn.execute(
            'SELECT * FROM recording_aliases WHERE recording_id IN (1833,2504)')]
        evidence['artist_aliases'] = [dict(row) for row in store.conn.execute(
            "SELECT * FROM artist_aliases WHERE artist_id IN (531,1699) OR lower(alias)='dmt'")]
        evidence['schema'] = [dict(row) for row in store.conn.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='table' AND "
            "(name LIKE '%relationship%' OR name LIKE '%group%' OR name LIKE '%provider%')")]
        evidence['total_changes'] = store.conn.total_changes - before
        report_file('spotify-equivalence-retained.json').write_text(
            json.dumps(evidence, indent=2, ensure_ascii=False,
                       default=lambda value: {'bytes': len(value)}) + '\n')
        assert evidence['total_changes'] == 0
