"""Metadata evidence for the same recording, shared by imports and local audio.

YouTube supplies descriptions, not audio fingerprints. A name match never creates
a verified MusicBrainz identity. Explicit versions and conflicting durations veto
a match; absent metadata does not. Several uploads can describe one recording.
"""
import math
import re
import unicodedata
from rapidfuzz.distance import Levenshtein

from yt_playlist.util.duration import parse_duration
from yt_playlist.util.matching import recording_duration_matches
from yt_playlist.util.recording_names import full_title, title_parts


def text_key(value):
    value = unicodedata.normalize('NFKD', str(value or '')).casefold()
    value = ''.join(c for c in value if not unicodedata.combining(c))
    value = value.translate(str.maketrans({'ø': 'o', 'ł': 'l', 'đ': 'd', 'ð': 'd', 'æ': 'ae', 'œ': 'oe'}))
    value = re.sub(r"[’'‘]", '', value)
    value = re.sub(r'(?<!\w)(?:[^\W\d_]\.)+[^\W\d_]\w*|(?<!\w)(?:[^\W\d_]\.){2,}',
                   lambda match: match[0].replace('.', ''), value)
    value = re.sub(r'\b(?:and)\b|&', ' and ', value)
    return ' '.join(''.join(c if c.isalnum() else ' ' for c in value).split())


def nearby_spelling(left, right, *, limit=2):
    """Share one edit allowance across all normalized components of a name."""
    if len(left) != len(right):
        return False
    for a, b in zip(left, right):
        limit -= Levenshtein.distance(a, b, score_cutoff=limit)
        if limit < 0:
            return False
    return True


def title_key(value):
    """Keep named mixes, edits, live performances and mixed/unmixed distinctions."""
    title = full_title(value)
    title = re.sub(r'\s*[\[(](?:feat\.?|ft\.?|featuring)\s+[^)\]]+[)\]]',
                   lambda match: match[0] if re.search(r'\b(?:remix|mix|edit)\b', match[0], re.I) else '',
                   title, flags=re.I)
    # A guest suffix is disposable; a remixer's credit is part of the version.
    if not re.search(r'\b(?:feat\.?|ft\.?|featuring)\s+.*\b(?:remix|mix|edit)\b', title, re.I):
        title = re.sub(r'\s*\b(?:feat\.?|ft\.?|featuring)\s+.*$', '', title, flags=re.I)
    title = re.sub(r'\s*[\[(](?:official\s+)?(?:audio|video|music video|lyrics?|lyric video)[)\]]\s*$', '', title, flags=re.I)
    # Dash, bracket and parenthesis versions describe the same words. Keep all
    # named qualifiers rather than treating every bracket as disposable noise.
    title = re.sub(r'\b(?:\d{4}\s*[-–]?\s*)?remaster(?:ed)?(?:\s+\d{4})?\b', '', title, flags=re.I)
    title = re.sub(r'\boriginal\s+(?:\d{4}\s+)?(?:album\s+)?(?:mix|version)\b|\balbum version\b', '', title, flags=re.I)
    title = re.sub(r'\s*(?:[-–—]\s*|[\[(]\s*)original\s*[\])]?$', '', title, flags=re.I)
    title = re.sub(r'([\[(])\s*mix cut\s*([\])])', r'\1Mixed\2', title, flags=re.I)
    title = re.sub(r'\s+[-–—]\s+mix cut\s*$', ' - Mixed', title, flags=re.I)
    key = text_key(title).replace(' vs ', ' versus ')
    key = re.sub(r'\b(?:pt|part)\s*(\d+)\b', r'part \1', key)
    key = re.sub(r'\b(vocal|instrumental) mix\b', r'\1', key)
    return key, ''


def duration(row):
    value = row.get('duration_s') or row.get('duration_seconds') or row.get('duration')
    if isinstance(value, str):
        value = parse_duration(value)
    return value if type(value) in (int, float) and math.isfinite(value) and value > 0 else None


def artist_key(value):
    key = text_key(value).removeprefix('the ').replace('μ', 'u')
    # Initialisms written with separators are the same name: M/A/R/R/S, MARRS.
    return ''.join(key.split()) if all(len(word) == 1 for word in key.split()) else key


def artists(row, aliases=None):
    credits = row.get('credits') or row.get('artists') or []
    names = [c.get('name') or c.get('credit') for c in credits
             if isinstance(c, dict) and (c.get('name') or c.get('credit'))]
    if not names:
        names = [row.get('artist') or '']
    names = [part for name in names for part in re.split(
        r'\s*[,;]\s*|(?<=\w)\s*&\s*(?=\w)|\s+(?:and|x|feat\.?|ft\.?|featuring|with|vs\.?)\s+',
        name, flags=re.I)]
    aliases = aliases or {}
    return frozenset(aliases.get(key, key) for name in names if (key := artist_key(name)))


_ALBUM_EDITION_RE = re.compile(
    r'\s+(?:(?:\d+(?:st|nd|rd|th)\s+)?anniversary(?:\s+(?:super\s+)?(?:deluxe|expanded|special|remaster(?:ed)?))*(?:\s+(?:edition|version))?|'
    r'(?:super\s+)?deluxe(?:\s+(?:edition|version|remaster(?:ed)?))*|'
    r'expanded(?:\s+(?:edition|version))?|special(?:\s+(?:edition|version))?|'
    r'complete(?:\s+(?:edition|version))?|collector[\'’]?s(?:\s+(?:edition|version))?|'
    r'(?:\d{4}\s+)?(?:(?:\d+(?:st|nd|rd|th)\s+)?anniversary\s+)?'
    r'remaster(?:ed)?(?:\s+\d{4})?(?:\s+(?:edition|version))?|'
    r'(?:with\s+)?bonus(?:\s+tracks?)?(?:\s+(?:edition|version))?|'
    r'dj\s+mix|mixed(?:\s+version)?|explicit|clean)$',
    re.I,
)


def album_key(value, artist=''):
    """Normalize album titles across edition and DJ-mix suffixes without collapsing volumes."""
    title = str(value or '')
    if artist:
        parts = re.split(r'\s+[-–—]\s+', title, maxsplit=1)
        artist_names = {text_key(artist), *artists({'artist': artist})}
        if len(parts) == 2 and text_key(parts[0]) in artist_names:
            title = parts[1]
    title = re.sub(r'\s*[\[(](?:feat\.?|ft\.?|featuring)\s+[^)\]]+[)\]]', '', title, flags=re.I)
    normalized = text_key(title)
    while True:
        shorter = _ALBUM_EDITION_RE.sub('', normalized).strip()
        if shorter == normalized:
            return normalized
        normalized = shorter


def _is_mix_album(row):
    if row.get('mix_context') == 'mixed':
        return True
    name = album(row)
    return bool(name and re.search(r'(?:[\[(]\s*(?:dj\s+mix|mixed(?:\s+version)?)\s*[\])]|:\s*dj\s+mix\b)', name, re.I))


def album(row):
    value = row.get('album') or ''
    return value.get('name') or '' if isinstance(value, dict) else value


def title_keys(row):
    """Index literal descriptions and a credited performer's video-title prefix."""
    keys = {title_key(row)}
    descriptions = [full_title(row)]
    if row.get('provider_title'):
        keys.add(title_key({**row, 'title': row['provider_title'], 'version': ''}))
        descriptions.append(row['provider_title'])
    credits = row.get('credits') or row.get('artists') or []
    names = [row.get('artist') or '', *[c.get('name') or c.get('credit') or ''
                                      for c in credits if isinstance(c, dict)]]
    prefixes = {text_key(name) for name in names if name}
    for title in descriptions:
        credit = re.fullmatch(r'(.+?)\s*[\[(]([^()\[\]]+)[)\]]', title)
        if (credit and len(artists(row)) > 1
                and not re.search(r'\b(?:remix|mix|edit|live|instrumental|demo|acoustic)\b', credit[2], re.I)
                and artists({'artist': credit[2]}) == artists(row)):
            keys.add(title_key({'title': credit[1]}))
        parts = re.split(r'\s+[-–—]\s+|\s*:\s*', title, maxsplit=1)
        if len(parts) == 2 and text_key(parts[0]) in prefixes:
            keys.add(title_key({'title': parts[1]}))
    return keys


_GENERIC_EDIT_RE = re.compile(
    r'\s*(?:[-–—]\s*|[\[(]\s*)(?:single(?: mix| version)?|radio (?:edit|mix|version)|edit)\s*[\])]?$',
    re.I,
)
_EXTENDED_EDIT_RE = re.compile(
    r'\s*(?:[-–—]\s*|[\[(]\s*)(?:single(?: mix| version)?|radio (?:edit|mix|version)|edit|'
    r'extended(?:\s+(?:mix|version))?|club(?:\s+mix)?|album(?:\s+(?:mix|version))?)\s*[\])]?$',
    re.I,
)
_MIX_EXCERPT_RE = re.compile(
    r'\s*(?:[-–—]\s*|[\[(]\s*)(?:mixed|mix cut)\s*[\])]?$',
    re.I,
)


def _unqualified_keys(row, *, include_extended=False, include_mixed=False):
    # Only a separately written generic edition can be omitted. Named remixes,
    # mixed excerpts and instrumental/live versions remain explicit identity.
    pattern = _EXTENDED_EDIT_RE if include_extended else _GENERIC_EDIT_RE
    base = full_title(row)
    title = pattern.sub('', base)
    if include_mixed and title == base:
        title = _MIX_EXCERPT_RE.sub('', base)
    return title_keys({**row, 'title': title, 'version': ''}) if title != base else set()


def index_keys(row):
    return title_keys(row) | _unqualified_keys(row, include_extended=True, include_mixed=True)


def _titles_agree(wanted, candidate, measured):
    left, right = title_keys(wanted), title_keys(candidate)
    if left & right:
        return True
    same_album = bool(album(wanted)) and album_key(album(wanted)) == album_key(album(candidate))
    same_mix_album = (_is_mix_album(wanted) or _is_mix_album(candidate)) and same_album
    if not measured and not same_mix_album:
        return False
    first = _unqualified_keys(wanted, include_extended=measured and same_album, include_mixed=same_mix_album)
    second = _unqualified_keys(candidate, include_extended=measured and same_album, include_mixed=same_mix_album)
    # An absent label can be supported by duration (with a matching album for
    # extended/club mixes, or a shared DJ-mix album for - Mixed / Mix Cut); two
    # conflicting explicit editions never match.
    return bool(first & right if not second else second & left if not first else False)


def comparison(wanted, candidate, *, aliases=None, require_duration=False):
    if (not wanted.get('title') or not candidate.get('title')
            or any(text_key(row.get('title')) in ('deleted video', 'private video')
                   for row in (wanted, candidate))):
        return 'missing_title'
    first, second = duration(wanted), duration(candidate)
    if (require_duration or candidate.get('metadata_basis') == 'video_title') and (first is None or second is None):
        return 'missing_duration'
    if not recording_duration_matches(first, second):
        return 'different_duration'
    if not _titles_agree(wanted, candidate, first is not None and second is not None):
        return 'different_title_or_version'
    support = (first is not None and second is not None
               or bool(album(wanted)) and album_key(album(wanted)) == album_key(album(candidate)))
    return performer_comparison(wanted, candidate, aliases=aliases, supported=support)


def performer_ids_equivalent(left_ids, right_ids, left_profiles=None, right_profiles=None):
    """Match performer sets directly, or across unmerged single-namespace artist duplicates."""
    left_set, right_set = set(left_ids), set(right_ids)
    if left_set == right_set:
        return True
    if not left_profiles or not right_profiles or len(left_set) != len(right_set):
        return False
    shared = left_set & right_set
    left_diff = [profile for profile in left_profiles if profile['artist_id'] not in shared]
    right_diff = [profile for profile in right_profiles if profile['artist_id'] not in shared]
    if not left_diff or len(left_diff) != len(right_diff):
        return False
    left_by_key = {profile['key']: profile for profile in left_diff if profile.get('key')}
    right_by_key = {profile['key']: profile for profile in right_diff if profile.get('key')}
    if len(left_by_key) != len(left_diff) or len(right_by_key) != len(right_diff):
        return False
    if set(left_by_key) != set(right_by_key):
        return False
    # Differing artist IDs can represent the same performer only when each came
    # from disjoint provider namespaces (e.g. YouTube vs MusicBrainz); two distinct
    # artists from the same provider remain distinct.
    return all(
        left_by_key[key]['providers']
        and right_by_key[key]['providers']
        and not (left_by_key[key]['providers'] & right_by_key[key]['providers'])
        for key in left_by_key
    )


def performer_comparison(wanted, candidate, *, aliases=None, supported=False):
    """Compare complete credits, allowing provider grouping with independent support."""
    wanted_ids, candidate_ids = wanted.get('performer_ids'), candidate.get('performer_ids')
    if wanted_ids and candidate_ids:
        if set(wanted_ids) == set(candidate_ids):
            return 'matched'
        if supported and performer_ids_equivalent(
            wanted_ids, candidate_ids, wanted.get('performer_profiles'), candidate.get('performer_profiles')
        ):
            return 'matched'
        return 'different_performers'
    left, right = artists(wanted, aliases), artists(candidate, aliases)
    if not left or not right:
        return 'missing_artist'
    if left == right:
        return 'matched'
    # Providers sometimes omit guest credits. A shared primary artist alone is
    # insufficient: require agreeing release or duration as independent support.
    same_credit = (sorted(word for name in left for word in name.split())
                   == sorted(word for name in right for word in name.split()))
    return 'matched' if supported and (left < right or right < left or same_credit) else 'different_performers'


def import_spelling_agrees(wanted, candidate, aliases=None):
    """A close spelling needs both timing and independent credit evidence."""
    first, second = duration(wanted), duration(candidate)
    if not first or not second or abs(first - second) > 2:
        return False
    if wanted.get('performer_ids') and candidate.get('performer_ids') and (
            performer_comparison(wanted, candidate, aliases=aliases, supported=True) != 'matched'):
        return False
    left, right = title_key(wanted)[0], title_key(candidate)[0]
    if not left or not right:
        return False
    a, b = artists(wanted, aliases), artists(candidate, aliases)
    if not a or not b:
        return False
    if left == right:
        if album(wanted) and text_key(album(wanted)) == text_key(album(candidate)):
            # A release credit can independently spell out a shortened artist
            # name. Keep numeric components intact (e.g. 16BL and 16 Bit Lolitas).
            for short, full in ((a, b), (b, a)):
                if len(short) == len(full) == 1:
                    name = next(iter(full))
                    credit = next(iter(short))
                    if (text_key(album(wanted)) != left and abs(first - second) <= 1
                            and name.startswith(credit) and len(name) > len(credit)):
                        # Regional credits can shorten a mononym or omit the
                        # ensemble suffix on a release by the same performer.
                        if (name.isalpha() and len(credit) >= 3 and nearby_spelling((credit,), (name,))
                                or len(credit.split()) >= 2 and name[len(credit):] in {
                                    ' band', ' orchestra', ' trio', ' quartet', ' experience'}):
                            return True
                    initials = ''.join(w if w.isnumeric() else w[0] for w in name.split())
                    if (len(initials) >= 3 and initials in short and len(name.split()) >= 2
                            and f' {name} ' in f' {text_key(album(wanted))} '):
                        return True
            # The release and guest credit distinguish an omitted article
            # from two unrelated artists with overlapping names.
            primary = artist_key(wanted.get('artist') or '')
            if (primary.startswith(('la ', 'le ', 'los ', 'las '))
                    and primary.split(' ', 1)[1] in b and len(primary) >= 10
                    and all(guest in text_key(full_title(candidate)) for guest in a - {primary})):
                return True
        if len(a - b) != 1 or len(b - a) != 1:
            return False
        x, y = next(iter(a - b)), next(iter(b - a))
        if x.replace(' ', '') == y.replace(' ', ''):
            return True
        if x.removeprefix('dj ') == y.removeprefix('dj ') and a & b:
            return True
        return (min(len(x), len(y)) >= 8 and not any(c.isdigit() for c in x + y)
                and nearby_spelling((x,), (y,), limit=1))
    if performer_comparison(wanted, candidate, aliases=aliases, supported=True) != 'matched':
        return False
    markers = {'mix', 'remix', 'edit', 'live', 'vip', 'dub', 'mixed', 'unmixed',
               'club', 'radio', 'extended', 'instrumental', 'acoustic', 'vocal', 'demo'}
    # Allow mix/remix variation only on a separately named version.
    if all(re.search(r'\b(?:mix|remix)$', title) for title in (left, right)):
        names = [title.rsplit(' ', 1)[0].replace(' ', '') for title in (left, right)]
        versions = [text_key(title_parts(row)[1]).split()[:-1] for row in (wanted, candidate)]
        if (names[0] == names[1] and versions[0] == versions[1]
                and set(versions[0]) - markers - {'original', 'album', 'single'}):
            return True
    # A dropped letter must not erase a conflicting version, volume or part number.
    words, other = left.split(), right.split()
    if len(words) != len(other) or min(len(left), len(right)) < 12:
        return False
    differences = [(x, y) for x, y in zip(words, other) if x != y]
    if len(differences) != 1:
        return False
    x, y = differences[0]
    if x in markers or y in markers or not (x + y).isalpha():
        return False
    return (max(len(x), len(y)) >= 4 and nearby_spelling((x,), (y,), limit=1)
            and (x in a or y in a or x in b or y in b
                 or (len(words) >= 4 and bool(markers.intersection(words)))))


def unavailable_source(row):
    return (row.get('isAvailable') is False or row.get('available') in (False, 0)
            or text_key(row.get('title')) in ('deleted video', 'private video'))


def agrees(wanted, candidate, *, aliases=None, require_duration=False):
    return comparison(wanted, candidate, aliases=aliases, require_duration=require_duration) == 'matched'


def select(wanted, rows, *, aliases=None, youtube=False, compare=None):
    compare = compare or (lambda left, right: comparison(left, right, aliases=aliases))
    compared = [(row, compare(wanted, row)) for row in rows]
    if youtube:
        compared = [(row, 'unavailable' if reason == 'matched' and unavailable_source(row)
                     else reason) for row, reason in compared]
    evidence = [dict(recording_id=row.get('recording_id'), video_id=row.get('videoId') or row.get('video_id'),
                     title=full_title(row), artists=sorted(artists(row, aliases)), album=album(row),
                     duration_s=duration(row), reason=reason,
                     **{field: row[field] for field in ('provider_title', 'provider_artists', 'metadata_basis',
                                                       'uploaders', 'unclassified_credits')
                        if field in row})
                for row, reason in compared]
    def result(status, match=None):
        return {'status': status, 'match': match, 'comparisons': evidence}
    matching = [row for row, reason in compared if reason == 'matched']
    # Historical attribution identifies a recording even when its audio source
    # is no longer playable. Availability only limits a requested YouTube source.
    usable = [row for row in matching if not youtube or (row.get('videoId') or row.get('video_id'))]
    if not usable:
        return result('unavailable' if matching or any(reason == 'unavailable'
                      for _, reason in compared) else 'unmatched')
    def identities(rows):
        return {row.get('recording_id') or row.get('videoId') or row.get('video_id')
                or row.get('identity_key') for row in rows}
    groups = identities(usable)
    if len(groups) > 1:
        supported = [row for row in usable if album(wanted)
                     and album_key(album(wanted)) == album_key(album(row))]
        if supported:
            usable = supported
        # Equal titles alone cannot collapse different recordings. An agreeing
        # source duration or shared release supports equivalent provider uploads;
        # every upload must still agree in title, performers and measured length.
        # Unmerged catalog rows sharing the exact verified MusicBrainz recording
        # ID also represent the same recording.
        first = usable[0]
        release_support = album(first) and all(album_key(album(first)) == album_key(album(row))
                                                for row in usable[1:])
        mbids = {row.get('mb_recording_id') for row in usable}
        same_mbid = len(mbids) == 1 and bool(next(iter(mbids)))
        has_catalog = any(row.get('recording_id') for row in usable)
        equivalent = (
            (same_mbid and has_catalog
             and all(agrees(left, right, aliases=aliases)
                     for index, left in enumerate(usable) for right in usable[index + 1:]))
            or (youtube and not has_catalog
                and (duration(wanted) or release_support)
                and all(agrees(left, right, aliases=aliases, require_duration=True)
                        for index, left in enumerate(usable) for right in usable[index + 1:]))
        )
        if len(identities(usable)) > 1 and not equivalent:
            return result('ambiguous')
    def preference(row):
        playable = bool(row.get('videoId') or row.get('video_id')) and not unavailable_source(row)
        return (not playable,
                row.get('metadata_basis') == 'video_title',
                album_key(album(row)) != album_key(album(wanted)),
                abs(duration(wanted) - duration(row)) if duration(wanted) and duration(row) else math.inf,
                str(row.get('videoId') or row.get('video_id') or row.get('recording_id')))
    return result('matched', min(usable, key=preference))


def description_key(row):
    return frozenset(title_keys(row)), artists(row), text_key(album(row)), duration(row)


def same_playlist(source, target, *, aliases=None, equivalent=None):
    """Compare every occurrence, preserving multiplicity and recording versions."""
    if len(source) != len(target):
        return False
    equivalent = equivalent or (lambda left, right: agrees(left, right, aliases=aliases))
    possible = [[index for index, candidate in enumerate(target)
                 if equivalent(row, candidate)] for row in source]
    assigned = {}
    def place(index, seen):
        for slot in possible[index]:
            if slot in seen:
                continue
            seen.add(slot)
            if slot not in assigned or place(assigned[slot], seen):
                assigned[slot] = index
                return True
        return False
    return all(place(index, set()) for index in sorted(range(len(source)), key=lambda i: len(possible[i])))


def provider_description(payload):
    """Project MusicBrainz facts without promoting a search lead to an identity."""
    credits = [credit for credit in payload.get('artist-credit', ()) if isinstance(credit, dict)]
    identifiers = [credit['artist']['id'] for credit in credits
                   if isinstance(credit.get('artist'), dict) and credit['artist'].get('id')]
    return dict(title=payload.get('title'),
        artists=[{'name': credit.get('name') or (credit.get('artist') or {}).get('name')}
                 for credit in credits],
        performer_ids=identifiers if len(identifiers) == len(credits) else [],
        duration_s=payload['length'] / 1000 if type(payload.get('length')) is int else None)


def corroborates(row, payload, *, aliases=None):
    """Require the lead's own release and measured recording description to agree."""
    release = text_key(str(album(row)).replace('.', ''))
    releases = {text_key(item.get('title', '').replace('.', ''))
                for item in payload.get('releases', ()) if isinstance(item, dict)}
    qualifier = payload.get('disambiguation') or ''
    # A bare provider title must not conceal a conflicting live/mix/edit label.
    if re.search(r'\b(?:remix|mix|edit|live|instrumental|demo|alternate|acoustic)\b', qualifier, re.I):
        described = {**provider_description(payload), 'version': qualifier}
        if not _titles_agree(row, described, False):
            return False
    return bool(release and release in releases
                and agrees(row, provider_description(payload), aliases=aliases, require_duration=True))


def playlist_remaster_equivalent(wanted, candidate, first, second, *, aliases=None):
    """Original/remaster equivalence is playlist membership, not audio identity.

    Each provider description must independently fit its source. Shared work
    alone is insufficient: require the same performers, release and version,
    plus an explicit remaster and whole-performance relationships on both sides.
    """
    if (not corroborates(wanted, first, aliases=aliases)
            or not corroborates(candidate, second, aliases=aliases)
            or not album(wanted) or text_key(album(wanted)) != text_key(album(candidate))
            or not _titles_agree(wanted, candidate, False)):
        return False
    left, right = provider_description(first), provider_description(second)
    if not left['performer_ids'] or set(left['performer_ids']) != set(right['performer_ids']):
        return False
    qualifiers = [payload.get('disambiguation') or '' for payload in (first, second)]
    if (not any(re.search(r'\bremaster(?:ed)?\b', value, re.I) for value in qualifiers)
            or any(re.search(r'\b(?:remix|mix|edit|live|instrumental|demo|alternate|acoustic)\b', value, re.I)
                   for value in qualifiers)):
        return False
    def works(payload):
        return {relation['work']['id'] for relation in payload.get('relations', ())
                if isinstance(relation, dict) and relation.get('type') == 'performance'
                and relation.get('direction') == 'forward' and relation.get('attributes') == []
                and isinstance(relation.get('work'), dict) and relation['work'].get('id')}
    left_works, right_works = works(first), works(second)
    return len(left_works) == 1 and left_works == right_works


def youtube_row(row):
    """Adapt catalog facts to the existing provider write interface."""
    return {'videoId': row['video_id'], 'title': full_title(row),
            'artists': row.get('credits') or [{'name': row.get('artist') or ''}],
            'album': {'name': album(row), 'id': row.get('album_browse_id')},
            'duration_seconds': duration(row), 'isAvailable': row.get('available'),
            'videoType': row.get('video_type'),
            'thumbnails': [{'url': row['thumbnail']}] if row.get('thumbnail') else [],
            **{field: row[field] for field in ('provider_title', 'provider_artists', 'metadata_basis',
                                              'uploaders', 'unclassified_credits') if field in row}}
