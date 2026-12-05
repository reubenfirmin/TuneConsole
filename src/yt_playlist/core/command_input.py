"""Small script input, projected from the shared recording metadata snapshot.

The Music API also serves diagnostic clients. Its raw catalog rows, alternate
prediction representations and model provenance are not the script contract.
Keep the fields below explicit; adding an API field must not silently add stdin.
"""
import copy
from pathlib import PurePath

from .audio_vibe_contract import INTENSITY_CHANNELS

VERSION = 'tuneconsole.command.v2'


def _fields(value, names):
    return {name: copy.deepcopy(value[name]) for name in names
            if value.get(name) is not None and value[name] != ''}


def _value(value):
    result = _fields(value, ('value', 'kind', 'source', 'unit', 'support'))
    if result.get('kind') == 'unknown':
        result.pop('kind')
    return result


def metadata(snapshot):
    if snapshot is None:
        return None
    if hasattr(snapshot, 'model_dump'):
        snapshot = snapshot.model_dump(mode='json')
    result = _fields(snapshot, ('track_id', 'identity_key', 'title', 'artist', 'year',
                                'duration_seconds', 'artwork', 'href'))
    for name, fields in (
        ('artist_credits', ('position', 'artist_id', 'credit', 'source')),
        ('releases', ('id', 'title', 'artist', 'year', 'thumbnail')),
        ('playlists', ('id', 'title', 'occurrence_id', 'position')),
        ('groups', ('group_id', 'external_key', 'name')),
    ):
        result[name] = [_fields(item, fields) for item in snapshot.get(name, [])]
    identifiers = sorted({item['value'] for item in snapshot.get('identifiers', [])
                          if item.get('scheme') == 'musicbrainz' and item.get('value')})
    if identifiers:
        result['identifiers'] = {'scheme': 'musicbrainz', 'values': identifiers}
    # Recording feedback already combines retained account/YouTube source ratings.
    # Raw ratings and the graduation guard are alternate/internal representations.
    result['feedback'] = [_fields(item, ('kind', 'surface', 'reason', 'scope', 'until', 'created_at'))
                          for item in snapshot.get('feedback', [])
                          if item.get('kind') not in ('rating', 'like_grad')]
    result['genres'] = [_fields(item, ('value', 'kind', 'source'))
                        for item in snapshot.get('genres', []) if item.get('value') is not None]
    result['listening'] = [{'timestamp': item['timestamp'], 'duration_seconds': item.get('duration_seconds')}
                           for item in snapshot.get('listening', {}).get('events', [])]
    for name in ('vibes', 'audio_attributes'):
        values = {key: _value(value) for key, value in snapshot.get(name, {}).items()
                  if value.get('value') is not None
                  and (name != 'vibes' or key not in INTENSITY_CHANNELS)}
        if values:
            result[name] = values
    dimensions = (snapshot.get('musical_character') or {}).get('dimensions', {})
    character = {key: _fields(value, ('value', 'support')) for key, value in dimensions.items()
                 if value.get('value') is not None}
    if character:
        result['character'] = character

    details = {item['source_id']: item for item in snapshot.get('source_metadata', [])}
    result['sources'] = []
    for source in snapshot.get('playback_sources', []):
        item = _fields(source, ('source_id', 'available', 'preferred'))
        item['type'] = source['source']
        if source['source'] == 'youtube':
            item.update(_fields(source, ('video_id',)))
        elif source['source'] == 'local':
            item.update(_fields(source, ('local_id',)))
            local = details.get(source['source_id'], {}).get('local') or {}
            if local.get('root') and local.get('file'):
                item['path'] = str(PurePath(local['root']) / local['file'])
            item.update(_fields(local, ('original_tags', 'audio_layout')))
        result['sources'].append(item)
    return result


def event(context):
    """Preserve action data, including explicit nulls in changed metadata fields."""
    result = copy.deepcopy(context)
    for key in ('recording_id', 'video_id', 'local_id'):
        if result.get(key) is None:
            result.pop(key, None)
    if source := result.get('playback_source'):
        result['playback_source'] = {key: value for key, value in source.items() if value is not None}
        for key in ('video_id', 'local_id'):
            if result.get(key) == source.get(key):
                result.pop(key, None)
    if 'original_event' in result:
        result['original_event'] = event(result['original_event'])
    return result
