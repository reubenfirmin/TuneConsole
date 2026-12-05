"""Independent scheduled Album publication, reopen and ordinary Home inspection."""
import json
import logging
from socket import socket
from threading import Event
from types import SimpleNamespace

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from yt_playlist.controllers.evidence_ledger import EvidenceLedger
from yt_playlist.core.store import Store
from yt_playlist.rec import album_choices, choice_evidence, home_prepared
from yt_playlist.rec.rec_worker import RecWorker
from yt_playlist.web.app import create_app


@pytest.mark.browser
def test_scheduled_actual_album_pool_survives_reopen_and_ordinary_home(
        page, monkeypatch, caplog):
    report = {'entry': 'RecWorker._schedule(home=True), reopen, Home > Long play',
              'limits': 'Private actual-library snapshot; controlled empty TV catalog; no playback'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    worker = None
    original_prepare, original_artifact = album_choices.prepare, EvidenceLedger.artifact
    calculations, publications, stages = [], [], []
    try:
        store.init_schema()
        now = report['managed_library']['created_at'] + 1
        report['saved_albums'] = len(store.collection.get_saved_albums())
        assert report['saved_albums']
        previous = album_choices.load(store, now)
        report['previous_built_at'] = previous and previous['built_at']
        assert previous is None or previous['built_at'] != now
        catalog = SimpleNamespace(search=lambda *args, **kwargs: [])
        worker = RecWorker(SimpleNamespace(
            store=store, client_provider=lambda: {1: catalog}, now_fn=lambda: now,
            logger=logging.getLogger(__name__)))
        finished = Event()
        advance, stage = worker._advance, worker._stage

        def observe_advance():
            result = advance()
            if result is None:
                finished.set()
            return result

        def observe_stage(name, *args, **kwargs):
            stages.append(name)
            return stage(name, *args, **kwargs)

        def prepare(reader, *args, **kwargs):
            calculations.append({'read_only': reader._read_only,
                                 'independent': reader.conn is not store._connection})
            return original_prepare(reader, *args, **kwargs)

        def artifact(ledger, value):
            publications.append({
                'query_only': ledger.repository.conn.execute('PRAGMA query_only').fetchone()[0],
                'coordinator': worker.work.coordinator.current})
            return original_artifact(ledger, value)

        with monkeypatch.context() as patch:
            patch.setattr(worker, '_advance', observe_advance)
            patch.setattr(worker, '_stage', observe_stage)
            patch.setattr(worker.tasks, 'stage', observe_stage)
            patch.setattr(album_choices, 'prepare', prepare)
            patch.setattr(EvidenceLedger, 'artifact', artifact)
            assert worker._schedule(full=False, home=True)
            assert finished.wait(180), 'Normal Home continuation did not finish'
            assert worker.work.wait(10)
        prepared = album_choices.load(store, now)
        assert prepared and prepared['built_at'] == now and prepared['items']
        expected_context = choice_evidence.resolve_context(store, prepared['context'])
        assert expected_context['at'] == now
        assert calculations == [{'read_only': True, 'independent': True}]
        assert len(publications) >= 2
        assert all(row == {'query_only': 0, 'coordinator': True} for row in publications)
        assert 'Home Discovery' in stages and 'Home revisit' in stages
        assert store.rec_proposals.get_proposals(home_prepared.DISCOVERY_SURFACE)
        assert store.rec_proposals.get_proposals(home_prepared.REVISIT_SURFACE)
        assert 'items' not in store.rec_proposals.get_proposals(album_choices.SURFACE)
        worker.shutdown()
        worker.join(10)
        worker.work.close_admission()
        worker.work.coordinator.shutdown()
        assert worker.work.coordinator.join(10)
        worker = None
        store.conn.close()
        store = Store.open_current(path)
        assert album_choices.load(store, now) == prepared
        assert choice_evidence.resolve_context(store, prepared['context']) == expected_context
        report.update(prepared=prepared, stages=stages, calculations=calculations,
                      publications=publications, exact_reopen=True)
        monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
        app = create_app(store, dict, now_fn=lambda: now, background_work=False)
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port,
                                                   log_level='warning'))
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                response = page.goto(f'http://127.0.0.1:{port}/', timeout=90000)
                assert response.ok
                tab = page.get_by_role('tab', name='Long play', exact=True)
                expect(tab).to_be_visible()
                tab.click()
                cards = page.locator('.album-choice:visible')
                expect(cards.first).to_be_visible(timeout=90000)
                expected = {item['browse_id']: item for item in prepared['items']}
                observed = []
                for card in cards.all():
                    identity = card.get_attribute('data-choice-option')
                    title = card.locator('.album-choice-title').inner_text()
                    assert identity in expected and title == expected[identity]['title']
                    opportunity_id = card.get_attribute('data-choice-opportunity')
                    opportunity = choice_evidence.opportunity(store, opportunity_id)
                    option = next(row for row in opportunity['options'] if row['id'] == identity)
                    assert option['title'] == title
                    expect(card.locator('.album-choice-play')).to_be_visible()
                    observed.append({'id': identity, 'title': title, 'opportunity': opportunity_id})
                assert observed
                for width in (1440, 1920):
                    page.set_viewport_size({'width': width, 'height': 1000})
                    page.evaluate('''async () => {
                        await document.fonts.ready;
                        await Promise.all(document.getAnimations().filter(a =>
                            a.effect?.getComputedTiming().iterations !== Infinity
                        ).map(a => a.finished.catch(() => {})));
                        await new Promise(resolve => requestAnimationFrame(resolve));
                    }''')
                    page.screenshot(path=report_file(f'album-pool-home-review-{width}.png'),
                                    full_page=True)
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                report['rendered'] = observed
        assert album_choices.load(store, now) == prepared
    finally:
        if worker is not None:
            worker.shutdown()
            worker.join(10)
            worker.work.close_admission()
            worker.work.coordinator.shutdown()
            assert worker.work.coordinator.join(10)
        report['worker_exceptions'] = [row.getMessage() for row in caplog.records if row.exc_info]
        report_file('album-pool-publication-review.json').write_text(
            json.dumps(report, indent=2) + '\n')
        store.conn.close()
