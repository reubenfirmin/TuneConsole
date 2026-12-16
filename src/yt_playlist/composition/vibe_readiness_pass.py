"""Maintain the bounded selections used to check Vibe availability."""
from yt_playlist.library import onboarding_evidence
from yt_playlist.rec import home_vibe, mix_tuning, mode_rules, recording_ranking, vibe_pools


class ReadinessPass:
    """Sample one preset's current reserves per turn for the readiness check."""
    def __init__(self):
        self.pools = {}
        self.genres = {}

    def run(self, store, now):
        preset = next(name for name in home_vibe.PRESETS if name not in self.pools)
        with store.read_view(pinned=True, seconds=None) as reader:
            if not recording_ranking.started(reader):
                return
            request = mix_tuning.genre_request(reader, now)
            filters = ((request.get('include_genres', ()), request.get('avoid_genres', ()))
                       if mix_tuning.genre_active(reader, request) else ((), ()))
            lanes = recording_ranking.VIBE_LANES
            surface = 'vibe:' + preset
            current = vibe_pools.live_reserves(reader, surface, lanes, (), ())
            if any(filters):
                selected = vibe_pools.live_reserves(reader, surface, lanes, *filters)
                axes = reader.genres.feature_axes(t.get('genre') for items in selected.values() for t in items)
                self.genres[preset] = {lane: {} for lane in lanes}
                for lane, tracks in selected.items():
                    for track in tracks:
                        family = axes.get(track.get('genre'), ('', None))[0]
                        self.genres[preset][lane].setdefault(family, []).append(track)
            self.pools[preset] = current
            if len(self.pools) != len(home_vibe.PRESETS):
                return
            prepared = {'pools': self.pools, 'genres': self.genres, 'version': home_vibe.VERSION}
            self.pools, self.genres = {}, {}
            # The onboarding thresholds require at most sixteen distinct songs.
            ranked = {lane: reader.recommendations.page('home', 'all', lane, limit=16)
                      for lane in mode_rules.CARD_SURFACES}
            ranked.update({lane: rows[:16] for lane, rows in current.items() if lane.startswith('temporal:')})
            bundle = {'_meta': mode_rules.bundle_metadata(reader), 'all': ranked, '_vibes': prepared,
                      '_counts': reader.recommendations.repository.ranking_counts()}
            # Use the same relational scores as live readiness. No display metadata
            # or per-song profile files are needed to evaluate these lists.
            items = [item for pools in prepared['pools'].values() for lane in pools.values() for item in lane]
            items.extend(item for genres in prepared['genres'].values() for groups in genres.values()
                         for tracks in groups.values() for item in tracks)
            state, profiles = reader.musical_profiles.readiness_state(item['key'] for item in items)
            for item in items:
                item['musical'] = profiles.get(item['key'])
            vibe_pools.attach_readiness(reader, bundle, now, profile_state=state)
        encoded = bundle['_meta'].get('vibe_readiness')
        if encoded:
            store.recommendations.save_vibe_index(encoded)
        onboarding_evidence.ranked(store, now, bundle)
        return True
