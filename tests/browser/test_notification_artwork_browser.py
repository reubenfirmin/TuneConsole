"""Render every production notification state with its actual bundled images."""
import json
import socket
from types import SimpleNamespace

from fastapi import Request
from fastapi.responses import HTMLResponse
import pytest
import uvicorn
from playwright.sync_api import expect

from tests.live_server import LiveServer
from yt_playlist.rec.actions import take_action
from yt_playlist.web.app import create_app


pytestmark = pytest.mark.browser


@pytest.mark.parametrize('covers', ['missing', 'cached', 'broken'])
def test_notification_artwork_displays_for_every_card_and_state(store, page, monkeypatch, covers):
    app = create_app(store, dict, background_work=False)
    store.rec_proposals.put_proposals('cleanup', {
        'count': 2,
        'thumbnails': [] if covers == 'missing' else (
            ['/static/nag/trends.png', '/static/nag/takeout.png'] if covers == 'cached'
            else ['/missing-notification-cover.png', '/also-missing-notification-cover.png']),
    }, now=1000)
    monkeypatch.setattr(store.actions, 'playlist_deletions', lambda status: [SimpleNamespace(
        id=17, kind='delete_playlist', status='delete_pending', params_json='{}', undo_json=json.dumps({'deletions': [{
            'title': 'Old playlist', 'phase': 'failed', 'confirmed_present': True,
        }]}))])
    # Production partials and action decisions; the gallery only makes all
    # otherwise mutually exclusive notification states available for inspection.
    template = app.state.ctx.templates.env.from_string('''<!doctype html>
      <html><head><title>Notification artwork check</title>
      <link rel="stylesheet" href="/static/app-styles.css"></head>
      <body><main style="max-width:1200px; margin:32px auto">
        {% include '_partials/alerts.html' %}
        <section class="alerts">
        {% for status in ('queued', 'running', 'done', 'failed') %}
          {% with job={'status':status,'report':{'playlists_failed':0}} %}
            {% include '_partials/spotify_library_notice.html' %}
          {% endwith %}
        {% endfor %}
        </section>
        {% include '_partials/takeout_nag.html' %}
      </main></body></html>''')

    @app.get('/notification-artwork-check', response_class=HTMLResponse)
    def gallery(request: Request):
        return template.render(request=request, actions=take_action(store, 1000, {1: 'Main account'}),
            show_intro=True, show_lastfm_nudge=True, show_identities_nudge=True,
            show_acoustid_nudge=True, show_backend_update=True, show_takeout_nag=True,
            backend_update={'kind': 'source', 'latest': '0.2.0', 'current': '0.1.0', 'command': 'Update'},
            recap={'month': '2026-11', 'month_name': 'November'},
            spotify_library_job={'status': 'interrupted'})

    page.set_viewport_size({'width': 1440, 'height': 1000})
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
        with LiveServer(server, sockets=[sock]):
            page.goto(f'http://127.0.0.1:{port}/notification-artwork-check')
            cards = page.locator('.alert-card')
            expect(cards).to_have_count(15)
            for card in cards.all():
                card.scroll_into_view_if_needed()
                expect(card.locator('.alert-cover')).to_be_visible()
                assert card.locator('.alert-cover img').count() >= 1
                card.locator('.alert-cover img').evaluate_all('''async images => {
                  await Promise.all(images.map(image => image.decode()));
                }''')
                assert card.locator('.alert-cover img').evaluate_all('''images => images.every(image =>
                  image.complete && image.naturalWidth > 0 && image.naturalHeight > 0 &&
                  image.getBoundingClientRect().width > 0 && image.getBoundingClientRect().height > 0)''')
            retries = page.get_by_role('link', name='Retry import')
            expect(retries).to_have_count(2)
            for retry in retries.all():
                expect(retry).to_have_attribute('href', '/setup?tab=import&source=spotify-library')
            expect(page.get_by_role('link', name='Set up AcoustID')).to_have_attribute(
                'href', '/setup?tab=enrichment#setup-acoustid')
            cleanup = cards.filter(has_text='Playlist cleanups')
            if covers == 'broken':
                assert cleanup.locator('img').evaluate_all('''images => images.every(image =>
                  image.src.endsWith('/static/nag/spotify-import.png'))''')
            elif covers == 'cached':
                expect(cleanup.locator('.alert-cover-2 img')).to_have_count(2)
            page.screenshot(path=f'/tmp/tuneconsole-1943-notification-artwork-{covers}.png', full_page=True)
