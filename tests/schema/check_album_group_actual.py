"""Actual-library album preparation and the current-group fallback."""

import json
import time
from contextlib import closing

import numpy as np

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.rec import album_choices, embedding_vectors, group_viz, scoring


def test_actual_library_prepares_album_companions_and_unassigned_group_fit(managed_library, monkeypatch):
    report = {}
    managed_database(report=report)
    store = Store(managed_library)
    with closing(store.conn):
        store.init_schema()
        now = max(time.time(), report['managed_library']['created_at'])
        prepared = album_choices.prepare_cached(store, now)
        assert prepared and prepared['items']
        companions = sum(len(item['companion']) for item in prepared['items'])
        assert companions

        head = group_viz.prepared(store)
        _, matrix, index = embedding_vectors.load_content_vectors(store)
        assert head and matrix is not None
        represented = [(group, [index[key] for key in group.get('rep_keys', ()) if key in index])
                       for group in head['groups']]
        group, rows = next((group, rows) for group, rows in represented
                           if rows and group.get('genres'))
        center = matrix[rows].mean(0)
        center /= np.linalg.norm(center)
        genre = group['genres'][0][0]
        monkeypatch.setattr(scoring, 'group_prior', lambda *_: (
            {item['group_id']: 1. for item in head['groups']}, 1.))
        score = scoring.album_group_scores(store, now, np.ones(1),
            [{'keys': [], 'genre': genre}], center.reshape(1, -1), matrix, index,
            store.genres.feature_axes([genre]))
        assert score[0] > 1.
        report.update(choices=len(prepared['items']), companions=companions,
                      groups=len(head['groups']), representative_group=group['group_id'],
                      unassigned_group_fit=float(score[0]))
    report_file('album-group-actual.json').write_text(json.dumps(report, indent=2) + '\n')
