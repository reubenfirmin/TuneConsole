"""Track artwork falls back once and hides only images that cannot load."""
from pathlib import Path
import json

import pytest
from playwright.sync_api import expect


@pytest.mark.parametrize('width', [1280])
@pytest.mark.parametrize('outcome', ['primary', 'fallback', 'both-fail', 'same-fallback'])
def test_track_artwork_loading(live_app, store, page, request, width, outcome):
    fallback = 'https://art.googleusercontent.com/cover=w120-h120'
    primary = fallback.replace('w120-h120', 'w800-h800')
    if outcome == 'same-fallback':
        primary = fallback = 'https://art.googleusercontent.com/missing-cover.jpg'
    store.tracks.upsert_track('artwork-control', 'Artwork control', 'Fixture artist', 'Album', 180,
                             thumbnail=fallback)
    requests, errors = [], []
    image = (Path(__file__).resolve().parents[2] /
             'src/yt_playlist/web/static/nag/identities.webp').read_bytes()

    def artwork(route):
        requests.append(route.request.url)
        success = (outcome == 'primary' and route.request.url == primary or
                   outcome == 'fallback' and route.request.url == fallback)
        if success:
            route.fulfill(content_type='image/webp', body=image)
        else:
            route.abort()

    page.route('https://art.googleusercontent.com/**', artwork)
    page.add_init_script('''
      window.trackArtworkResults = [];
      window.trackThumbnailResults = [];
      for (const type of ['load', 'error']) {
        document.addEventListener(type, event => {
          const image = event.target;
          if (!(image instanceof HTMLImageElement)) return;
          const result = {url: image.currentSrc || image.src, outcome: type};
          if (image.matches('.track-detail-art')) {
            window.trackArtworkResults.push(result);
          } else if (result.url.startsWith('https://art.googleusercontent.com/')) {
            window.trackThumbnailResults.push({...result,
              video_id: image.closest('tr')?.dataset.vid || null,
              kind: image.closest('[data-thumbnail-kind]')?.dataset.thumbnailKind || null});
          }
        }, true);
      }
    ''')
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.set_viewport_size({'width': width, 'height': 900})
    page.goto(live_app + '/track/artwork-control')
    art = page.locator('.track-detail-art')
    if outcome in ('primary', 'fallback'):
        expect(art).to_be_visible()
        page.wait_for_function("document.querySelector('.track-detail-art').naturalWidth > 0")
        expect(art).to_have_attribute('src', primary if outcome == 'primary' else fallback)
    else:
        expect(art).to_have_css('visibility', 'hidden')
        assert art.evaluate('el => el.complete && el.naturalWidth === 0')
    # Observe the hero itself: the Versions table legitimately requests its own
    # smaller thumbnail, sometimes sharing the hero's fallback request.
    expected = [primary, fallback] if outcome in ('fallback', 'both-fail') else [primary]
    hero_results = page.evaluate('window.trackArtworkResults')
    assert [result['url'] for result in hero_results] == expected
    assert [result['outcome'] for result in hero_results] == {
        'primary': ['load'], 'fallback': ['error', 'load'],
        'both-fail': ['error', 'error'], 'same-fallback': ['error'],
    }[outcome]
    variant = page.get_by_role('table', name='Versions').locator('tr[data-vid="artwork-control"]')
    if outcome == 'fallback':
        expect(variant.locator('img.pl-thumb')).to_have_attribute('src', fallback)
    else:
        expect(variant.locator('img.pl-thumb')).to_have_count(0)
        expect(variant.locator('.entity-thumbnail-placeholder')).to_be_visible()
    thumbnail_results = page.evaluate('window.trackThumbnailResults')
    assert any(result['video_id'] == 'artwork-control' and result['kind'] == 'track'
               for result in thumbnail_results)
    thumbnail_urls = [result['url'] for result in thumbnail_results]
    assert set(thumbnail_urls) == {fallback}
    assert set(requests) == set(expected) | set(thumbnail_urls)
    assert len(requests) <= len(expected) + len(thumbnail_urls)
    assert not errors, errors
    expect(page.get_by_role('heading', name='Artwork control', exact=True)).to_be_visible()
    expect(page.locator('.track-detail-actions').get_by_role('button', name='Play', exact=True)).to_be_visible()
    expect(page.get_by_role('heading', name='Listening history', exact=True)).to_be_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    report = Path(request.config.getoption('output'))
    report.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=report / f'track-artwork-{outcome}-{width}.png', full_page=True)
    (report / f'track-artwork-{outcome}-{width}.json').write_text(json.dumps({
        'hero_results': hero_results, 'requests': requests, 'thumbnail_results': thumbnail_results,
    }, indent=2))
