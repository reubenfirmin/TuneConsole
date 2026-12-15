"""Acquire coherent draft inputs before detached Road Trip state transitions."""
from yt_playlist.util.version_policy import VersionSelection, capture, freshness_key
from yt_playlist.rec import road_trip_rules as policy
from yt_playlist.rec.road_trip_artists import recipe_inputs
from yt_playlist.rec.road_trip_candidates import artist_genre_years_from_songs, own_rows
from yt_playlist.rec.road_trip_ranking import TrackRanking, source_id


class RoadTripFacts:
    def __init__(self, query, model, genres, *, rank=None, excluded_videos=None,
                 version_policy=None, version_keys=None, version_revision=None):
        self.query, self.model, self.genres = query, model, genres
        self.rank = rank
        self.excluded_videos = excluded_videos
        self.version_policy, self.version_keys = version_policy, version_keys
        self.version_revision = version_revision

    def excluded(self, state, now):
        if self.excluded_videos is None:
            return frozenset()
        return self.excluded_videos([*(state.get('pool') or []), *(state.get('picked') or [])], now)

    def own(self, state, now):
        songs = self.query.library_songs()
        plays = self.query.play_counts()
        blocked = self.model.suppressed_keys('for_you', now)
        if blacklist := state.get('blacklist_genres'):
            blocked |= self.query.keys_in_genre_selection(blacklist)
        return own_rows(songs, plays, blocked, self.model.muted_artists(),
                        artist_genre_years_from_songs(songs), state.get('own_facts') or {})

    def axes(self, state, own=()):
        rows = [*(state.get('pool') or []), *(state.get('picked') or []), *own,
                *(state.get('artist_contexts') or {}).values()]
        return self.genres.feature_axes([*state.get('inputs', {}).get('genres', []),
                                        *(row.get('genre') for row in rows)])

    def families(self):
        result = {}
        for row in self.genres.taxonomy()['genres']:
            result.setdefault(row['family'], []).append(row['name'])
        return result

    def ranking(self, state, own, now):
        if self.rank is None:
            return TrackRanking()
        seeds = state.get("inputs") or {}
        passengers = [c for c in state.get("pool") or [] if c["source"] == "theirs"]
        return self.rank(own, passengers, seeds.get("artists") or [], seeds.get("genres") or [], now,
                         artist_refs=seeds.get("artist_refs") or {})

    def recording_keys(self, state):
        # Crossed-out sources may no longer be playable or in either pool.
        # Resolve their stored links too, so another copy cannot undo a ban.
        sources = [source_id(row) for row in (
            *(state.get('pool') or ()), *(state.get('picked') or ()))]
        return self.version_keys([*sources, *(state.get('banned') or ())]) if self.version_keys else {}


def _picked_version_conflict(state, versions, known):
    if (state.get('stats') or {}).get('version_short'):
        return True
    banned_keys = {known.get(sid) for sid in (state.get('banned') or ()) if known.get(sid)}
    selection = VersionSelection(versions)
    seen_keys = set()
    for row in state.get('picked') or ():
        key = known.get(source_id(row), row.get('key'))
        if key:
            if key in banned_keys or key in seen_keys or not selection.take(key):
                return True
            seen_keys.add(key)
    return False


class RoadTripTransitions:
    def __init__(self, inputs):
        self.inputs = inputs

    def _capture(self, facts, state, now, *, own_pool=None, families=False, versions=None, known=None):
        own = facts.own(state, now) if own_pool is None else own_pool
        if versions is None and facts.version_policy:
            versions = facts.version_policy()
        if known is None:
            known = facts.recording_keys(state)
        return policy.DraftInputs(own, facts.axes(state, own), facts.families() if families else {},
                                  version_policy=versions, version_keys=known,
                                  version_snapshot=capture(versions) if versions else None,
                                  ranking=facts.ranking(state, own, now), excluded=facts.excluded(state, now))

    def capture(self, state, now, *, own_pool=None, families=False):
        with self.inputs() as facts:
            return self._capture(facts, state, now, own_pool=own_pool, families=families)

    def repick(self, state, now, *, own_pool=None):
        return policy.repick_values(state, self.capture(state, now, own_pool=own_pool))

    def reroll(self, state, index, now):
        return policy.reroll_values(state, index, self.capture(state, now))

    def start(self, recipe, now, seed, previous=None, *, initial_targets=None):
        state = {'blacklist_genres': recipe.get('blacklist_genres') or [], 'inputs': recipe_inputs(recipe)}
        return policy.start_values(recipe, seed, self.capture(state, now), previous, initial_targets=initial_targets)

    def apply_recipe(self, state, recipe, now):
        # Capture ranking after the transition removes tracks acquired for retired
        # inputs. This also keeps a same-name replacement out of the new seed set.
        return policy.apply_recipe_values(state, recipe, lambda updated: self.capture(updated, now))

    def finish(self, state, now):
        return policy.finish_values(state, self.capture(state, now))

    def normalize(self, state, now):
        with self.inputs() as facts:
            preview = state.get('version_policy')
            can_check_stale = not state.get('saved_playlist_id') and not state.get('building') and bool(state.get('picked'))
            versions = None
            if can_check_stale:
                if (callable(getattr(facts, 'version_revision', None))
                        and preview and freshness_key(preview) == facts.version_revision()):
                    versions = None
                elif facts.version_policy:
                    versions = facts.version_policy()
            stale = (versions and can_check_stale and freshness_key(preview) != freshness_key(versions)
                     and (versions['membership_revision'] != '0' or preview))
            known = {}
            if stale:
                known = facts.recording_keys(state)
                if _picked_version_conflict(state, versions, known):
                    return policy.repick_values(
                        state, self._capture(facts, state, now, versions=versions, known=known))
                state = {**state, 'version_policy': capture(versions)}
            axes = facts.axes(state)
            own = None
            ranking = TrackRanking()
            if policy.normalization_requires_pool(state, axes):
                own = facts.own(state, now)
                axes = facts.axes(state, own)
                ranking = facts.ranking(state, own, now)
                if not known:
                    known = facts.recording_keys(state)
            excluded = facts.excluded(state, now)
        return policy.normalized_values(state, policy.DraftInputs(
            own, axes, {}, ranking=ranking, excluded=excluded, version_keys=known))

    def tilt(self, state, party, axis, share, now):
        inputs = self.capture(state, now, families=party == 'theirs')
        return policy.set_share_values(state, party, axis, share, inputs)

    def unpin(self, state, party, axis, now):
        return policy.clear_share_values(state, party, axis, self.capture(state, now))
