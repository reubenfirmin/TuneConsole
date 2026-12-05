"""Exercise saved-progress producers against private actual-library inputs."""
import json
from time import perf_counter

import pytest

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.rec import account_growth, album_choices, choice_evidence, home_prepared, mode_surfaces


def test_normal_preparation_accumulates_progress_from_actual_library(monkeypatch):
    report = {'steps': []}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    destination = report_file('normal-onboarding-producers.json')
    store = Store(path)
    try:
        store.init_schema()
        # Controlled boundary: keep the owner's actual inputs and producer
        # outputs, but begin with no accumulated progress in this private copy.
        store.onboarding_progress.path.unlink()
        assert not any(node['unlocked'] for node in account_growth.view(store, 1000)['nodes']
                       if not node['optional'])
        now = report['managed_library']['created_at'] + 60

        def observe(name, producer):
            before = store.onboarding_progress.read()
            started = perf_counter()
            result = producer()
            after = store.onboarding_progress.read()
            report['steps'].append({'entry': name, 'seconds': perf_counter() - started,
                'result_type': type(result).__name__,
                'changed_facts': sorted(key for key, value in after['facts'].items()
                                        if before['facts'].get(key) != value),
                'saved': after})
            destination.write_text(json.dumps(report, indent=2) + '\n')
            return result, after

        generation, ranked = observe('mode_surfaces.prepare_bundles',
            lambda: mode_surfaces.prepare_bundles(store, now))
        assert generation is not None
        assert ranked['facts']['fresh_count'] >= 48
        assert ranked['facts']['mixes'] is True
        assert ranked['facts']['radio_candidates'] > 0
        assert 'listening' in ranked['usable']
        assert 'listening' not in ranked['unlocked'], 'Later output cannot skip earlier stops'

        releases, albums = observe('album_choices.prepare_cached',
            lambda: album_choices.prepare_cached(store, now))
        assert releases and len({row['browse_id'] for row in releases['items']}) >= 2
        assert len({row['artist'] for row in releases['items']}) >= 2
        assert albums['facts']['albums'] is True
        assert isinstance(albums['facts']['taste_prepared'], bool)
        # An actual library can have useful albums without a current prepared
        # taste context. Normal Home metadata also supplies group readiness;
        # neither source may be manufactured to advance the journey here.
        report['album_context'] = releases.get('context')
        report['album_unlocked'] = albums['unlocked']
        assert 'listening' not in albums['unlocked'], 'Discovery still precedes Mix Tapes'

        discoveries, discovered = observe('home_prepared.prepare_discovery',
            lambda: home_prepared.prepare_discovery(store, now))
        assert discoveries and (len(discoveries['discovery_tracks']) >= 10
                               or len(discoveries['discovery_albums']) >= 3)
        assert discovered['facts']['discover_ready'] is True
        assert 'discover' in discovered['usable']

        _, revisited = observe('home_prepared.prepare_revisit',
            lambda: home_prepared.prepare_revisit(store, now))
        remembered = store.rec_proposals.get_proposals(home_prepared.REVISIT_SURFACE)
        assert remembered and (len(remembered.get('rediscover', [])) >= 2
            or len(remembered.get('rediscover_albums', [])) >= 3
            or len(remembered.get('rediscover_tracks', [])) >= 12)
        assert revisited['facts']['revisit_ready'] is True
        assert 'rediscover' in revisited['usable']

        _, choices = observe('choice_evidence.refresh_report',
            lambda: choice_evidence.refresh_report(store, now))
        assert choices['facts']['usage'] == store.rec_proposals.choice_usage()['episodes']
        assert any(choices['facts']['usage'].values()), 'Actual confirmed usage must be present'

        # The actual Home worker must also reach its metadata publication. The
        # stage records its own producer outputs; no readiness helper is called
        # from this review check to manufacture that publication.
        import logging
        from types import SimpleNamespace
        from yt_playlist.rec.worker_tasks import ServingTasks
        account = store.accounts.get_master_account().id
        tasks = ServingTasks(SimpleNamespace(store=store, now_fn=lambda: now,
            client_provider=lambda: {account: FakeClient()}, logger=logging.getLogger(__name__)),
            lambda name, target, *args, **kwargs: target(*args, **kwargs))
        _, maintained = observe('ServingTasks.home', tasks.home)
        assert maintained['facts']['total'] > 0
        assert maintained['facts']['arrival']['songs'] > 0
        assert 'measured' in maintained['facts'] and 'predicted' in maintained['facts']
        assert maintained['facts']['has_starts']
        assert {'first', 'foundation', 'albums', 'discover', 'listening', 'rediscover'} <= set(maintained['unlocked'])
        report['file_bytes'] = store.onboarding_progress.path.stat().st_size
        report['before_restart'] = maintained
        destination.write_text(json.dumps(report, indent=2) + '\n')
    finally:
        store.conn.close()
    restarted = Store(path)
    try:
        restarted.init_schema()
        report['after_restart'] = restarted.onboarding_progress.read()
        assert report['after_restart'] == report['before_restart']
        report['served'] = account_growth.view(restarted, now)
        destination.write_text(json.dumps(report, indent=2) + '\n')
    finally:
        restarted.conn.close()
