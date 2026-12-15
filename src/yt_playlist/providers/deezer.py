"""Expose Deezer's verified recording facts to the enrichment registry."""
from yt_playlist.integrations.deezer import DeezerIAO
from yt_playlist.providers import descriptive_tags
from yt_playlist.providers.base import EnrichmentResult, IAOProvider

name = 'deezer'
_iao = DeezerIAO()
_provider = IAOProvider(lambda: _iao)
access, available, tripped = _provider.access, _provider.available, _provider.tripped


def lookup(title, artist, *, duration=None, isrc=None, store=None):
    with access(store):
        return _iao.lookup(title, artist, duration=duration, isrc=isrc)


def probe(track, store=None) -> EnrichmentResult:
    with access(store):
        facts = _iao.lookup(track['title'], track['artist'], duration=track.get('duration_s'),
                            isrc=track.get('isrc'))
    fields = {key: facts[key] for key in ('bpm', 'popularity', 'gain', 'label', 'art',
              'year', 'artist_credits') if facts.get(key) is not None}
    observations = []
    single = facts.get('genre_release')
    if facts.get('release_genres'):
        record_type = (single['record_type'] if single and single['release_id'] == facts['release_id']
                       else facts.get('release_record_type'))
        descriptive_tags.retain(observations, scope='release', entity_id=facts['release_id'],
            tags=facts['release_genres'], source_path='album:genres',
            match_evidence={'method': 'verified_track', 'track_id': facts['matched_track_id'],
                            'input_title': track['title'], 'input_artist': track['artist'],
                            'title_artist_match': True,
                            'genre_basis': single['genre_basis'] if single and
                                single['release_id'] == facts['release_id'] else None,
                            **({'record_type': record_type} if record_type else {}),
                            **({'release_title': single['release_title']} if single and
                               single['release_id'] == facts['release_id'] else {})})
    if single and single['release_id'] != facts.get('release_id'):
        descriptive_tags.retain(observations, scope='release', entity_id=single['release_id'],
            tags=single['tags'], source_path='album:genres',
            match_evidence={'method': 'verified_track', 'track_id': single['track_id'],
                            'input_title': track['title'], 'input_artist': track['artist'],
                            'title_artist_match': True, 'genre_basis': single['genre_basis'],
                            'record_type': single['record_type'], 'release_title': single['release_title']})
    if 'year' in fields:
        fields['year'] = str(fields['year'])
    return EnrichmentResult(name, fields, tuple(observations),
                            genre_tags=tuple(tag['name'] for tag in single['tags']
                                             if isinstance(tag.get('name'), str) and tag['name'].strip())
                            if single else ())
