"""Pure recording assessments and the missing facts worth acquiring.

Search leads never become recording identities here. Evidence only supports a
particular comparison; the supplied descriptions and catalog IDs stay intact.
"""
from dataclasses import dataclass, field
import re

from yt_playlist.core import recording_matching as matching
from yt_playlist.util.matching import recording_duration_matches
from yt_playlist.util.recording_names import full_title


@dataclass(frozen=True)
class RecordingQuery:
    title: str
    artist: str
    album: str = ''
    duration_s: float | None = None
    reference: str = ''


@dataclass(frozen=True)
class EvidenceRequest:
    query: RecordingQuery
    aliases: bool = False
    decorations: tuple[str, ...] = ()


@dataclass
class RecordingProof:
    recordings: tuple[dict, ...] = ()
    artists: dict = field(default_factory=dict)
    releases: dict = field(default_factory=dict)
    deferred: bool = False
    error: Exception | None = None


@dataclass(frozen=True)
class RecordingAssessment:
    source: dict
    candidate: dict
    reason: str
    conflicts: tuple[str, ...]
    request: EvidenceRequest | None = None
    description: dict | None = None


_VERSION = re.compile(r'\b(?:mix|mixed|unmixed|remix|edit|live|instrumental|vocal|demo|'
                      r'acoustic|alternate|extended|slowed|sped|part|pt)\b', re.I)


def upload_title(row):
    """Separate possible upload annotations for investigation, never acceptance.

    Only attributed upload descriptions qualify. Named versions are never
    disposable. Each other bracket still needs its own provider corroboration
    before it can be omitted from a comparison.
    """
    title, annotations = full_title(row), []
    if row.get('metadata_basis') != 'video_title':
        return row, ()
    while match := re.search(r'\s*\[([^\[\]]+)\]\s*$', title):
        if _VERSION.search(match[1]):
            break
        annotations.append(match[1])
        title = title[:match.start()].strip()
    return ({**row, 'title': title, 'version': ''}, tuple(annotations)) if annotations else (row, ())


def recording_query(candidate, *, described=None):
    described = described or candidate
    return RecordingQuery(full_title(described), described.get('artist') or ' & '.join(
        credit.get('name') or credit.get('credit') or ''
        for credit in described.get('artists') or described.get('credits') or []),
        matching.album(candidate), matching.duration(candidate), candidate.get('mb_recording_id') or '')


def recording_supports(row, payload, *, aliases=None):
    """Corroborate a source without treating its search rank as identity.

    An existing attributed MBID keeps its stricter release check. Fresh search
    descriptions need measured duration and complete version/performer agreement;
    any supplied release must occur on the provider recording itself.
    """
    known = row.get('mb_recording_id')
    if known and payload.get('id') != known:
        return False
    release = matching.album_key(matching.album(row).replace('.', ''))
    releases = {matching.album_key(item.get('title', '').replace('.', ''))
                for item in payload.get('releases') or []}
    return (matching.agrees(row, payload, aliases=aliases, require_duration=True)
            and versions_agree(row, payload)
            and (bool(release) if known else True) and (not release or release in releases))


def versions_agree(row, facts):
    """Every reported version must fit; projection cannot hide a contradiction."""
    return all(matching._titles_agree(row, {**facts, 'version': version}, True)
               for version in facts.get('versions') or ())


def annotations_supported(annotations, payload, releases):
    labels, genres = set(), set()
    for genre in payload.get('genres') or []:
        genres.update(matching.text_key(genre).split())
    for release in releases.values():
        if release.get('id') not in {item.get('id') for item in payload.get('releases') or []}:
            continue
        labels.update(matching.text_key(label) for label in release.get('labels') or [])
        for genre in release.get('genres') or []:
            genres.update(matching.text_key(genre).split())
    return all(matching.text_key(annotation) in labels or
               bool(words := set(matching.text_key(annotation).split()) - {'and'}) and words <= genres
               for annotation in annotations)


def comparison_aliases(candidate, proof, *, aliases=None):
    """Aliases belong to a corroborated credited artist, not a global name map."""
    names = {}
    for payload in proof.recordings:
        if not recording_supports(candidate, payload, aliases=aliases):
            continue
        for artist in payload.get('artists') or []:
            details = proof.artists.get(artist.get('id')) or {}
            canonical = matching.artist_key(artist.get('canonical_name'))
            if (not canonical or details.get('id') != artist.get('id')
                    or canonical != matching.artist_key(details.get('name'))):
                continue
            for name in [details.get('name'), artist.get('name'), *(details.get('aliases') or [])]:
                if name:
                    names.setdefault(matching.artist_key(name), set()).add(canonical)
    return {**(aliases or {}), **{name: next(iter(values)) for name, values in names.items()
                                if len(values) == 1}}


def assess_recording(source, candidate, *, aliases=None, proof=None, require_duration=False):
    """Assess all constraints before deciding whether an external fact is useful."""
    described, decorations = upload_title(candidate)
    if proof is not None:
        for payload in proof.recordings:
            if (decorations and recording_supports(described, payload, aliases=aliases)
                    and annotations_supported(decorations, payload, proof.releases)):
                candidate_for_comparison = described
                break
        else:
            candidate_for_comparison = candidate
        scoped = comparison_aliases(candidate_for_comparison, proof, aliases=aliases)
    else:
        candidate_for_comparison, scoped = candidate, aliases
    reason = matching.comparison(source, candidate_for_comparison, aliases=scoped,
                                 require_duration=require_duration)
    first, second = matching.duration(source), matching.duration(candidate)
    conflicts = []
    if not recording_duration_matches(first, second):
        conflicts.append('different_duration')
    measured = first is not None and second is not None
    if not matching._titles_agree(source, described, measured):
        conflicts.append('different_title_or_version')
    same_album = (bool(matching.album(source))
                  and matching.album_key(matching.album(source)) == matching.album_key(matching.album(candidate)))
    support = measured or same_album
    performers = matching.performer_comparison(source, described, aliases=scoped, supported=support)
    if performers != 'matched':
        conflicts.append(performers)
    # Provider evidence cannot repair an explicit duration/version conflict. In
    # particular, do not investigate aliases for every rejected search result.
    request = None
    if (reason != 'matched' and (measured or same_album) and not set(conflicts) & {
            'different_duration', 'different_title_or_version', 'missing_artist'}
            and source.get('title') and candidate.get('title')
            and (performers == 'different_performers' or decorations)):
        request = EvidenceRequest(recording_query(candidate, described=described),
                                  performers == 'different_performers', decorations)
    return RecordingAssessment(source, candidate, reason, tuple(conflicts), request,
                               candidate_for_comparison)


def required_evidence(assessments):
    """Merge questions by exact subject; repeated candidates do not repeat I/O."""
    grouped = {}
    for assessment in assessments:
        request = assessment.request
        if request is None:
            continue
        previous = grouped.get(request.query)
        if previous is not None:
            request = EvidenceRequest(request.query, request.aliases or previous.aliases,
                tuple(dict.fromkeys((*previous.decorations, *request.decorations))))
        grouped[request.query] = request
    return tuple(grouped.values())


def select_recording(source, assessments, *, youtube=False, aliases=None):
    """Use the ordinary selector with completed, pure assessments."""
    assessments = tuple(assessments)
    reasons = {id(item.description): item.reason for item in assessments}
    return matching.select(source, [item.description for item in assessments], aliases=aliases,
        youtube=youtube, compare=lambda left, right: reasons[id(right)])


def release_tracks(payload):
    """Project complete release contents, including disc order and repetitions."""
    return payload.get('tracks')


def release_matches(source_tracks, candidate_tracks):
    """A complete ordered recording sequence identifies an edition, not its size."""
    return bool(source_tracks and candidate_tracks and len(source_tracks) == len(candidate_tracks)
                and all(matching.agrees(left, right, require_duration=True)
                        and versions_agree(left, right) and versions_agree(right, left)
                        for left, right in zip(source_tracks, candidate_tracks)))
