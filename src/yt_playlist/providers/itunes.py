"""Use a verified iTunes song result as broad genre evidence."""

from yt_playlist.integrations.base import AccessState
from yt_playlist.integrations.itunes import ITunesIAO, STOREFRONT
from yt_playlist.providers import descriptive_tags
from yt_playlist.providers.base import EnrichmentResult, IAOProvider

name = 'itunes'
_iao = ITunesIAO()
_provider = IAOProvider(lambda: _iao)
available, tripped = _provider.available, _provider.tripped


def probe(track, store=None):
    title, artist = track.get('title') or '', track.get('artist') or ''
    if not title.strip() or not artist.strip():
        return EnrichmentResult(name, deferred_reason='Waiting for title and artist metadata.')
    song = _iao.lookup(title, artist, album=track.get('album'), duration=track.get('duration_s'),
                       state=AccessState.for_store(store))
    if song is None:
        return EnrichmentResult(name)
    observations = []
    if song.genre:
        descriptive_tags.retain(observations, scope='recording', entity_id=song.id,
            tags=[song.genre], source_path='search:primaryGenreName',
            match_evidence={'method': 'matched_catalog_song', 'song_id': song.id,
                            'storefront': STOREFRONT,
                            'input_title': title, 'input_artist': artist,
                            'input_album': track.get('album'),
                            'input_duration_s': track.get('duration_s'),
                            'returned_title': song.title, 'returned_artist': song.artist,
                            'collection': song.collection,
                            'returned_duration_s': song.duration})
    fields = {'art': song.art} if song.art else {}
    return EnrichmentResult(name, fields, observations=tuple(observations),
                            genre_tags=(song.genre,) if song.genre else ())
