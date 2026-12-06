"""Map MusicBrainz evidence to enrichment fields; vendor access belongs to its IAO."""
import logging
import re
import urllib.error
from urllib.parse import urlsplit
from uuid import UUID
from yt_playlist.core.activity import WorkClosing, WorkBudgetExceeded
from yt_playlist.integrations.base import AccessState, IntegrationUnavailable
from yt_playlist.integrations.musicbrainz import MusicBrainzIAO, TIMEOUT_S, lucene_escape as _lucene_escape
from yt_playlist.util.matching import is_remix, normalize, recording_title
from yt_playlist.providers.base import EnrichmentResult
from yt_playlist.repos.metadata_observations import MetadataObservation
from yt_playlist.providers import descriptive_tags

logger = logging.getLogger(__name__)

name = "musicbrainz"
_iao = MusicBrainzIAO()
ENRICHMENT_INCLUDES = 'artist-credits+genres+tags+releases+isrcs+work-rels'


def access(store=None):
    return _iao.context(AccessState.for_store(store))


def available(store=None) -> bool:
    # Configuration availability is distinct from a temporary access cooldown.
    return _iao.configured


def tripped() -> bool:
    return not _iao.availability().ready(_iao.now())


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


PERFORMANCE_RELATION = 'a3005666-a872-32c3-ad06-98af558e99b0'
WORK_MATCHER_VERSION = 'recording-work-v1'
ALBUM_WORK_MATCHER_VERSION = 'official-album-work-v1'
CREDIT_WORK_MATCHER_VERSION = 'youtube-writer-work-v1'
SUPPORTED_WORK_MATCHERS = (ALBUM_WORK_MATCHER_VERSION, CREDIT_WORK_MATCHER_VERSION)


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


def album_recording_source(payload, sources):
    """Corroborate a composition lead against this source's recording metadata."""
    length = payload.get('length')
    releases = {release['title'].strip().casefold()
                for release in payload.get('releases') or ()
                if isinstance(release, dict) and isinstance(release.get('title'), str)}
    if type(length) is not int or length <= 0 or not releases:
        return None
    for source in sources:
        if (not source.get('album') or not source.get('duration_s')
                or source['album'].strip().casefold() not in releases
                or abs(length / 1000 - source['duration_s']) > 3
                or not matches_recording(payload, source.get('orig_title'), source.get('orig_artist'))):
            continue
        return source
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


def recording_id_from_reference(reference):
    """Accept an MBID or a MusicBrainz recording page URL."""
    try:
        reference = reference.strip()
        url = urlsplit(reference)
        if url.scheme == 'https' and url.netloc == 'musicbrainz.org' and url.path.startswith('/recording/'):
            reference = url.path.removeprefix('/recording/').rstrip('/')
        return str(UUID(reference))
    except (ValueError, AttributeError):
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


def recording_candidates(title, artist, *, album=None, duration_s=None, store=None):
    """Search full source metadata without stripping version qualifiers.

    Release and duration narrow catalog investigations before the result limit;
    otherwise popular edits and compilations can hide the known album track.
    They are search constraints, not proof of exact recording identity.
    """
    with access(store):
        return _iao.recording_candidates(title, artist, album=album, duration_s=duration_s)


def _recording_search(title, artist):
    """One recording search with the parens-stripped retry (a remaster / live / remix suffix often
    blocks the match). The IAO shares successful responses across callers."""
    from yt_playlist.controllers.provider_acquisition import musicbrainz_search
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
                    from yt_playlist.providers.artist_credits import musicbrainz
                    credits.extend(musicbrainz([full]))
                return tags, year, full['id'], _release_ids([full]), full.get('isrcs') or []
    try:
        recs = _recording_search(title, artist)
    except IntegrationUnavailable:
        return [], None, None, [], []
    tags, year = _genre_year(recs, title=title, observations=observations)
    if credits is not None:
        from yt_playlist.providers.artist_credits import musicbrainz
        credits.extend(musicbrainz(recs))
    return (tags, year, (recs[0].get("id") if recs else None), _release_ids(recs),
            (recs[0].get("isrcs") or []) if recs else [])


def _genre_year(recordings, *, title="", observations=None):
    from yt_playlist.controllers.provider_acquisition import musicbrainz_genre_year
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


