"""Literal filename formats used only when embedded names are absent.

Parsing supplies names for fingerprint comparisons and metadata-only catalog
association. It never writes file tags, identifies audio on its own, or treats
a separator as proof of an artist/title split. Keep named recording versions.
"""
from functools import lru_cache
import json
from pathlib import Path
import re
from string import Formatter

from yt_playlist.library.local_audio_files import AUDIO_FORMATS
from yt_playlist.util.recording_names import title_key


SETTING = 'local_filename_formats'
DEFAULTS = (
    '{artist} - {title} ({version})',
    '{artist} - {title} [{version}]',
    '{artist} - {title} - {version}',
    '{artist} - {title}',
    '{track} {artist} - {title}',
    '{track} - {artist} - {title}',
    '{track} {title}',
    '{track} - {title}',
    '{disc}-{track} {title}',
    '{title}',
)
FIELDS = frozenset({'artist', 'title', 'version', 'track', 'disc'})


@lru_cache(maxsize=128)
def compile_format(pattern):
    if not isinstance(pattern, str) or not pattern.strip() or len(pattern) > 200:
        raise ValueError('Enter a filename format of up to 200 characters.')
    if any(character in pattern for character in ('/', '\\', '\n', '\r')):
        raise ValueError('Use the filename only, without folders.')
    fields, pieces = set(), []
    try:
        for literal, field, spec, conversion in Formatter().parse(pattern.strip()):
            # A spaced dash may be written as a hyphen, en dash or em dash.
            literal = re.sub(r'\s+[-–—]\s+', ' - ', literal)
            escaped = re.escape(literal).replace(r'\ \-\ ', r'\s+[-–—]\s+')
            pieces.append(re.sub(r'(?:\\ )+', lambda _: r'\s+', escaped))
            if field is None:
                continue
            if field not in FIELDS or field in fields or spec or conversion:
                raise ValueError('Use each of {artist}, {title}, {version}, {track} and {disc} at most once.')
            if pieces and not literal and fields:
                raise ValueError('Separate fields with a space or punctuation.')
            fields.add(field)
            value = r'[0-9]+' if field in ('track', 'disc') else r'.+?'
            pieces.append(f'(?P<{field}>{value})')
    except ValueError as error:
        raise ValueError('Use a literal filename format with {title} and optional {artist}, {version}, {track}, {disc}.') from error
    if 'title' not in fields:
        raise ValueError('Include {title} in every filename format.')
    return re.compile(''.join(pieces), re.IGNORECASE)


def validate(rows):
    if not isinstance(rows, list):
        raise ValueError('Supply a list of filename formats.')
    if len(rows) > 32:
        raise ValueError('Keep up to 32 filename formats.')
    result = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('pattern'), str):
            raise ValueError('Enter a filename format.')
        pattern = row['pattern'].strip()
        compile_format(pattern)
        if pattern not in {item['pattern'] for item in result}:
            result.append({'pattern': pattern, 'enabled': bool(row['enabled'])})
    return result


def load(settings):
    raw = (settings.get_setting(SETTING) if hasattr(settings, 'get_setting')
           else (settings or {}).get(SETTING))
    if raw is not None:
        try:
            return validate(json.loads(raw))
        except (TypeError, ValueError, KeyError):
            pass
    return [{'pattern': pattern, 'enabled': True} for pattern in DEFAULTS]


def enabled(rows):
    return [row['pattern'] for row in rows if row['enabled']]


def parse(filename, patterns):
    name = Path(filename).name.strip()
    if Path(name).suffix.lower() in AUDIO_FORMATS:
        name = Path(name).stem
    name = re.sub(r' \[[A-Za-z0-9_-]{11}\]$', '', name)
    results = []
    for pattern in patterns:
        match = compile_format(pattern).fullmatch(name)
        if not match:
            continue
        values = {key: value.strip() for key, value in match.groupdict().items()}
        artist, title = values.get('artist', ''), values['title']
        if not title or (artist and artist.isdecimal()):
            continue
        if any(int(value) == 0 for key, value in values.items() if key in ('disc', 'track')):
            continue
        option = {'artist': artist, 'title': title, 'pattern': pattern}
        if version := values.get('version'):
            option['version'] = version
        if not any(item['title'] == title and item['artist'] == artist
                   and item.get('version') == option.get('version') for item in results):
            results.append(option)
    # A broad {title} format must not erase a version captured by a more
    # specific enabled format. Keep genuinely different interpretations.
    explicit = {(item['artist'], title_key(item)) for item in results if item.get('version')}
    return [item for item in results if item.get('version')
            or (item['artist'], title_key(item)) not in explicit]


def tagged(row):
    """Even an artist-only tag prevents guessing names from the filename."""
    return bool(row.get('tagged') or row.get('artist') or any(
        str(value).strip() for part in ('stream', 'container')
        for key, value in row.get('original_tags', {}).get(part, {}).items()
        if key.casefold() in ('artist', 'title')))


def embedded_names(row):
    tags = {key.casefold(): str(value).strip() for part in ('container', 'stream')
            for key, value in row.get('original_tags', {}).get(part, {}).items()}
    if tags.get('artist') or tags.get('title'):
        return {key: tags.get(key, '') for key in ('title', 'artist')}
    return {'title': row.get('title', '') if row.get('tagged') else '',
            'artist': row.get('artist') or ''}


def options(row, patterns=None):
    if tagged(row):
        return []
    return parse(row.get('title') or row.get('file') or '', DEFAULTS if patterns is None else patterns)
