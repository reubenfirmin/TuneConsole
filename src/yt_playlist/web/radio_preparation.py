"""Prepared candidate upgrades and bounded detached current-listening samples.

The coordinator publishes these results only while their session and candidate
objects are still current. Preparation never writes a playlist or changes a plan.
"""
from contextlib import contextmanager
from copy import copy
from dataclasses import dataclass, replace
from types import SimpleNamespace

from yt_playlist.core.activity import cancellable_work
from yt_playlist.core.read_role import background_reads
from yt_playlist.core.work_diagnostics import work_span
from yt_playlist.controllers.radio_inputs import inputs_for
from yt_playlist.rec.radio_policy import FeedbackUpdate


@dataclass(frozen=True)
class CandidateUpgrade:
    candidates: object
    directions: object


@dataclass(frozen=True)
class MetadataRefresh:
    tracks: tuple[dict, ...]
    rejected: frozenset[str]
    axes: dict


@dataclass(frozen=True)
class FeedbackRefresh:
    update: FeedbackUpdate
    eligibility_at: float
    blocked: frozenset[str]
    muted: frozenset[str]


class RadioPreparation:
    def __init__(self, store, policy, work, now_fn):
        self.store, self.policy, self.work, self.now_fn = store, policy, work, now_fn

    def upgrade(self, view, history, candidates_factory):
        """Load published groups on a reader without planning all four streams."""
        ready = self.store.recommendations.radio_group_pools_ready()
        if not ready:
            return None
        candidates = candidates_factory(self.store, self.now_fn(), view.candidates.tuning,
                                        now_source=view.candidates)
        if not candidates.modes:
            close = getattr(candidates, 'close', None)
            if close is not None:
                close()
            return None
        try:
            directions = self.policy.upgrade_directions(view, history, candidates)
            return CandidateUpgrade(candidates, directions)
        except BaseException:
            candidates.close()
            raise

    def metadata(self, view, history, selected):
        """Enrich detached rows; neither source choices nor live plans are edited."""
        source = view.candidates
        # Catalog hydration mutates candidate caches as well as row metadata.
        # Keep those writes private until the controller's short publication.
        model = getattr(source, 'planning_model', None)
        source = model() if callable(model) else source
        candidates = copy(source)
        for name in ('by_key', 'by_video', 'axes', 'affinities', '_credit_cache'):
            if isinstance(value := getattr(source, name, None), dict):
                setattr(candidates, name, dict(value))
        view = replace(view, candidates=candidates)
        tracks = self.policy.metadata_tracks(view, history, selected)
        rejected = self.policy.refresh_metadata(view, history, tracks)
        if rejected is None:
            return None
        return MetadataRefresh(tuple(tracks), rejected, dict(getattr(candidates, 'axes', {})))

    def feedback(self, view, context):
        """Sample accumulated evidence independently of its capture callbacks.

        No Now Playing/report handler calls this policy. The recurring reader
        consumes saved likes, exclusions and exits; only app slot history can
        attribute an exit to this session. A provider mirror is local metadata,
        not a request for player state or permission to prepare a stream.
        """
        now = self.now_fn()
        mirror = (self.store.youtube.mirror_header(view.playlist_id)
                  if callable(getattr(self.store.youtube, 'mirror_header', None))
                  else self.store.youtube.mirror_state(view.playlist_id))
        context = replace(context,
            playlist=mirror['provider_playlist_id'] if mirror else None,
            identity=mirror['account_id'] if mirror else None)
        facts = inputs_for(self.store).feedback(context.started_at, now)
        # Feedback only needs these small maps, not a copied lazy model whose
        # attribute lookup could construct the catalog during a routine pass.
        candidates = SimpleNamespace(by_key=dict(view.candidates.by_key),
            by_video=dict(view.candidates.by_video), blocked=facts['blocked'], muted=facts['muted'])
        update = self.policy.feedback_update(replace(view, candidates=candidates), context, facts)
        return FeedbackRefresh(update, now, frozenset(facts['blocked']), frozenset(facts['muted']))

    @contextmanager
    def sample_now(self, s, candidates, now):
        """Keep the source snapshot open through the caller's guarded publication."""
        with (background_reads(),
              cancellable_work(lambda: s.stop.is_set() or not self.work.accepting),
              work_span('radio: current listening'), self.store.read_snapshot() as snapshot):
            yield snapshot, candidates.sample_now(now, store=snapshot.store)
