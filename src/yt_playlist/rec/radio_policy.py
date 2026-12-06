"""Session recommendation and feedback policy, with no playback or playlist writes."""
import logging
from copy import copy
from dataclasses import dataclass
from typing import Mapping

from yt_playlist.library.listen_derive import classify_exit
from yt_playlist.rec import radio_intensity, radio_rotation
from yt_playlist.rec.radio_candidates import RadioCandidates
from yt_playlist.rec.radio_directions import RadioDirections
from yt_playlist.rec.radio_genres import GenrePolicy
from yt_playlist.rec.radio_identity import excluded as track_excluded

logger = logging.getLogger(__name__)
SOURCE_IDENTITY = frozenset({'key', 'id', 'recording_id', 'video_id', 'local_id'})


@dataclass(frozen=True)
class CandidateView:
    candidates: RadioCandidates
    directions: RadioDirections | None
    selected: tuple[dict, ...]
    rejected: frozenset[str]
    metadata_rejected: frozenset[str]
    playlist_id: int | None = None
    current: dict | None = None


@dataclass(frozen=True)
class PlaybackHistory:
    tracks: tuple[dict, ...]
    heard: tuple[dict, ...]
    position: int
    furthest: int
    transition: int

    @property
    def current(self):
        return self.heard[-1] if self.heard else self.tracks[0] if self.tracks else None


@dataclass(frozen=True)
class FeedbackContext:
    playlist: str | None
    identity: object
    started_at: float
    starts: Mapping[str, float]
    observed_video: str | None
    mutation_windows: tuple[tuple[float, float], ...]
    seen: frozenset


@dataclass(frozen=True)
class FeedbackUpdate:
    blocked: frozenset[str]
    seen: frozenset
    strengths: dict
    changed: bool


class RadioPolicy:
    def __init__(self, store, now_fn):
        self.store, self.now_fn = store, now_fn

    @staticmethod
    def genre_mismatch(view: CandidateView, history: PlaybackHistory, track):
        return not GenrePolicy(view.candidates.tuning["theme"], [], current=history.current,
                               axes=getattr(view.candidates, 'axes', None)).allows(track)

    def next_track(self, view: CandidateView):
        """Return the next eligible track for the current stream direction."""
        view.candidates.refresh_exclusions(self.now_fn())
        directions = view.directions
        genres = GenrePolicy(view.candidates.tuning['theme'], list(view.selected),
                             current=view.current, axes=getattr(view.candidates, 'axes', None))
        excluded = view.rejected
        catalog = getattr(self.store, 'tracks', None)
        if callable(query := getattr(catalog, 'version_policy', None)):
            candidate_query = getattr(view.candidates, 'version_policy', None)
            versions = candidate_query() if callable(candidate_query) else None
            if not isinstance(versions, dict):
                versions = query()
            if versions['confirmed_memberships']:
                excluded |= catalog.version_exclusion_videos(
                    [row['key'] for row in view.selected], versions)
        if directions:
            excluded |= directions.blocked | directions.continuation_excluded
        # A sparse graph starts with isolated Library tracks. Place one into
        # the continuing queue occasionally so playback can capture audio and
        # the worker can later score its missing links.
        gap_pick = getattr(view.candidates, 'gap_pick', None)
        mix_position = directions.mix_position(view.selected) if directions else None
        if callable(gap_pick):
            pick = gap_pick(list(view.selected), excluded=excluded, mix_position=mix_position)
            if pick is not None and genres.allows(pick):
                return pick
        pick = None
        if directions and (active := directions.slots[directions.active]):
            used = {t["key"] for t in view.selected} | excluded
            pick = next((t for t in active["tracks"] if not track_excluded(t, used)
                         and t['key'] not in view.candidates.blocked
                         and genres.allows(t)
                         and radio_intensity.allows(t, view.candidates.tuning['energy'])
                         and (t.get('artist') or '').casefold() not in view.candidates.muted), None)
        if pick is None:
            # Apply keeps the visible previews while independent replacements
            # calculate. They can still describe the previous tuning or slot;
            # never commit one against a genre pin for a different current song.
            # The current song is app queue input, not a provider observation.
            pick = view.candidates.next_track(list(view.selected), excluded=excluded,
                destination=[(t['key'], t['video_id']) for t in view.selected],
                recipe={'surface': 'radio', 'tuning': dict(view.candidates.tuning)}, policy='source',
                mix_position=mix_position, **({'current': view.current} if view.current is not None else {}))
        return pick

    def startup_tracks(self, view: CandidateView, count):
        shortlist = getattr(view.candidates, 'startup_tracks', None)
        if shortlist is None:
            return []
        catalog = getattr(self.store, 'tracks', None)
        query = getattr(catalog, 'version_policy', None)
        # The ordinary picker ranks group members together and replenishes blocked versions.
        if callable(query) and query()['confirmed_memberships']:
            return []
        return shortlist(list(view.selected), count) or []

    @staticmethod
    def reject(view: CandidateView, track):
        """A failed delivery excludes this YouTube source without adding taste feedback."""
        identity = track.get('video_id') or track['key']
        logger.info("Radio skipping unavailable candidate: recording=%s source=%s", track['key'], track.get('video_id'))
        return view.rejected | {identity}

    @staticmethod
    def update_directions(view: CandidateView, history: PlaybackHistory, *, force=False):
        position = max(0, history.furthest)
        view.directions.retired = {t["key"] for t in history.tracks[:position + 1] + history.heard}
        view.directions.version_occupied = {t['key'] for t in (*view.selected, *history.heard)
                                          if t['key'] in view.directions.retired}
        view.directions.update(list(history.heard or history.tracks[:1]), list(history.tracks[position + 1:]),
                               history.transition, force=force, **({'depth': 1} if view.directions.filling else {}))

    @staticmethod
    def metadata_tracks(view: CandidateView, history: PlaybackHistory, selected):
        end = min(len(history.tracks), max(1, history.furthest + 1, history.position + 1))
        tracks = list(reversed(history.heard[-8:])) + list(reversed(history.tracks[max(0, end - 8):end]))
        branches = sorted(enumerate(view.directions.slots), key=lambda item: item[0] != selected)
        tracks += [t for _, branch in branches if branch for t in branch["tracks"]]
        return tracks + list(history.tracks[end:])

    def refresh_metadata(self, view: CandidateView, history: PlaybackHistory, tracks):
        identities = [(track, {key: track[key] for key in SOURCE_IDENTITY if key in track})
                      for track in tracks]
        if not view.candidates.refresh_metadata(tracks):
            return None
        # Catalog representatives may change after a source preference edit.
        # Metadata enrichment cannot change the audio of a saved/visible choice;
        # evaluate fit against the same source that the application selected.
        for track, identity in identities:
            for key in SOURCE_IDENTITY:
                if key in identity:
                    track[key] = identity[key]
                else:
                    track.pop(key, None)
        rejected = set(view.metadata_rejected)
        for branch in view.directions.slots:
            if branch:
                rejected.update(t.get('video_id') or t['key'] for t in branch["tracks"]
                    if not self.genre_mismatch(view, history, t) and not view.candidates.fits(t,
                        history.current if view.candidates.tuning["theme"] == 1 else branch["anchor"]))
        return frozenset(rejected)

    def feedback(self, view: CandidateView, context: FeedbackContext) -> FeedbackUpdate:
        from yt_playlist.controllers.radio_inputs import inputs_for
        now = self.now_fn()
        facts = inputs_for(self.store).feedback(context.started_at, now)
        view.candidates.eligibility_at = max(view.candidates.eligibility_at, now)
        view.candidates.blocked, view.candidates.muted = facts['blocked'], facts['muted']
        return self.feedback_update(view, context, facts)


    @staticmethod
    def feedback_update(view: CandidateView, context: FeedbackContext, facts) -> FeedbackUpdate:
        directions = view.directions
        seen, strengths = set(context.seen), dict(directions.feedback)
        changed = False
        blocked = view.rejected | view.metadata_rejected | {t.get('video_id') or t['key'] for t in view.candidates.by_key.values()
            if t["key"] in view.candidates.blocked
            or (t.get("artist") or "").casefold() in view.candidates.muted}
        if directions.blocked != blocked:
            changed = True
        for key, at in facts['likes']:
            token = ("like", key, at)
            if at >= context.started_at and key in view.candidates.by_key and token not in seen:
                seen.add(token)
                strengths[key] = .45
                changed = True
        for event in facts['exits']:
            video, at = event["video_id"], event["at"]
            token = ("exit", video, at, event["position"], event["duration"])
            if (event["playlist_ytm_id"] != context.playlist or event["account_id"] != context.identity
                    or video not in context.starts or at < context.starts[video] or video == context.observed_video
                    or token in seen or video not in view.candidates.by_video):
                continue
            seen.add(token)
            if any(start <= at <= end for start, end in context.mutation_windows):
                continue
            if classify_exit(event["position"], event["duration"]) != "skip":
                continue
            key = view.candidates.by_video[video]["key"]
            strengths[key] = max(-.6, strengths.get(key, 0) - .18)
            changed = True
        return FeedbackUpdate(frozenset(blocked), frozenset(seen), strengths, changed)


    @staticmethod
    def invalid(view: CandidateView, history: PlaybackHistory, track):
        if (RadioPolicy.genre_mismatch(view, history, track) or track_excluded(track, view.directions.blocked)
                or track['key'] in view.candidates.blocked
                or track["key"] not in view.candidates.by_key):
            return True
        negative = sum(-strength * max(0, (view.candidates.similarity(
            track, view.candidates.by_key[key]) - .55) / .45)
            for key, strength in view.directions.feedback.items()
            if strength < 0 and key in view.candidates.by_key)
        return negative >= .32

    @staticmethod
    def selection_prefix(tracks, resequence_after, history):
        """Keep the clicked song as the only fixed part when resequencing."""
        if resequence_after is None:
            return tracks
        if any(track['video_id'] == resequence_after for track in history.tracks[:history.furthest + 1]):
            return []
        return [t for t in tracks if t['video_id'] == resequence_after]

    @staticmethod
    def selection_spacing_prefix(view: CandidateView, history: PlaybackHistory, proposed, *, play=None):
        directions = view.directions
        heard = history.heard or history.tracks[:1]
        if directions.mix_position(heard) is not None:
            return proposed
        # An explicit song is a listener choice. Apply spacing from that song
        # onward even if an artist from the recent queue was selected directly.
        if play and proposed and proposed[0]['video_id'] == play['video_id']:
            return proposed[:1] + radio_rotation.spaced_prefix(proposed[1:], (*heard, proposed[0]))
        return radio_rotation.spaced_prefix(proposed, heard)

    @staticmethod
    def replenish(view: CandidateView, history: PlaybackHistory, proposed, slot, *, excluded=()):
        # The caller may compare its original menu snapshot after planning.
        directions = copy(view.directions)
        anchor = directions.slots[slot]["anchor"]
        valid = [t for t in proposed if not track_excluded(t, directions.blocked)]
        heard = list(history.heard or history.tracks[:1])
        prepared = directions.mix_position(heard) is None and getattr(directions.candidates, 'prepared_streams', False)
        return directions.continue_sequence(heard, valid, anchor, excluded, prepared=prepared)

    @staticmethod
    def upgrade_directions(view: CandidateView, history: PlaybackHistory, candidates):
        """Prepare a candidate-owner swap while retaining every visible stream.

        The application publishes this useful upgrade first. Its independent
        alternative jobs then replace their own streams; loading prepared groups
        must never turn into a single slow calculation of all four streams.
        """
        metadata = list(history.tracks + history.heard) + [t for b in view.directions.slots if b for t in [b["anchor"], *b["tracks"]]]
        candidates.retain(metadata)
        directions = view.directions.snapshot()
        directions.candidates = candidates
        directions.decay = dict(view.directions.decay)
        active = directions.slots[directions.active]
        if active:
            mid = candidates.cluster_for(active["anchor"])
            active["cluster_id"] = mid
            active["label"] = candidates.modes.get(mid, {}).get("label") or active["label"]
        position = max(0, history.furthest)
        directions.retired = {t['key'] for t in history.tracks[:position + 1] + history.heard}
        directions.context = None
        return directions
