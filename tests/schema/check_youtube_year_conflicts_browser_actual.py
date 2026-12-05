"""Independent existing resolver interaction on the named actual-library source."""
from contextlib import closing
import json

import pytest
from playwright.sync_api import expect

from tests.library_image.fixtures import managed_database, report_file
from tests.schema.check_onboarding_retirement_review_actual import application, navigate
from tests.test_waterfall import FakeProv, _cfg, _run
from yt_playlist.core import updatecheck
from yt_playlist.core.store import Store

pytestmark = pytest.mark.browser


def test_named_youtube_year_through_existing_playlist_and_global_resolvers(page, monkeypatch):
    report = {'controlled': 'Captured exact-release YouTube year and saved external answers replayed'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.clock.install()
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        track = store.tracks.catalog_subject(292)
        assert track['video_id'] == 'bxNGns5bdEw'
        assert store.tracks.get_track_enrichment(track['id'])[1] == '2000'
        saved = store.enrichment_state.enrichment_provider_state(
            track['recording_id'], include_previous=True, entry_id=track['id'])
        years = {name: saved[name]['fields']['year']
                 for name in ('musicbrainz', 'discogs', 'deezer')}
        store.tracks.retain_youtube_year(track['id'], track['video_id'], '2001',
            album_browse_id='MPREb_GZ1yeBMPTow', source_path='get_album.year', now=1800000000.)
        providers = [FakeProv(name, {track['title']: {'year': value}}) for name, value in years.items()]
        _run(store, [track], providers, _cfg(*[(name, True) for name in years]), include_artwork=False)
        containing = store.playlists.playlist_ids_for_video(track['video_id'])
        playlist = next(row for row in store.playlists.get_playlists() if row.id in containing)
        report.update(source=track, years=years, playlist_id=playlist.id, playlist_title=playlist.title)
        with application(store) as url:
            page.goto(url)
            expect(page.locator('.home-dashboard')).to_be_visible(timeout=30000)
            navigate(page, 'Playlists')
            link = page.get_by_role('link', name=playlist.title, exact=True).locator('visible=true').first
            if link.count() == 0:
                page.get_by_role('button', name='Generated playlists', exact=False).click()
            expect(link).to_be_visible()
            link.click()
            expect(page).to_have_url(f'{url}/playlist/{playlist.id}')
            control = page.get_by_role('button', name='Resolve enrichment disagreements', exact=True)
            expect(control).to_be_visible()
            page.clock.run_for(500)
            page.screenshot(path=str(report_file('year-playlist-page.png')), full_page=True)
            control.click()
            modal = page.locator('#conflicts-modal .modal')
            expect(modal).to_be_visible()
            named = modal.locator('.conflict-track').filter(has_text=track['title'])
            expect(named).to_be_visible()
            expect(named.locator(f'input[name="{track["id"]}:year"][value="2001"]')).to_have_count(2)
            expect(named).to_contain_text('youtube')
            page.clock.run_for(500)
            page.screenshot(path=str(report_file('year-playlist-modal.png')))
            report['playlist_options'] = named.inner_text()
            modal.get_by_role('button', name='Cancel', exact=True).click()
            expect(modal).to_be_hidden()
            assert store.tracks.get_track_enrichment(track['id'])[1] == '2000'

            navigate(page, 'Enrichment', tools=True)
            review = page.get_by_role('link', name='Review open conflicts', exact=True).first
            expect(review).to_be_visible()
            page.clock.run_for(500)
            review.click()
            expect(page.get_by_role('heading', name='Enrichment conflicts', exact=True)).to_be_visible()
            section = page.locator('.enrich-conflict').filter(has=page.locator(
                f'form[action^="/enrich/conflicts/{track["id"]}/year?"]'))
            report['pagination'] = []
            while section.count() == 0:
                next_page = page.get_by_role('navigation', name='Enrichment pages', exact=True).get_by_role(
                    'link', name='Next', exact=True)
                expect(next_page).to_be_visible()
                href = next_page.get_attribute('href')
                assert href not in report['pagination'], 'Pagination has not advanced'
                report['pagination'].append(href)
                with page.expect_response(url + href) as response:
                    next_page.click()
                assert response.value.status == 200
                response.value.finished()
                expect(page).to_have_url(url + href)
                page.clock.run_for(500)
                page.wait_for_function('''previous => !document.querySelector(
                    'nav[aria-label="Enrichment pages"] a[href="' + previous + '"]')''', arg=href)
            section.scroll_into_view_if_needed()
            expect(section.get_by_role('radio', name='2000', exact=True)).to_be_checked()
            expect(section).to_contain_text('YouTube Music')
            page.clock.run_for(500)
            page.screenshot(path=str(report_file('year-global-page-before.png')), full_page=True)
            section.screenshot(path=str(report_file('year-global-choice-before.png')))
            section.get_by_role('radio', name='2001', exact=True).check()
            expect(section.locator('[data-save-status]')).to_contain_text('Saved')
            expect(section.get_by_role('radio', name='2001', exact=True)).to_be_checked()
            assert store.tracks.get_track_enrichment(track['id'])[1] == '2001'
            report['selected_year'] = store.tracks.get_track_enrichment(track['id'])[1]
            report['global_saved'] = section.inner_text()
            section.screenshot(path=str(report_file('year-global-choice-saved.png')))
            page.screenshot(path=str(report_file('year-global-page-saved.png')), full_page=True)
            report.update(browser=page.context.browser.version, errors=errors)
            assert errors == []
    report_file('youtube-year-resolver-browser.json').write_text(json.dumps(report, indent=2, default=str))
