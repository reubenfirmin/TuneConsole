"""Store and read the ordered membership of a recommendation pool."""
from itertools import zip_longest
import math

from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core.recommendation_pools import FORMAT, UnresolvedCandidate, header, owner
from yt_playlist.repos.recording_library import RECORDINGS_SQL
from yt_playlist.core.sql import in_placeholders


def matches(conn, pool_id, prepared):
    stored = conn.execute('SELECT pool_key,input_fingerprint,purpose,eligible_count '
                          'FROM recommendation_pools WHERE id=?', (pool_id,)).fetchone()
    if stored is None:
        raise ValueError('Missing recommendation pool')
    if canonical([FORMAT, *stored]) != header(prepared):
        return False
    candidates = conn.execute(
        'SELECT recording_id,raw_key,rank,score,intensity_band,genre_key FROM recommendation_candidates '
        'WHERE pool_id=? ORDER BY rank', (pool_id,))
    # Compare each typed column in rank order. Keep the canonical encoding's
    # float and zero rules when comparing the stored and prepared scores.
    for index, (row, candidate) in enumerate(zip_longest(candidates, prepared.candidates)):
        if row is None or candidate is None:
            return False
        recording, raw_key, rank, score, band, genre = row
        subject = ['recording', recording] if recording is not None else ['unresolved', raw_key]
        expected_owner = owner(candidate)
        if (rank != index or subject != expected_owner
                or recording is not None and type(expected_owner[1]) is not int
                or (band, genre) != (candidate.intensity_band, candidate.genre_key)
                or band is not None and type(candidate.intensity_band) is not int):
            return False
        expected = candidate.score
        if score is None:
            if expected is not None:
                return False
        elif (type(expected) is not float or expected != score
              or expected == 0.0 and math.copysign(1.0, expected) < 0):
            return False
    return True


def verify(conn, pool_id, prepared):
    if not matches(conn, pool_id, prepared):
        raise ValueError('Recommendation pool digest collision or incomplete membership')


def append(conn, pool_id, candidates, start):
    if not conn.in_transaction:
        raise RuntimeError('Recommendation pool writes require an outer transaction')

    def values():
        for rank, candidate in enumerate(candidates, start):
            if isinstance(candidate, UnresolvedCandidate):
                recording, raw_key = None, candidate.raw_key
            else:
                recording, raw_key = candidate.recording_id, None
            yield pool_id, recording, raw_key, rank, candidate.score, candidate.intensity_band, candidate.genre_key

    conn.executemany('INSERT INTO recommendation_candidates(pool_id,recording_id,raw_key,rank,score,intensity_band,genre_key) '
                     'VALUES (?,?,?,?,?,?,?)', values())


def page(conn, pool_id, *, after=-1, limit=None, band=None, genres=None, group_key=None):
    """Read the selected membership once; an explicit limit is a caller's shortlist."""
    if type(after) is not int or after < -1 or limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError('Invalid recommendation selection')
    parameters = [pool_id, after]
    predicate = ''
    candidate = 'c.' if group_key is not None else ''
    if band is not None:
        if type(band) is not int or not 0 <= band <= 50:
            raise ValueError('Invalid radio intensity band')
        predicate += f' AND {candidate}intensity_band=?'
        parameters.append(band)
    if genres is not None:
        if not isinstance(genres, (list, tuple)) or any(not isinstance(g, str) for g in genres):
            raise ValueError('Invalid radio genre selection')
        if not genres:
            return []
        predicate += f' AND {candidate}genre_key IN (' + in_placeholders(genres) + ')'
        parameters.extend(genres)
    parameters.append(limit if limit is not None else -1)
    if group_key is not None:
        if not isinstance(group_key, str) or not group_key:
            raise ValueError('Invalid current group selection')
        candidates = 'recommendation_candidates c'
        if predicate:
            index = 'ix_recommendation_radio_band' if band is not None else 'ix_recommendation_radio_genre'
            candidates += f' INDEXED BY {index}'
            predicate += ' AND c.intensity_band IS NOT NULL'
        # Membership flags are maintained at write time; group reads need no
        # reconstruction of saved sources, listening evidence or album history.
        return [dict(row) for row in conn.execute(f'''
            WITH library AS ({RECORDINGS_SQL})
                SELECT c.recording_id,c.rank,c.score,c.intensity_band,c.genre_key
                FROM taste_groups g
                JOIN group_members m ON m.group_id=g.id
                JOIN {candidates} ON c.recording_id=m.recording_id
                JOIN library l ON l.recording_id=c.recording_id
                WHERE g.external_key=? AND g.current_definition IS NOT NULL
                  AND c.pool_id=? AND c.rank>?{predicate}
                ORDER BY c.rank LIMIT ?''', (group_key, *parameters)).fetchall()]
    table = 'recommendation_candidates'
    if predicate:
        # Start with the selected region. Scanning the ranked global head for a
        # rare band/genre defeats the purpose of retaining indexed membership.
        index = 'ix_recommendation_radio_band' if band is not None else 'ix_recommendation_radio_genre'
        table += f' INDEXED BY {index}'
        predicate += ' AND intensity_band IS NOT NULL'
    return [dict(row) for row in conn.execute(
        f'SELECT recording_id,rank,score,intensity_band,genre_key FROM {table} '
        'WHERE pool_id=? AND rank>? AND recording_id IS NOT NULL' + predicate + ' ORDER BY rank LIMIT ?', parameters)]
