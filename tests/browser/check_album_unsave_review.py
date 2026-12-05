"""Independent all-account Unsave through each remaining shared entry point."""
from hashlib import sha256
import json
from pathlib import Path

from playwright.sync_api import expect
import pytest

from tests.browser.check_album_library_review import capture
from tests.browser.test_artist_album_browser import live_artist_app
from tests.home_fixture_support import returning_listener

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('surface', ['track-table', 'album-header', 'home-inline', 'discovery'])
@pytest.mark.parametrize('width', [1440, 1920])
def test_one_unsave_clears_all_owners_through_shared_entry_points(
        live_artist_app, page, request, surface, width):
    app = live_artist_app
    store = app['store']
    album = {'browse': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X'}
    for account, remote in app['clients'].items():
        store.collection.add_saved_album(album, account_id=account)
        remote.saved = True
    store.collection.add_saved_album(
        {'browse': 'unrelated-album', 'title': 'Unrelated album', 'artist': 'Another artist'},
        account_id=app['iid'])
    if surface == 'home-inline':
        returning_listener(store, 'mixes', 'albums', now=1)
        store.rec_proposals.put_proposals('album_prepared', {
            'built_at': 1, 'context': {}, 'items': [{
                'browse_id': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X',
                'classification': 'comfort', 'score': .9, 'genre': 'House', 'year': '2001'}]}, 1)
    if surface == 'discovery':
        store.discovery.upsert_discovered_album('MPREb_x', 'Artist X', 'The Album', '2001', None, 1)

    evidence = Path(request.config.getoption('output'))
    evidence.mkdir(parents=True, exist_ok=True)
    prefix = f'{surface}-{width}'
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': width, 'height': 1000 if width == 1440 else 1080})
    page.goto(app['base'] + '/setup')
    if surface in ('track-table', 'album-header'):
        page.locator('.topbar a[href="/playlists"]').click()
        page.locator('main').get_by_role('link', name='Mix', exact=True).click()
        page.locator('#playlist-track-body a[href^="/track/recording/"]').first.click()
        table = page.get_by_role('table', name='Albums', exact=True)
        control = table.locator('[data-album-library="MPREb_x"]')
        if surface == 'album-header':
            table.get_by_role('link', name='The Album', exact=True).click()
            control = page.locator('.album-release-hero [data-album-library="MPREb_x"]')
    elif surface == 'home-inline':
        page.locator('.topbar a.nav-home').click()
        page.get_by_role('tab', name='Long play', exact=True).click()
        card = page.locator('.album-choice').filter(has_text='The Album')
        expect(card).to_be_visible()
        card.get_by_role('button', name='Open album', exact=True).click()
        control = card.locator('.album-inline [data-album-library="MPREb_x"]')
    else:
        page.get_by_role('button', name='Tools', exact=True).click()
        entry = page.get_by_role('link', name='Discovery pools', exact=True)
        expect(entry).to_be_visible()
        expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
        capture(page, evidence / f'{prefix}-entry.png')
        entry.click()
        page.get_by_role('button', name='Albums (1)', exact=True).click()
        control = page.get_by_role('table', name='Discovery albums', exact=True).locator(
            '[data-album-library="MPREb_x"]')

    button = control.locator('button[type="submit"]')
    expect(button).to_be_enabled()
    expect(button).to_have_attribute('title', 'Remove album from library')
    button.scroll_into_view_if_needed()
    capture(page, evidence / f'{prefix}-before.png')
    page.evaluate('''() => {
        window.unsaveReviewDocument = document;
        window.addEventListener('pointerdown', () => {
            window.unsaveReviewScroll = scrollY;
        }, {capture: true, once: true});
    }''')
    remote = app['clients'][app['iid']]
    remote.entered.clear()
    remote.release.clear()
    try:
        button.click()
        assert remote.entered.wait(10)
        expect(button).to_be_disabled()
        expect(button).to_have_attribute('title', 'Save album to library')
        expect(page.get_by_role('dialog', name='Unsave album', exact=True)).to_have_count(0)
        assert page.evaluate('document === window.unsaveReviewDocument && scrollY === window.unsaveReviewScroll')
        assert store.collection.saved_album_ids() == {'MPREb_x', 'unrelated-album'}
        capture(page, evidence / f'{prefix}-pending.png')
    finally:
        remote.release.set()
    expect(button).to_be_enabled()
    expect(button).to_have_attribute('title', 'Save album to library')
    assert page.evaluate('document === window.unsaveReviewDocument && scrollY === window.unsaveReviewScroll')
    assert store.collection.saved_album_ids() == {'unrelated-album'}
    assert store.collection.saved_album_owners('MPREb_x') == {}
    assert all(client.rated == [('PLAUDIO', 'INDIFFERENT')] for client in app['clients'].values())
    capture(page, evidence / f'{prefix}-confirmed.png')

    # The inline expansion is intentionally closed by a reload. Reopen it
    # normally rather than accepting an absent/hidden control as persistence.
    page.reload()
    if surface == 'home-inline':
        card = page.locator('.album-choice').filter(has_text='The Album')
        card.get_by_role('button', name='Open album', exact=True).click()
    elif surface == 'discovery':
        page.get_by_role('button', name='Albums (1)', exact=True).click()
    expect(button).to_be_enabled()
    expect(button).to_have_attribute('title', 'Save album to library')
    assert store.collection.saved_album_ids() == {'unrelated-album'}
    capture(page, evidence / f'{prefix}-reloaded.png')
    served = page.request.get(app['base'] + '/static/album-library.js')
    source_hash = sha256(Path('src/yt_playlist/web/static/album-library.js').read_bytes()).hexdigest()
    assert served.ok and sha256(served.body()).hexdigest() == source_hash
    assert errors == []
    (evidence / f'{prefix}.json').write_text(json.dumps({
        'entry': surface, 'width': width,
        'dataset': 'Controlled two-account provider fixture with real application routes and ownership writes',
        'source_sha256': source_hash,
        'asset_version': page.locator('meta[name="app-asset-version"]').get_attribute('content'),
        'browser_version': page.context.browser.version,
        'writes': {str(account): client.rated for account, client in app['clients'].items()},
        'saved_after_reload': sorted(store.collection.saved_album_ids()),
        'page_errors': errors,
    }, indent=2) + '\n')


def test_track_header_stays_save_only_after_all_account_unsave(live_artist_app, page):
    app = live_artist_app
    for owner in app['clients']:
        app['store'].collection.add_saved_album(
            {'browse': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X'},
            account_id=owner)
    page.goto(app['base'] + '/playlists')
    page.locator('main').get_by_role('link', name='Mix', exact=True).click()
    page.locator('#playlist-track-body a[href^="/track/recording/"]').first.click()
    expect(page.locator('.track-album-status')).to_have_text('Saved to collection')
    page.get_by_role('table', name='Albums', exact=True).get_by_role(
        'button', name='Unsave', exact=True).click()
    header_save = page.get_by_role('button', name='Save album to collection', exact=True)
    expect(header_save).to_be_enabled()
    assert app['store'].collection.saved_album_ids() == set()
    header_save.click()
    expect(page.locator('.track-album-status')).to_be_visible()
    expect(page.locator('.track-album-status')).to_have_text('Saved to collection')
    expect(page.get_by_role('table', name='Albums', exact=True).get_by_role(
        'button', name='Unsave', exact=True)).to_be_enabled()
    owners = app['store'].collection.saved_album_owners('MPREb_x')['MPREb_x']
    assert [owner['account_id'] for owner in owners] == [app['iid']]
    assert app['clients'][app['iid']].rated == [('PLAUDIO', 'INDIFFERENT'), ('PLAUDIO', 'LIKE')]
    assert app['clients'][app['other']].rated == [('PLAUDIO', 'INDIFFERENT')]
    page.reload()
    expect(page.locator('.track-album-status')).to_be_visible()
    expect(page.get_by_role('button', name='Save album to collection', exact=True)).to_be_hidden()
