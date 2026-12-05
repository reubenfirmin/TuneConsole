"""Catalog and current-group facts for sparse-neighbor preparation and replay."""
from yt_playlist.repos.catalog_query import LIBRARY_RECORDINGS_SQL
from yt_playlist.repos.recording_library import RECORDINGS_SQL


def library_identity_artists(conn):
    """Return canonical Library IDs and artist evidence before graph scoring."""
    return {key: (recording_id, artist_id) for key, recording_id, artist_id in conn.execute(
        f'SELECT l.identity_key,l.recording_id,r.primary_credit_artist_id '
        f'FROM ({RECORDINGS_SQL}) l JOIN recordings r ON r.id=l.recording_id')}


def likeness_replay_catalog(conn):
    """Return scoped identities, artists and display facts for the replay."""
    rows = conn.execute(
        'SELECT l.identity_key,l.recording_id,r.primary_credit_artist_id,'
        'r.effective_title,r.effective_artist '
        f'FROM ({LIBRARY_RECORDINGS_SQL}) l JOIN recordings r ON r.id=l.recording_id')
    library, artists, titles = {}, {}, {}
    for key, recording_id, artist_id, title, performer in rows:
        library[key] = recording_id
        artists[key] = artist_id
        titles[key] = (title, performer)
    return library, artists, titles


def current_membership(conn):
    """Current Library membership supplies boundary labels to graph grooming."""
    return {key: group for key, group in conn.execute(
        f'SELECT l.identity_key,t.external_key FROM ({LIBRARY_RECORDINGS_SQL}) l '
        'JOIN group_members m ON m.recording_id=l.recording_id '
        'JOIN taste_groups t ON t.id=m.group_id WHERE t.current_definition IS NOT NULL')}


def flat_home_lane_recordings(conn, purposes):
    """Published Home candidate IDs for the flat-group capacity replay."""
    generation = conn.execute('''SELECT id FROM recommendation_generations
        WHERE status='published' ORDER BY id DESC LIMIT 1''').fetchone()[0]
    lanes = {}
    for purpose in purposes:
        pool = conn.execute('''SELECT pool_id FROM recommendation_surface_pools
            WHERE generation_id=? AND surface='home' AND mode_key='all' AND purpose=?''',
            (generation, purpose)).fetchone()
        if pool is not None:
            lanes[purpose] = {row[0] for row in conn.execute(
                'SELECT recording_id FROM recommendation_candidates WHERE pool_id=? '
                'AND recording_id IS NOT NULL', (pool[0],))}
    return generation, lanes


def recording_descriptions(conn, keys):
    """Human-readable catalog facts for a bounded graph diagnostic sample."""
    if not keys:
        return {}
    marks = ','.join('?' for _ in keys)
    return {row[0]: {'title': row[1], 'artist': row[2], 'genre': row[3]}
            for row in conn.execute(
                'SELECT identity_key,COALESCE(effective_title,title),'
                'COALESCE(effective_artist,artist),COALESCE(effective_genre_key,genre_key) '
                f'FROM recordings WHERE identity_key IN ({marks})', tuple(keys))}


def measured_vibe_fits(conn, recording_ids):
    """Load direct measurements for the admitted recordings in one query.

    These fits carry independent evidence from captured audio. A musical profile
    can have no sound dimensions even when the recording has measured Vibes.
    The source and support establish independent measurement evidence.
    """
    fits = {}
    ids = list(recording_ids)
    if not ids:
        return fits
    marks = ','.join('?' for _ in ids)
    for recording_id, vibe, score, support, source, version in conn.execute(
            'SELECT recording_id,vibe,score,support,source,inputs_version '
            f'FROM vibe_recording_fits WHERE recording_id IN ({marks}) '
            "AND source='audio_measurement' AND support>0", ids):
        fits.setdefault(recording_id, {})[vibe] = {
            'score': score, 'support': support, 'source': source, 'inputs_version': version}
    return fits


def pending_grooming_evidence(conn):
    """Recording IDs whose current musical evidence has queued replacements."""
    return {row[0] for row in conn.execute('''
        SELECT r.id FROM recordings r WHERE r.content_pending_position IS NOT NULL
        UNION
        SELECT s.recording_id FROM enrichment_provider_state s
        JOIN enrichment_provider_config c ON c.provider=s.provider
        WHERE s.queued=1 AND c.status='available'
        UNION
        SELECT l.recording_id FROM rec_musical_links l
        JOIN rec_musical_sources s ON s.source_key=l.source_key
        WHERE s.pending_position IS NOT NULL
    ''')}


