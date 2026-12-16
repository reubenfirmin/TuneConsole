"""Map MusicBrainz evidence to enrichment fields; vendor access belongs to its IAO."""
from contextlib import contextmanager
import logging
import re
import urllib.error
from urllib.parse import urlsplit
from uuid import UUID
from yt_playlist.core.activity import WorkClosing, WorkBudgetExceeded
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.core.recording_matching import text_key as _text_key
from yt_playlist.integrations.musicbrainz import MusicBrainzIAO, TIMEOUT_S, lucene_escape as _lucene_escape
from yt_playlist.util.matching import is_remix, lookup_title, normalize, recording_title
from yt_playlist.util.song_versions import PART_LABEL, TITLE_QUALIFIER, VERSION_LABEL, song_title
from yt_playlist.providers.base import EnrichmentResult, IAOProvider
from yt_playlist.core.metadata_observations import MetadataObservation
from yt_playlist.util.musicbrainz_ids import (
    ALBUM_WORK_MATCHER_VERSION, CREDIT_WORK_MATCHER_VERSION, PERFORMANCE_RELATION,
    SUPPORTED_WORK_MATCHERS, WORK_MATCHER_VERSION, recording_id_from_reference,
)
from yt_playlist.providers import descriptive_tags

logger = logging.getLogger(__name__)

name = "musicbrainz"
_iao = MusicBrainzIAO()
ENRICHMENT_INCLUDES = 'artist-credits+genres+tags+releases+isrcs+work-rels'


_provider = IAOProvider(lambda: _iao)
available, tripped = _provider.available, _provider.tripped


@contextmanager
def access(store=None, *, foreground=None):
    target = _iao._foreground.get() if foreground is None else bool(foreground)
    with _provider.access(store):
        with _iao.foreground(target):
            yield


def probe(track, store=None) -> EnrichmentResult:
    """Look up metadata without applying it; the IAO can persist access cooldowns."""
    observations = []
    credits = []
    with access(store):
        tags, year, mbid, release_ids, isrcs = enrich_full(track["title"], track["artist"],
                                                           recording_id=track.get('mb_recording_id'),
                                                           observations=observations, credits=credits)
    fields = {}
    if credits:
        fields['artist_credits'] = credits
    if year:
        fields["year"] = year
    if mbid:
        fields["mb_recording_id"] = mbid
    if release_ids:
        fields["mb_release_ids"] = release_ids
    if isrcs:
        fields["isrc"] = isrcs
    return EnrichmentResult("musicbrainz", fields, tuple(observations), genre_tags=tuple(tags))

def _get(path, params, *, timeout=TIMEOUT_S):
    return _iao.get(path, params, timeout=timeout)


def enrichment_details(recording_id, *, store=None):
    """Share the same recording response between enrichment and its work fallback."""
    with access(store):
        return _get('recording/' + str(UUID(recording_id)),
                    {'inc': ENRICHMENT_INCLUDES, 'fmt': 'json'})


def work_observation(payload):
    """Retain the requested work relationships, including a completed empty list.

    This is provider evidence, not an accepted catalog relationship. Keep the
    recording title, credits and disambiguation so consumers can check identity
    and version without asking MusicBrainz for the same response again.
    """
    reference = recording_id_from_reference(payload.get('id'))
    if not reference or not isinstance(payload.get('title'), str):
        return None
    relations = payload.get('relations', [])
    if not isinstance(relations, list):
        return None
    value = {key: payload[key] for key in
             ('id', 'title', 'artist-credit', 'disambiguation', 'length', 'releases') if key in payload}
    value['relations'] = []
    for relation in relations:
        if not isinstance(relation, dict) or relation.get('type-id') != PERFORMANCE_RELATION:
            continue
        work = relation.get('work')
        value['relations'].append({
            **{key: relation[key] for key in ('type', 'type-id', 'target-type', 'direction', 'attributes') if key in relation},
            'work': {key: work[key] for key in ('id', 'title') if key in work} if isinstance(work, dict) else work})
    return MetadataObservation('work_relations', value, 'recording', reference, 'reported',
        source_path=f'recording/{reference}:work-rels')


def work_candidate(recording_id, payload):
    """Project an exact recording lookup into a reviewable, whole-work suggestion."""
    if payload.get('id') != recording_id:
        return None
    whole = {}
    for relation in payload.get('relations') or ():
        if relation.get('type-id') != PERFORMANCE_RELATION or relation.get('direction') != 'forward':
            continue
        work = relation.get('work')
        attributes = relation.get('attributes', [])
        if not isinstance(work, dict) or not isinstance(attributes, list) or not all(
                isinstance(attribute, str) for attribute in attributes):
            return None
        if set(attributes) & {'medley', 'partial'}:
            return None
        identifier, title = work.get('id'), work.get('title')
        try:
            external = str(UUID(identifier))
        except (TypeError, ValueError, AttributeError):
            return None
        if not isinstance(title, str) or not 0 < len(title.strip()) <= 500:
            return None
        credits = work.get('relations')
        writers = [{'id': rel['artist'].get('id'), 'name': rel['artist']['name'], 'role': rel['type']}
                   for rel in (credits if isinstance(credits, list) else [])
                   if isinstance(rel, dict) and rel.get('type') in ('writer', 'composer', 'lyricist')
                   and isinstance(rel.get('artist'), dict) and rel['artist'].get('name')]
        # Duplicate links to one work must not erase an earlier version qualifier.
        attributes = sorted(set(attributes) | set(whole.get(external, {}).get('attributes', ())))
        whole[external] = dict(scheme='musicbrainz', recording_reference=recording_id, work_reference=external,
                               title=title, matcher_version=WORK_MATCHER_VERSION, writers=writers,
                               attributes=attributes, relation=PERFORMANCE_RELATION,
                               recording_disambiguation=payload.get('disambiguation') or '')
    return next(iter(whole.values())) if len(whole) == 1 else None


_RELEASE_PART_RE = re.compile(
    r'(?i)\b(?:vol(?:ume)?\.?\s*(?:\d+|[ivx]+)|part\s+(?:\d+|[ivx]+)|pt\.?\s*\d+'
    r'|disc\s*\d+|cd\s*\d+|side\s+[a-d1-4]|chapter\s+\d+|act\s+(?:\d+|[ivx]+))\b'
)
_RELEASE_EDITION_LABEL_RE = re.compile(
    r'(?i)^(?:'
    r'(?:super\s+)?deluxe(?:\s+(?:edition|version|remaster(?:ed)?))*'
    r'|(?:expanded|special|collector[\'’]?s?|limited|international|tour|anniversary'
    r'|standard|digital|bonus\s+tracks?|remaster(?:ed)?|original|re-?issue)\s+(?:edition|version)'
    r'|(?:\d+(?:st|nd|rd|th)\s+)?anniversary(?:\s+(?:super\s+)?(?:deluxe|expanded|special|remaster(?:ed)?))*(?:\s+(?:edition|version))?'
    r'|(?:with\s+)?bonus\s+tracks?(?:\s+(?:edition|version))?'
    r'|(?:\d{4}\s*[-–]?\s*)?remaster(?:ed)?(?:\s+\d{4})?(?:\s+(?:edition|version))?'
    r'|(?:explicit|clean)(?:\s+(?:edition|version))?'
    r'|(?:ep|single)(?:\s+(?:edition|version))?'
    r'|expanded|re-?issue'
    r')$'
)
_TRAILING_BRACKET_RE = re.compile(r'^(?P<base>.+?)\s*[\(\[](?P<label>[^()\[\]]+)[\)\]]\s*$')
_TRAILING_DASH_RE = re.compile(r'^(?P<base>.+?)\s+[-–—:]\s+(?P<label>[^-–—:()\[\]]+)\s*$')
_MEDLEY_RE = re.compile(r'(?i)\b(?:medley|megamix|mashup|mash-up)\b')
_EXTRA_TRACK_VERSION_RE = re.compile(
    r'(?i)^(?:extended|dub|rework|vip|club|radio\s+cut|club\s+cut|mix\s+cut|director[\'’]?s\s+cut)$'
)
_DISAMBIGUATION_VERSION_RE = re.compile(
    r'(?i)\b(?:remix|mix|edit|live|instrumental|demo|alternate|acoustic)\b'
)
_COMPILATION_RELEASE_RE = re.compile(
    r'(?i)(?:'
    r'\b(?:continuous\s+)?dj\s+mix\b'
    r'|\bcontinuous\s+mix\b'
    r'|\bmixed\s*(?:&|and)?\s*(?:compiled\s+)?by\b'
    r'|\bcompiled\s*(?:&|and)?\s*mixed\s+by\b'
    r'|[\[(]\s*(?:un[- ]?mixed|mixed)(?:\s+(?:version|edit|track)s?)?\s*[\])]'
    r'|\b(?:greatest\s+hits|best\s+of|the\s+very\s+best|anthology|retrospective'
    r'|complete\s+recordings|rarities|b[- ]sides|compilation|sampler'
    r'|original\s+(?:motion\s+picture\s+)?soundtrack|soundtrack|ost)\b'
    r'|\b(?:global\s+underground|fabriclive|fabric\s+\d+|balance\s+\d+|dj[- ]kicks'
    r'|late\s+night\s+tales|back\s+to\s+mine|anjunabeats\s+volume|anjunadeep\s+\d+'
    r'|a\s+state\s+of\s+trance)\b'
    r'|(?:[\(\[]\s*(?:ep|single)\s*[\)\]]|\s+[-–—:]\s+(?:ep|single))\s*$'
    r')'
)


def release_title_key(title):
    """Normalize release titles across formatting and edition qualifiers without collapsing volumes/parts."""
    current = str(title or '').strip()
    while current:
        matched = _TRAILING_BRACKET_RE.match(current) or _TRAILING_DASH_RE.match(current)
        if not matched:
            break
        base, label = matched.group('base').strip(), matched.group('label').strip()
        if (_RELEASE_PART_RE.search(label)
                or not _RELEASE_EDITION_LABEL_RE.fullmatch(label)
                or not _text_key(base)):
            break
        current = base
    return _text_key(current)


def release_matches(payload, album):
    """Whether any MusicBrainz release on payload matches album after edition/formatting normalization."""
    wanted = release_title_key(album)
    if not wanted:
        return False
    return any(
        isinstance(release, dict)
        and isinstance(release.get('title'), str)
        and release_title_key(release['title']) == wanted
        for release in payload.get('releases') or ()
    )


def _strip_extra_track_versions(title):
    stripped = False

    def replace_bracket(match):
        nonlocal stripped
        label = match.group(1).strip()
        if not PART_LABEL.search(label) and (VERSION_LABEL.search(label) or _EXTRA_TRACK_VERSION_RE.fullmatch(label)):
            stripped = True
            return ''
        return match.group(0)

    cleaned = TITLE_QUALIFIER.sub(replace_bracket, str(title or ''))
    parts = re.split(r'\s+[-–—]\s+', cleaned)
    if len(parts) > 1:
        tail = parts[-1].strip()
        if not PART_LABEL.search(tail) and (VERSION_LABEL.search(tail) or _EXTRA_TRACK_VERSION_RE.fullmatch(tail)):
            stripped = True
            cleaned = ' - '.join(parts[:-1])
    return ' '.join(cleaned.split()), stripped


def _underlying_search_title(title):
    cleaned = lookup_title(str(title or ''), strip_feat=False)
    cleaned = re.sub(
        r'\s*[\[(](?:feat\.?|ft\.?|featuring|with)\s+[^)\]]+[)\]]',
        lambda m: m[0] if re.search(r'\b(?:remix|mix|edit|version)\b', m[0], re.I) else ' ',
        cleaned,
        flags=re.I,
    )
    if not re.search(r'\b(?:feat\.?|ft\.?|featuring)\s+.*\b(?:remix|mix|edit|version)\b', cleaned, re.I):
        cleaned = re.sub(r'\s+\b(?:feat\.?|ft\.?|featuring)\s+.*$', '', cleaned, flags=re.I)
    base, _ = _strip_extra_track_versions(cleaned)
    return base


def composition_title_key(title):
    """Underlying composition title key preserving named parts while rejecting medleys."""
    raw = str(title or '')
    if _MEDLEY_RE.search(raw):
        return ''
    base = _underlying_search_title(raw)
    underlying, _ = song_title(base)
    key = _text_key(underlying)
    return re.sub(r'\b(?:pt|part)\s*(\d+)\b', r'part \1', key)


def is_version_or_compilation_source(source):
    """Whether source carries an explicit track-version, DJ-mix, compilation, or single/EP qualifier."""
    title = str(source.get('orig_title') or '')
    album = str(source.get('album') or '')
    if _MEDLEY_RE.search(title) or _MEDLEY_RE.search(album):
        return False
    _, title_labelled = song_title(title)
    _, extra_labelled = _strip_extra_track_versions(title)
    _, album_labelled = song_title(album)
    return bool(
        title_labelled
        or extra_labelled
        or is_remix(title)
        or album_labelled
        or _COMPILATION_RELEASE_RE.search(album)
    )


def album_recording_source(payload, sources):
    """Corroborate a composition lead against this source's recording metadata."""
    length = payload.get('length')
    releases = {release_title_key(release['title'])
                for release in payload.get('releases') or ()
                if isinstance(release, dict) and isinstance(release.get('title'), str)}
    releases.discard('')
    if type(length) is not int or length <= 0 or not releases:
        return None
    for source in sources:
        if (not source.get('album') or not source.get('duration_s')
                or release_title_key(source['album']) not in releases
                or abs(length / 1000 - source['duration_s']) > 3
                or not matches_recording(payload, source.get('orig_title'), source.get('orig_artist'))):
            continue
        return source
    return None


def unambiguous_work_source(payload, sources):
    """Match a compilation, DJ-mix, versioned, or slightly duration-shifted source for unanimity checking."""
    if (_MEDLEY_RE.search(str(payload.get('title') or ''))
            or _MEDLEY_RE.search(str(payload.get('disambiguation') or ''))):
        return None
    length = payload.get('length')
    valid_length = type(length) is int and length > 0
    disambiguation = str(payload.get('disambiguation') or '')
    for source in sources:
        title, artist = source.get('orig_title'), source.get('orig_artist')
        album, duration_s = source.get('album'), source.get('duration_s')
        if not title or not artist or not album or not duration_s:
            continue
        if _MEDLEY_RE.search(str(title)) or _MEDLEY_RE.search(str(album)):
            continue
        versioned = is_version_or_compilation_source(source)
        if (valid_length
                and release_matches(payload, album)
                and abs(length / 1000 - duration_s) <= max(15, duration_s * 0.08)
                and matches_recording(payload, title, artist)
                and (versioned or not _DISAMBIGUATION_VERSION_RE.search(disambiguation))):
            return source
        if versioned and matches_recording(payload, title, artist, title_key=composition_title_key):
            return source
    return None


def unambiguous_work_candidate(recording_id, payload, sources):
    """Project a single-work lead for a versioned/compilation/duration-shifted source."""
    candidate = work_candidate(recording_id, payload)
    source = unambiguous_work_source(payload, sources)
    if candidate is not None and source is not None:
        return {**candidate, 'matcher_version': ALBUM_WORK_MATCHER_VERSION,
                'support': {'video_id': source['video_id'], 'title': source['orig_title'],
                            'artist': source['orig_artist'], 'album': source['album'],
                            'duration_s': source['duration_s'],
                            'artist_browse_id': source['artist_browse_id'],
                            'album_browse_id': source['album_browse_id'],
                            'musicbrainz_length_ms': payload.get('length')}}
    return None


def album_work_candidate(recording_id, payload, sources):
    """Corroborate a work without claiming that a YouTube video is this recording.

    A search-selected recording ID is only a lead. MusicBrainz must agree with
    the source on title, artist, release and duration. Uploaded tracks can supply
    these facts without having a public YouTube artist or release identity.
    """
    candidate = work_candidate(recording_id, payload)
    source = album_recording_source(payload, sources)
    if candidate is not None and source is not None:
        return {**candidate, 'matcher_version': ALBUM_WORK_MATCHER_VERSION,
                'support': {'video_id': source['video_id'], 'title': source['orig_title'],
                            'artist': source['orig_artist'], 'album': source['album'],
                            'duration_s': source['duration_s'],
                            'artist_browse_id': source['artist_browse_id'],
                            'album_browse_id': source['album_browse_id'],
                            'musicbrainz_length_ms': payload['length']}}
    return None


def recording_reference_and_work(reference, *, store):
    recording_id = recording_id_from_reference(reference)
    if recording_id is None:
        raise ValueError('Enter a MusicBrainz recording link or ID.')
    with access(store):
        result = _get('recording/' + recording_id, {'fmt': 'json', 'inc': 'work-rels+work-level-rels+artist-rels'})
    if result.get('id') != recording_id:
        raise ValueError('MusicBrainz returned a different recording. Verify its current ID before confirming.')
    return recording_id, work_candidate(recording_id, result)


def recording_details(recording_id, *, store=None):
    """Fetch metadata for an exact MusicBrainz recording reference."""
    with access(store):
        return _iao.recording_details(recording_id)


def artist_details(artist_id, *, store=None):
    """Read aliases and external links for an already attributed artist reference."""
    with access(store):
        return _iao.artist_details(artist_id)


def linked_releases(url, *, store=None):
    """Expose the IAO's exact external release identity lookup."""
    with access(store):
        return _iao.linked_releases(url)


def release_details(release_id, *, store=None):
    """Read complete edition contents and explicit source links in one request."""
    with access(store):
        return _iao.release_details(release_id)


def work_candidates(title, writers, *, store=None):
    """Find compositions using the source's explicit songwriting credits."""
    query = f'work:"{_lucene_escape(title)}"'
    for writer in writers:
        query += f' AND artist:"{_lucene_escape(writer)}"'
    with access(store):
        return _get('work', {'query': query, 'fmt': 'json', 'limit': '25'}).get('works') or []


def work_details(reference, *, store=None):
    with access(store):
        return _get('work/' + str(UUID(reference)), {'fmt': 'json', 'inc': 'artist-rels+aliases'})


def matches_work_title(payload, title):
    names = {row['name'].strip().casefold() for row in payload.get('aliases') or ()
             if isinstance(row, dict) and isinstance(row.get('name'), str)}
    if isinstance(payload.get('title'), str):
        names.add(payload['title'].strip().casefold())
    return title.strip().casefold() in names


def writer_work_candidate(reference, payload, title, writers, *, artist_names=None):
    """Corroborate the whole title and every writer supplied by YouTube.

    Credits need not list every contributor in MusicBrainz. A provider may name
    additional composers, but it must account for every supplied writer. The
    caller must still establish that only one composition satisfies these facts.
    """
    if payload.get('id') != reference:
        return None
    try:
        reference = str(UUID(reference))
    except (TypeError, ValueError, AttributeError):
        return None
    if not matches_work_title(payload, title):
        return None
    credits = [row for row in payload.get('relations') or ()
               if row.get('type') in ('writer', 'composer', 'lyricist')
               and row.get('direction') == 'backward' and isinstance(row.get('artist'), dict)
               and isinstance(row['artist'].get('name'), str) and row['artist'].get('id')
               and not set(row.get('attributes') or ()) & {'partial', 'additional'}]
    given = {normalize(writer) for writer in writers}
    found = {normalize(row['artist'].get('name')) for row in credits}
    for row in credits:
        found.update(normalize(name) for name in (artist_names or {}).get(row['artist']['id'], ()))
    if not given or '' in given or not given <= found:
        return None
    return dict(scheme='musicbrainz', work_reference=str(UUID(reference)), title=payload['title'],
                matcher_version=CREDIT_WORK_MATCHER_VERSION,
                writers=[{'id': row['artist']['id'], 'name': row['artist']['name'], 'role': row['type']}
                         for row in credits])


def tag_artists(tag, decade=None, limit=25, *, store=None):
    """Artists MusicBrainz files under a genre tag, optionally narrowed to those who RELEASED in a
    given decade. [] on error.

    Queries release-groups rather than artists when a decade is given: an artist's own date range is
    when they existed, not when they put anything out, and "80s new wave" means records from the 80s.
    MB has no popularity ranking, so this is a source of NAMES - the ordering that matters comes from
    whoever consumes them (Last.fm's listener counts, then YouTube's own per-artist track ranking)."""
    tag = (tag or "").strip()
    if not tag:
        return []
    query = f'tag:"{_lucene_escape(tag)}"'
    try:
        if decade:
            query += f" AND firstreleasedate:[{int(decade)} TO {int(decade) + 9}]"
            with access(store):
                res = _get("release-group", {"query": query, "fmt": "json", "limit": str(limit)})
            rows = res.get("release-groups") or []
            names = []
            for row in rows:
                credit = next((c for c in row.get('artist-credit') or [] if isinstance(c, dict)), {})
                names.append((credit.get('name') or (credit.get('artist') or {}).get('name') or '').strip())
        else:
            with access(store):
                res = _get("artist", {"query": query, "fmt": "json", "limit": str(limit)})
            names = [(a.get("name") or "").strip() for a in (res.get("artists") or [])]
    except (WorkClosing, WorkBudgetExceeded):
        raise
    except Exception as e:  # noqa: BLE001 - optional candidate acquisition can defer
        logger.warning("MusicBrainz tag artists failed for %r: %s", tag, e)
        return []
    out = []
    for nm in names:
        if nm and nm not in out:
            out.append(nm)
    return out


def _years(dates):
    return [d[:4] for d in dates if d and len(d) >= 4 and d[:4].isdigit()]


def _earliest_year(recordings):
    """A song's original release year: the earliest recording-level first-release-date across ALL
    candidate recordings. The top search match is usually a remaster/compilation with a much later
    date. Fall back to release dates, then release-group dates."""
    frd = _years(r.get("first-release-date") for r in recordings)
    if frd:
        return min(frd)
    rel = _years(rel.get("date") for r in recordings for rel in (r.get("releases") or []))
    if rel:
        return min(rel)
    rg = _years((rel.get("release-group") or {}).get("first-release-date")
                for r in recordings for rel in (r.get("releases") or []))
    return min(rg) if rg else None


def _ranked_tags(obj):
    """Keep the recording's tags by vote count, favoring curated genres on ties."""
    tags, seen = [], set()
    def count(item):
        try:
            return int(item.get('count') or 0)
        except (TypeError, ValueError):
            return 0
    items = [(item, kind) for kind in ('genres', 'tags') for item in obj.get(kind) or []
             if isinstance(item, dict)]
    items.sort(key=lambda pair: (-count(pair[0]), pair[1] != 'genres'))
    for item, _kind in items:
        name = item.get('name')
        if isinstance(name, str) and name.strip() and name.casefold() not in seen:
            tags.append(name)
            seen.add(name.casefold())
    return tags


def _retain_tags(observations, data, scope, mbid, match):
    tags = [{**tag, 'kind': field} for field in ('genres', 'tags') for tag in data.get(field) or []]
    descriptive_tags.retain(observations, scope=scope, entity_id=mbid, tags=tags,
        source_path=f'{scope}/{mbid}:genres+tags', match_evidence=match or {})


_PARENS = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")


def _strip_parens(title):
    """Drop parenthetical/bracketed qualifiers, e.g. 'No Quarter (Remaster)' -> 'No Quarter'."""
    return _PARENS.sub("", title or "").strip()


def recording_mbid(title, artist, *, store=None):
    """Best-match MusicBrainz recording MBID for a track, or None. Used to key AcousticBrainz.
    Retries once with parenthetical qualifiers stripped, same as enrich_full()."""
    with access(store):
        recs = _recording_search(title, artist)
    return recs[0].get("id") if recs else None


def _search_recordings(title, artist):
    """Wide-net MB recording search (limit 25 so the original is in the pool, not just remasters
    near the top). Returns the recordings list, best match first, or [] on no match / error."""
    try:
        return _iao.recording_candidates(title, artist)
    except (IntegrationUnavailable, WorkClosing, WorkBudgetExceeded):
        raise  # A transient failure must not trigger the alternate search.
    except Exception as e:  # noqa: BLE001
        logger.debug("MB search failed for %r / %r: %s", title, artist, e)
        return []


def recording_candidates(title, artist, *, album=None, duration_s=None, broaden=False, store=None):
    """Search full source metadata without stripping version qualifiers.

    Release and duration narrow catalog investigations before the result limit;
    otherwise popular edits and compilations can hide the known album track.
    They are search constraints, not proof of exact recording identity.
    When broaden=True, progressively relax release and version/duration search
    constraints only when no strict release+duration candidate is returned.
    """
    with access(store):
        rows = list(_iao.recording_candidates(title, artist, album=album, duration_s=duration_s))
        if not broaden:
            return rows
        probe = {'orig_title': title, 'orig_artist': artist, 'album': album, 'duration_s': duration_s}
        versioned = is_version_or_compilation_source(probe)
        if (not versioned and album and duration_s
                and any(album_recording_source(row, [probe]) is not None for row in rows)):
            return rows
        seen = {row.get('id') for row in rows if isinstance(row, dict) and row.get('id')}

        def merge(extra):
            for row in extra or ():
                if not isinstance(row, dict):
                    continue
                ident = row.get('id')
                if ident and ident in seen:
                    continue
                if ident:
                    seen.add(ident)
                rows.append(row)

        if album:
            merge(_iao.recording_candidates(title, artist, duration_s=duration_s))
            if (not versioned and duration_s
                    and any(album_recording_source(row, [probe]) is not None for row in rows)):
                return rows
        if album or versioned:
            merge(_iao.recording_candidates(title, artist))
            if versioned:
                base_title = _underlying_search_title(title)
                if base_title and base_title.casefold() != (title or '').strip().casefold():
                    merge(_iao.recording_candidates(base_title, artist))
        return rows


def _recording_search(title, artist):
    """One recording search with the parens-stripped retry (a remaster / live / remix suffix often
    blocks the match). The IAO shares successful responses across callers."""
    from yt_playlist.providers.provider_acquisition import musicbrainz_search
    from types import SimpleNamespace
    policy = SimpleNamespace(_matches_recording=matches_recording, _strip_parens=_strip_parens)
    return musicbrainz_search(policy, _search_recordings, title, artist)


def matches_recording(recording, title, artist, *, title_key=recording_title):
    """Search ranking is not identity: verify the title and the credited artist(s).

    A collaboration can credit the requested artist second (e.g. MAARVN & Deco (BE)). Accept
    individual credits, credited names/aliases, or the combined credit without accepting another
    artist's recording of the same title. Keep meaningful title qualifiers even on the retry.
    """
    wanted_title, wanted_artist = title_key(title), normalize(artist)
    if not wanted_title or not wanted_artist or title_key(recording.get("title")) != wanted_title:
        return False
    names, joined = set(), []
    for credit in recording.get("artist-credit") or []:
        if isinstance(credit, str):
            joined.append(credit)
            continue
        credited_artist = credit.get("artist") or {}
        credited_name = credit.get("name") or credited_artist.get("name") or ""
        joined.append(credited_name + (credit.get("joinphrase") or ""))
        names.update(normalize(n) for n in (credited_name, credited_artist.get("name")))
        names.update(normalize(a.get("name")) for a in credited_artist.get("aliases") or [])
    names.add(normalize("".join(joined)))
    return wanted_artist in names


def _release_ids(recordings):
    """Candidate release MBIDs, best match first. Cover Art Archive is keyed by RELEASE (not
    recording), and these ride along in the search response we already made, so the fallback costs
    no extra MusicBrainz traffic. De-duplicated: the same release recurs across candidates."""
    ids = []
    for rec in recordings:
        for rel in (rec.get("releases") or []):
            rid = rel.get("id")
            if rid and rid not in ids:
                ids.append(rid)
    return ids


def enrich_full(title, artist, *, recording_id=None, observations=None, credits=None):
    """(ranked tags, year, mb_recording_id, release_ids, isrcs) for one recording.

    Verify a known recording ID directly before using the search endpoint. Release IDs key
    Cover Art Archive, which is keyed by release rather than recording."""
    known = recording_id_from_reference(recording_id)
    if known:
        try:
            full = enrichment_details(known)
        except urllib.error.HTTPError as error:
            if error.code != 404:
                raise
        else:
            if matches_recording(full, title, artist):
                tags, year = project([full], full, observations=observations)
                if credits is not None:
                    from yt_playlist.util.artist_credits import musicbrainz
                    credits.extend(musicbrainz([full]))
                return tags, year, full['id'], _release_ids([full]), full.get('isrcs') or []
    try:
        recs = _recording_search(title, artist)
    except IntegrationUnavailable:
        return [], None, None, [], []
    tags, year = _genre_year(recs, title=title, observations=observations)
    if credits is not None:
        from yt_playlist.util.artist_credits import musicbrainz
        credits.extend(musicbrainz(recs))
    return (tags, year, (recs[0].get("id") if recs else None), _release_ids(recs),
            (recs[0].get("isrcs") or []) if recs else [])


def _genre_year(recordings, *, title="", observations=None):
    from yt_playlist.providers.provider_acquisition import musicbrainz_genre_year
    from types import SimpleNamespace
    policy = SimpleNamespace(project=project, logger=logger)
    return musicbrainz_genre_year(policy, _get, recordings, includes=ENRICHMENT_INCLUDES, title=title,
                                 observations=observations)


def project(recordings, full, *, observations=None):
    """Project supplied matched recordings and details without provider access."""
    if not recordings:
        return ([], None)
    rec = recordings[0]
    year = _earliest_year(recordings)            # but year comes from the earliest candidate
    tags = _ranked_tags(full)
    mbid = rec.get("id")
    match = {'method': 'title_artist_match', 'recording_mbid': mbid,
             'search_score': rec.get('score')}
    if mbid and full:
        _retain_tags(observations, full, 'recording', mbid, match)
        if observations is not None and full.get('id') == mbid:
            work = work_observation(full)
            if work is not None:
                observations.append(work)
        year = year or _earliest_year([full])
    return (tags, year)


