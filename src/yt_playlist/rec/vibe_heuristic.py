"""Estimate missing Vibe scores from other directly sampled songs by an artist.

Scores are weighted means of direct measurements, with confidence calculated
separately from their amount and agreement. Each measured recording contributes
once, including collaborations. The immutable index is reusable within a batch.
"""

from collections import defaultdict

from yt_playlist.core.activity import WorkBudgetExceeded, check_stopping
from yt_playlist.core.vibe_confidence import confidence


# Evidence mass at half strength. This affects confidence, never the score.
CONFIDENCE_MASS = 2.0
MAX_ROWS = 32768
MAX_CACHED_ARTISTS = 8192
OTHER_GENRE_WEIGHT = 0.7
ALBUM_BONUS = 1.25


def evidence_indexes(reader, vibes, artists):
    """Reuse immutable evidence until a measurement, album or metadata input changes.

    The revision is captured on the same snapshot as the evidence.
    """
    artists_set = frozenset(artists)
    revision = reader.vibe_predictions.joint_revision()
    owner = getattr(reader, '_evidence_source', reader)
    cache = getattr(owner, '_vibe_heuristic_indexes', None)
    if (cache is None or cache.get('revision') != revision
            or len(cache.get('known_artists', ())) > MAX_CACHED_ARTISTS):
        cache = {'revision': revision, 'known_artists': set(), 'loaded': defaultdict(set),
                 'by_artist': defaultdict(dict), 'last_artists': None, 'last_indexes': {}}
        owner._vibe_heuristic_indexes = cache
    loaded = cache['loaded']
    by_artist = cache['by_artist']
    missing_vibes = [vibe for vibe in vibes if not artists_set.issubset(loaded[vibe])]
    if missing_vibes:
        missing_artists = {artist for vibe in missing_vibes for artist in (artists_set - loaded[vibe])}
        groups = reader.vibe_predictions.joint_inputs(missing_vibes, MAX_ROWS, missing_artists)
        cache['known_artists'].update(missing_artists)
        for vibe in missing_vibes:
            rows = list({row['recording']: row for row in groups.get(vibe, ()) if row['support'] > 0}.values())
            vibe_artists = by_artist[vibe]
            for artist in artists_set - loaded[vibe]:
                vibe_artists.setdefault(artist, {})
            for row in rows:
                check_stopping()
                rec = row['recording']
                for artist in row['artists']:
                    if artist in missing_artists:
                        vibe_artists.setdefault(artist, {})[rec] = row
            loaded[vibe].update(missing_artists)
    if cache['last_artists'] != artists_set:
        cache['last_artists'] = artists_set
        cache['last_indexes'] = {}
    last_indexes = cache['last_indexes']
    for vibe in vibes:
        if vibe not in last_indexes:
            vibe_artists = by_artist[vibe]
            selected_recordings = {rec for artist in artists_set for rec in vibe_artists.get(artist, ())}
            if len(selected_recordings) > MAX_ROWS:
                raise WorkBudgetExceeded('Joint vibe original manifest exceeds bounded admission')
            index = EvidenceIndex.__new__(EvidenceIndex)
            index.by_artist = defaultdict(dict, {
                artist: dict(entries) for artist in artists_set
                if (entries := vibe_artists.get(artist))
            })
            last_indexes[vibe] = index
    return {vibe: last_indexes[vibe] for vibe in vibes}


class EvidenceIndex:
    def __init__(self, rows):
        self.by_artist = defaultdict(dict)
        rows = list({row['recording']: row for row in rows if row['support'] > 0}.values())
        for row in rows:
            check_stopping()
            for artist in row['artists']:
                self.by_artist[artist][row['recording']] = row

    def predict(self, artists, genre, *, album=None, recording=None):
        """Return the measured weighted mean and its independent reliability.

        One agreeing song and ten agreeing songs predict the same score. More
        evidence raises confidence; disagreement lowers it. Unrelated artists
        and a catalog-wide prior must not move this artist's prediction.
        """
        artists = set(artists)
        if not artists:
            return None
        related = {identity: row for artist in artists for identity, row in self.by_artist.get(artist, {}).items()
                   if identity != recording}
        if not related:
            return None
        weighted_score = mass = 0.0
        components = []
        exact_count = 0
        for row in related.values():
            check_stopping()
            overlap = artists.intersection(row['artists'])
            credit = len(overlap) / max(len(artists), len(row['artists']))
            exact = bool(genre) and row['genre'] == genre
            exact_count += exact
            weight = row['support'] * credit * (1.0 if exact else OTHER_GENRE_WEIGHT)
            if album is not None and row['album'] == album:
                weight *= ALBUM_BONUS
            weighted_score += weight * row['score']
            mass += weight
            components.append((row['score'], weight))
        observed = weighted_score / mass
        disagreement = sum(weight * (value - observed) ** 2 for value, weight in components) / mass
        strength = mass / (CONFIDENCE_MASS + mass)
        return {'score': observed, 'support': strength,
                'confidence': confidence(strength, disagreement),
                'source': 'artist_genre' if exact_count else 'artist',
                'recordings': len(related), 'variance': disagreement,
                'inputs': {row['recording']: row['measurement'] for row in related.values()}}
