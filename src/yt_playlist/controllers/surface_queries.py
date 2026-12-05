"""Acquire bounded local recommendation facts before detached surface ranking."""
from yt_playlist.rec import surface_values as surfaces
from yt_playlist.core.activity import check_stopping


class SurfaceQueries:
    def __init__(self, query, candidates, model, genres, *, parameter, taste, vectors, score, content,
                 capture=lambda _key, read: read()):
        self.query, self.candidates, self.model, self.genres = query, candidates, model, genres
        self.parameter, self.taste, self.vectors, self.score, self.content = parameter, taste, vectors, score, content
        self.capture = capture

    def wheelhouse(self, now, limit=24, include_traces=False, *, explain=False):
        pool = limit * self.parameter('candidate_pool_factor')
        sims, traces, taste, vectors, index = None, None, None, None, None
        if self.model.rec_vectors_count():
            taste = self.taste(now)
            keys, vectors, index = self.vectors()
            if taste and vectors is not None:
                scored = self.score(taste, keys, vectors, index, now, include_traces=include_traces)
                sims, traces = scored if include_traces else (scored, None)
        if sims is not None:
            seeds = set(self.query.top_played_keys(limit=8))
            top = surfaces.neighborhood_keys(sims, seeds, pool)
            metadata = self.query.tracks_by_keys(top, include_local=True)
            rows = [{'key': key, 'plays': 0, **metadata[key]} for key in top if key in metadata]
            sources = [(rows, lambda row: 'In your taste neighbourhood', 'neighbourhood')]
        else:
            rotation = self.capture(('wheelhouse-rotation', pool), lambda: self.candidates.more_like_rotation(limit=pool))
            sources = [(rotation,
                        lambda row: surfaces._rotation_reason(row['shared_playlists']), 'rotation')]
        deep_cuts = self.capture(('wheelhouse-deep-cuts', pool), lambda: self.candidates.deep_cuts(limit=pool))
        sources.append((deep_cuts,
                        lambda row: f"A deep cut from {row['artist']}, who you play a lot", 'deep_cut'))
        weights = self.model.get_weights(now=now, revert_halflife_d=self.parameter('weight_revert_halflife_d'))
        return surfaces.wheelhouse_values(sources, sims, weights, self.model.suppressed_keys('for_you', now),
            self.model.muted_artists(), limit, traces=traces, taste=taste, vectors=vectors, index=index,
            include_traces=include_traces, explain=explain)

    def comfort(self, now, limit=24):
        recency = self.parameter('comfort_recency_full_days')
        rows = self.candidates.comfort_candidates(now, min_plays=self.parameter('comfort_min_plays'),
            recency_full_days=recency, limit=limit * self.parameter('candidate_pool_factor'))
        return surfaces.comfort_values(rows, self.model.suppressed_keys('for_you', now),
                                       self.model.muted_artists(), limit)

    def catalog(self, now, limit=24, *, source=None, selection=None):
        if limit <= 0:
            return []
        available = None
        if source is not None:
            available = self.query.playback_sources_by_key(source=source, track_length_limit=True)
            if not available:
                return []
        plays, taste = self.query.play_counts(), self.taste(now)
        keys, vectors, index = self.vectors()
        scores = self.score(taste, keys, vectors, index, now) if taste and vectors is not None else {}
        collab = surfaces._catalog_scores(scores, plays, all_keys=keys) if scores else {}
        content = self.content(plays, now)
        owned = self.query.library_keys() if available is None else set(available)
        order, missing = surfaces.catalog_order(collab, content, owned, plays)
        weights = self.model.get_weights(now=now, revert_halflife_d=self.parameter('weight_revert_halflife_d'))
        suppressed = self.model.suppressed_keys('for_you', now)
        muted = self.model.muted_artists()
        if available is not None:
            order = [key for key in dict.fromkeys(order) if key in available and key not in suppressed]
            metadata = {key: available[key][0] for key in order}
            genres = {key: row['genre'] for key, row in metadata.items() if row['genre']}
            axes = self.genres.feature_axes(set(genres.values()))
            eligible = surfaces.catalog_eligible(order, (), genres, axes, weights)
            return surfaces.catalog_values(eligible, metadata, plays, muted, collab, content, missing, limit,
                                           selection=selection)
        batch_size = max(1, int(limit * self.parameter('candidate_pool_factor')))
        results = []
        for start in range(0, len(order), batch_size):
            check_stopping()
            batch = [key for key in order[start:start + batch_size] if key not in suppressed]
            if not batch:
                continue
            genres = self.query.track_genres(batch)
            axes = self.genres.feature_axes(genres.values())
            eligible = surfaces.catalog_eligible(batch, (), genres, axes, weights)
            if not eligible:
                continue
            metadata = self.query.tracks_by_keys(eligible, include_local=True)
            results.extend(surfaces.catalog_values(eligible, metadata, plays, muted, collab,
                                                   content, missing, limit - len(results), selection=selection))
            if len(results) == limit:
                break
        return results
