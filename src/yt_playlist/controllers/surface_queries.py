"""Acquire bounded local recommendation facts before detached surface ranking."""
from yt_playlist.rec import surface_values as surfaces
from yt_playlist.core.activity import check_stopping


class SurfaceQueries:
    def __init__(self, query, candidates, model, genres, *, parameter, ranking,
                 capture=lambda _key, read: read(), traces_for=None, lazy_traces=None):
        self.query, self.candidates, self.model, self.genres = query, candidates, model, genres
        self.parameter, self.ranking = parameter, ranking
        self.capture = capture
        self.traces_for = traces_for
        self.lazy_traces = lazy_traces

    def wheelhouse(self, now, limit=24, include_traces=False, *, explain=False, prepared=None):
        pool = limit * self.parameter('candidate_pool_factor')
        scored = prepared or self.ranking(now)
        sims = scored.scores
        blocked = self.model.suppressed_keys('for_you', now)
        seeds = set(self.query.top_played_keys(limit=8)) if any(sims.values()) else set()
        top = surfaces.neighborhood_keys(sims, seeds | blocked, pool, order=scored.top_order)
        metadata = self.query.tracks_by_keys(top, include_local=True)
        rows = [{'key': key, 'plays': 0, **metadata[key]} for key in top if key in metadata]
        sources = [(rows, lambda row: 'In your taste neighbourhood' if sims[row['key']] > 0
                    else 'From your library', 'neighbourhood')]
        deep_cuts = self.capture(('wheelhouse-deep-cuts', pool), lambda: self.candidates.deep_cuts(limit=pool))
        sources.append((deep_cuts,
                        lambda row: f"A deep cut from {row['artist']}, who you play a lot", 'deep_cut'))
        weights = self.model.get_weights(now=now, revert_halflife_d=self.parameter('weight_revert_halflife_d'))
        result = surfaces.wheelhouse_values(sources, sims, weights, blocked,
            self.model.muted_artists(now), limit, explain=explain)
        if include_traces:
            items = result['items'] if explain else result
            selected_keys = [item.key for item in items]
            item_traces = self.traces_for(scored, selected_keys) if self.traces_for is not None else {}
            for item in items:
                item.trace = item_traces.get(item.key)
            if explain:
                result['traces'] = (self.lazy_traces(scored, item_traces)
                                    if self.lazy_traces is not None else item_traces)
        return result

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
        ranking = self.ranking(now)
        plays = {key: facts.plays for key, facts in ranking.evidence.items()}
        scores = ranking.explore
        order = sorted(scores, key=lambda key: (-scores[key], key))
        missing = {key for key in scores if scores[key] <= 0}
        weights = self.model.get_weights(now=now, revert_halflife_d=self.parameter('weight_revert_halflife_d'))
        suppressed = self.model.suppressed_keys('for_you', now)
        muted = self.model.muted_artists(now)
        if available is not None:
            order = [key for key in dict.fromkeys(order) if key in available and key not in suppressed]
            metadata = {key: available[key][0] for key in order}
            genres = {key: row['genre'] for key, row in metadata.items() if row['genre']}
            axes = self.genres.feature_axes(set(genres.values()))
            eligible = surfaces.catalog_eligible(order, (), genres, axes, weights)
            return surfaces.catalog_values(eligible, metadata, plays, muted, scores, {}, missing, limit,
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
            results.extend(surfaces.catalog_values(eligible, metadata, plays, muted, scores,
                                                   {}, missing, limit - len(results), selection=selection))
            if len(results) == limit:
                break
        return results
