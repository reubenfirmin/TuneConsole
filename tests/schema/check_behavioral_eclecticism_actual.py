"""Run the behavioral eclecticism probe only on a managed library snapshot."""

from contextlib import closing
import json

import pytest

from experiments.investigations.behavioral_eclecticism import (
    area_summary, liked_group_clusters, probe, transition_summary,
)
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store


def test_behavioral_eclecticism_probe():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        ledger = store.rec_ledger.evidence()
        reports = {days: probe(store.conn, days=days, ledger=ledger) for days in (30, 90, 365)}
        clusters = liked_group_clusters(store.conn)
    report_file('behavioral-eclecticism.json').write_text(json.dumps(reports, indent=2, sort_keys=True) + '\n')
    report_file('liked-group-clusters.json').write_text(json.dumps(clusters, indent=2, sort_keys=True) + '\n')
    print(json.dumps({days: {'events': report['audit']['exact_events'],
                             'classes': {kind: row['exact_events'] for kind, row in report['areas'].items()
                                         if 'exact_events' in row},
                             'effective_groups': {kind: row['effective_groups']
                                                  for kind, row in report['areas'].items()}}
                      for days, report in reports.items()}, sort_keys=True))
    for report in reports.values():
        assert report['areas']['current_likes']['observations'] == report['audit']['current_likes']
        assert report['audit']['exact_events'] == sum(report['audit']['source_combinations'].values())
        for row in report['areas'].values():
            pairs = row['group_pairs']
            assert pairs['possible'] == pairs['same'] + pairs['linked'] + pairs['unknown']


def test_missing_links_remain_unknown_and_intervening_plays_break_transitions():
    scoped = {'a': (1, 'family'), 'b': (2, 'family'), 'c': (3, 'other')}
    links = {(1, 2): (0.8, 0.5)}
    summary = area_summary(['a', 'b', 'c', 'missing'], scoped, links)
    assert summary['effective_groups'] == 3
    assert summary['effective_genres'] < 3
    assert summary['group_pairs'] == {
        'possible': 3, 'same': 0, 'linked': 1, 'unknown': 2,
        'supported_mean_distance': 0.2,
    }
    events = [
        {'account_id': 1, 'identity_key': 'a', 'played_at': 0, 'class': 'live_ordinary'},
        {'account_id': 1, 'identity_key': 'b', 'played_at': 60, 'class': 'generated'},
        {'account_id': 1, 'identity_key': 'c', 'played_at': 120, 'class': 'live_ordinary'},
    ]
    assert transition_summary(events, scoped, links, maximum_gap_s=7200) == {}
