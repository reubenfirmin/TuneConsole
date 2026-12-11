"""Recording genres, with verified whole-song claims as a version-aware fallback."""
import logging
import re
from urllib.parse import urlsplit
from yt_playlist.core.provider_queries import recording_mbid as mbid

from yt_playlist.integrations.wikidata import WikidataIAO, MAX_ROWS, entity_id
from yt_playlist.providers import descriptive_tags, genres, musicbrainz
from yt_playlist.providers.base import EnrichmentResult, IAOProvider
from yt_playlist.core.metadata_observations import MetadataObservation
from yt_playlist.util.matching import is_remix, recording_title

name = 'wikidata'
_iao = WikidataIAO()
logger = logging.getLogger(__name__)


_provider = IAOProvider(lambda: _iao)
access, available, tripped = _provider.access, _provider.available, _provider.tripped


def linked_entity(value):
    if entity_id(value):
        return value
    url = urlsplit(value or '')
    if url.scheme == 'https' and url.netloc == 'www.wikidata.org' and not url.query and not url.fragment:
        return entity_id(url.path.removeprefix('/wiki/'))
    return None


def matched_entity(rows, identity, entity=None):
    """A complete answer must refer to one Wikidata entity with the requested MBID."""
    if len(rows) >= MAX_ROWS:
        return None
    entities = set()
    for row in rows:
        item = urlsplit(row.get('item', {}).get('value', ''))
        qid = entity_id(item.path.removeprefix('/entity/'))
        if (item.scheme not in ('http', 'https') or item.netloc != 'www.wikidata.org' or not qid
                or mbid(row.get('mbid', {}).get('value')) != identity or entity and qid != entity):
            return None
        entities.add(qid)
    return next(iter(entities)) if len(entities) == 1 else None


def project(rows, recording, *, scope='recording', artist=None, entity=None, work=None, matcher=None):
    """Ambiguous identities and truncated answers supply no genre evidence."""
    identity = work['work_reference'] if scope == 'work' else artist if scope == 'artist' else recording
    qid = matched_entity(rows, identity, entity)
    evidence = {'method': {'recording': 'musicbrainz_recording_id',
                           'artist': 'verified_musicbrainz_artist', 'work': 'musicbrainz_performance_work'}[scope],
                'recording_mbid': recording, 'artist_mbid': artist}
    if work is not None:
        evidence.update(work_mbid=identity, performance=work)
    observations = []
    if qid is None:
        outcome = 'no_item' if not rows else 'ambiguous_or_incomplete'
        observations.append(_lookup(scope, identity, outcome, evidence))
        return EnrichmentResult(name, {}, tuple(observations))
    labels, genre_ids, tags = [], [], []
    for row in rows:
        label = row.get('genreLabel', {})
        if label.get('xml:lang') == 'en' and label.get('value'):
            labels.append(label['value'])
            genre_uri = row.get('genre', {}).get('value')
            genre_ids.append(genre_uri)
            parsed = urlsplit(genre_uri or '')
            genre_qid = (entity_id(parsed.path.removeprefix('/entity/'))
                         if parsed.netloc == 'www.wikidata.org' and parsed.scheme in ('http', 'https')
                         else None)
            tags.append({'name': label['value'], **({'id': genre_qid} if genre_qid else {})})
    descriptive_tags.retain(observations, scope=scope, entity_id=qid,
        tags=tags, source_path='P136', match_evidence={
            **evidence, 'genre_entities': genre_ids})
    outcome = ('recognized' if any(genres.match_tag(label, matcher) for label in labels) else
               'unmapped' if labels else 'no_genre')
    observations.append(_lookup(scope, qid, outcome, evidence))
    return EnrichmentResult(name, {}, tuple(observations), genre_tags=tuple(dict.fromkeys(labels)))


def _lookup(scope, identity, outcome, evidence):
    logger.debug('Wikidata genre lookup scope=%s identity=%s outcome=%s', scope, identity, outcome)
    return MetadataObservation('genre_lookup', {'outcome': outcome}, scope, identity, 'reported',
        source_path={'work': 'P435/P136', 'recording': 'P4404/P136', 'artist': 'P434/P136'}[scope],
        match_evidence=evidence)


def _work_title(title):
    """A DJ-mix label does not change the core song's genre.

    This normalization is only for borrowing a song genre. Exact recording
    identity and named remixes retain their ordinary version checks.
    """
    return re.sub(r'\(\s*mixed\s*\)|\[\s*mixed\s*\]|\s[-–—]\s*mixed\s*$',
                  ' ', title or '', flags=re.I).strip()


def _work_title_key(title):
    return recording_title(_work_title(title))


def eligible_work(track, candidate, *, disambiguation=''):
    """Song identity does not establish that an altered performance keeps its genre."""
    if not candidate or not mbid(candidate.get('work_reference')):
        return False
    attributes = candidate.get('attributes')
    if (not isinstance(attributes, list) or not all(isinstance(value, str) for value in attributes)
            or {value.casefold() for value in attributes} & {'live', 'cover', 'medley', 'partial', 'remix'}):
        return False
    title = _work_title(track.get('title'))
    version = re.search(r'(?:[\[(][^)\]]*|\s[-–—]\s.*)\b(?:live|cover|medley|partial|excerpt)\b', title, re.I)
    return (recording_title(title) == _work_title_key(candidate.get('title')) and not is_remix(title)
            and not version and not re.search(r'\b(?:live|cover|remix|medley|partial|excerpt)\b',
                disambiguation or candidate.get('recording_disambiguation') or '', re.I))


def work_candidate(track, recording, payload):
    if payload.get('id') != recording or not musicbrainz.matches_recording(
            payload, track.get('title'), track.get('artist'), title_key=_work_title_key):
        logger.debug('Wikidata work fallback recording=%s outcome=identity_mismatch', recording)
        return None
    candidate = musicbrainz.work_candidate(recording, payload)
    if not eligible_work(track, candidate, disambiguation=payload.get('disambiguation') or ''):
        logger.debug('Wikidata work fallback recording=%s outcome=no_eligible_whole_work', recording)
        return None
    return {**candidate, 'recording_title': payload['title'], 'recording_artist': track['artist'],
            'recording_disambiguation': payload.get('disambiguation') or ''}


def _saved_work(track, recording, store):
    if store is None or not track.get('recording_id'):
        return None
    candidate, blocked = store.enrichment_state.genre_work(track['recording_id'], recording)
    # A false candidate stops the fallback without replacing a listener's
    # rejected or conflicting work association with a fresh network answer.
    if blocked:
        return {}
    if candidate is not None:
        if not eligible_work(track, candidate):
            return {}
        # A composition link alone cannot establish this version's genre.
        # Fetch recording details if the saved evidence omitted its qualifier.
        if 'recording_disambiguation' in candidate:
            return candidate
    payload = store.enrichment_state.source_observation(
        track['id'], 'musicbrainz', 'recording', recording, 'work_relations')
    if payload is not None:
        return work_candidate(track, recording, payload) or {}
    return None


def has_saved_work(track, store) -> bool:
    """True when Wikidata will not need a live MusicBrainz recording lookup."""
    recording = mbid(track.get('mb_recording_id'))
    return bool(recording) and _saved_work(track, recording, store) is not None


def probe(track, store=None):
    recording = mbid(track.get('mb_recording_id'))
    if not recording:
        return EnrichmentResult(name, {}, deferred_reason='Waiting for a MusicBrainz recording ID.')
    from yt_playlist.providers.provider_acquisition import wikidata_enrich
    matcher = genres.snapshot(store) if store is not None else None

    def saved_work():
        return _saved_work(track, recording, store)

    def project_with_matcher(rows, recording, **kwargs):
        return project(rows, recording, matcher=matcher, **kwargs)

    with access(store):
        return wikidata_enrich(track, recording, _iao.genres,
            project=project_with_matcher, linked_entity=linked_entity, work_candidate=work_candidate,
            work_observation=musicbrainz.work_observation,
            recording_details=lambda reference: musicbrainz.enrichment_details(reference, store=store),
            saved_work=saved_work, recognized=lambda tags: any(genres.match_tag(tag, matcher) for tag in tags))
