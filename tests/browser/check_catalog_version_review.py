"""Opt-in independent review of cross-release Versions and Mix Tape consumers.

Catalog and playlist data are private controlled fixtures. Candidate availability,
the ordering recipe and earned Home access are controlled; the ordinary groomer,
version policy, rendered pages and generated-playlist save remain production code.
This does not replace acceptance against the named actual-library recordings.
"""
from contextlib import closing
import json
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.browser.test_song_actions_browser import song_app  # noqa: F401
from tests.home_fixture_support import returning_listener
from yt_playlist.core.store import Store
from yt_playlist.rec import home_cards, recipes
from yt_playlist.repos import catalog_grooming
from yt_playlist.util.version_policy import VersionSelection


def _settle(page):
    page.evaluate('''() => Promise.all(document.getAnimations().filter(animation =>
        Number.isFinite(animation.effect.getTiming().iterations))
        .map(animation => animation.finished.catch(() => {})))''')


@pytest.mark.parametrize('width', [1440, 1920])
def test_cross_release_versions_discovery_preview_save_and_reload(
        song_app, page, monkeypatch, request, unlocked_home_controls, width):
    store = song_app['store']
    output = Path(request.config.getoption('output'))
    page.set_viewport_size({'width': width, 'height': 1080})
    # These provider identifiers are fixture evidence, not acquired identities.
    inputs = [
        ('review-columbia-original', 'Oasis', 'UC-review-oasis', 'Definitely Maybe', 378),
        ('review-columbia-remaster', 'Oasis', 'UC-review-oasis',
         'Definitely Maybe (Deluxe Edition Remastered)', 377),
        ('review-columbia-unrelated', 'Another band', 'UC-review-another-band',
         'Another album', 378),
    ]
    tracks = []
    for video, artist, artist_id, album, duration in inputs:
        source = store.tracks.upsert_track(video, 'Columbia', artist, album, duration,
            True, library=True, album_browse_id='release-' + video,
            artist_browse_id=artist_id, video_type='MUSIC_VIDEO_TYPE_ATV',
            thumbnail='/static/road-trip-hero.png')
        subject = store.tracks.catalog_subject(source)
        tracks.append({'video_id': video, 'recording_id': subject['recording_id'],
                       'key': subject['identity_key'], 'title': 'Columbia', 'artist': artist,
                       'album': album, 'duration': duration,
                       'thumbnail': '/static/road-trip-hero.png'})
    # Ingesting a second exact display-name collision gives both recordings
    # their stable disambiguated keys. Read the completed input as Home does.
    for track in tracks:
        track['key'] = store.tracks.recording_detail(track['recording_id'])['identity_key']
    assert len({track['recording_id'] for track in tracks}) == 3
    store.playlists.set_playlist_tracks(song_app['source'], [
        store.tracks.track_ids_for_videos([track['video_id']])[track['video_id']]
        for track in tracks])
    original_playlist = [tuple(row) for row in store.conn.execute('''
        SELECT position,recording_id,track_source_id FROM playlist_items
        WHERE playlist_id=? ORDER BY position''', (song_app['source'],))]
    identities_before = [tuple(row) for row in store.conn.execute('''
        SELECT id,recording_id,video_id FROM track_sources
        WHERE video_id LIKE 'review-columbia-%' ORDER BY id''')]
    returning_listener(store, 'mixes', now=100)
    store.settings.set_setting('last_sync_at', '100')
    store.settings.set_setting('onboard_dismissed', '1')
    monkeypatch.setattr(recipes, 'roll_recipe', lambda *args, **kwargs: {
        'facets': {}, 'journey': 'shuffle', 'dj': {'seed': 1}})

    def offered(service, request):
        # Offer both versions and the contrasting same-title recording to the
        # real final selection consumer on every ordinary Home request.
        proto = home_cards._carded(service.store, 'comfort', 'Comfort listening',
                                   [dict(track) for track in tracks], now=request.now)
        return home_cards.CardsResult([proto], [{'proto': proto, 'pool': None}],
            None, None, [], [], home_cards._epoch(service.store, 'cards'), None)

    monkeypatch.setattr(home_cards.HomeCards, 'cards', offered)
    page.goto(song_app['base'] + '/playlists')
    page.get_by_role('link', name='Source mix', exact=True).click()
    rows = page.locator('tr.srow')
    expect(rows).to_have_count(3)
    rows.first.get_by_role('link', name='Columbia', exact=True).click()
    variants = page.get_by_role('region', name='Versions')
    expect(variants.locator('tbody tr')).to_have_count(1)
    _settle(page)
    page.screenshot(path=output / f'columbia-before-groom-{width}.png', full_page=True)

    # Run a complete ordinary bounded cycle on the fixture, without calling the
    # relationship writer directly or altering its checkpoint.
    while catalog_grooming._state(store.conn).get('next_at', 0) <= 100:
        store.tracks.groom_catalog_batch(100)
    policy = store.tracks.version_policy()
    selection = VersionSelection(policy, existing=[tracks[0]['key']])
    diagnosis = {
        'state': catalog_grooming._state(store.conn), 'policy': policy,
        'proposals': catalog_grooming._official_album_track_groups(
            store.conn, [track['recording_id'] for track in tracks]),
        'sources': [dict(row) for row in store.conn.execute('''
            SELECT id,recording_id,orig_title,orig_artist,album,video_type,available,
                   artist_browse_id,album_browse_id FROM track_sources
            WHERE video_id LIKE 'review-columbia-%' ORDER BY id''')],
        'credits': [dict(row) for row in store.conn.execute('SELECT * FROM entry_artists')],
    }
    (output / f'columbia-groom-inputs-{width}.json').write_text(
        json.dumps(diagnosis, indent=2, default=lambda value: sorted(value)))
    assert not selection.permits(tracks[1]['key']), diagnosis
    assert selection.permits(tracks[2]['key'])
    page.reload()
    expect(variants.locator('tbody tr')).to_have_count(2)
    expect(variants.get_by_text('6:18', exact=True)).to_be_visible()
    expect(variants.get_by_text('6:17', exact=True)).to_be_visible()
    expect(variants.get_by_text('Another band', exact=True)).to_have_count(0)
    _settle(page)
    page.screenshot(path=output / f'columbia-versions-{width}.png', full_page=True)
    # Follow the peer row and check the album belongs to that displayed record.
    variants.locator('tbody tr').nth(1).get_by_role('link', name='Columbia', exact=True).click()
    expect(page.locator('.track-album').get_by_role('link',
        name='Definitely Maybe (Deluxe Edition Remastered)', exact=True)).to_be_visible()
    expect(page.get_by_role('region', name='Versions').locator('tbody tr')).to_have_count(2)

    page.get_by_role('link', name='Home', exact=True).click()
    page.get_by_role('tab', name='Mix tapes', exact=True).click()
    card = page.locator('#home-mode-cards > .gen-card').first
    expect(card).to_be_visible()
    offered = card.locator('[data-tracks]').evaluate('el => JSON.parse(el.dataset.tracks)')
    assert len(offered) == 2
    assert sum(track['artist'] == 'Oasis' for track in offered) == 1
    assert sum(track['artist'] == 'Another band' for track in offered) == 1
    _settle(page)
    page.screenshot(path=output / f'columbia-mix-board-{width}.png', full_page=True)
    card.locator('.gen-poster-cell').first.click()
    expect(card.locator('.gen-focus')).to_be_visible()
    _settle(page)
    page.screenshot(path=output / f'columbia-mix-preview-{width}.png', full_page=True)
    with page.expect_response('**/home/generate') as saved:
        card.get_by_role('button', name='Save and play this mix', exact=True).click()
    response = saved.value.json()
    assert response['added'] == 2, response
    playlist = int(response['playlist_url'].rsplit('/', 1)[1])
    saved_rows = [dict(row) for row in store.conn.execute('''
        SELECT recording_id,track_source_id FROM playlist_items
        WHERE playlist_id=? ORDER BY position''', (playlist,))]
    assert len(saved_rows) == 2
    assert len({row['recording_id'] for row in saved_rows} & {
        tracks[0]['recording_id'], tracks[1]['recording_id']}) == 1
    assert tracks[2]['recording_id'] in {row['recording_id'] for row in saved_rows}
    assert [tuple(row) for row in store.conn.execute('''
        SELECT position,recording_id,track_source_id FROM playlist_items
        WHERE playlist_id=? ORDER BY position''', (song_app['source'],))] == original_playlist
    assert [tuple(row) for row in store.conn.execute('''
        SELECT id,recording_id,video_id FROM track_sources
        WHERE video_id LIKE 'review-columbia-%' ORDER BY id''')] == identities_before
    with closing(Store(store._db_path).conn) as restarted:
        from yt_playlist.repos.recording_relationships import policy as read_policy
        persisted = VersionSelection(read_policy(restarted), existing=[tracks[0]['key']])
        assert not persisted.permits(tracks[1]['key'])
        assert persisted.permits(tracks[2]['key'])
    (output / f'columbia-browser-outcomes-{width}.json').write_text(json.dumps({
        'fixture': True, 'controlled': ['candidate availability', 'ordering recipe', 'earned Home access'],
        'input_recordings': tracks, 'rendered_mix': offered, 'save_response': response,
        'saved_rows': saved_rows, 'source_playlist_preserved': True,
        'recording_and_source_ids_preserved': True, 'restart_policy_retained': True,
    }, indent=2))
