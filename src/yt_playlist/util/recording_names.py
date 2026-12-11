"""Recording names retain explicit versions across filenames and provider metadata."""
import re

from yt_playlist.util.matching import recording_title
from yt_playlist.util.song_versions import VERSION_LABEL


def full_title(names):
    title = names.get('title') or ''
    version = names.get('version') or ''
    return f'{title} ({version})' if version else title


def title_parts(names):
    """Separate a qualifier without treating its absence as an original/unmixed version."""
    title = names.get('title') or ''
    if names.get('version'):
        return title.strip(), names['version'].strip()
    match = re.fullmatch(r'(.+?)\s*[\(\[]([^\)\]]+)[\)\]]', title.strip())
    if match:
        return match[1].strip(), match[2].strip()
    parts = re.split(r'\s+[-–—]\s+', title)
    if len(parts) > 1 and VERSION_LABEL.search(parts[-1]):
        return ' - '.join(parts[:-1]).strip(), parts[-1].strip()
    return title.strip(), ''


def title_key(names):
    title, version = title_parts(names)
    return recording_title(f'{title} ({version})' if version else title)


def described(names):
    """MusicBrainz may put the recording version in disambiguation, outside its title."""
    title, version = title_parts(names)
    description = names.get('disambiguation') or ''
    if not version:
        if re.search(r'\b(?:DJ[- ]mix|mixed|unmixed)\b', description, re.I):
            version = 'Unmixed' if re.search(r'\bunmixed\b', description, re.I) else 'Mixed'
        elif match := re.fullmatch(r'\s*(.+?)\s+version\s*', description, re.I):
            version = match[1]
        elif VERSION_LABEL.search(description):
            version = description.strip()
    return {**names, 'title': title, **({'version': version} if version else {})}


def identified_title_agrees(identified, named):
    """A filename can supply a missing version, but cannot contradict a known one."""
    if title_key(identified) == title_key(named):
        return True
    first, second = described(identified), described(named)
    return (recording_title(first['title']) == recording_title(second['title'])
            and bool(second.get('version'))
            and (not first.get('version')
                 or recording_title(first['version']) == recording_title(second['version'])))
