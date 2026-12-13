"""Read current placements in rank order."""
from yt_playlist.core.sql import in_placeholders
from yt_playlist.repos.recording_library import RECORDINGS_SQL


def page(conn, pool_id, *, after=-1, limit=None, band=None, genres=None, group_key=None):
    """Read the selected membership once; an explicit limit is a caller's shortlist."""
    if type(after) is not int or after < -1 or limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError('Invalid recommendation selection')
    if group_key is None and band is None and genres is None:
        # Apply the offset before skipping historical holes. A first page
        # needs only its index prefix, even for a very long list.
        rows = conn.execute('SELECT recording_id,score,intensity_band,genre_key FROM recommendation_candidates '
                            'WHERE pool_id=? ORDER BY order_key,recording_id LIMIT -1 OFFSET ?', (pool_id, after + 1))
        result = []
        for rank, row in enumerate(rows, after + 1):
            if row[0] is not None:
                result.append(dict(row, rank=rank))
                if len(result) == limit:
                    break
        return result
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
                SELECT c.recording_id,r.rank,c.score,c.intensity_band,c.genre_key
                FROM taste_groups g
                JOIN group_members m ON m.group_id=g.id
                JOIN {candidates} ON c.recording_id=m.recording_id
                JOIN resolved_recommendation_candidates r ON r.pool_id=? AND r.recording_id=c.recording_id
                JOIN library l ON l.recording_id=c.recording_id
                WHERE g.external_key=? AND g.name IS NOT NULL
                  AND c.pool_id=? AND r.rank>?{predicate}
                ORDER BY r.rank LIMIT ?''', (pool_id, group_key, *parameters)).fetchall()]
    table = 'recommendation_candidates'
    if predicate:
        # Start with the selected region. Scanning the ranked global head for a
        # rare band/genre defeats the purpose of retaining indexed membership.
        index = 'ix_recommendation_radio_band' if band is not None else 'ix_recommendation_radio_genre'
        table += f' INDEXED BY {index}'
        predicate += ' AND intensity_band IS NOT NULL'
    return [dict(row) for row in conn.execute(
        f'SELECT recording_id,rank,score,intensity_band,genre_key FROM resolved_recommendation_candidates '
        f'WHERE pool_id=? AND rank>? AND recording_id IN (SELECT recording_id FROM {table} WHERE pool_id=?'
        + predicate + ') ORDER BY rank LIMIT ?', (pool_id, after, pool_id, *parameters[2:]))]
