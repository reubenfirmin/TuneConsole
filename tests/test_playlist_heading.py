"""Playlist headings and the rename response show the actual saved name."""
from html import unescape
import re
from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('generated', [False, True])
@pytest.mark.parametrize('metadata', [False, True])
@pytest.mark.parametrize('title', [
    'More in your wheelhouse - November 9 2026 #143',
    'Radio Session · 2026-11-09 #2',
    'My "own" mix & favorites',
])
def test_saved_name_survives_rendering_and_rename(store, generated, metadata, title):
    account = store.accounts.upsert_account('Main', None, True)
    pid = store.playlists.upsert_playlist(account, 'PL1', title, 0, 'h', 1)
    if metadata:
        tid = store.tracks.upsert_track('song', 'Song', 'Artist')
        store.tracks.set_track_genre(tid, 'Space Rock')
        store.tracks.set_track_year(tid, '1994')
        store.playlists.set_playlist_tracks(pid, [tid])
    if generated:
        store.playlists.mark_generated_playlist('PL1')
    provider = FakeClient()
    client = TestClient(create_app(store, lambda: {account: provider}, now_fn=lambda: 1),
                        base_url='http://127.0.0.1')
    for response in (client.get(f'/playlist/{pid}'),
                     client.post(f'/playlist/{pid}/rename', data={'title': title})):
        assert response.status_code == 200
        heading = re.search(r'<div id="pl-title"[^>]* data-title="([^"]*)".*?<h1\b[^>]*>(.*?)</h1>',
                            response.text, re.S)
        assert heading is not None
        assert unescape(heading[1]) == title
        recognized = generated and title != 'My "own" mix & favorites'
        expected = title.split(' - November')[0].split(' · 2026')[0] if recognized else title
        if recognized and metadata:
            expected = 'Mostly space rock from the 1990s'
        assert unescape(heading[2].strip()) == expected
        assert ('class="pl-type-badge"' in response.text) == recognized
        assert ('class="pl-version"' in response.text) == recognized
        assert 'class="pl-title-context"' not in response.text
    assert store.playlists.get_playlist(pid).title == title


def test_sparse_track_metadata_does_not_name_the_mix():
    from yt_playlist.web.playlist_heading import title_context

    tracks = [{'genre': 'Space Rock', 'year': 1994}] + [{} for _ in range(5)]
    heading = title_context('From your catalog - November 12 2026 #1',
                            is_generated=True, tracks=tracks)['generated_heading']
    assert heading['name'] == 'From your catalog'


@pytest.mark.parametrize('vibe, vibe_label', [(None, None), ('relax', 'Relax')])
@pytest.mark.parametrize('label', ['Comfort listening', 'Throwback'])
def test_saved_title_with_genres_and_eras_does_not_duplicate_cue(label, vibe, vibe_label):
    from yt_playlist.web.playlist_heading import title_context

    base = f'{label} with space rock and ambient mostly from the 1990s'
    title = f'{base} - {vibe_label} - December 4 2026 #2' if vibe_label else f'{base} - December 4 2026 #2'
    tracks = [{'genre': 'Space Rock', 'year': 1994}] * 4
    result = title_context(title, is_generated=True,
                           recipe={'vibe': vibe} if vibe else {}, tracks=tracks)
    assert result['generated_heading'] == {
        'name': 'Space rock and ambient mostly from the 1990s',
        'kind': label,
        'date': '2026-12-04',
        'date_label': 'December 4, 2026',
        'version': '2',
    }
    assert result['build_vibe_label'] == vibe_label


def test_title_context_prunes_mix_badge_and_leading_with():
    from yt_playlist.web.playlist_heading import title_context

    wheelhouse = title_context(
        'More in your wheelhouse with electronic mostly from the 2000s and 2010s - December 14 2026 #1',
        is_generated=True,
        recipe={},
    )
    assert wheelhouse['generated_heading']['name'] == 'Electronic mostly from the 2000s and 2010s'
    assert wheelhouse['generated_heading']['kind'] == 'More in your wheelhouse'

    era_only = title_context(
        'Throwback from the 1990s - December 14 2026 #1',
        is_generated=True,
        recipe={},
    )
    assert era_only['generated_heading']['name'] == 'From the 1990s'
    assert era_only['generated_heading']['kind'] == 'Throwback'

    cluster = title_context(
        'Indie Rock - From your catalog - December 4 2026 #1',
        is_generated=True,
        recipe={},
    )
    assert cluster['generated_heading']['name'] == 'Indie Rock'
    assert cluster['generated_heading']['kind'] == 'From your catalog'


def test_project_proto_builds_complete_title_from_theme_note():
    from datetime import datetime
    from yt_playlist.rec.home_cards import project_proto

    when = datetime(2026, 12, 4, 12, 0).timestamp()
    rich = project_proto(
        'comfort',
        'Comfort listening',
        [],
        when,
        ['house', 'downtempo'],
        'Favorites you have not reached for lately, with house and downtempo from the 1990s and 2000s.',
        vibe='relax',
    )
    assert rich['name'] == 'Comfort listening with house and downtempo from the 1990s and 2000s - Relax - December 4 2026'

    sparse = project_proto('explore', 'From your catalog', [], when, [], 'Songs you own but hardly ever play.')
    assert sparse['name'] == 'From your catalog - December 4 2026'
