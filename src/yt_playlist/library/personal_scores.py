"""Prepare listener decisions for Library ranking and previews. Road Trip still uses vectors."""
from dataclasses import dataclass, field, replace

from yt_playlist.core import personal_score_cache, rec_model_policy
from yt_playlist.core.db_context import _REQUEST_READ
from yt_playlist.core.work_diagnostics import maintenance_job
from yt_playlist.core.worker_coordinator import _CURRENT, finalize
from yt_playlist.library.listening_window import listening_window
from yt_playlist.rec import (embedding_vectors as vectors, mix_tuning, rec_params,
                             scoring, score_weights, taste_context, track_ranking, vector_math)
from yt_playlist.repos import listener_state


PHASE = 'prepare personal scores'
DECAY_TICK_S = 3600

_SETTING_KEYS = frozenset({
    *(rec_params.SETTING_PREFIX + spec.name for spec in rec_params.PARAMS),
    'listening_timezone',
    'rec_dim',
    'rec_cooc_weighting',
    'rec_content_model',
    'rec_fit_fingerprint',
    'rec_content_generation',
    'choice_interests',
})

DEPENDENCIES = frozenset({
    ('recordings', 'group:catalog'),
    ('track_sources', ''),
    ('entry_artists', ''),
    ('artists', 'group:identity'),
    ('genre_family', ''),
    ('genre_catalog', ''),
    ('genre_alias', ''),
    ('playlists', ''),
    ('playlist_items', ''),
    ('playlist_scopes', ''),
    ('accounts', ''),
    ('albums', ''),
    ('account_albums', ''),
    ('album_tracklists', ''),
    ('album_item_observations', ''),
    ('album_track_occurrences', ''),
    ('album_occurrence_sources', ''),
    ('album_provider_ids', ''),
    ('album_feedback', ''),
    ('play_events', ''),
    ('play_event_sources', ''),
    ('listening_observations', ''),
    ('player_events', ''),
    ('player_event_seeds', ''),
    ('rec_feedback', ''),
    ('item_ratings', ''),
    ('taste_axes', ''),
    ('taste_groups', ''),
    ('group_members', ''),
    ('mix_choice_options', ''),
    ('mix_choice_menus', ''),
    ('mix_choice_descriptor_genres', ''),
    ('mix_choice_descriptors', ''),
    ('recording_embedding_files', ''),
    ('collection_file_writes', 'key:owner:' + listener_state.FILES[rec_model_policy.PERMANENT_SURFACE]),
    ('collection_file_writes', 'key:owner:' + listener_state.FILES[rec_model_policy.CHOICE_SUPPORT_SURFACE]),
    ('collection_file_writes', 'key:owner:' + rec_model_policy.SESSION_WEIGHTS),
    *mix_tuning.PUBLICATION_INPUTS,
    *(('settings', 'key:' + key) for key in _SETTING_KEYS),
})

_VOLATILE_KEYS = frozenset({
    ('player_events', ''),
    ('player_event_seeds', ''),
})

_BACKGROUND_STABLE_KEYS = frozenset({
    ('recording_embedding_files', ''),
    ('rec_feedback', ''),
    ('item_ratings', ''),
    ('taste_axes', ''),
    *(('settings', 'key:' + key) for key in _SETTING_KEYS),
})


@dataclass(frozen=True)
class PersonalScores:
    stamp: tuple
    prepared_at: float
    expires_at: float
    collaborative: scoring.ScoredSpace | None
    content_scores: dict[str, float] | None
    content_generation: str | None
    deep_cuts: dict[str, float] = field(default_factory=dict)
    seeds: frozenset[str] = frozenset()

    recording_scores: dict[str, float] = field(default_factory=dict)
    worker_prepared: bool = False
    ranking: track_ranking.TrackRanking | None = None
    radio_scores: dict[str, float] = field(default_factory=dict)

    @property
    def sweep_scores(self):
        return self.recording_scores, self.ranking.explore if self.ranking else {}, self.radio_scores


def _radio_scores(reader, ranking, now):
    """Keep the pre-existing On Air input isolated until the graph-only cutover (#2733)."""
    scores = {key: value for key, facts in ranking.evidence.items()
              for level, _, value, _, _ in facts.subjects if level == 'recording' and value}
    positive = {key: value for key, value in scores.items() if value > 0}
    if positive:
        weighted = score_weights._apply_axis_weights(reader, positive, now)
        scores.update(vector_math.percentile_scores(weighted))
    return scores


@dataclass(frozen=True)
class Preview:
    stamp: tuple
    prepared_at: float
    expires_at: float
    ranking: track_ranking.TrackRanking


def listener_ranking(reader, now):
    """A request can refresh explanations without replacing a worker sweep."""
    stamp = capture_stamp(reader)
    if stamp is not None:
        current = _get_cached(reader)
        if _valid(current, stamp, now) and current.worker_prepared:
            return current.ranking
        preview = personal_score_cache.preview(reader)
        if _valid(preview, stamp, now):
            return preview.ranking
    ranking = track_ranking.prepare(reader, now)
    if stamp is not None and capture_stamp(reader) == stamp:
        personal_score_cache.put_preview(reader, Preview(stamp, now, _expiry(reader, now, ranking), ranking))
    return ranking


def _owner(store):
    return personal_score_cache.owner(store)


def _is_cacheable_reader(reader):
    # ExperimentSettings injects in-memory parameter overrides that do not exist
    # in SQLite; never read from or write to the shared store cache for it.
    if hasattr(reader.settings, 'overrides'):
        return False
    owner = _owner(reader)
    if getattr(owner, '_snapshot_revisions', None) is None:
        return False
    writer_conn = getattr(owner, '_connection', owner.conn)
    if writer_conn.in_transaction:
        return False
    return True


def _is_borrowed_request_view(reader):
    """True when `reader` is the active RequestRead._view inside a background coordinator turn.

    Calling `finalize()` in that state runs `release_request_read()`, which closes or pools
    `reader.conn` underneath the caller holding `reader`.
    """
    coordinator = _CURRENT.get()
    if coordinator is None or coordinator.writing:
        return False
    scope = _REQUEST_READ.get()
    return scope is not None and scope._view is reader


def _capture_stamp(reader):
    owner = _owner(reader)
    writer_conn = getattr(owner, '_connection', owner.conn)
    if writer_conn.in_transaction or _is_borrowed_request_view(reader):
        return None

    def inspect():
        writer_lock = getattr(owner, '_connection_lock', owner._lock)
        conn = getattr(owner, '_connection', owner.conn)
        with writer_lock:
            if conn.in_transaction:
                return None
            revisions = owner._snapshot_revisions.capture(DEPENDENCIES)
            external = conn.execute('PRAGMA data_version').fetchone()[0]
        return (tuple(sorted(revisions.items())), external)

    return finalize(inspect)


def capture_stamp(store):
    """Capture the dependency stamp before entering a pinned read view."""
    return _capture_stamp(store) if _is_cacheable_reader(store) else None


def _expiry(reader, now, ranking=None):
    deadline = now + DECAY_TICK_S
    if ranking is not None and ranking.expires_at is not None:
        deadline = min(deadline, ranking.expires_at)
    feedback_expiry = reader.rec_model.next_feedback_expiry(now)
    if feedback_expiry is not None:
        deadline = min(deadline, feedback_expiry)
    window_expiry = listening_window(reader, now).expires_at
    if window_expiry is not None:
        deadline = min(deadline, window_expiry)
    tuning_remaining = mix_tuning.remaining(reader, now)
    if tuning_remaining > 0:
        deadline = min(deadline, now + tuning_remaining)
    return deadline


def _valid(entry, stamp, now):
    return (entry is not None and stamp is not None
            and entry.stamp == stamp
            and entry.prepared_at <= now < entry.expires_at)


def _stale_reusable(entry, stamp):
    if entry is None or (entry.collaborative is None and entry.content_scores is None):
        return False
    if stamp is None:
        return True
    if entry.stamp[1] != stamp[1]:
        return False
    entry_map = dict(entry.stamp[0])
    stamp_map = dict(stamp[0])
    if all(entry_map.get(key) == stamp_map.get(key) for key in entry_map if key not in _VOLATILE_KEYS):
        return True
    if entry.collaborative is None and not entry.content_scores:
        return False
    return all(entry_map.get(key) == stamp_map.get(key) for key in _BACKGROUND_STABLE_KEYS)


def _compute_collaborative(reader, now):
    if not reader.rec_model.rec_vectors_count():
        return None
    space = reader.memoized_read(('collaborative-vectors',), lambda: vectors.load_vectors(reader))
    keys, matrix, index = space
    if matrix is None:
        return None
    taste = taste_context.playlist_taste(reader, now=now, vector_space=space)
    if not taste:
        return None
    return scoring.score_space(reader, taste, keys, matrix, index, now)


def _compute_content_scores(reader, now, *, snapshot=None, content_space=None):
    if snapshot is None:
        snapshot = reader.rec_model.content_generation()
    if snapshot is None:
        return {}, None
    if content_space is None:
        content_space = vectors.content_space(reader, include_new=True, snapshot=snapshot)
    keys, matrix, index = content_space
    if matrix is None:
        return {}, snapshot.get('generation')
    taste = taste_context.content_taste(reader, snapshot=snapshot, now=now)
    components = scoring.personalized_track_components(
        reader, taste, matrix, index, now,
        content_only=True, content_listening=True, content_snapshot=snapshot,
    )
    base = components['combined']
    if not (taste or base.any()):
        return {}, snapshot.get('generation')
    weighted = score_weights._apply_axis_weights(reader, dict(zip(keys, map(float, base), strict=True)), now)
    return weighted, snapshot.get('generation')


def _get_cached(store):
    return personal_score_cache.get(store)


def _store_cached(store, entry):
    # A preview can refresh the vector scores between ranking batches. Carry
    # forward the last complete worker inputs until the next worker turn.
    if not entry.worker_prepared and (prior := _get_cached(store)) is not None:
        entry = replace(entry, recording_scores=prior.recording_scores, ranking=prior.ranking,
                        radio_scores=prior.radio_scores,
                        deep_cuts=prior.deep_cuts, seeds=prior.seeds)
    personal_score_cache.put(store, entry)


def clear(store):
    personal_score_cache.clear(store)


def prepare(store, now, *, include_content=True):
    """Prepare listener and preview scores once for the whole population."""
    with maintenance_job(PHASE), store.read_snapshot() as snapshot:
        reader = snapshot.store
        stamp = _capture_stamp(reader)
        if stamp is None:
            return False
        existing = _get_cached(store)
        if (_valid(existing, stamp, now) and existing.worker_prepared
                and (not include_content or existing.content_scores is not None)):
            return False
        ranking = track_ranking.prepare(reader, now)
        recording_scores = {key: value for key, value in ranking.scores.items() if value}
        radio_scores = _radio_scores(reader, ranking, now)
        collab = _compute_collaborative(reader, now)
        if include_content:
            content_scores, content_gen = _compute_content_scores(reader, now)
        else:
            content_scores, content_gen = None, None
        cuts = reader.rec_candidates.deep_cuts(limit=int(rec_params.get_param(reader, 'modes_pool_limit')))
        seeds = reader.rec_query.top_played_keys(limit=8) if recording_scores else ()
        expires_at = _expiry(reader, now, ranking)
        snapshot.release_reader()
        # Keep the captured stamp. Exact previews still check it, while the
        # recording worker can use this completed calculation during an import.
        entry = PersonalScores(
            stamp=stamp,
            prepared_at=now,
            expires_at=expires_at,
            collaborative=collab,
            content_scores=content_scores,
            content_generation=content_gen,
            recording_scores=recording_scores,
            ranking=ranking,
            radio_scores=radio_scores,
            worker_prepared=True,
            deep_cuts=vector_math.percentile_scores({row['key']: row['artist_plays'] for row in cuts}),
            seeds=frozenset(seeds),
        )
        _store_cached(store, entry)
        store.maintenance_diagnostics.record('completed', phase=PHASE)
        return True


def collaborative(reader, now, *, stamp=None):
    """Return prepared collaborative ScoredSpace when current; otherwise compute once and cache."""
    if _is_cacheable_reader(reader):
        borrowed = _is_borrowed_request_view(reader)
        if stamp is None and not borrowed:
            stamp = _capture_stamp(reader)
        entry = _get_cached(reader)
        if _valid(entry, stamp, now):
            return entry.collaborative
        scored = _compute_collaborative(reader, now)
        if not borrowed and stamp is not None and _capture_stamp(reader) == stamp:
            _store_cached(reader, PersonalScores(
                stamp=stamp,
                prepared_at=now,
                expires_at=_expiry(reader, now),
                collaborative=scored,
                content_scores=None,
                content_generation=None,
            ))
        return scored
    return _compute_collaborative(reader, now)


def _compute_collaborative_driver_fallback(reader, now):
    """Handle the rare case where collaborative vectors + listening tilts exist without a playlist taste."""
    if not reader.rec_model.rec_vectors_count():
        return {}, {}
    keys, matrix, index = reader.memoized_read(('collaborative-vectors',), lambda: vectors.load_vectors(reader))
    if matrix is None:
        return {}, {}
    components = scoring.personalized_track_components(reader, None, matrix, index, now)
    base = components['combined']
    if not base.any():
        return {}, index
    weighted = score_weights._apply_axis_weights(reader, dict(zip(keys, map(float, base), strict=True)), now)
    return weighted, index


def driver_scores(reader, now, candidate_keys, *, stamp=None, allow_stale=False):
    """Return exact personal driver scores for `candidate_keys`, reusing worker-prepared scores."""
    candidate_keys = set(candidate_keys)
    if not candidate_keys:
        return {}
    cacheable = _is_cacheable_reader(reader)
    borrowed = _is_borrowed_request_view(reader)
    if stamp is None and cacheable and not borrowed:
        stamp = _capture_stamp(reader)
    entry = _get_cached(reader) if cacheable else None
    if _valid(entry, stamp, now) or (allow_stale and _stale_reusable(entry, stamp)):
        collab = entry.collaborative
        if collab is not None:
            collab_scores, collab_index = collab.scores, collab.index
        else:
            collab_scores, collab_index = _compute_collaborative_driver_fallback(reader, now)
        scores = {key: collab_scores[key] for key in candidate_keys if key in collab_scores}
        missing = candidate_keys.difference(collab_index)
        if not missing:
            return scores
        if entry.content_scores is not None:
            for key in missing:
                if key in entry.content_scores:
                    scores[key] = entry.content_scores[key]
            return scores
        # Collaborative was already prepared, only content scores need one-time fill.
        content_scores, content_gen = _compute_content_scores(reader, now)
        if not borrowed and stamp is not None and _valid(entry, stamp, now) and _capture_stamp(reader) == stamp:
            _store_cached(reader, replace(entry, content_scores=content_scores, content_generation=content_gen))
        for key in missing:
            if key in content_scores:
                scores[key] = content_scores[key]
        return scores

    collab = _compute_collaborative(reader, now)
    if collab is not None:
        collab_scores, collab_index = collab.scores, collab.index
    else:
        collab_scores, collab_index = _compute_collaborative_driver_fallback(reader, now)
    scores = {key: collab_scores[key] for key in candidate_keys if key in collab_scores}
    missing = candidate_keys.difference(collab_index)
    content_scores, content_gen = (None, None)
    if missing:
        content_scores, content_gen = _compute_content_scores(reader, now)
        for key in missing:
            if key in content_scores:
                scores[key] = content_scores[key]
    if cacheable and not borrowed and stamp is not None and _capture_stamp(reader) == stamp:
        _store_cached(reader, PersonalScores(
            stamp=stamp,
            prepared_at=now,
            expires_at=_expiry(reader, now),
            collaborative=collab,
            content_scores=content_scores,
            content_generation=content_gen,
        ))
    return scores
