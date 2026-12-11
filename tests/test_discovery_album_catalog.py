"""Discovery intake retains album totals without a page-time provider request."""
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from yt_playlist.composition.discovery_composition import catalog


def test_background_intake_backfills_old_fetches_and_keeps_unavailable_totals_unknown(store, monkeypatch):
    responses = {
        'full': {'title': 'Complete album', 'trackCount': 2, 'tracks': [
            {'videoId': 'first', 'title': 'First'}, {'videoId': 'second', 'title': 'Second'}]},
        'partial': {'title': 'Partial album', 'trackCount': 9, 'continuations': ['more'],
                    'tracks': [{'videoId': 'third', 'title': 'Third'}]},
        'total-only': {'title': 'Total only', 'trackCount': 7, 'tracks': []},
        'unavailable': {'title': 'Unavailable', 'tracks': []},
    }
    for browse, data in responses.items():
        store.discovery.upsert_discovered_album(browse, 'Artist', data['title'], None, None, 1000)
        store.discovery.remember_album_fetch(browse)
    # An old album-origin membership must not conceal the missing catalog either.
    store.discovery.upsert_discovered_track('third|artist', 'third', 'Third', 'Artist', 'Partial album',
        None, None, None, 'partial', 1000)
    client = Mock(spec_set=['get_album'])
    client.get_album.side_effect = responses.__getitem__
    monkeypatch.setattr('yt_playlist.composition.discovery_composition.embedding_vectors.build_discovered_content_vectors',
                        Mock())
    command = catalog(SimpleNamespace(store=store, client_provider=lambda: {1: client}, now_fn=lambda: 1000,
                                      logger=Mock()))
    before = store.discovery.get_discovered_albums()
    assert not any(row['catalog_fetched'] for row in before)
    for _ in range(2):
        previous = client.get_album.call_count
        command.populate(1000, budget=2)
        assert client.get_album.call_count - previous == 2
    assert {entry.args[0] for entry in client.get_album.call_args_list} == set(responses)
    assert all(row['catalog_fetched'] for row in store.discovery.get_discovered_albums())
    command.populate(1000, budget=2)
    assert client.get_album.call_count == 4
    rows = {row['browse_id']: row for row in store.discovery.discovery_album_view(1000, gc_days=30)}
    assert {browse: row['song_count'] for browse, row in rows.items()} == {
        'full': 2, 'partial': 9, 'total-only': 7, 'unavailable': None}
    assert store.collection.has_published_album_tracklist('full')
    assert not any(store.collection.has_published_album_tracklist(browse)
                   for browse in ('partial', 'total-only', 'unavailable'))
    assert not store.rec_query.library_keys()


def test_failed_or_empty_catalog_response_is_not_marked_as_retained(store, monkeypatch):
    store.discovery.upsert_discovered_album('retry', 'Artist', 'Retry album', None, None, 1000)
    client = Mock(spec_set=['get_album'])
    client.get_album.side_effect = [OSError('unavailable'), {}, {'title': 'Retry album', 'trackCount': 11}]
    monkeypatch.setattr('yt_playlist.composition.discovery_composition.embedding_vectors.build_discovered_content_vectors',
                        Mock())
    command = catalog(SimpleNamespace(store=store, client_provider=lambda: {1: client}, now_fn=lambda: 1000,
                                      logger=Mock()))
    for _ in range(2):
        command.populate(1000)
        assert not store.discovery.get_discovered_albums()[0]['catalog_fetched']
        assert not store.discovery.fetched_albums(['retry'])
    command.populate(1000)
    assert store.discovery.discovery_album_view(1000, gc_days=30)[0]['song_count'] == 11
    command.populate(1000)
    assert client.get_album.call_args_list == [call('retry')] * 3


@pytest.mark.parametrize('failure', ('empty', 'error'))
def test_failed_albums_do_not_starve_later_album_count_backfill(store, monkeypatch, failure):
    for index in range(5):
        store.discovery.upsert_discovered_album(
            f'album-{index}', 'Artist', f'Album {index}', None, None, 1000)
    album_ids = sorted(row['browse_id'] for row in store.discovery.get_discovered_albums())
    blocked = set(album_ids[:4])
    available = album_ids[4]

    client = Mock(spec_set=['get_album'])
    def response(browse):
        if browse in blocked:
            if failure == 'error':
                raise OSError('unavailable')
            return None
        return {'title': 'Available album', 'trackCount': 12}

    client.get_album.side_effect = response
    monkeypatch.setattr('yt_playlist.composition.discovery_composition.embedding_vectors.build_discovered_content_vectors',
                        Mock())
    ctx = SimpleNamespace(store=store, client_provider=lambda: {1: client}, now_fn=lambda: 1000,
                          logger=Mock())

    # Production obtains the command through composition again on every tick.
    catalog(ctx).populate(1000, budget=4)
    assert client.get_album.call_count == 4
    assert {entry.args[0] for entry in client.get_album.call_args_list} == blocked
    catalog(ctx).populate(1000, budget=4)
    assert client.get_album.call_count == 8

    assert call(available) in client.get_album.call_args_list
    rows = {row['browse_id']: row for row in store.discovery.discovery_album_view(1000, gc_days=30)}
    assert rows[available]['song_count'] == 12
    catalog(ctx).populate(1000, budget=4)
    assert client.get_album.call_count == 12
    assert client.get_album.call_args_list.count(call(available)) == 1
    assert all(client.get_album.call_args_list.count(call(browse)) >= 2 for browse in blocked)
