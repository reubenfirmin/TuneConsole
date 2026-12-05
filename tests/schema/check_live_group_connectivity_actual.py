"""Describe current group edge coverage on a managed actual-library image."""

from contextlib import closing
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store


def test_group_connectivity_by_grooming_state():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        rows = store.conn.execute('''
            WITH group_sizes AS (
                SELECT group_id, count(*) AS size FROM group_members
                WHERE group_id IS NOT NULL GROUP BY group_id
            ), intragroup AS (
                SELECT e.recording_a_id AS recording_id
                FROM recording_neighbor_edges e
                JOIN group_members a ON a.recording_id=e.recording_a_id
                JOIN group_members b ON b.recording_id=e.recording_b_id
                WHERE a.group_id=b.group_id AND a.group_id IS NOT NULL
                UNION
                SELECT e.recording_b_id AS recording_id
                FROM recording_neighbor_edges e
                JOIN group_members a ON a.recording_id=e.recording_a_id
                JOIN group_members b ON b.recording_id=e.recording_b_id
                WHERE a.group_id=b.group_id AND a.group_id IS NOT NULL
            ), any_edge AS (
                SELECT recording_a_id AS recording_id FROM recording_neighbor_edges
                UNION
                SELECT recording_b_id AS recording_id FROM recording_neighbor_edges
            )
            SELECT CASE WHEN m.groomed_input_digest IS NULL THEN 'ungroomed' ELSE 'groomed' END AS state,
                   CASE WHEN s.size=1 THEN 'singleton' ELSE 'multi' END AS group_size,
                   CASE WHEN i.recording_id IS NULL THEN 'no_within_edge' ELSE 'has_within_edge' END AS within_edge,
                   CASE WHEN e.recording_id IS NULL THEN 'no_edge' ELSE 'has_edge' END AS any_edge,
                   count(*) AS recordings
            FROM group_members m
            JOIN group_sizes s ON s.group_id=m.group_id
            LEFT JOIN intragroup i ON i.recording_id=m.recording_id
            LEFT JOIN any_edge e ON e.recording_id=m.recording_id
            GROUP BY 1,2,3,4 ORDER BY 1,2,3,4
        ''').fetchall()
        report = [dict(row) for row in rows]
        report_file('group-connectivity.json').write_text(json.dumps(report, indent=2) + '\n')
        print(json.dumps(report, sort_keys=True))
        assert report
