"""Independent in-place album membership review through ordinary navigation."""
from hashlib import sha256
import json
from pathlib import Path

from playwright.sync_api import expect
import pytest

from tests.browser.test_artist_album_browser import live_artist_app

pytestmark = pytest.mark.browser


def capture(page, path, *, full_page=True):
    page.evaluate('''async () => {
        await document.fonts.ready;
        await Promise.all(document.getAnimations().filter(animation =>
            Number.isFinite(animation.effect.getComputedTiming().endTime)
        ).map(animation => animation.finished.catch(() => {})));
        await new Promise(requestAnimationFrame);
    }''')
    page.screenshot(path=path, full_page=full_page)


@pytest.mark.parametrize('width', [1440, 1920])
def test_album_change_and_uncertain_readback_keep_the_original_page(live_artist_app, page, request, width):
    app = live_artist_app
    store = app['store']
    remote = app['clients'][app['iid']]
    remote.saved = True
    store.collection.add_saved_album({'browse': 'MPREb_x', 'title': 'The Album', 'artist': 'Artist X'},
                                     account_id=app['iid'])
    evidence = Path(request.config.getoption('output'))
    evidence.mkdir(parents=True, exist_ok=True)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': width, 'height': 1000 if width == 1440 else 1080})
    page.goto(app['base'] + '/setup')
    page.locator('.topbar a[href="/playlists"]').click()
    page.locator('main').get_by_role('link', name='Mix', exact=True).click()
    page.locator('#playlist-track-body a[href^="/track/recording/"]').first.click()
    table = page.get_by_role('table', name='Albums', exact=True)
    row = table.locator('tbody tr').filter(has=page.get_by_role('link', name='The Album', exact=True))
    expect(row.get_by_role('button', name='Unsave', exact=True)).to_be_enabled()
    capture(page, evidence / f'album-track-before-{width}.png')
    response = page.request.get(app['base'] + '/static/album-library.js')
    assert response.ok
    source_hash = sha256(Path('src/yt_playlist/web/static/album-library.js').read_bytes()).hexdigest()
    assert sha256(response.body()).hexdigest() == source_hash
    results = []

    for desired in (False, True):
        row.scroll_into_view_if_needed()
        page.evaluate('window.reviewAlbumDocument = document; '
                      'window.reviewAlbumRow = document.querySelector("[data-album-library]").closest("tr"); '
                      'window.reviewAlbumScroll = scrollY')
        original_facts = row.locator('td').all_text_contents()[:-1]
        remote.entered.clear()
        remote.release.clear()
        try:
            row.get_by_role('button', name='Save' if desired else 'Unsave', exact=True).click()
            assert remote.entered.wait(10)
            changed = row.get_by_role('button', name='Unsave' if desired else 'Save', exact=True)
            expect(changed).to_be_disabled()
            assert ('MPREb_x' in store.collection.saved_album_ids()) is not desired
            assert page.evaluate('document === window.reviewAlbumDocument && '
                'document.querySelector("[data-album-library]").closest("tr") === window.reviewAlbumRow && '
                'scrollY === window.reviewAlbumScroll')
            assert row.locator('td').all_text_contents()[:-1] == original_facts
            capture(page, evidence / f'album-track-pending-{desired}-{width}.png', full_page=False)
        finally:
            remote.release.set()
        expect(changed).to_be_enabled()
        assert page.evaluate('document === window.reviewAlbumDocument && scrollY === window.reviewAlbumScroll')
        assert ('MPREb_x' in store.collection.saved_album_ids()) is desired
        page.reload()
        expect(row.get_by_role('button', name='Unsave' if desired else 'Save', exact=True)).to_be_enabled()
        results.append({'desired_saved': desired, 'persisted_after_reload': True})
    assert remote.rated == [('PLAUDIO', 'INDIFFERENT'), ('PLAUDIO', 'LIKE')]

    # A lost acknowledgement must keep its original intent, including when a
    # subsequent successful provider read reports the opposite state.
    page.route('**/collection/album-state?*saved=*', lambda route: route.abort())
    remote.lose_reply = True
    row.get_by_role('button', name='Unsave', exact=True).click()
    check = row.get_by_role('button', name='Check library change', exact=True)
    expect(check).to_be_enabled()
    assert len(remote.rated) == 3
    assert 'MPREb_x' in store.collection.saved_album_ids()
    capture(page, evidence / f'album-track-unconfirmed-{width}.png', full_page=False)
    page.reload()
    expect(check).to_be_enabled()
    page.unroute('**/collection/album-state?*saved=*')
    remote.saved = True
    check.click()
    expect(check).to_be_enabled()
    assert len(remote.rated) == 3
    assert 'MPREb_x' in store.collection.saved_album_ids()
    remote.saved = False
    check.click()
    expect(row.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    assert len(remote.rated) == 3
    assert 'MPREb_x' not in store.collection.saved_album_ids()
    assert app['clients'][app['other']].rated == []
    page.reload()
    expect(row.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    capture(page, evidence / f'album-track-readback-confirmed-{width}.png')

    # Follow the same album from its ordinary table to the existing header
    # bookmark and inspect both directions there as well.
    row.get_by_role('link', name='The Album', exact=True).click()
    bookmark = page.locator('.album-release-hero .album-library')
    expect(bookmark).to_have_attribute('aria-pressed', 'false')
    remote.lose_reply = False
    for desired in (True, False):
        bookmark.click()
        expect(bookmark).to_have_attribute('aria-pressed', str(desired).lower())
        expect(bookmark).to_be_enabled()
        assert ('MPREb_x' in store.collection.saved_album_ids()) is desired
    capture(page, evidence / f'album-header-confirmed-{width}.png')
    assert not errors
    (evidence / f'album-review-{width}.json').write_text(json.dumps({
        'entry': 'Setup > Playlists > Mix > song > Albums row > album',
        'dataset': 'Controlled two-account catalog/provider fixture, not the installed library',
        'width': width, 'album_library_sha256': source_hash, 'directions': results,
        'lost_ack_mutation_count': 1, 'opposite_read_did_not_confirm': True,
        'later_desired_read_confirmed_without_replay': True,
        'provider_writes': remote.rated, 'other_account_writes': [], 'page_errors': errors,
    }, indent=2) + '\n')


def test_other_shared_album_controls_use_persisted_ownership(live_artist_app, page, request):
    app = live_artist_app
    store = app['store']
    remote = app['clients'][app['iid']]
    evidence = Path(request.config.getoption('output'))
    evidence.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.goto(app['base'] + '/playlists')
    page.locator('main').get_by_role('link', name='Mix', exact=True).click()
    page.locator('#playlist-track-body a[href^="/track/recording/"]').first.click()
    header_save = page.get_by_role('button', name='Save album to collection', exact=True)
    expect(header_save).to_be_enabled()
    remote.release.clear()
    try:
        header_save.click()
        assert remote.entered.wait(10)
        expect(page.get_by_role('button', name='Saved to collection', exact=True)).to_be_disabled()
        expect(page.get_by_role('table', name='Albums', exact=True)
               .get_by_role('button', name='Unsave', exact=True)).to_be_disabled()
        capture(page, evidence / 'album-track-header-pending.png')
    finally:
        remote.release.set()
    expect(page.locator('.track-album-status')).to_be_visible()
    expect(page.locator('.track-album-status')).to_have_text('Saved to collection')
    assert 'MPREb_x' in store.collection.saved_album_ids()
    page.locator('.topbar a[href="/artists"]').click()
    page.locator('main').get_by_role('link', name='Artist X', exact=True).first.click()
    artist_unsave = page.get_by_role('button', name='Unsave', exact=True)
    expect(artist_unsave).to_be_enabled()
    capture(page, evidence / 'album-artist-before.png')
    with page.expect_response('**/collection/unsave-album') as removal:
        artist_unsave.click()
    (evidence / 'album-artist-removal.json').write_text(json.dumps({
        'status': removal.value.status, 'response': removal.value.json(),
        'provider_writes': remote.rated, 'owners': store.collection.saved_album_owners('MPREb_x'),
    }, indent=2) + '\n')
    expect(page.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    page.reload()
    expect(page.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    page.get_by_role('button', name='Save', exact=True).click()
    expect(page.get_by_role('button', name='Unsave', exact=True)).to_be_enabled()
    page.locator('.topbar a[href="/albums"]').click()
    page.get_by_role('link', name='Saved in YouTube', exact=True).click()
    saved_row = page.locator('main tbody tr').filter(has=page.get_by_role('link', name='The Album', exact=True))
    expect(saved_row.get_by_role('button', name='Unsave', exact=True)).to_be_enabled()
    page.evaluate('window.savedAlbumDocument = document')
    saved_row.get_by_role('button', name='Unsave', exact=True).click()
    expect(saved_row.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    assert page.evaluate('document === window.savedAlbumDocument')
    assert 'MPREb_x' not in store.collection.saved_album_ids()
    capture(page, evidence / 'album-saved-index-after-unsave.png')

    store.discovery.upsert_discovered_album('MPREb_x', 'Artist X', 'The Album', '2001', None, 1)
    page.get_by_role('button', name='Tools', exact=True).click()
    discovery_link = page.get_by_role('link', name='Discovery pools', exact=True)
    expect(discovery_link).to_be_visible()
    capture(page, evidence / 'album-discovery-entry.png', full_page=False)
    discovery_link.click()
    page.get_by_role('button', name='Albums (1)', exact=True).click()
    discovery = page.get_by_role('table', name='Discovery albums', exact=True)
    discovery_row = discovery.locator('tbody tr').filter(has_text='The Album')
    expect(discovery_row.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    discovery_row.get_by_role('button', name='Save', exact=True).click()
    expect(discovery_row.get_by_role('button', name='Unsave', exact=True)).to_be_enabled()
    assert 'MPREb_x' in store.collection.saved_album_ids()
    capture(page, evidence / 'album-discovery-saved.png')
    page.reload()
    page.get_by_role('button', name='Albums (1)', exact=True).click()
    capture(page, evidence / 'album-discovery-reloaded.png')
    (evidence / 'album-discovery-persistence.json').write_text(json.dumps({
        'entry': 'Playlists > song > Track header, Artists > Artist > Albums, '
                 'Albums > Saved in YouTube, Tools > Discovery pools > Albums',
        'dataset': 'Controlled two-account catalog/provider fixture; real app routes and ownership persistence',
        'width': 1440, 'saved_ids_after_reload': sorted(store.collection.saved_album_ids()),
        'saved_owners_after_reload': store.collection.saved_album_owners('MPREb_x'),
        'provider_saved_after_reload': remote.saved,
        'visible_save_buttons': discovery_row.get_by_role('button', name='Save', exact=True).count(),
        'visible_unsave_buttons': discovery_row.get_by_role('button', name='Unsave', exact=True).count(),
        'provider_writes': remote.rated, 'other_account_writes': app['clients'][app['other']].rated,
        'album_library_sha256': sha256(Path('src/yt_playlist/web/static/album-library.js').read_bytes()).hexdigest(),
    }, indent=2) + '\n')
    expect(discovery_row).to_have_count(1)
    expect(discovery_row.get_by_role('button', name='Unsave', exact=True)).to_be_enabled()
    page.evaluate('window.discoveryAlbumDocument = document; window.discoveryAlbumScroll = scrollY')
    remote.entered.clear()
    remote.release.clear()
    try:
        discovery_row.get_by_role('button', name='Unsave', exact=True).click()
        assert remote.entered.wait(10)
        expect(discovery_row.get_by_role('button', name='Save', exact=True)).to_be_disabled()
        assert 'MPREb_x' in store.collection.saved_album_ids()
        assert page.evaluate('document === window.discoveryAlbumDocument && scrollY === window.discoveryAlbumScroll')
        capture(page, evidence / 'album-discovery-unsave-pending.png', full_page=False)
    finally:
        remote.release.set()
    expect(discovery_row.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    page.reload()
    page.get_by_role('button', name='Albums (1)', exact=True).click()
    expect(discovery_row.get_by_role('button', name='Save', exact=True)).to_be_enabled()
    assert 'MPREb_x' not in store.collection.saved_album_ids()
    assert app['clients'][app['other']].rated == []
    capture(page, evidence / 'album-discovery-unsaved-reloaded.png')
    (evidence / 'album-other-entries.json').write_text(json.dumps({
        'entries': ['Track header', 'Artists > Artist > Albums', 'Albums > Saved in YouTube',
                    'Tools > Discovery pools > Albums'],
        'dataset': 'Controlled two-account catalog/provider fixture',
        'saved_ids': sorted(store.collection.saved_album_ids()), 'provider_writes': remote.rated,
    }, indent=2) + '\n')
