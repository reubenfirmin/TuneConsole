"""Adaptive group choices over ranked pools and current membership."""
from collections import defaultdict
from contextlib import contextmanager, nullcontext

from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.rec import artist_variety, group_viz, home_vibe, mode_rules as mode_surfaces, musical_character, rec_params
from yt_playlist.rec.eligibility import comfort_tracks, home_exclusions
from yt_playlist.repos.group_ordering import GroupOrderingRepo


def source(lane):
    return 'home', 'all', 'explore' if lane == 'temporal' else lane


def lane_candidates(ranks, lane):
    tracks = ranks.get(source(lane), ())
    if lane != 'temporal':
        return tracks
    familiar = {row['key']: position for position, row in enumerate(
        ranks.get(source('wheelhouse'), ()))}
    return sorted((row for row in tracks if row.get('year') is not None),
                  key=lambda row: (familiar.get(row['key'], float('inf')), row['key']))


@contextmanager
def selection(store, now):
    # Keep current membership and ranked pool files pinned through selection.
    if not getattr(store, '_read_only', False):
        with store.read_view(pinned=True) as reader:
            yield Selection(reader, now)
    else:
        yield Selection(store, now)


class Selection:
    def __init__(self, reader, now, ordering=None):
        self.reader, self.now, self.ordering = reader, now, ordering
        self.preset = home_vibe.current(reader, now)
        self.muted = reader.rec_model.muted_artists()
        self.weights = reader.rec_model.get_weights(now=now)
        self.maximum = 60 * rec_params.get_param(reader, 'max_track_minutes')
        self.affinities = {}
        self.mix_candidates = None

    def eligible(self, page, lane, epoch, include, avoid, seen, meta, *, eligibility=None):
        if eligibility is None:
            blocked = home_exclusions(self.reader, [track['key'] for track in page], self.now)
            axes = self.reader.genres.feature_axes({track.get('genre') or '' for track in page})
        else:
            blocked, axes = eligibility
        eligible = eligible_page(page, lane, epoch, include, avoid, seen, meta, blocked=blocked,
            axes=axes, muted=self.muted, weights=self.weights, maximum=self.maximum)
        return comfort_tracks(self.reader, list(eligible), self.now) if lane == 'comfort' else eligible

    def tracks(self, version, lane, epoch, include, avoid, seen, artist_cap, album_cap, meta, *, version_policy=None):
        check_cancellable_work()
        source = self.source(lane)
        candidates, _ = self.reader.recommendations.complete_candidates(self.sources([lane]), group_key=version)
        eligible = list(self.eligible(self.lane_tracks(candidates, lane), lane, epoch, include, avoid, seen, meta))
        limit = mode_surfaces.PROTO_SIZE * 3
        if self.preset:
            profiles = musical_character.load(self.reader, [track['key'] for track in eligible])
            with (nullcontext(self.ordering) if self.ordering is not None else GroupOrderingRepo.open()) as ordering:
                ordering.clear()
                ordering.add(affinity_rows(eligible, self.preset, profiles))
                rows = self.reader.artists.credited_rows(ordering.ranked())
                chosen = artist_variety.select(rows, artist_cap, album_cap, limit=limit, version_policy=version_policy)
            by_rank = {track['pool_rank']: track for track in eligible}
            tracks = [by_rank[row['rank']] for row in chosen]
            for track, row in zip(tracks, chosen, strict=True):
                track['serving_context']['vibe_affinity'] = row['fit']
        else:
            tracks = artist_variety.select(self.reader.artists.credited_rows(eligible), artist_cap,
                                           album_cap, limit=limit, version_policy=version_policy)
            self.default_affinity(tracks)
        self.reader.recommendations.explain_candidates(source, tracks)
        return tracks

    def source(self, lane):
        return source(lane)

    def sources(self, lanes):
        return list(dict.fromkeys([*(self.source(lane) for lane in lanes),
                                  *([self.source('wheelhouse')] if 'temporal' in lanes else [])]))

    def lane_tracks(self, ranks, lane):
        return lane_candidates(ranks, lane)

    def group_members(self, version, lane, epoch, include, avoid, seen, meta):
        ranks = self.reader.recommendations.group_mix_facts(self.sources([lane]), version)
        return list(self.eligible(self.lane_tracks(ranks, lane), lane, epoch, include, avoid, seen, meta,
                                  eligibility=self.lane_eligibility(ranks)))

    def load_lanes(self, lanes, memberships=None, *, scored_only=True):
        slots = self.sources(lanes)
        if self.preset:
            mix_candidates = self.reader.recommendations.mix_candidates(
                slots, (), vibe=self.preset, scored_only=scored_only)
            self.mix_candidates = mix_candidates
            self.affinities.update((track['key'], track['vibe_fit'])
                                   for track in mix_candidates.facts.values())
            ranks = mix_candidates.candidates(slots)
        else:
            ranks = self.reader.recommendations.complete_candidates(slots)[0]
        if memberships is None:
            memberships = group_viz.current_recording_groups(self.reader.conn) if ranks else {}
        return ranks, memberships

    def lane_eligibility(self, ranks):
        """Share current exclusions and genre lookups across the ranked lanes."""
        check_cancellable_work()
        if not ranks:
            return set(), {}
        blocked = home_exclusions(self.reader, None, self.now, check_genres=not self.preset)
        axes = self.reader.genres.feature_axes({track.get('genre') or ''
                                               for tracks in ranks.values() for track in tracks})
        return blocked, axes

    def lane_groups(self, ranks, memberships, lane, epoch, include, avoid, seen, meta, *, eligibility):
        grouped = defaultdict(list)
        page = self.lane_tracks(ranks, lane)
        if lane == 'comfort':
            # Only a recording with a group can contribute to this card.
            page = (track for track in page if memberships.get(track['recording_id']))
        # Both candidate readers attach current credits on this pinned reader.
        # Reuse them across lanes instead of querying the same performers again.
        eligible = self.eligible(page, lane, epoch, include, avoid, seen, meta, eligibility=eligibility)
        for track in eligible:
            for version in memberships.get(track['recording_id'], ()):
                grouped[version].append(track)
        return grouped

    @staticmethod
    def default_affinity(tracks):
        for track in tracks:
            track['serving_context']['vibe_affinity'] = .5

    def vibe_order(self, members):
        """Rank group members with the scores read alongside the published ranks."""
        def priority(track):
            return (*home_vibe.score_order(track, self.affinities[track['key']]), track['pool_rank'])

        return sorted(members, key=priority)

    def hydrate(self, cards):
        tracks = [track for card in cards for track in card['tracks']]
        self.reader.recommendations.explain_mix(tracks)
        unavailable = self.mix_candidates.load_display(tracks)
        for card in cards:
            card['tracks'] = [track for track in card['tracks'] if track['recording_id'] not in unavailable]
            for track in card['tracks']:
                track['serving_context']['vibe_affinity'] = self.affinities[track['key']]


def eligible_page(page, lane, epoch, include, avoid, seen, meta, *, blocked, axes, muted, weights, maximum):
    """Apply lane and playback eligibility to prepared candidates."""
    for track in page:
        genre = track.get('genre') or ''
        family, subgenre = axes.get(genre, ('', None))
        if (track.get('_radio_fresh') or track['key'] in seen or track['key'] in blocked
                or track.get('artist') in muted
                or weights.get(f'genre:{family}', 1) == 0
                or weights.get(f'genre:{subgenre}', 1) == 0
                or track.get('duration') and track['duration'] > maximum
                or (include or avoid) and (not genre or family in avoid or include and family not in include)):
            continue
        if lane == 'temporal':
            cuts = meta.get('year_cuts')
            if not cuts or not mode_surfaces._in_band(track.get('year'), epoch % 3, *cuts):
                continue
        yield track


def affinity_rows(eligible, preset, profiles):
    rows = []
    for track in eligible:
        fit = home_vibe.affinity(track, preset, profiles)
        rows.append((track['pool_rank'], track['key'], track.get('artist') or '',
                     track.get('album') or '', -home_vibe.taste_score(track), fit))
    return rows
