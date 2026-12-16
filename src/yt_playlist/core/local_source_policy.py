"""Pure local-file identity, metadata and saved-association rules."""
import json
from dataclasses import dataclass
from pathlib import Path
import re
from uuid import NAMESPACE_URL, uuid5

from yt_playlist.core.recording_audio_match import compare
from yt_playlist.core.track_policy import equivalent_recording_metadata
from yt_playlist.core import recording_matching
from yt_playlist.util.matching import normalize, recording_title
from yt_playlist.util.recording_names import identified_title_agrees, title_key, title_parts


SCAN_CHECKPOINT = 'local_music_scan_checkpoint'


def artwork_url(identity, row):
    if row.get('artwork_stream') is not None:
        return f"/local-artwork/{identity}?revision={row['revision'][4]}"
    return None


def source_available(row, folder):
    return (folder.get('available', True) and not row.get('probe_pending', False)
            and row.get('identity_evidence', {}).get('reason') != 'file_changed')


def verified_identification(row):
    match = row.get('identification')
    return match if match and match.get('verified') is True and match.get('recording_id') else None


def confirmed_source(row):
    match = row.get('source_association')
    if not match or match.get('confirmed') is not True or match.get('revision') != row['revision']:
        return None
    if match.get('basis') == 'recording_metadata' and not valid_saved_association(row, match):
        return None
    return match


def original_metadata(row):
    match = verified_identification(row) or confirmed_source(row) or {}
    title = row.get('title') or Path(row['file']).stem
    if not row.get('tagged') and title == Path(row['file']).stem:
        downloaded_title = re.fullmatch(r'(?:\d{1,3} - )?(.+) \[[A-Za-z0-9_-]{11}\]', title)
        if downloaded_title:
            title = downloaded_title[1]
    original = row.get('original_tags') or {}
    tags = {key.casefold(): value.strip() for part in ('stream', 'container')
            for key, value in original.get(part, {}).items() if isinstance(value, str)}
    year = re.match(r'([0-9]{4})(?:\b|$)', tags.get('date') or tags.get('year') or '')
    return {'title': match.get('title') or title,
            'artist': match.get('artist') or row.get('artist') or '',
            'album': row.get('album') or match.get('album') or '',
            'genre': tags.get('genre', '')[:80],
            'year': year[1] if year else match.get('year') or ''}


def display_metadata(row):
    return {**original_metadata(row), **row.get('metadata', {})}


def local_recordings(snapshot):
    """Resolve independent file identities and exact decoded copies together."""
    registered = {}
    confirmed_copies = {}
    folders = snapshot.get('folders', {})
    for collection in ('missing_files', 'files'):
        for identity, row in snapshot.get(collection, {}).items():
            if row['root'] not in folders:
                continue
            digest = row.get('audio_digest')
            audio = json.dumps([digest, row.get('audio_layout'), row.get('duration')]) if digest else identity
            origin = str(uuid5(NAMESPACE_URL, 'tuneconsole:local-audio:' + audio))
            match = verified_identification(row)
            if match:
                confirmed_copies.setdefault(origin, {})[match['recording_id']] = match
            if collection == 'files':
                registered[identity] = row, origin, match
    for identity, (row, origin, match) in registered.items():
        copies = confirmed_copies.get(origin, {})
        if match is None and len(copies) == 1 and not copies.keys() & set(row.get('rejected_recordings', ())):
            match, = copies.values()
        yield identity, row, origin, match


@dataclass
class LocalChanges:
    before: dict
    after: dict
    affected: set | None
    metadata: dict


def local_changes(snapshot, previous):
    """Resolve exact copies and provider selections before acquiring the writer."""
    def recordings(value):
        return {identity: (row, origin, match) for identity, row, origin, match in local_recordings(value)}

    before, after = recordings(previous or {}), recordings(snapshot)
    affected = None
    if previous is not None:
        affected = {identity for identity in before.keys() | after.keys() if before.get(identity) != after.get(identity)}
        affected.update(identity for identity, (row, _, _) in after.items()
                        if previous.get('folders', {}).get(row['root'], {}).get('available', True)
                        != snapshot['folders'][row['root']].get('available', True))
        affected.update(identity for identity, row in snapshot.get('missing_files', {}).items()
                        if previous.get('missing_files', {}).get(identity) != row)
    metadata = {}
    for identity, (row, _, match) in after.items():
        if not match or not match.get('musicbrainz') or (identity in before and before[identity][2] == match):
            continue
        display = display_metadata(row)
        fields = {('mb_year' if field == 'year' else field): str(value)
                  for field in ('title', 'artist', 'album', 'year')
                  if (value := match.get(field)) not in (None, '') and str(display[field]) == str(value)}
        if fields:
            metadata[identity] = fields
    return LocalChanges(before, after, affected, metadata)


def metadata_conflicts(row, candidate, *, named=None):
    identified = row['identification']
    identified_names = {**identified, 'credits': identified.get('artist_credit') or []}
    if (not identified_title_agrees(identified, candidate)
            and not recording_matching.title_keys(identified_names) & recording_matching.title_keys(candidate)):
        return True
    if named is not None and not recording_matching.title_keys(named) & recording_matching.title_keys(candidate):
        return True
    if named is None and title_parts(candidate)[1] and not title_parts(identified)[1]:
        # Older audio confirmations have no parsed name. They may corroborate
        # a qualified title with the actual filename, never its base alone.
        physical = recording_title(row.get('title') or Path(row.get('file', '')).stem)
        if physical != title_key(candidate) and not physical.endswith(' ' + title_key(candidate)):
            return True
    artist = normalize(candidate.get('artist'))
    credits = identified.get('artist_credit') or [{'name': identified['artist']}]
    local_credit = named.get('performer_ids') if named else None
    candidate_credit = candidate.get('performer_ids')
    complete_credit = local_credit and candidate_credit
    if complete_credit and not recording_matching.performer_ids_equivalent(
        local_credit,
        candidate_credit,
        named.get('performer_profiles') if named else None,
        candidate.get('performer_profiles'),
    ):
        return True
    if not complete_credit and artist and not any(normalize(credit['name']) == artist or
                          (' ' + normalize(credit['name']) + ' ') in (' ' + artist + ' ')
                          for credit in credits):
        return True
    if row.get('tagged'):
        if row.get('title') and not recording_matching.title_keys(row) & recording_matching.title_keys(candidate):
            return True
        if (not complete_credit and row.get('artist') and artist
                and recording_matching.artists(row) != recording_matching.artists(candidate)):
            return True
    return False


def valid_saved_association(row, association):
    """Recheck persisted confirmation facts before publishing their local source."""
    if association.get('basis') == 'recording_metadata':
        local, provider = association.get('local', {}), association.get('provider', {})
        current = {**local, **row.get('metadata', {}), 'duration': row.get('duration')}
        if 'title' in row.get('metadata', {}):
            current.pop('version', None)
        if 'artist' in row.get('metadata', {}):
            current.pop('performer_ids', None)
            current.pop('performer_profiles', None)
        return (association.get('revision') == row['revision'] and association.get('confirmed') is True
                and equivalent_recording_metadata(local, provider)
                and equivalent_recording_metadata(current, provider)
                and (not verified_identification(row) or not metadata_conflicts(row, provider, named=current)))
    if (association.get('revision') != row['revision'] or not association.get('confirmed')
            or not compare(association.get('local', {}), association.get('audio', {}))['accepted']):
        return False
    identified = row.get('identification') or association
    file = {**row, 'identification': {**identified, 'artist': identified.get('artist') or ''}}
    return not (metadata_conflicts(file, association)
                or metadata_conflicts(file, association.get('provider') or association))
