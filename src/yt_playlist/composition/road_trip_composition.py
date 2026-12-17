"""Compose bounded draft acquisition with existing repository/provider owners."""
from contextlib import contextmanager, nullcontext

from yt_playlist.controllers.road_trip_transitions import RoadTripFacts, RoadTripTransitions
from yt_playlist.core import worker_coordinator
from yt_playlist.library import personal_scores
from yt_playlist.rec import embedding_vectors, road_trip_ranking
from yt_playlist.rec.road_trip_artists import selected_artist
from yt_playlist.rec.road_trip_axes import canonical_genre
from yt_playlist.rec.road_trip_ranking import source_id
from yt_playlist.util.matching import identity_key


def _driver_scores(reader, now, candidate_keys, *, stamp=None):
    return personal_scores.driver_scores(reader, now, candidate_keys, stamp=stamp, allow_stale=True)


def _candidate_content_space(reader, candidate_keys):
    empty = embedding_vectors.VectorSpace([], None, {})
    if not candidate_keys:
        return empty
    pools = reader.rec_model.content_vector_pools(candidate_keys)
    rows = dict(pools['library'])
    if pools['discovered']:
        lib_dim = len(next(iter(rows.values()))) if rows else None
        for key, blob in pools['discovered'].items():
            if key not in rows and (lib_dim is None or len(blob) == lib_dim):
                rows[key] = blob
    return embedding_vectors.load_vector_rows(list(rows.items()))


def _rank(reader, own, passengers, artists, genres, now, *, artist_refs=None, personal_stamp=None):
    artist_refs = artist_refs or {}
    keys = {source_id(row): row.get('key') for row in own}
    candidate_keys = {key for key in keys.values() if key}
    observed = reader.tracks.identity_keys_for_videos([row["video_id"] for row in passengers])
    for row in passengers:
        video = row["video_id"]
        if video not in keys:
            key = observed.get(video)
            artist = selected_artist(row, artists, artist_refs)
            # A title/name match cannot prove that a provider source belongs to
            # the selected recording when artists share a display name.
            if key is None and not (artist and artist.startswith('@artist:')):
                key = identity_key(row["title"], row["artist"])
            keys[video] = key
    driver_scores = _driver_scores(reader, now, candidate_keys, stamp=personal_stamp)
    if artists or genres:
        needed = {key for key in keys.values() if key}
        content = _candidate_content_space(reader, needed)
    else:
        content = embedding_vectors.VectorSpace([], None, {})
    return road_trip_ranking.rank_tracks(own, passengers, artists, map(canonical_genre, genres),
                                         keys, content, driver_scores, artist_refs=artist_refs)


def transitions(store):
    @contextmanager
    def inputs():
        owned = getattr(store, '_read_only', False) or store._lock.held_by_current_thread
        in_worker = worker_coordinator._CURRENT.get() is not None
        stamp = None if (owned or not in_worker) else personal_scores.capture_stamp(store)
        with (nullcontext(store) if owned else store.read_view(pinned=True)) as reader:
            def excluded_videos(rows, now):
                videos = {source_id(row): row for row in rows}
                known = reader.tracks.identity_keys_for_videos([row['video_id'] for row in rows if row['video_id']])
                keys = {video: row.get('key') or known.get(video) or identity_key(row['title'], row['artist'])
                        for video, row in videos.items()}
                blocked = reader.rec_model.disliked_identity_keys(keys=keys.values(), now=now)
                return frozenset(video for video, key in keys.items() if key in blocked)

            yield RoadTripFacts(reader.rec_query, reader.rec_model, reader.genres,
                                rank=lambda *args, **kwargs: _rank(reader, *args, personal_stamp=stamp, **kwargs),
                                excluded_videos=excluded_videos, version_policy=reader.tracks.version_policy,
                                version_revision=reader.tracks.version_revision,
                                version_keys=reader.tracks.identity_keys_for_sources)
    return RoadTripTransitions(inputs)


def acquisition(store):
    from yt_playlist.controllers.road_trip_acquisition import RoadTripAcquisition
    from yt_playlist.rec import road_trip_candidates as candidates
    return RoadTripAcquisition(transitions(store),
        fetch=lambda client, request: candidates.acquire_input(client, store, request),
        project=lambda rows: candidates.to_candidates(rows, store),
        durations=lambda client, rows, **kw: candidates._resolve_durations(store, client, rows, **kw),
        facts=lambda title, artist: candidates.track_facts(store, title, artist),
        context=lambda client, name, **kwargs: candidates.artist_context(client, name, store, **kwargs),
        songs=candidates.artist_songs,
        feature_axes=store.genres.feature_axes)


def drafts(store, *, now, work, spawn):
    from yt_playlist.controllers.road_trip_drafts import RoadTripDrafts
    from yt_playlist.rec import measurement, road_trip_candidates as candidates
    from yt_playlist.repos.music_api import MusicAPIRepo

    def draft_recordings(keys):
        with store.read_view() as reader:
            return MusicAPIRepo(reader).recording_references(keys, ())[0]

    return RoadTripDrafts(store.road_trip, transitions(store), acquisition(store), now=now,
        work=work, spawn=spawn, artist_genre=lambda name: candidates.artist_genre(store, name),
        served=store.rec_ledger.has_served_request, identity=store.tracks.identity_key_for_video,
        identity_keys=store.tracks.identity_keys_for_videos, draft_recordings=draft_recordings,
        record=lambda *args, **kw: measurement.record_recommendations(store, *args, **kw))
