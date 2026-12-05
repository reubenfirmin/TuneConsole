"""An ordinary catalog-search click reaches the real shared-player backend."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path

from playwright.sync_api import expect
from websockets.sync.client import connect

from tests.conftest import file_backed_store as store  # noqa: F401
from tests.browser.test_music_search_browser import music_app, prepare_page  # noqa: F401
from tests.test_music_search import wait_for_projection
from yt_playlist.rec import choice_evidence


def test_catalog_search_click_reaches_shared_player(music_app, store, page, request):
    base, catalog = music_app
    search = catalog.search
    catalog.search = lambda *args, **kwargs: [
        {**row, 'year': '2001'} for row in search(*args, **kwargs)]
    errors = prepare_page(page, 1440)
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    page.goto(base + '/playlists')
    page.locator('.omni-input').click()
    dialog = page.locator('#music-search')
    expect(dialog).to_be_visible()
    dialog.get_by_role('searchbox', name='Search music').fill('favorite')
    dialog.get_by_role('tab', name='YouTube Music', exact=True).click()
    row = dialog.locator('[data-video-id="exact-song"]')
    expect(row).to_contain_text('A favorite song')
    row.locator('.pl-cover').hover()
    play = row.get_by_role('button', name='Play A favorite song', exact=True)
    expect(play).to_have_css('opacity', '1')
    page.screenshot(path=output / 'search-before-launch.png', full_page=True)

    # Only the player acknowledgement is controlled. The browser's Play click,
    # HTTP handler, catalog admission, shared player and journal worker are real.
    with connect(base.replace('http:', 'ws:') + '/api/music/player') as socket:
        socket.send(json.dumps({'type': 'visibility', 'visible': True}))

        def acknowledge():
            command = json.loads(socket.recv(timeout=5))
            identity = command['entries'][0]['listeningChoice']
            # Challenge the pending-to-persisted boundary before the delayed
            # player reply. Observe the real scheduled projector; do not drain
            # the journal manually or manufacture a persisted offer.
            wait_for_projection(lambda: store.rec_ledger.evidence().get(
                'opportunity', identity) is not None, True)
            wait_for_projection(lambda: any(row['opportunity_id'] == identity
                and row['kind'] == 'choice'
                for row in store.rec_ledger.evidence().records('response')), True)
            socket.send(json.dumps({'id': command['id'], 'status': 'playing'}))
            return command

        with ThreadPoolExecutor(max_workers=1) as executor:
            received = executor.submit(acknowledge)
            with page.expect_response('**/search/songs/play') as response:
                play.click()
            assert response.value.ok and response.value.json()['status'] == 'playing'
            command = received.result(timeout=5)
    recording = store.tracks.recording_for_source('exact-song')
    entry = command['entries'][0]
    assert entry['recordingId'] == recording
    action = response.value.request.post_data_json['action_id']
    assert entry['listeningChoice'] == 'search:' + action
    source = store.tracks.track_ids_for_videos(['exact-song'])['exact-song']
    year = store.enrichment_state.source_observation(
        source, 'youtube', 'release', 'MPREfavorite', 'year')
    assert year == '2001'
    assert not store.tracks.library_identity_key_for_video('exact-song')
    try:
        wait_for_projection(lambda: choice_evidence.compile_report(store, 1001)['intent']['rows']['search'],
                            {'chosen': 1, 'played': 1, 'liked': 0})
        expect(dialog).to_be_visible()
        assert not errors
    finally:
        page.evaluate('''async () => {
            await Promise.all(document.getAnimations().filter(animation =>
                Number.isFinite(animation.effect?.getTiming().iterations))
                .map(animation => animation.finished.catch(() => {})));
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        }''')
        page.screenshot(path=output / 'search-after-launch.png', full_page=True)
        rendered = dialog.evaluate('''element => {
            const style = getComputedStyle(element), rect = element.getBoundingClientRect();
            const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
            return {open: element.open, opacity: style.opacity, visibility: style.visibility,
                filter: style.filter, hit: hit?.outerHTML.slice(0, 500),
                dialogs: [...document.querySelectorAll('dialog[open]')].map(item => item.id)};
        }''')
        ledger = store.rec_ledger.evidence()
        (output / 'search-launch.json').write_text(json.dumps({
            'entry': 'Playlists > Search music > YouTube Music > visible song Play',
            'browser': page.context.browser.version, 'request': response.value.request.post_data_json,
            'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
            'database_kind': 'file-backed' if store._db_path else 'memory',
            'reply_after_offer_and_choice_publication': True,
            'rendered_after_launch': rendered,
            'status': response.value.json(), 'command': command, 'recording': recording,
            'retained_release_year': year, 'library_admitted': False,
            'report': choice_evidence.compile_report(store, 1001)['intent']['rows']['search'],
            'opportunity': ledger.get('opportunity', entry['listeningChoice']),
            'responses': [row for row in ledger.records('response')
                          if row['opportunity_id'] == entry['listeningChoice']],
            'pending': list(store.choice_capture.file.rows()),
            'controlled': ['catalog response', 'player acknowledgement', 'artwork', 'bridge status'],
            'page_errors': errors, 'search_handler_sha256': hashlib.sha256(
                Path('src/yt_playlist/web/routes/search.py').read_bytes()).hexdigest(),
        }, indent=2) + '\n')
