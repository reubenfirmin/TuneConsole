"""Independent HTTP observations of immutable Album offers across tab actions."""
from copy import deepcopy
import json

import pytest
from fastapi.testclient import TestClient

from tests.conftest import FakeClient
from tests.home_fixture_support import without_metadata_providers
from tests.rec.test_compact_choice_capture import prepared
from tests.test_music_search import wait_for_projection
from yt_playlist.core.onboarding_progress import MAIN_PATH
from yt_playlist.rec import choice_evidence
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.usefixtures('without_metadata_providers')


@pytest.fixture
def album_client(file_backed_store):
    store = file_backed_store
    account = store.accounts.upsert_account('main', None, True)
    store.onboarding_progress.record(999, usable=MAIN_PATH, setup_complete=True)
    app = create_app(store, lambda: {account: FakeClient()},
                     now_fn=lambda: 1000., background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        yield client, app.state.ctx.work, store


def held_menu(client, store):
    page = client.get('/home/album-choices')
    assert page.status_code == 200, page.text
    opportunity = page.context['opportunity_id']
    assert opportunity and opportunity in page.text
    wait_for_projection(lambda: bool(store.rec_ledger.evidence().get('opportunity', opportunity)), True)
    saved = deepcopy(store.rec_ledger.evidence().get('opportunity', opportunity))
    assert saved['format'] == 'albums' and len(saved['options']) == 4
    return saved


@pytest.mark.parametrize('endpoint', ['refresh', 'tune'])
def test_older_tab_closes_only_its_original_offer_and_retains_both_pools(
        album_client, endpoint, record_property):
    client, work, store = album_client
    work.command(prepared, store)
    first = held_menu(client, store)
    work.command(prepared, store, 1)
    second = held_menu(client, store)
    assert first['id'] != second['id']
    assert first['album_pool'] != second['album_pool']
    for held in (first, second):
        response = client.post('/home/listening-response', json={
            'opportunity_id': held['id'], 'kind': 'visible',
            'option_id': held['options'][0]['id'],
            'visible': [held['options'][0]['id']]})
        assert response.status_code == 204, response.text
    form = {'opportunity_id': first['id']}
    if endpoint == 'tune':
        form['novelty'] = '50'
    returned = []
    for _ in range(2):
        response = client.post('/home/album-choices/' + endpoint, data=form)
        assert response.status_code == 200, response.text
        newer = response.context['opportunity_id']
        assert newer and newer not in {first['id'], second['id']}
        returned.append(newer)
        offered = choice_evidence.opportunity(store, newer)
        assert not {item['browse_id'] for item in first['options']} & {
            item['browse_id'] for item in offered['options']}
    wait_for_projection(lambda: store.choice_capture.pending(), False)
    ledger = store.rec_ledger.evidence()
    closed = [row for row in ledger.records('response') if row['kind'] == 'close']
    assert [row['opportunity_id'] for row in closed] == [first['id']]
    assert ledger.get('opportunity', first['id']) == first
    assert ledger.get('opportunity', second['id']) == second
    record_property('observed', json.dumps({'entry': 'GET /home/album-choices twice; POST ' + endpoint + ' twice',
        'older': first['id'], 'newer_tab': second['id'], 'returned': returned,
        'closed': closed, 'old_pool': first['album_pool'], 'new_pool': second['album_pool'],
        'original_offers_unchanged': True, 'refresh_excludes_older_four': True,
        'controlled': 'earned access, two prepared artifact pools, providers and clock'}))


@pytest.mark.parametrize('previous', ['', 'missing', 'x' * 65, 'wrong-format'])
def test_invalid_tab_reference_does_not_close_the_current_album_offer(
        album_client, previous, record_property):
    client, work, store = album_client
    work.command(prepared, store)
    current = held_menu(client, store)
    work.command(choice_evidence.issue, store, 'mixes', [{'id': 'mix'}], 1000,
                 context={}, opportunity_id='wrong-format')
    response = client.post('/home/album-choices/refresh', data={'opportunity_id': previous})
    assert response.status_code == 200, response.text
    wait_for_projection(lambda: store.choice_capture.pending(), False)
    ledger = store.rec_ledger.evidence()
    assert not [row for row in ledger.records('response') if row['kind'] == 'close']
    assert ledger.get('opportunity', current['id']) == current
    record_property('observed', json.dumps({'entry': 'POST /home/album-choices/refresh',
        'reference': previous, 'retained_current': current['id'], 'close_responses': 0,
        'controlled': 'earned access, prepared artifact pool, providers and clock'}))


def test_earned_album_tab_waits_for_output_independently_of_mix_preparation(
        album_client, record_property):
    client, work, store = album_client
    waiting = client.get('/home/album-choices')
    assert waiting.status_code == 200, waiting.text
    assert waiting.context['preparing'] and not waiting.context['albums']
    assert 'hx-get="/home/album-choices" hx-trigger="every 3s"' in waiting.text
    work.command(prepared, store)
    ready = client.get('/home/album-choices')
    assert ready.status_code == 200, ready.text
    assert not ready.context['preparing'] and len(ready.context['albums']) == 4
    assert 'hx-get="/home/album-choices" hx-trigger="every 3s"' not in ready.text
    record_property('observed', json.dumps({'entry': 'GET /home/album-choices before and after controlled publication',
        'waiting_status': waiting.status_code, 'ready_status': ready.status_code,
        'albums': [item['browse_id'] for item in ready.context['albums']],
        'controlled': 'earned access, pool arrival, providers and clock; no Mix preparation'}))
