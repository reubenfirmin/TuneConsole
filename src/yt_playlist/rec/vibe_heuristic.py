"""Estimate missing Vibe scores from other directly sampled songs by an artist.

Scores are weighted means of direct measurements, with confidence calculated
separately from their amount and agreement. Each measured recording contributes
once, including collaborations. The immutable index is reusable within a batch.
"""

from collections import defaultdict

from yt_playlist.core.activity import check_stopping
from yt_playlist.core.vibe_confidence import confidence


# Evidence mass at half strength. This affects confidence, never the score.
CONFIDENCE_MASS = 2.0
MAX_ROWS = 32768
OTHER_GENRE_WEIGHT = 0.7
ALBUM_BONUS = 1.25


def evidence_index(reader, vibe):
    """Reuse immutable evidence until a measurement, album or metadata input changes.

    The revision is captured on the same snapshot as the evidence.
    """
    revision = reader.vibe_predictions.joint_revision()
    owner = getattr(reader, '_evidence_source', reader)
    cache = getattr(owner, '_vibe_heuristic_indexes', None)
    if cache is not None and cache['revision'] == revision and vibe in cache['indexes']:
        return cache['indexes'][vibe]
    rows = reader.vibe_predictions.joint_inputs(vibe, MAX_ROWS)
    index = EvidenceIndex(rows)
    if cache is None or cache['revision'] != revision:
        cache = {'revision': revision, 'indexes': {}}
        owner._vibe_heuristic_indexes = cache
    cache['indexes'][vibe] = index
    return index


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
