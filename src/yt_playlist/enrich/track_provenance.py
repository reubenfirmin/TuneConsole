"""Track Info's values and their saved, source-scoped attribution; no lookups."""
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
from urllib.parse import urlsplit

from yt_playlist.core.metadata_values import CANONICAL_FIELDS, RECORDING_FIELDS, RUNTIME_FIELDS
from yt_playlist.core.enrichment_selection_policy import scoped_fields
from yt_playlist.core.enrichment_state_policy import runtime_observations
from yt_playlist.core.local_source_policy import original_metadata


FIELDS = {
    'title': 'Title', 'artist': 'Artist', 'album': 'Album', 'mb_year': 'Year',
    'genre': 'Genre', 'duration_s': 'Length', 'bpm': 'Tempo', 'music_key': 'Key',
    'music_scale': 'Scale', 'danceability': 'Danceability', 'thumbnail': 'Artwork',
    'label': 'Label', 'gain': 'Gain', 'loudness': 'Loudness',
    'dynamic_complexity': 'Dynamic complexity', 'popularity': 'Popularity',
    'mood_happy': 'Happy', 'mood_sad': 'Sad', 'mood_relaxed': 'Relaxed',
    'mood_acoustic': 'Acoustic', 'instrumental': 'Instrumental',
    'mb_recording_id': 'MusicBrainz recording',
}
PROVIDERS = {'musicbrainz': 'MusicBrainz', 'acousticbrainz': 'AcousticBrainz',
             'youtube': 'YouTube', 'deezer': 'Deezer', 'itunes': 'iTunes',
             'discogs': 'Discogs', 'lastfm': 'Last.fm', 'wikidata': 'Wikidata',
             'local_tags': 'File tags', 'local_file_tags': 'File tags',
             'local_music': 'File tags', 'user': 'Your edit',
             'local_file': 'File',
             'conflict_resolution': 'Your choice', 'legacy_unknown': 'Unknown'}
PERCENT = {'danceability', 'mood_happy', 'mood_sad', 'mood_relaxed', 'mood_acoustic', 'instrumental'}


def value_text(field, value):
    if value is None:
        return '—'
    if value == '':
        return 'Blank'
    if field == 'thumbnail':
        return 'Artwork'
    if isinstance(value, (int, float)) and math.isfinite(value):
        if field == 'duration_s':
            return f'{int(value) // 60}:{int(value) % 60:02d}'
        if field in PERCENT:
            return f'{value * 100:.4g}%'
        suffix = ' BPM' if field == 'bpm' else ' dB' if field == 'gain' else ''
        return f'{value:.3f}'.rstrip('0').rstrip('.') + suffix
    return str(value)


def date_text(at):
    if not isinstance(at, (float, int)) or not math.isfinite(at):
        return None
    return datetime.fromtimestamp(at, timezone.utc).strftime('%d %b %Y, %H:%M UTC')


def artwork_url(value):
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    return value if (url.scheme in ('http', 'https') and url.netloc
                     or not url.scheme and not url.netloc and value.startswith(('/static/', '/local-artwork/'))) else None


def links(provider, fields, *, source=None, entity=None):
    """Link only retained provider identifiers; never synthesize search results."""
    result = []
    if provider in ('musicbrainz', 'acousticbrainz'):
        identifiers = [('recording', fields.get('mb_recording_id') or entity)]
        releases = fields.get('mb_release_ids') or ()
        if isinstance(releases, (list, tuple)):
            identifiers.extend(('release', identity) for identity in releases)
        for kind, identity in identifiers:
            if isinstance(identity, str) and re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', identity):
                result.append({'label': kind.capitalize(), 'url': f'https://musicbrainz.org/{kind}/{identity}'})
    if provider == 'youtube' and source and re.fullmatch(r'[A-Za-z0-9_-]{11}', source.get('video_id') or ''):
        result.append({'label': 'Video', 'url': 'https://www.youtube.com/watch?v=' + source['video_id']})
    return result


def evidence(provider, *, at=None, identity=None, source=None, fields=None, entity=None):
    return {'provider': PROVIDERS.get(provider, provider or 'Unknown'), 'at': date_text(at),
            'identity': identity, 'links': links(provider, fields or {}, source=source, entity=entity)}


def compose(track, facts):
    owners = {field: track.get('_metadata_entries', {}).get(field, track['id']) for field in FIELDS}
    offers = {field: [] for field in FIELDS}

    def offer(field, value, provider, at=None, *, fields=None, entity=None, source=None, identity=None):
        field = 'mb_year' if field == 'year' else field
        if field not in offers or value in (None, ''):
            return
        item = {'value': value, 'text': value_text(field, value), '_at': at or 0,
                'url': artwork_url(value) if field == 'thumbnail' else None,
                **evidence(provider, at=at, fields=fields, entity=entity, source=source, identity=identity)}
        # Keep agreeing providers and distinct source records; collapse only an
        # identical retained claim from the same provider and source record.
        existing = next((prior for prior in offers[field] if all(prior[key] == item[key]
            for key in ('value', 'provider', 'links', 'identity'))), None)
        if existing is None:
            offers[field].append(item)
        elif item['at'] and (not existing['at'] or (at or 0) > existing.get('_at', 0)):
            existing.update(at=item['at'], _at=at)

    for provider in facts['providers']:
        data = provider['data']
        if data.get('recording_id') != track['recording_id']:
            continue
        for field in FIELDS:
            source = facts['tracks'][owners[field]]
            subject = {'entry_id': source['id'], 'recording_id': source['recording_id'], 'video_id': source['video_id']}
            fields = scoped_fields(subject, data)
            raw = 'year' if field == 'mb_year' and 'year' in fields else field
            genre_tags = [tag for tag in data.get('genre_tags', ()) if isinstance(tag, str)]
            if raw in fields and not (field == 'genre' and genre_tags):
                offer(field, fields[raw], provider['provider'], data.get('at'), fields=data.get('fields'), source=source)
            if field == 'artist' and isinstance(fields.get('artist_credits'), list):
                credit = ', '.join(member['name'] for member in fields['artist_credits']
                                  if isinstance(member, dict) and isinstance(member.get('name'), str))
                offer(field, credit, provider['provider'], data.get('at'), fields=data.get('fields'))
            if field == 'genre' and genre_tags:
                tags = list(dict.fromkeys(([fields['genre']] if fields.get('genre') else []) + genre_tags))
                offer(field, ', '.join(tags), provider['provider'], data.get('at'), fields=data.get('fields'))
            for old in data.get('history', ()):
                if ('mb_year' if old[0] == 'year' else old[0]) != field:
                    continue
                # Historical item values without their original input cannot
                # be attributed to this release just because the title agrees.
                if field not in RECORDING_FIELDS and (len(old) < 6 or old[5] != [source['id'], source['video_id']]):
                    continue
                offer(field, old[1], provider['provider'], old[3], identity='Earlier report')

    for native in facts['native']:
        data = native['data']
        if not data:
            continue
        for observation in runtime_observations({**native, 'cursor': 0}, data, 0):
            field = 'mb_year' if observation['field'] == 'year' else observation['field']
            if field not in FIELDS or native['scope'] == 'artist':
                continue
            if field in RECORDING_FIELDS and native['scope'] != 'recording':
                continue
            source = facts['tracks'][owners[field]]
            if field not in RECORDING_FIELDS and data.get('entry_id') != source['id']:
                continue
            offer(field, observation['value'], native['provider'], observation['observed_at'],
                  entity=native['entity_id'], source=source)

    selections = facts['selections']
    corrections = {event[2]: event for event in facts['corrections'] if event[2] in CANONICAL_FIELDS}
    choices = {(choice['entry_id'], RUNTIME_FIELDS[choice['field'] - 1]): choice for choice in facts['choices']}
    rows = []
    for field, label in FIELDS.items():
        owner = owners[field]
        source = facts['tracks'][owner]
        value = track.get(field)
        if field == 'mb_year':
            value = track.get('year', value)
        elif field == 'duration_s':
            value = track.get('duration', value)
        provider = facts['sources'][owner].get(field)
        event = next((event for event in reversed(selections) if event[2] == field
            and (field in RECORDING_FIELDS or event[1] == owner) and event[3] == provider), None)
        choice = choices.get((owner, field))
        correction = corrections.get(field)
        if field in CANONICAL_FIELDS:
            if correction is not None:
                choice = choices.get((correction[1], field)) if correction[4] != 'reset' else None
                event = correction if correction[4] != 'reset' else event
            else:
                eligible = [candidate for (entry, name), candidate in choices.items() if name == field
                    and field not in json.loads(facts['tracks'][entry]['metadata_corrected_fields'])]
                choice = max(eligible, key=lambda candidate: candidate['id'], default=None)
        if choice is not None:
            provider = choice['provider']
            event = None
            detail = evidence(provider, at=choice['data'].get('at'), identity=f"Choice {choice['id']}")
        elif correction is not None and correction[4] != 'reset':
            detail = evidence(correction[3], at=correction[7], identity=f'Selection {correction[0]}')
        else:
            detail = evidence(provider, at=event[7] if event else None,
                identity=f'Selection {event[0]}' if event else None, source=source)
            # Tagged files are read directly into their source row, rather than
            # arriving as an enrichment delivery. Attribute only exact saved
            # tag values; a later identification is a separate source.
            if provider is None and source.get('source_type') == 'local':
                tags = json.loads(source['local_details'] or '{}')
                tag_field = {'mb_year': 'year', 'duration_s': 'duration'}.get(field, field)
                filename = Path(source['local_path']).name
                original = original_metadata({**tags, 'file': filename, 'identification': None, 'source_association': None})
                if value not in (None, ''):
                    if tags.get('metadata', {}).get(tag_field) == value:
                        detail = evidence('user', identity=filename)
                    elif field == 'duration_s' and tags.get('duration') == value:
                        detail = evidence('local_file', identity=filename)
                    elif tags.get('tagged') and original.get(tag_field) == value:
                        detail = evidence('local_tags', identity=filename)
        if value in (None, '') and not offers[field] and choice is None and correction is None:
            continue
        alternatives = offers[field]
        # Repeated identical reports do not add another alternative. Keep
        # older differing values and separately identified source records.
        alternatives = [offer for offer in alternatives if not (offer['identity'] == 'Earlier report'
            and any(other['identity'] != 'Earlier report' and other['provider'] == offer['provider']
                    and other['value'] == offer['value'] for other in alternatives))]
        rows.append({'field': field, 'label': label, 'value': value, 'text': value_text(field, value),
                     'url': artwork_url(value) if field == 'thumbnail' else None,
                     'selected': detail, 'alternatives': alternatives})
    return rows
