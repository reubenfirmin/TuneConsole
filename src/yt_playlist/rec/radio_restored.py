"""Restore a published Radio menu before loading candidates for future planning."""
import threading
from copy import deepcopy

from yt_playlist.rec import radio_tuning


class RestoredCandidates:
    """Saved metadata serves projection and selection; planning loads the model.

    The single WorkerCoordinator owns model construction. This object's lock
    protects only metadata publication, never model loading or hydration reads.
    Queue reconciliation can retain a recording while preparation is running.
    Neither the factory nor ``model.retain`` may run under this lock: a writer
    publishing a stream can hold the database while it retains metadata.
    """

    def __init__(self, store, now_fn, state, factory, *, initial_queue=False):
        self.store = store
        self._now_fn, self._factory = now_fn, factory
        self._model = None
        self._initial_queue = initial_queue
        self._state_lock = threading.RLock()
        # Independent stream readers share one lazy model construction. This is
        # separate from metadata publication: playback retain never waits for it.
        self._planning_lock = threading.Lock()
        context = state.get('candidate_context') or {}
        choice_context = dict(context.get('choice_context') or {})
        choice_context.pop('comparison', None)
        self._saved = {
            'tuning': radio_tuning.controls(state.get('tuning') or radio_tuning.DEFAULTS),
            'by_video': {}, 'by_key': {}, 'prepared': None,
            # Updating feedback's exclusion cutoff must not load the catalog
            # model. Saved successors can play while planning is still warming.
            'eligibility_at': 0,
            'encoding_model': context.get('encoding_model'), 'now_gain': context.get('now_gain', 0.),
            'choice_context': choice_context,
            'group_allocation': context.get('group_allocation') or {},
            'now_posterior': context.get('now_posterior') or {},
            'now_sampled_at': context.get('now_sampled_at', 0),
        }

    @property
    def model_ready(self):
        return self._model is not None

    @property
    def read_store(self):
        return getattr(self._model, 'read_store', self.store)

    def __getattr__(self, name):
        model = self._model
        if model is None and name in self._saved:
            return self._saved[name]
        return getattr(model if model is not None else self.planning_model(), name)

    def retain(self, tracks):
        tracks = list(tracks)
        with self._state_lock:
            for track in tracks:
                if video := track.get('video_id'):
                    self._saved['by_video'][video] = track
                self._saved['by_key'][track['key']] = track
            model = self._model
        # Hydration may read musical profiles and artist credits. Waiting for
        # those reads with the metadata lock held inverts the writer's locks.
        if model is not None:
            model.retain(tracks)

    def _artist_credits(self, tracks, *, refresh=False):
        if self._model is not None and hasattr(self._model, '_artist_credits'):
            return self._model._artist_credits(tracks, refresh=refresh)
        keys = list(dict.fromkeys(track['key'] for track in tracks))
        identities = {}
        for start in range(0, len(keys), 500):
            identities.update(self.store.artists.track_keys(keys=keys[start:start + 500]))
        changed = False
        for track in tracks:
            artists = sorted(identities.get(track['key'], ()))
            changed |= track.get('artist_ids') != artists
            track['artist_ids'] = artists
        return changed

    def for_tuning(self, values):
        model = self.planning_model(initial_queue=True)
        plan = getattr(model, 'for_tuning', None)
        return plan(values) if plan else None

    def planning_model(self, *, initial_queue=False):
        with self._planning_lock:
            return self._load_model(initial_queue=initial_queue)

    def _load_model(self, *, initial_queue=False):
        if self._model is None:
            options = {'initial_queue': True} if self._initial_queue or initial_queue else {}
            model = self._factory(self.store, self._now_fn(), self._saved['tuning'], now_source=self, **options)
            try:
                with self._state_lock:
                    saved = dict(self._saved['by_key'])
                model.retain(deepcopy(list(saved.values())))
                with self._state_lock:
                    # Keep metadata arriving during hydration too. After this
                    # short publication, new retains reach the model directly.
                    pending = deepcopy([track for key, track in self._saved['by_key'].items()
                                        if saved.get(key) is not track])
                    self._model = model
                if pending:
                    model.retain(pending)
            except BaseException:
                with self._state_lock:
                    if self._model is model:
                        self._model = None
                prepared = getattr(model, 'prepared', None)
                if prepared is not None:
                    prepared.close()
                raise
        return self._model

    def close(self):
        with self._state_lock:
            if self._model is not None:
                self._model.close()
