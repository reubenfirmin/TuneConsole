"""Metadata comparisons stay accessible through ordinary navigation and edits."""
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.test_song_actions_browser import song_app  # noqa: F401
from tests.metadata_provenance_support import provider_result


@pytest.mark.parametrize('width', [1280])
def test_metadata_sources_follow_displayed_values_after_edit(song_app, page, request, width):
    store = song_app['store']
    entry = store.tracks.track_ids_for_videos(['owned-song'])['owned-song']
    mbid = '27b481a7-0d7d-45ee-a8ff-d03a778e40ea'
    provider_result(store, entry, 'musicbrainz', {'year': '2001', 'genre': 'Electronic',
                                                'mb_recording_id': mbid}, now=10)
    provider_result(store, entry, 'deezer', {'year': '1997', 'bpm': 126.8}, now=11)
    provider_result(store, entry, 'itunes', {'year': '1997'}, now=12)
    store.metadata_choices.select(entry, 'bpm', 126.8, 'deezer', now=11)
    store.metadata_choices.select_fields(entry, {'mb_year': '2001', 'genre': 'Electronic'}, 'musicbrainz', now=10)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': width, 'height': 1000})
    page.goto(f"{song_app['base']}/playlist/{song_app['source']}")
    page.locator('tr[data-vid="owned-song"] a.ptitle').click()
    expect(page.get_by_role('heading', name='Owned Song', exact=True)).to_be_visible()
    toggle = page.get_by_text('Sources and musical character', exact=True)
    table = page.get_by_role('table', name='Metadata sources', exact=True)
    expect(toggle).to_be_visible()
    expect(table).to_be_hidden()
    expect(page.locator('.track-metadata')).to_contain_text('127 BPM')
    expect(page.locator('#track-variants')).to_be_visible()
    toggle.click()
    expect(table).to_be_visible()
    expect(page.locator('[data-musical-signal="tempo"] dd')).to_have_text('—')
    tempo = table.locator('[data-metadata-field="bpm"]')
    expect(tempo.locator('td').first).to_contain_text('127 BPM')
    expect(tempo.locator('small').first).to_have_text('126.8 BPM')
    expect(tempo.locator('td').last).to_have_text('—')
    expect(table).not_to_contain_text('Selection ')
    expect(table).not_to_contain_text(' UTC')
    expect(table).not_to_contain_text(mbid)
    year = table.locator('[data-metadata-field="mb_year"]')
    expect(year.locator('td').nth(0)).to_have_text('2001')
    expect(year.locator('td').nth(1)).to_contain_text('MusicBrainz')
    expect(year.get_by_role('link', name='Recording')).to_have_attribute('href', f'https://musicbrainz.org/recording/{mbid}')
    expect(year.locator('.metadata-offer-value')).to_have_text('1997')
    expect(year.locator('td').nth(2)).to_contain_text('1997')
    expect(year.locator('td').nth(2)).to_contain_text('Deezer')
    expect(year.locator('td').nth(2)).to_contain_text('iTunes')
    assert table.evaluate('node => node.scrollWidth <= node.clientWidth')
    page.get_by_role('button', name='Edit metadata', exact=True).click()
    dialog = page.get_by_role('dialog', name='Edit Metadata', exact=True)
    dialog.get_by_label('Year', exact=True).fill('1995')
    dialog.get_by_role('button', name='Save changes', exact=True).click()
    expect(dialog).not_to_be_visible()
    expect(page.locator('.track-metadata')).to_contain_text('1995')
    toggle.click()
    expect(year.locator('td').nth(0)).to_have_text('1995')
    expect(table).not_to_contain_text('Choice ')
    expect(year.locator('td').nth(1)).to_contain_text('Your edit')
    expect(year.locator('td').nth(2)).to_contain_text('2001')
    expect(year.locator('td').nth(2)).to_contain_text('1997')
    year.scroll_into_view_if_needed()
    page.screenshot(path=Path(request.config.getoption('output')) / f'metadata-sources-edit-{width}.png')
    assert not errors, errors
