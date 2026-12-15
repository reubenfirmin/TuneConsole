"""Publish the first live sparse graph from current Library evidence."""
from collections import defaultdict
from hashlib import sha256
import json

from yt_playlist.core.activity import check_stopping
from yt_playlist.core.worker_coordinator import checkpoint, finalizer
from yt_playlist.rec import group_neighbors, group_similarity, musical_profiles
from yt_playlist.repos import group_neighbor_inputs, live_group_queries, recording_neighbor_edges
from yt_playlist.repos.state_document_files import WORKERS


INITIAL_SWEEP = 'graph_initial_sweep_complete'
GROOM_CURSOR = 'graph_groom_cursor'
GROOM_INTERVAL = 600
GROOM_RUNTIME = 120
GROOM_BATCH = 128


def initial_due(store):
    return store.settings.get_setting(INITIAL_SWEEP) != '1'


def _evidence(reader):
    library = group_neighbor_inputs.library_identity_artists(reader.conn)
    corpus = reader.taste_groups.corpus()
    sources = reader.musical_profiles.library_recording_inputs()
    genres = {payload['library'].get('genre') for _key, payload in corpus if payload['library'] is not None}
    matched = reader.genres.feature_axes(genres) if genres else {}
    axes = {genre: matched.get(genre, ('', None)) for genre in genres}
    sound, normalized = [], {}
    for key, payload in corpus:
        check_stopping()
        # The corpus is already on an independent reader. No writer lock or
        # publication transaction spans this per-recording calculation.
        checkpoint()
        if key not in library or payload['library'] is None:
            continue
        native, overrides, _truncated = sources[key]
        profiles = []
        for source in native:
            # The controller shares one decoded dictionary per source head.
            # Distinct heads must stay distinct even if their payload labels
            # happen to name the same provider/entity.
            identity = id(source)
            if identity not in normalized:
                normalized[identity] = (source if source['version'] == musical_profiles.VERSION
                                        else musical_profiles.source_profile(source))
            profiles.append(normalized[identity])
        # Base source normalization is shared only within this pass. Explicit
        # corrections remain recording-specific inside the resolver.
        profile = musical_profiles.resolve(profiles, overrides=overrides,
            genre=overrides.get('genre', payload['library'].get('genre')))
        sound.append(group_similarity.recording(key, payload['library'], profile, genre_axes=axes))
    ids = [library[row.key][0] for row in sound]
    measured = group_neighbor_inputs.measured_vibe_fits(reader.conn, ids)
    albums, playlists = defaultdict(set), defaultdict(set)
    for album, key in reader.rec_evidence.repository.album_memberships():
        if key in library:
            albums[key].add(album)
    for playlist, key in reader.rec_evidence.repository.playlist_memberships(
            excluded=reader.rec_evidence._excluded_playlists()):
        if key in library:
            playlists[key].add(playlist)
    rows = [group_similarity.likeness_recording(
        row, artist=library[row.key][1], albums=albums[row.key],
        playlists=playlists[row.key], vibe_fits=measured.get(library[row.key][0]))
        for row in sound]
    return rows, library


def _fingerprints(evidence):
    by_key = {row.sound.key: row for row in evidence}
    fingerprints = {}
    for key, row in by_key.items():
        sound = row.sound
        fingerprints[key] = sha256(musical_profiles.canonical([
            group_similarity.POLICY, sound.genre, sound.family, sound.year,
            sound.values, sound.support, sound.profile_version, row.artist,
            sorted(row.albums, key=str), sorted(row.playlists, key=str), row.measured_vibes,
        ]).encode()).digest()
    return fingerprints


def _edge_row(key_a, key_b, score, support, library, fingerprints, now):
    id_a, id_b = library[key_a][0], library[key_b][0]
    digest_a, digest_b = fingerprints[key_a], fingerprints[key_b]
    if id_a > id_b:
        id_a, id_b = id_b, id_a
        digest_a, digest_b = digest_b, digest_a
    return (id_a, id_b, score / 1000, support / 1000,
            sha256(digest_a + digest_b).digest(), now)


def _rows(graph, evidence, library, now):
    fingerprints = _fingerprints(evidence)
    for left, right, score, support in graph['edges']:
        key_a, key_b = graph['keys'][left], graph['keys'][right]
        yield _edge_row(key_a, key_b, score, support, library, fingerprints, now)


def prepare_initial(store, now):
    """Publish available evidence; later grooming incorporates newer inputs."""
    if not initial_due(store):
        return False
    with store.read_snapshot() as snapshot:
        reader = snapshot.store
        evidence, library = _evidence(reader)
        membership = live_group_queries.member_keys(reader.conn)
        graph = group_neighbors.build(evidence, membership)
        pairs = tuple(_rows(graph, evidence, library, now))
        pending = recording_neighbor_edges.pending_audio_remeasurement(reader.conn)

        def publish():
            # Edges and sweep readiness become visible in the same transaction.
            live_group_queries.require_current_recordings(
                store.conn, (endpoint for row in pairs for endpoint in row[:2]))
            recording_neighbor_edges.replace_current(store.conn, pairs, pending_audio=pending)
            WORKERS.write(store.conn, INITIAL_SWEEP, '1')

        return snapshot.publish(publish, validate_inputs=False)


def _cursor(store):
    if hasattr(store, 'conn'):
        value = dict(WORKERS.read(store.conn, GROOM_CURSOR) or {})
    else:
        raw = store.settings.get_setting(GROOM_CURSOR)
        value = json.loads(raw) if raw else {}
    if (not isinstance(value, dict) or not isinstance(value.get('after', ''), str)
            or type(value.get('cycle', 0)) is not int or value.get('cycle', 0) < 0
            or type(value.get('at', 0)) not in (int, float)
            or any(type(value.get(key, 0)) not in (int, float) or value.get(key, 0) < 0
                   for key in ('window_at', 'runtime'))):
        raise ValueError('Invalid graph grooming cursor')
    return value


def groom_due(store, now):
    return not initial_due(store) and groom_remaining(store, now) > 0


def groom_remaining(store, now):
    """Remaining runtime in the current ten-minute admission window.

    The serialized worker takes one bounded batch per turn, yielding between
    turns. A successful publication must not impose another ten-minute wait
    while the owner's 120-second allowance still has time available.
    """
    cursor = _cursor(store)
    if now - cursor.get('window_at', now - GROOM_INTERVAL) >= GROOM_INTERVAL:
        return GROOM_RUNTIME
    return max(0, GROOM_RUNTIME - cursor.get('runtime', 0))


@finalizer
def record_groom_runtime(store, now, seconds):
    """Charge all attempts, preserving the last committed exploration cursor."""
    # The worker calls this after publication, outside the snapshot's lock.
    # Own the shared connection before inspecting or opening its transaction.
    with store._lock, store.conn.atomic():
        cursor = _cursor(store)
        if now - cursor.get('window_at', now - GROOM_INTERVAL) >= GROOM_INTERVAL:
            cursor.update(window_at=now, runtime=0)
        cursor['runtime'] += seconds
        WORKERS.write(store.conn, GROOM_CURSOR, cursor)
