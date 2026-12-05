"""Independent current-play publication and rendered consumer acceptance."""
from contextlib import closing
import json
from socket import socket
from time import time

import pytest
import uvicorn
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.live_server import LiveServer
from tests.rec.test_taste_priority import DAY, home_pass, track
from tests.rec.test_taste_priority_review import exercise_rating_admission
from tests.rec.test_taste_admission import exercise_poll_admission
from yt_playlist.core import updatecheck
from yt_playlist.core.rec_model_policy import PERMANENT_WORK
from yt_playlist.core.store import Store
from yt_playlist.rec import scoring
from yt_playlist.web.app import create_app


def test_normal_rating_admission_on_actual_backlog(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        observed = exercise_rating_admission(store, time(), monkeypatch, add_history=False)
        report_file('normal-rating-admission.json').write_text(json.dumps(observed, indent=2) + '\n')
        assert observed['current_through'] == observed['requested_at'], observed


def test_background_evidence_admission_and_restart_on_actual_backlog(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        observed = exercise_poll_admission(store, time(), monkeypatch, add_history=False, page_size=512)
        report_file('background-evidence-admission.json').write_text(json.dumps(observed, indent=2) + '\n')


@pytest.mark.browser
def test_new_play_reaches_serving_and_existing_taste_overview(page, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time()
        count = store.conn.execute('SELECT COUNT(*) FROM play_events').fetchone()[0]
        assert count > 10000
        account = store.accounts.upsert_account('review-current-play', None, False)
        artist = 'Review current play artist'
        key = track(store, 'review-current-play', artist)
        control = track(store, 'review-current-control', 'Review unqualified artist')
        store.tracks.record_item_ratings(account, {'review-current-play': 'LIKE'},
                                        source='api', now=now - 2 * DAY)
        store.history.record_play_event(account, key, 'review-current-play',
                                         now - DAY, source_timezone='UTC')
        for at in (now - 2 * DAY, now - DAY):
            store.history.record_play_event(account, control, 'review-current-control',
                                             at, source_timezone='UTC')
        before = home_pass(store, now - 60, page_size=512)
        axis = f'artist:{artist}'
        assert axis not in before['weights']
        checkpoint = store.rec_proposals.get_proposals(PERMANENT_WORK)
        assert checkpoint['after'][0] < now - 30 * DAY
        store.history.record_play_event(account, key, 'review-current-play', now, source_timezone='UTC')
        store.history.record_play_event(account, control, 'review-current-control', now, source_timezone='UTC')
        after = home_pass(store, now, page_size=512)
        progress = store.rec_proposals.get_proposals(PERMANENT_WORK)
        assert progress['until'] == checkpoint['until']
        assert tuple(progress['after']) > tuple(checkpoint['after'])
        assert progress['after'][0] < now - 30 * DAY
        assert after['facets'][axis]['support'] == 1.5
        assert after['weights'][axis] > 1
        assert 'artist:Review unqualified artist' not in after['weights']
        events = after['evidence'][axis]
        assert {event['at'] for event in events} == {now, now - DAY, now - 2 * DAY}
        assert sorted(event['source'] for event in events) == ['Like', 'Play', 'Play']
        served = scoring.facet_preferences(store, now, recent={}).weights
        assert served[axis] == after['weights'][axis]
        # Contrasting candidate metadata uses the production scoring consumer.
        metadata = {key: {'artist': artist, 'genre': 'techno'},
                    control: {'artist': 'Review unqualified artist', 'genre': 'techno'}}
        candidate_weights = scoring.metadata_axis_weights(store, metadata, now)
        assert candidate_weights[key] > candidate_weights[control]
        monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
        app = create_app(store, lambda: {}, background_work=False)
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        with socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port,
                                                   log_level='warning'))
            base = f'http://127.0.0.1:{port}'
            with LiveServer(server, sockets=[sock]):
                page.set_viewport_size({'width': 1440, 'height': 1000})
                page.goto(base + '/playlists')
                page.get_by_role('button', name='Tools', exact=True).click()
                expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
                link = page.get_by_role('link', name='Taste model', exact=True)
                expect(link).to_be_visible()
                link.click()
                page.get_by_role('tab', name='Overview', exact=True).click()
                expect(page.get_by_text(artist, exact=True).first).to_be_visible(timeout=30000)
                page.screenshot(path=report_file('current-play-overview.png'), full_page=True)
                page.goto(base + '/model-admin#durable')
                definition = page.get_by_role('dialog', name='PERMANENT taste baseline', exact=True)
                expect(definition).to_be_visible()
                expect(definition).to_contain_text('first publishes eligible support')
                expect(definition).to_contain_text('one historical page')
                expect(definition).to_contain_text('expired, unqualified historical support')
                expect(definition).to_contain_text('Confirmed ratings directly queue this work')
                expect(definition).to_contain_text('without requiring Home or a provider connection')
                page.screenshot(path=report_file('current-first-model.png'), full_page=True)
                assert errors == []
                report_file('current-play-review.json').write_text(json.dumps({
                    'real_history_rows': count, 'historical_cutoff': checkpoint['until'],
                    'cursor_before': checkpoint['after'], 'cursor_after': progress['after'],
                    'current_support': after['facets'][axis], 'original_evidence': events,
                    'served_baseline': served[axis], 'candidate_multipliers': candidate_weights,
                    'browser_errors': errors,
                    'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
                    'browser_version': page.context.browser.version,
                    'limits': 'Private actual-library snapshot; two controlled new recordings and '
                              'dated signals. Normal Home dispatch/taste stage and HTTP consumers; '
                              'unrelated Home shelf producers controlled. No installed writes or audio.',
                }, indent=2) + '\n')
