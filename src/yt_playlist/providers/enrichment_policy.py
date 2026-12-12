"""Detached provider order, configuration and coverage fingerprints."""
import hashlib
import json

from yt_playlist.util import genre_catalog

SETTING_PREFIX = 'enrichment:'
GENRE_POLICY_VERSION = 6  # Recheck ranked recording tags and waterfall agreement.
_GENRE_PROVIDERS = frozenset(('musicbrainz', 'acousticbrainz', 'lastfm', 'discogs', 'deezer', 'itunes', 'wikidata'))

PROVIDERS = [
    {"name": "musicbrainz", "label": "MusicBrainz", "key": None, "requires": None,
     "blurb": "Genre & release year, by recording match."},
    {"name": "acousticbrainz", "label": "AcousticBrainz", "key": None, "requires": "musicbrainz",
     "blurb": "Tempo and native sound classifiers. Looks up the MusicBrainz recording ID."},
    {"name": "wikidata", "label": "Wikidata", "key": None, "requires": "musicbrainz",
     "blurb": "Genres from a matching recording, with a verified song match as a fallback. Uses MusicBrainz; no key needed."},
    {"name": "lastfm", "label": "Last.fm", "key": "lastfm_api_key", "requires": None,
     "blurb": "Genre tags and release years. Requires a Last.fm API key."},
    {"name": "discogs", "label": "Discogs", "key": "discogs_token", "requires": None,
     "blurb": "Genres from verified song or single matches, plus release years. Search needs a personal Discogs API token."},
    {"name": "deezer", "label": "Deezer", "key": None, "requires": None,
     "blurb": "Genres from matching singles, plus artwork, release year and tempo."},
    {"name": "itunes", "label": "iTunes Search", "key": None, "requires": None,
     "blurb": "Broad genre labels from matching songs in the US iTunes storefront."},
]
_BY_NAME = {p['name']: p for p in PROVIDERS}
SETTING_KEYS = tuple(f'{SETTING_PREFIX}{name}:{field}'
                     for name in _BY_NAME for field in ('position', 'enabled'))


def configuration_fingerprints(config, facts, vocabulary, *, policy_version=GENRE_POLICY_VERSION):
    result = {}
    for p in config:
        fact = facts.get(p['name'])
        if fact is None:
            continue
        status = 'disabled' if not p['enabled'] else 'available' if fact['available'] else 'unavailable'
        inputs = {'version': 1, 'key': fact['credential']}
        if p['name'] in _GENRE_PROVIDERS:
            inputs['genres'] = {'catalog': genre_catalog.REVISION, 'policy': policy_version,
                                'enabled': vocabulary}
            if p['name'] == 'discogs':
                # Revisit saved year/credit-only answers when admitting genres
                # from verified songs/singles, without repeating other providers.
                inputs['genres']['scope'] = 'verified_song_single'
            if p['name'] == 'deezer':
                inputs['genres']['scope'] = 'verified_single_track'
            if p['name'] == 'acousticbrainz':
                inputs['genres']['scope'] = 'recording_classifier_winners'
            if p['name'] == 'wikidata':
                inputs['genres']['scope'] = 'recording_then_verified_whole_work'
                inputs['genres']['version_evidence'] = 'attributes_title_and_recording_disambiguation'
                inputs['genres']['mixed'] = 'core_song'
        fingerprint = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
        result[p['name']] = {'status': status, 'fingerprint': fingerprint}
    return result


def repair_order(names):
    names = list(names)
    changed = True
    while changed:
        changed = False
        for i, name in enumerate(names):
            req = _BY_NAME[name]['requires']
            if req is not None and req in names and names.index(req) > i:
                names.pop(i)
                names.insert(names.index(req) + 1, name)
                changed = True
                break
    return names


def normalize_config(values):
    """Read scalar user preferences; append new providers in registry order."""
    positions = {}
    for name in _BY_NAME:
        try:
            position = int(values.get(f'{SETTING_PREFIX}{name}:position'))
        except (ValueError, TypeError):
            continue
        if position >= 0:
            positions[name] = position
    order = sorted(_BY_NAME, key=lambda name: (name not in positions, positions.get(name, 0)))
    return [{**_BY_NAME[name],
             'enabled': values.get(f'{SETTING_PREFIX}{name}:enabled') != '0'}
            for name in repair_order(order)]


def setting_values(items):
    cleaned, seen = [], set()
    for item in items:
        name = item.get('name')
        if name not in _BY_NAME:
            raise ValueError(f'unknown provider: {name!r}')
        if name in seen:
            raise ValueError(f'duplicate provider: {name!r}')
        seen.add(name)
        cleaned.append({'name': name, 'enabled': bool(item.get('enabled', True))})
    names = [c['name'] for c in cleaned]
    for i, name in enumerate(names):
        req = _BY_NAME[name]['requires']
        if req is not None and req in names and names.index(req) > i:
            raise ValueError(f'{name!r} must come after {req!r}')
    for name in _BY_NAME:
        if name not in seen:
            cleaned.append({'name': name, 'enabled': True})
    enabled = {item['name']: item['enabled'] for item in cleaned}
    order = repair_order([item['name'] for item in cleaned])
    return {key: value for position, name in enumerate(order) for key, value in (
        (f'{SETTING_PREFIX}{name}:position', str(position)),
        (f'{SETTING_PREFIX}{name}:enabled', str(int(enabled[name]))),
    )}
