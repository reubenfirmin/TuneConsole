"""Retain existing findings through the production artist-update entry points."""
import json

import pytest

from tests.rec.test_recurring_retention import report  # noqa: F401
from tests.test_catalog_artist_grooming import clients
from tests.test_catalog_song_versions import official
from yt_playlist.rec import catalog_artist_grooming, recurring_choice_display, recurring_choices


@pytest.mark.parametrize('entry', ['track_refresh', 'album_refresh', 'catalog_worker'])
def test_artist_update_keeps_completed_patterns(report, record_property, entry):
    store, now, saved = report
    expired = now + 2 * 86400
    visible = recurring_choice_display.view(store, expired)
    assert visible['sources']

    if entry == 'track_refresh':
        store.tracks.upsert_track('retention-video', 'A song', 'Retention artist', None, 200, True)
        previous = store.artists.repository.provisional_id('Retention artist')
        target = store.artists.ensure_artist('Retention artist', provider='youtube',
                                            provider_id='retention-channel')
        assert previous != target
        store.tracks.upsert_track('retention-video', 'A song', 'Retention artist', None, 200, True,
                                  video_type='MUSIC_VIDEO_TYPE_ATV',
                                  artist_browse_id='retention-channel')
    elif entry == 'album_refresh':
        store.albums.observe('retention-release', title='A release', artist='Retention artist')
        previous = store.artists.repository.provisional_id('Retention artist')
        target = store.artists.ensure_artist('Retention artist', provider='youtube',
                                            provider_id='retention-channel')
        assert previous != target
        store.albums.observe('retention-release', title='A release', artist='Retention artist',
                             credits=[{'name': 'Retention artist', 'id': 'retention-channel'}])
    else:
        official(store, 'retention-one', 'Song (Mixed)', artist_id='artist-one')
        official(store, 'retention-two', 'Song', artist_id='artist-two')
        first = store.artists.repository.provider_id('youtube', 'artist-one')
        second = store.artists.repository.provider_id('youtube', 'artist-two')
        assert first != second
        assert catalog_artist_grooming.run_one(store, now, clients())
        target = store.artists.repository.provider_id('youtube', 'artist-one')
        assert target == store.artists.repository.provider_id('youtube', 'artist-two')
        previous = first if first != target else second

    assert store.artists.resolve(previous) == target
    assert recurring_choices.publication(store) == saved
    assert recurring_choice_display.view(store, expired) == visible
    record_property('retention_entry_point', json.dumps({
        'entry': entry, 'previous_artist': previous, 'resolved_artist': target,
        'publication_id': saved['id'], 'publication_unchanged': True,
        'expired_display_unchanged': True,
        'provider': 'controlled shared channel' if entry == 'catalog_worker' else 'delivered metadata',
    }))
