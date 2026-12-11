"""Verify recording identity from local audio fingerprints."""

import os
from math import isfinite
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import unicodedata
from urllib.error import HTTPError

from rapidfuzz.distance import Levenshtein

from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.providers import acoustid, coverart, musicbrainz
from yt_playlist.library import local_filename_formats
from yt_playlist.library.local_audio_files import LOOKUP_RETRY_SECONDS
from yt_playlist.util.matching import recording_title
from yt_playlist.util.recording_names import described, full_title, title_parts


RECORDING_TAGS = frozenset({
    'musicbrainz_trackid', 'musicbrainz_recordingid', 'musicbrainz track id', 'ufid:http://musicbrainz.org',
})
MATCHER_VERSION = 'acoustid-musicbrainz-v1'
FILENAME_MATCHER_VERSION = 'acoustid-filename-musicbrainz-v6'
MATCHING_VERSION = 2
REVIEW_CANDIDATES = 12
REVIEW_METADATA_VERSION = 2


def audio_tool(name):
    if sys.platform == 'darwin' and getattr(sys, 'frozen', False):
        bundled = Path(sys._MEIPASS) / 'audio-tools' / name
        return str(bundled) if os.access(bundled, os.X_OK) else None
    return shutil.which(name)


def recording_tag(tags):
    values = {musicbrainz.recording_id_from_reference(tags[key]) for key in RECORDING_TAGS if tags.get(key)}
    return next(iter(values)) if len(values) == 1 else None


def _id3_size(data):
    # ID3v2 tag sizes and v2.4 frame sizes use seven bits per byte.
    if any(byte >= 128 for byte in data):
        return 0
    size = 0
    for byte in data:
        size = (size << 7) | byte
    return size


def id3_recording_tag(file):
    """Read Picard's MusicBrainz UFID frame, which ffprobe omits."""
    file.seek(0)
    header = file.read(10)
    if (len(header) != 10 or header[:3] != b'ID3' or header[3] not in (3, 4)
            or header[5] & 0xc0):
        return None
    end = 10 + min(_id3_size(header[6:]), 16 * 1024 * 1024)
    owner = b'http://musicbrainz.org\x00'
    while file.tell() + 10 <= end:
        frame = file.read(10)
        if len(frame) != 10 or frame[0] == 0:
            break
        size = _id3_size(frame[4:8]) if header[3] == 4 else int.from_bytes(frame[4:8], 'big')
        if size <= 0 or file.tell() + size > end:
            break
        if frame[:4] == b'UFID' and frame[9] == 0 and size == len(owner) + 36:
            payload = file.read(size)
            if payload.startswith(owner):
                return payload[len(owner):].decode('ascii', errors='replace')
        else:
            file.seek(size, 1)
    return None


def _artist(recording):
    return ''.join(
        credit if isinstance(credit, str) else
        (credit.get('name') or (credit.get('artist') or {}).get('name') or '') + (credit.get('joinphrase') or '')
        for credit in recording.get('artist-credit', ())
    ).strip()


def _near_duration(recording, duration):
    length = recording.get('length')
    return type(length) is int and durations_agree(length / 1000, duration)


def durations_agree(length, duration):
    """Allow small encoding/end-silence differences, but reject cuts and excerpts.

    The same rule owns fingerprint admission, MusicBrainz verification and
    review: three seconds or two percent of the local track's length. Names
    and named versions still need their own evidence; length is not identity.
    """
    return (type(length) in (int, float) and type(duration) in (int, float)
            and isfinite(length) and isfinite(duration) and length > 0 and duration > 0
            and abs(length - duration) <= max(3, .02 * duration))


def reconsider_evidence(evidence, row):
    """Re-evaluate saved fingerprints once without undoing review decisions."""
    if evidence.get('matching_version') == MATCHING_VERSION or evidence.get('reason') not in (
            'no_match', 'weak_match', 'ambiguous', 'metadata_duration', 'metadata_pending'):
        return evidence
    candidates = []
    for saved in evidence.get('candidates', ()):
        candidate = dict(saved)
        contender = (candidate.get('score', 0) >= .90 and (
            candidate.get('duration') is None or durations_agree(candidate['duration'], row['duration'])))
        candidate['contender'] = contender
        candidate['confirmable'] = bool(contender
            and candidate['recording_id'] not in row.get('rejected_recordings', ())
            and (not row.get('recording_tag') or row['recording_tag'] == candidate['recording_id'])
            and candidate.get('verification') in (None, 'metadata_duration'))
        if candidate.get('verification') == 'metadata_duration':
            candidate.pop('verification')
        candidates.append(candidate)
    reason = 'weak_match' if candidates else 'no_match'
    contenders = [candidate for candidate in candidates if candidate['contender']]
    if len(contenders) > 1:
        reason = 'ambiguous'
    elif contenders:
        candidate, = contenders
        if candidate['recording_id'] in row.get('rejected_recordings', ()):
            reason = 'rejected'
        elif not candidate['confirmable']:
            reason = 'tag_conflict'
        elif candidate.get('score', 0) >= .95:
            reason = 'metadata_pending'
    selected = evidence.get('selected')
    if (selected and evidence.get('reason') == 'metadata_pending'
            and any(candidate['confirmable'] and candidate['recording_id'] == selected
                    for candidate in candidates)):
        reason = 'metadata_pending'
    return {**evidence, 'candidates': candidates, 'reason': reason, 'matching_version': MATCHING_VERSION}


def fingerprint(audio, demuxer):
    """Fingerprint up to 120 seconds of the registered audio descriptor."""
    decoder = audio_tool('ffmpeg')
    if not decoder:
        return None
    fd = audio.fileno()
    decode = [
        decoder, '-v', 'error', '-nostdin', '-protocol_whitelist', 'file', '-f', demuxer,
        '-i', f'/dev/fd/{fd}', '-map', '0:a:0', '-t', '120',
    ]
    if calculator := audio_tool('fpcalc'):
        # Pass only bounded PCM to fpcalc. FFmpeg enforces the registered file
        # descriptor, demuxer and protocol restrictions when opening the file.
        pcm = subprocess.run([*decode, '-ac', '1', '-ar', '11025', '-f', 's16le', 'pipe:1'],
                             capture_output=True, check=True, timeout=30, pass_fds=(fd,))
        result = subprocess.run([calculator, '-format', 's16le', '-rate', '11025', '-channels', '1', '-plain', '-'],
                                input=pcm.stdout, capture_output=True, check=True, timeout=5)
    else:
        result = subprocess.run([*decode, '-f', 'chromaprint', 'pipe:1'], capture_output=True, check=True,
                                timeout=30, pass_fds=(fd,))
    encoded = result.stdout.strip()
    return encoded.decode('ascii') if re.fullmatch(rb'[A-Za-z0-9_-]+', encoded) else None


def acoustic_evidence(encoded, row, *, store):
    matches = acoustid.lookup(encoded, row['duration'], settings=store.settings)
    candidates = {}
    tag = row.get('recording_tag')
    rejected = row.get('rejected_recordings', ())
    for match in sorted(matches, key=lambda match: -match.score):
        close_length = match.duration is None or durations_agree(match.duration, row['duration'])
        contender = match.score >= .90 and close_length
        candidate = {
            'recording_id': match.recording_id, 'acoustid_id': match.acoustid_id,
            'title': match.title, 'artist': match.artist, 'duration': match.duration,
            'score': match.score, 'contender': contender,
            'confirmable': contender and match.recording_id not in rejected and (not tag or tag == match.recording_id),
        }
        previous = candidates.get(match.recording_id)
        if previous is None or (candidate['contender'] and not previous['contender']):
            candidates[match.recording_id] = candidate
    ordered = sorted(candidates.values(), key=lambda item: (not item['contender'], -item['score']))
    contenders = [item for item in ordered if item['contender']]
    reason = 'weak_match' if candidates else 'no_match'
    if len(contenders) > 1:
        reason = 'ambiguous'
    elif contenders:
        candidate, = contenders
        if candidate['recording_id'] in rejected:
            reason = 'rejected'
        elif not candidate['confirmable']:
            reason = 'tag_conflict'
        elif candidate['score'] >= .95:
            reason = 'metadata_pending'
    return {'reason': reason, 'candidates': ordered[:REVIEW_CANDIDATES], 'candidate_count': len(ordered),
            'matching_version': MATCHING_VERSION}


def resolve_evidence(evidence, row, *, store, now=None):
    selected = evidence.get('selected')
    patterns = local_filename_formats.enabled(local_filename_formats.load(getattr(store, 'settings', None)))
    candidate = next((item for item in evidence['candidates']
                      if item['confirmable'] and (not selected or selected == item['recording_id'])), None)
    if candidate is None:
        fallback = 'rejected' if selected and selected in row.get('rejected_recordings', ()) else 'tag_conflict'
        return {'identity_evidence': {**evidence, 'reason': fallback, 'selected': None}}
    match, reason = _verified_recording(
        candidate['recording_id'], row, store=store,
        allow_filename_artist_conflict=bool(selected and evidence.get('artist_conflict_confirmed') == selected))
    if reason == 'filename_conflict':
        # A fingerprint may name another artist's recording. Keep the candidate
        # available for an informed correction, but do not identify it silently.
        described = describe_candidates(evidence, store=store, now=now)['identity_evidence']
        return {'identity_evidence': {**described, 'reason': 'ambiguous', 'selected': None}}
    if match is None:
        candidates = [{**item, 'confirmable': False, 'verification': reason} if item is candidate else item
                      for item in evidence['candidates']]
        return {'identity_evidence': {**evidence, 'reason': reason, 'candidates': candidates}}
    if (not selected and not local_filename_formats.tagged(row)
            and any(option['artist'] or _filename_title_parts(option['title'])[1]
                    for option in local_filename_formats.options(row, patterns))
            and filename_candidate_rank({'title': match['title'], 'artist': match['artist']}, row,
                                        patterns=patterns) is None):
        described = describe_candidates(evidence, store=store, now=now)['identity_evidence']
        return {'identity_evidence': {**described, 'reason': 'ambiguous', 'selected': None}}
    match['verified'] = True
    match['acoustid'] = {'id': candidate['acoustid_id'], 'score': candidate['score'], 'matcher': 'chromaprint-v1'}
    if selected:
        match['matcher'] = (FILENAME_MATCHER_VERSION if evidence.get('selection') == 'filename'
                            else MATCHER_VERSION if evidence.get('selection') == 'tags'
                            else 'musicbrainz-confirmed-v1')
    return {'identity_evidence': {**evidence, 'reason': 'identified'}, 'identification': match}


def _review_label(candidate, *, version=False):
    fields = [candidate.get('title') or '', candidate.get('artist') or '']
    if version:
        fields.extend([candidate.get('disambiguation') or '',
                       *sorted(candidate.get('releases') or ()),
                       str(candidate.get('musicbrainz_duration') or '')])
    return tuple(' '.join(value.casefold().split()) for value in fields)


def reviewable(candidate, evidence=None, *, duration=None):
    """A recording choice must be named and distinguishable from the alternatives."""
    if not (candidate.get('confirmable') and all(_review_label(candidate))):
        return False
    if candidate.get('metadata_status') == 'missing_metadata' or candidate_metadata_pending(candidate):
        return False
    if candidate_duration_conflict(candidate, duration):
        return False
    return not any(other.get('confirmable')
                   and other.get('recording_id') != candidate.get('recording_id')
                   and _review_label(other, version=True) == _review_label(candidate, version=True)
                   for other in (evidence or {}).get('candidates', ()))


def candidate_metadata_pending(candidate):
    # AcoustID can attach several unrelated names to the same fingerprint.
    # Fetch comparison details even when those names already differ. This also
    # refreshes older saved candidates that retained names alone.
    return bool(candidate.get('confirmable')
                and candidate.get('review_metadata_version') != REVIEW_METADATA_VERSION)


def _candidate_artwork_pending(candidate):
    # Missing cover references must not hide otherwise usable saved choices.
    return bool(candidate.get('confirmable') and candidate.get('metadata_status') == 'ready'
                and not candidate.get('thumbnail') and (
                    'release_ids' not in candidate or (
                        candidate['release_ids'] and candidate.get('artwork_status') != 'absent')))


def candidate_details_pending(candidate):
    return candidate_metadata_pending(candidate) or (
        _candidate_artwork_pending(candidate) and 'release_ids' not in candidate)


def candidate_duration_conflict(candidate, duration):
    length = candidate.get('musicbrainz_duration')
    return bool(length and duration and not _near_duration({'length': round(length * 1000)}, duration))


def review_metadata_pending(evidence):
    return evidence.get('reason') in ('ambiguous', 'weak_match') and any(
        candidate_metadata_pending(candidate) or _candidate_artwork_pending(candidate)
        for candidate in evidence.get('candidates', ()))


def review_metadata_retry_at(evidence):
    """Next useful background read across unfinished recording and artwork details."""
    deadlines = []
    for candidate in evidence.get('candidates', ()):
        if candidate_details_pending(candidate):
            deadlines.append(candidate.get('metadata_retry_at', 0))
        elif _candidate_artwork_pending(candidate):
            deadlines.append(candidate.get('artwork_retry_at', 0))
    return min(deadlines, default=0)


def describe_candidates(evidence, *, store, now=None):
    """Name Track Info review candidates without resolving or linking them."""
    now = time.time() if now is None else now
    candidates = []
    for candidate in evidence['candidates']:
        if candidate_details_pending(candidate):
            if candidate.get('metadata_retry_at', 0) > now:
                candidates.append(candidate)
                continue
            try:
                recording = musicbrainz.recording_details(candidate['recording_id'], store=store)
            except IntegrationUnavailable as error:
                # Keep earlier candidates and defer only this unfinished lookup.
                # A provider-wide outage also makes later lookups cheap to defer.
                retry_at = max(now + LOOKUP_RETRY_SECONDS,
                               error.retry_at if isfinite(error.retry_at) else 0)
                candidates.append({**candidate, 'metadata_retry_at': retry_at})
                continue
            except HTTPError as error:
                if error.code != 404:
                    raise
                recording = {}
            candidate = {key: value for key, value in candidate.items() if key != 'metadata_retry_at'}
            title = (recording.get('title') or '').strip()
            artist = _artist(recording)
            if recording.get('id') == candidate['recording_id'] and title and artist:
                releases = [release for release in recording.get('releases', ()) if release.get('title')]
                length = recording.get('length')
                candidate = {**candidate, 'title': title, 'artist': artist, 'metadata_status': 'ready',
                             'review_metadata_version': REVIEW_METADATA_VERSION,
                             'disambiguation': (recording.get('disambiguation') or '').strip(),
                             'musicbrainz_duration': length / 1000 if type(length) is int and length > 0 else None,
                             'year': musicbrainz._earliest_year([recording]),
                             'releases': list(dict.fromkeys(release['title'] for release in releases))}
                release_ids = [release['id'] for release in releases if isinstance(release.get('id'), str)
                               and re.fullmatch(r'[0-9a-fA-F-]{36}', release['id'])]
                candidate['release_ids'] = release_ids
            else:
                candidate = {**candidate, 'metadata_status': 'missing_metadata',
                             'review_metadata_version': REVIEW_METADATA_VERSION}
        if (_candidate_artwork_pending(candidate) and candidate.get('release_ids')
                and candidate.get('artwork_retry_at', 0) <= now):
            with coverart.access(store):
                artwork = coverart.lookup(candidate['release_ids'])
            candidate = {**candidate, 'artwork_status': artwork.status}
            if artwork.url:
                candidate['thumbnail'] = artwork.url
            if artwork.status == 'retry':
                candidate['artwork_retry_at'] = now + artwork.retry_in
            else:
                candidate.pop('artwork_retry_at', None)
        candidates.append(candidate)
    return {'identity_evidence': {**evidence, 'candidates': candidates}}


def _filename_title_parts(title):
    text = (title or '').strip()
    # A featured performer is a credit, not a different mix. Keep actual remix,
    # edit and live qualifiers when comparing recording titles.
    text = re.sub(r'\s*[\(\[]\s*(?:featuring|feat\.?|ft\.?)\s+[^\)\]]+[\)\]]', '', text, flags=re.I)
    parts = re.fullmatch(r'(.+?)\s*[\(\[]([^\)\]]+)[\)\]]', text)
    return (recording_title(parts[1]), recording_title(parts[2])) if parts else (recording_title(text), '')


def featured_credits_match(title, candidate):
    """Move featured names into the credit comparison rather than dropping them."""
    features = lambda value: re.findall(
        r'[\(\[]\s*(?:featuring|feat\.?|ft\.?)\s+([^\)\]]+)[\)\]]', value or '', flags=re.I)
    credited = ' feat. '.join([candidate.get('artist') or '', *features(candidate.get('title'))])
    return all(_artist_rank(name.strip(), credited) is not None for name in features(title))


def _filename_title_matches(filename, candidate):
    return _filename_title_rank(filename, candidate) is not None


def _name(value, *, folded=False):
    # NFKD does not transliterate the Nordic letters used in Trentemøller.
    if folded:
        value = value.translate(str.maketrans({'ø': 'o', 'Ø': 'O', 'æ': 'ae', 'Æ': 'Ae', 'ß': 'ss'}))
    return ''.join(character for character in unicodedata.normalize('NFKD', value).casefold()
                   if character.isalnum())


def _filename_title_rank(filename, candidate):
    if _name(filename) == _name(candidate):
        return 0
    folded = lambda text: text.translate(str.maketrans({'ø': 'o', 'Ø': 'O', 'æ': 'ae', 'Æ': 'Ae', 'ß': 'ss'}))
    if _name(filename, folded=True) == _name(candidate, folded=True):
        return 1
    file_base, file_version = _filename_title_parts(folded(filename))
    named_base, named_version = _filename_title_parts(folded(candidate))
    if not named_base or bool(file_version) != bool(named_version):
        return None
    # Short titles must agree exactly; the version still has to agree too.
    if file_base != named_base and (len(file_base) < 8 or Levenshtein.distance(file_base, named_base) > 1):
        return None
    if file_version != named_version and (len(file_version) < 8 or Levenshtein.distance(file_version, named_version) > 2):
        return None
    return 2


def _artist_rank(artist, credited):
    if not artist:
        return 3
    if _name(artist) == _name(credited):
        return 0
    if _name(artist, folded=True) == _name(credited, folded=True):
        return 1
    names = re.split(r'\s+(?:featuring|feat\.?|ft\.?|&|and|x)\s+', credited, flags=re.I)
    return 2 if _name(artist, folded=True) in {_name(name, folded=True) for name in names} else None


def filename_candidate_rank(candidate, row, *, patterns=None):
    matches = []
    for option in local_filename_formats.options(row, patterns):
        candidate_title = full_title(described(candidate)) if title_parts(option)[1] else candidate.get('title') or ''
        title = _filename_title_rank(full_title(option), candidate_title)
        artist = _artist_rank(option['artist'], candidate.get('artist') or '')
        if not featured_credits_match(full_title(option), candidate):
            artist = None
        if title is not None:
            matches.append((option, title, artist))
    # A title-only interpretation cannot erase a conflicting artist prefix.
    if any(option['artist'] for option, _, _ in matches):
        matches = [item for item in matches if item[0]['artist']]
    duration = candidate.get('musicbrainz_duration')
    delta = abs(duration - row['duration']) if duration is not None and row.get('duration') else float('inf')
    ranks = [(artist, title, delta) for _, title, artist in matches if artist is not None]
    return min(ranks) if ranks else None


def filename_artist_conflict(candidate, file, *, filename=False, patterns=None):
    """Recognize an artist prefix only when an untagged filename has one."""
    artist = file.get('artist') or ''
    if filename and not artist:
        options = local_filename_formats.options(file, patterns)
        matching = [option for option in options if _filename_title_matches(
            full_title(option), full_title(described(candidate)) if title_parts(option)[1] else candidate.get('title') or '')]
        named = [option for option in (matching or options) if option['artist']]
        if named:
            return all(_artist_rank(option['artist'], candidate.get('artist') or '') is None for option in named)
    if not artist or not candidate.get('artist'):
        return False
    return _artist_rank(artist, candidate['artist']) is None


def _filename_comparison_pending(candidate):
    # Older saved details may lack release IDs but already verify the names
    # and duration. Acquiring cover references cannot change that comparison.
    return candidate_metadata_pending(candidate) or (candidate_details_pending(candidate) and not (
        candidate.get('title') and candidate.get('artist')
        and candidate.get('musicbrainz_duration') is not None))


def resolve_ambiguous_evidence(evidence, row, *, store, now=None):
    """Corroborate credible fingerprints with names, including weak single matches."""
    patterns = local_filename_formats.enabled(local_filename_formats.load(getattr(store, 'settings', None)))
    described = {**describe_candidates(evidence, store=store, now=now)['identity_evidence'],
                 'filename_matcher': FILENAME_MATCHER_VERSION, 'filename_formats': patterns}
    if described['reason'] not in ('ambiguous', 'weak_match') or not row.get('title'):
        return {'identity_evidence': described}
    complete = [candidate for candidate in described['candidates'] if not _filename_comparison_pending(candidate)]
    selected = filename_selection(complete, row, patterns=patterns)
    # An unrelated named remix need not finish its comparison or artwork reads
    # before a verified filename match is usable. Unfinished candidates with
    # matching or unknown names can still compete, so keep waiting for those.
    competing = any(_filename_comparison_pending(candidate) and (
        not candidate.get('title') or not candidate.get('artist')
        or candidate_name_rank(candidate, row, patterns=patterns) is not None)
        for candidate in described['candidates'])
    if selected is None or competing:
        return {'identity_evidence': described}
    selected = {**described, 'reason': 'metadata_pending', 'selected': selected['recording_id'],
                'selection': 'tags' if local_filename_formats.tagged(row) else 'filename'}
    return resolve_evidence(selected, row, store=store, now=now)


def filename_selection(candidates, row, *, patterns=None):
    """Choose a unique best verified fingerprint candidate; never resolve real ties.

    Require agreement with the filename's title and any named mix, then prefer
    exact artist credit, title spelling and measured duration. Close matches
    may be selected automatically even when MusicBrainz lists distinct mixes
    under the same title; duration is a preference, not proof of the exact mix.
    Fingerprint score alone cannot distinguish names on the same fingerprint.
    """
    matches = [candidate for candidate in candidates
               if candidate.get('confirmable')
               and candidate.get('metadata_status') == 'ready'
               and not candidate_duration_conflict(candidate, row.get('duration'))
               and candidate.get('musicbrainz_duration') is not None
               and candidate_name_rank(candidate, row, patterns=patterns) is not None]
    if matches:
        best = min(candidate_name_rank(candidate, row, patterns=patterns) for candidate in matches)
        matches = [candidate for candidate in matches if candidate_name_rank(candidate, row, patterns=patterns) == best]
    if len(matches) != 1 or matches[0].get('score', 0) < .90:
        return None
    return matches[0]


def candidate_name_rank(candidate, row, *, patterns=None):
    if not local_filename_formats.tagged(row):
        return filename_candidate_rank(candidate, row, patterns=patterns)
    names = local_filename_formats.embedded_names(row)
    if (not names['artist'] or not names['title']
            or recording_title(names['title']) != recording_title(candidate.get('title') or '')):
        return None
    artist = _artist_rank(names['artist'], candidate.get('artist') or '')
    if artist is None:
        return None
    length = candidate.get('musicbrainz_duration')
    return (artist, 0, abs(length - row['duration']) if length is not None else float('inf'))


def candidate_comparison(candidate, file, *, filename=False, patterns=None):
    """Describe the evidence a listener can compare; never choose an identity."""
    differences = []
    titles = [file.get('title') or '']
    if filename:
        # Untagged files often include an artist before the song title. Compare
        # that title too, retaining the entire named version and the original
        # title for filenames whose song name itself contains a spaced dash.
        titles = [full_title(option) for option in local_filename_formats.options(file, patterns)]
    if titles and candidate.get('title') and not any(
            _filename_title_matches(title, full_title(described(candidate))
                                    if title_parts({'title': title})[1] else candidate['title'])
            or recording_title(title) == recording_title(candidate['title']) for title in titles):
        differences.append('The title differs from this file.')
    if filename_artist_conflict(candidate, file, filename=filename, patterns=patterns):
        differences.append('The artist name differs from this file.')
    duration = candidate.get('musicbrainz_duration')
    if duration and file.get('duration'):
        delta = round(duration - file['duration'])
        if not durations_agree(duration, file['duration']):
            differences.append(f"This recording is {abs(delta)} seconds {'longer' if delta > 0 else 'shorter'} than the file.")
    return differences


def _verified_recording(recording_id, row, *, store, allow_filename_artist_conflict=False):
    duration = row['duration']
    try:
        recording = musicbrainz.recording_details(recording_id, store=store)
    except HTTPError as error:
        if error.code != 404:
            raise
        return None, 'missing_metadata'
    if recording.get('id') != recording_id or not _near_duration(recording, duration):
        return None, 'metadata_duration'
    names = local_filename_formats.embedded_names(row)
    if ((names['artist'] and not musicbrainz.matches_recording(
            recording, names['title'] or recording.get('title') or '', names['artist']))
            or (names['title'] and recording_title(names['title']) != recording_title(recording.get('title') or ''))):
        return None, 'tag_conflict'
    title = (recording.get('title') or '').strip()
    artist = _artist(recording)
    if not title or not artist:
        return None, 'missing_metadata'
    patterns = local_filename_formats.enabled(local_filename_formats.load(getattr(store, 'settings', None)))
    if (not local_filename_formats.tagged(row) and not allow_filename_artist_conflict
            and filename_artist_conflict({'title': title, 'artist': artist}, row, filename=True, patterns=patterns)):
        return None, 'filename_conflict'
    match = {'recording_id': recording_id, 'title': title, 'artist': artist,
             'matcher': MATCHER_VERSION,
             'duration': duration, 'musicbrainz_duration': round(recording['length'] / 1000)}
    credits = []
    for credit in recording.get('artist-credit', ()):
        if isinstance(credit, dict):
            entity = credit.get('artist') or {}
            if name := credit.get('name') or entity.get('name'):
                credits.append({'name': name, 'id': entity.get('id')})
    if credits:
        match['artist_credit'] = credits
    if isinstance(recording.get('disambiguation'), str) and recording['disambiguation'].strip():
        match['disambiguation'] = recording['disambiguation'].strip()[:500]
    match.update(_recording_release_metadata(recording))
    if work := musicbrainz.work_candidate(recording_id, recording):
        match['composition'] = {**work, 'reference': work['work_reference']}
    return match, None


def _recording_release_metadata(recording):
    """Retain release choices; only a shared title is safe as a scalar album."""
    releases = {}
    for item in recording.get('releases') or ():
        if not isinstance(item, dict) or not isinstance(item.get('id'), str) or not item['id']:
            continue
        releases[item['id']] = {
            'id': item['id'],
            'title': item['title'].strip() if isinstance(item.get('title'), str) else '',
            'date': item['date'] if isinstance(item.get('date'), str) else '',
        }
    _, year = musicbrainz.project([recording], recording)
    details = {'musicbrainz': recording, 'release_details': list(releases.values()),
               'first_release_date': recording.get('first-release-date') or '',
               'year': year or ''}
    if releases:
        details['release_references'] = list(releases)
        titles = {release['title'] for release in releases.values() if release['title']}
        if len(titles) == 1 and all(release['title'] for release in releases.values()):
            details['album'] = next(iter(titles))
            if len(releases) == 1:
                details['release_reference'] = next(iter(releases))
    return details


def complete_verified_metadata(match, *, store):
    """Fill saved identifications without reconsidering their audio decision."""
    try:
        recording = musicbrainz.recording_details(match['recording_id'], store=store)
    except HTTPError as error:
        if error.code != 404:
            raise
        recording = {}
    if recording.get('id') != match['recording_id']:
        return {**match, 'release_details': []}
    # A later MusicBrainz response may widen the release list. Do not retain an
    # earlier single-album choice when the current evidence no longer supports it.
    refreshed = {key: value for key, value in match.items()
                 if key not in ('album', 'release_reference', 'release_references')}
    return {**refreshed, **_recording_release_metadata(recording)}
