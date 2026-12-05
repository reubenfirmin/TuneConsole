"""AcousticBrainz enrichment: native descriptors and classifiers, keyed by MusicBrainz
recording MBID.

AcousticBrainz is a frozen (2022) but still-served CC0 dataset of Essentia acoustic descriptors. It
has no name-based lookup (every query is by MusicBrainz *recording* MBID) so for a track without a
stored MBID we resolve one live via the MusicBrainz provider, then query two endpoints:
low-level (rhythm.bpm) and high-level (genre/mood/danceability classifiers). A 404 means "no data for
this MBID" (common, given frozen coverage): a clean miss, not an outage. Failures degrade to Nones.
"""
import logging
import math
import urllib.error

from yt_playlist.integrations.acousticbrainz import AcousticBrainzIAO, API
from yt_playlist.integrations.base import AccessState, IntegrationUnavailable
from yt_playlist.util import net
from yt_playlist.providers import musicbrainz
from yt_playlist.providers.base import EnrichmentResult, MetadataObservation

logger = logging.getLogger(__name__)

name = "acousticbrainz"
_iao = AcousticBrainzIAO()


def access(store=None):
    return _iao.context(AccessState.for_store(store))


def available(store=None) -> bool:
    return True


def tripped() -> bool:
    return not _iao.availability().ready(_iao.now())


def probe(track, store=None, enrich_fn=None, mbid_fn=None) -> EnrichmentResult:
    """Retain source predictions alongside their typed metadata fields."""
    mbid_fn = mbid_fn or (lambda title, artist: musicbrainz.recording_mbid(title, artist, store=store))
    mbid = track.get("mb_recording_id") or mbid_fn(track["title"], track["artist"])
    if not mbid:
        return EnrichmentResult("acousticbrainz", {})
    if enrich_fn is None:
        with access(store):
            low, high = _read(mbid)
        feat = _features(low, high)
    else:
        feat, low, high = enrich_fn(mbid), {}, {}
    return project(track, mbid, low, high, features=feat)


def project(track, mbid, low, high, *, features=None):
    """Detached feature and observation projection, retaining source/model units."""
    feat = _features(low, high) if features is None else features
    fields = {"mb_recording_id": mbid}
    fields.update({k: feat[k] for k in _OBSERVATIONS
                   if feat.get(k) is not None and k not in {'mood_party', 'mood_aggressive'}})
    match = {'method': 'supplied_recording_mbid' if track.get('mb_recording_id') else 'musicbrainz_lookup',
             'recording_mbid': mbid}
    observations = []
    for name, (endpoint, path, kind, unit) in _OBSERVATIONS.items():
        if feat.get(name) is None:
            continue
        response = low if endpoint == 'low-level' else high
        model = _object(_object(high.get('highlevel')).get(path.split('.')[1])) if endpoint == 'high-level' else {}
        observations.append(MetadataObservation(
            field=name, value=feat[name], scope='recording', entity_id=mbid, kind=kind, unit=unit,
            source_path=f'{endpoint}:{path}', provider_version=_object(response.get('metadata')).get('version'),
            model_version=model.get('version'), match_evidence=match))
    genre_tags = _genre_predictions(high, mbid, match, observations)
    return EnrichmentResult("acousticbrainz", fields, tuple(observations), genre_tags=genre_tags)


# These labels belong to different trained vocabularies. Combined classes cannot
# identify one genre; retain them as evidence rather than inventing a precise tag.
_GENRE_LABELS = {
    'genre_dortmund': {
        'alternative': 'Alternative Rock', 'blues': 'Blues', 'electronic': 'Electronic',
        'jazz': 'Jazz', 'pop': 'Pop', 'raphiphop': 'Hip Hop', 'rock': 'Rock'},
    'genre_rosamerica': {'cla': 'Classical', 'dan': 'Dance', 'hip': 'Hip Hop',
                        'jaz': 'Jazz', 'pop': 'Pop', 'rhy': 'R&B', 'roc': 'Rock'},
    'genre_tzanetakis': {'blu': 'Blues', 'cla': 'Classical', 'cou': 'Country',
                        'dis': 'Disco', 'hip': 'Hip Hop', 'jaz': 'Jazz',
                        'met': 'Metal', 'pop': 'Pop', 'reg': 'Reggae', 'roc': 'Rock'},
    'genre_electronic': {'ambient': 'Ambient', 'dnb': 'Drum & Bass', 'house': 'House',
                         'techno': 'Techno', 'trance': 'Trance'},
}


def _genre_predictions(high, mbid, match, observations):
    """Retain distributions; submit winners as one provider's ranked suggestions.

    More broad classifiers agreeing on a genre rank it first, then their summed
    probabilities break ties. Do not submit every nonzero class as a genre tag.
    The electronic-only classifier always chooses an electronic style, even for
    rock or speech: use its winner only when the broad result is electronic/dance.
    """
    winners = {}
    for name, labels in _GENRE_LABELS.items():
        model = _object(_object(high.get('highlevel')).get(name))
        probabilities = {label: value for label in _object(model.get('all'))
                         if (value := _prob(_object(high.get('highlevel')), name, label)) is not None}
        if not probabilities:
            continue
        top = max(probabilities.values())
        leaders = [label for label, value in probabilities.items() if value == top]
        winner = leaders[0] if len(leaders) == 1 else None
        observations.append(MetadataObservation(
            field=name, value={'all': probabilities, 'value': winner}, scope='recording',
            entity_id=mbid, kind='prediction', unit='classifier_probability',
            source_path=f'high-level:highlevel.{name}',
            provider_version=_object(high.get('metadata')).get('version'),
            model_version=model.get('version'), match_evidence=match))
        if winner in labels:
            winners[name] = (labels[winner], top)

    support = {}
    for name, (label, probability) in winners.items():
        if name != 'genre_electronic':
            count, score = support.get(label, (0, 0.))
            support[label] = (count + 1, score + probability)
    ranked = sorted(support, key=lambda label: support[label], reverse=True)
    if ranked and ranked[0] in {'Electronic', 'Dance'} and 'genre_electronic' in winners:
        ranked.insert(0, winners['genre_electronic'][0])
    return tuple(dict.fromkeys(ranked))


def _get_json(url):
    return _iao.get_url(url)


def _prob(highlevel, model, label):
    try:
        raw = highlevel[model]["all"][label]
        value = float(raw)
        return value if not isinstance(raw, bool) and math.isfinite(value) and 0 <= value <= 1 else None
    except (KeyError, TypeError, ValueError):
        return None


# Keep source descriptor units distinct from normalized profile dimensions
# and other providers' gain measurements.
_OBSERVATIONS = {
    'bpm': ('low-level', 'rhythm.bpm', 'prediction', 'bpm'),
    'music_key': ('low-level', 'tonal.key_key', 'prediction', None),
    'music_scale': ('low-level', 'tonal.key_scale', 'prediction', None),
    'loudness': ('low-level', 'lowlevel.average_loudness', 'measurement', 'essentia.average_loudness'),
    'dynamic_complexity': ('low-level', 'lowlevel.dynamic_complexity', 'measurement', 'essentia.dynamic_complexity'),
    **{field: ('high-level', f'highlevel.{model}.all.{label}', 'prediction', 'classifier_probability')
       for field, model, label in (
           ('danceability', 'danceability', 'danceable'),
           ('mood_party', 'mood_party', 'party'),
           ('mood_aggressive', 'mood_aggressive', 'aggressive'),
           ('mood_happy', 'mood_happy', 'happy'),
           ('mood_sad', 'mood_sad', 'sad'),
           ('mood_relaxed', 'mood_relaxed', 'relaxed'),
           ('mood_acoustic', 'mood_acoustic', 'acoustic'),
           ('instrumental', 'voice_instrumental', 'instrumental'))},
}


def _empty():
    return dict.fromkeys(_OBSERVATIONS)


def _object(value):
    return value if isinstance(value, dict) else {}


def _num(d, key):
    v = _object(d).get(key)
    try:
        value = float(v) if v is not None else None
        return value if not isinstance(v, bool) and value is not None and math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def _read(mbid):
    """Read endpoints independently so partial failures retain the successful half."""
    from yt_playlist.controllers.provider_acquisition import acousticbrainz_read
    return acousticbrainz_read(mbid, _read_endpoint, _record_failure, logger)


def _record_failure(error):
    if (not isinstance(error, IntegrationUnavailable)
            and not (isinstance(error, urllib.error.HTTPError) and error.code == 404)):
        net.record_probe_failure(error)


def _read_endpoint(mbid, endpoint):
    data = _get_json(f'{API}/{mbid}/{endpoint}')
    if not isinstance(data, dict):
        error = ValueError(f'AcousticBrainz {endpoint} response is not an object')
        raise error
    return data


def _features(low, high):
    feat = _empty()
    for name, (endpoint, path, _kind, _unit) in _OBSERVATIONS.items():
        value = low if endpoint == 'low-level' else high
        parts = path.split('.')
        for part in parts[:-1]:
            value = _object(value).get(part, {})
        if endpoint == 'high-level':
            model, label = parts[1], parts[-1]
            feat[name] = _prob(high.get('highlevel', {}), model, label)
        elif name in {'music_key', 'music_scale'}:
            text = _object(value).get(parts[-1])
            feat[name] = text if isinstance(text, str) and text.strip() else None
        else:
            feat[name] = _num(value, parts[-1])
    return feat


def enrich(mbid):
    """Compatibility projection; probe() additionally preserves source observations."""
    return _features(*_read(mbid))


