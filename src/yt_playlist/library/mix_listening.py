"""Prepare the listening adjustment shared by Mix Tape ranks and group selection."""
from dataclasses import dataclass, field
import hashlib
import json

import numpy as np

from yt_playlist.controllers.listening_layers import ListeningLayers
from yt_playlist.core.work_diagnostics import maintenance_job
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.library.listening_composition import layer_plays
from yt_playlist.library.listening_window import listening_window
from yt_playlist.rec import embedding_vectors, group_viz, layers, rec_params, taste_modes, transient
from yt_playlist.repos import live_group_queries


SURFACE = 'mix_listening'
PHASE = 'prepare Mix Tape listening'
PARAMETERS = ('now_min_events', 'now_gain', 'session_halflife_h', 'session_alpha')


def _parameters(store):
    return [rec_params.get_param(store, name) for name in PARAMETERS]


def _basis(store):
    state = store.rec_model.recording_state()
    return {
        'collaborative': [state.fit_fingerprint, *(store.rec_model.collaborative_basis() or ())],
        'content': [state.generation, *(store.embeddings.head('rec_content_vectors') or ()),
                    *(store.embeddings.head('rec_discovered_content_vectors') or ())],
    }


@dataclass(frozen=True)
class MixListening:
    """A bounded, detached reading in each space used by the current ranks."""

    at: float = 0.
    now_gain: float = 0.
    today_gain: float = 0.
    half_life: float = 1.
    spaces: dict = field(default_factory=dict)

    def direction(self, space, now, dimension):
        current, today = self.spaces.get(space, (None, None))
        current = np.asarray(current) * self.now_gain if current is not None and len(current) == dimension else None
        if today is None or len(today) != dimension:
            return current
        decayed = np.asarray(today) * self.today_gain * 2 ** ((self.at - now) / (3600 * self.half_life))
        return decayed if current is None else current + decayed


def _capture(store, now, checkpoint):
    window = listening_window(store, now)
    plays = layer_plays(store, now)
    keys = plays.current.keys() | plays.today.keys()
    params = _parameters(store)
    minimum, now_gain, half_life, today_gain = params
    parameters = dict(zip(PARAMETERS, params, strict=True))
    reading = ListeningLayers(parameter=parameters.__getitem__, evidence=None, plays=lambda _: plays)
    head = group_viz.prepared(store, shared=True)
    spaces = {}
    mode_prior = ({}, 0.)
    for space, rows in (
        ('collaborative', store.rec_model.vectors_by_keys(keys)),
        ('content', store.rec_model.content_vectors_by_keys(keys)),
    ):
        _, matrix, index = embedding_vectors.load_vector_rows(list(rows.items()))
        if matrix is not None:
            tilts = reading.track_tilts(now, matrix, index)
            if any(tilt is not None for tilt in tilts):
                spaces[space] = [tilt.tolist() if tilt is not None else None for tilt in tilts]
            if space == 'content' and head is None:
                modes = taste_modes.live_modes(store)
                if modes:
                    evidence = layers.RecentEvidence({}, modes, matrix, index, plays)
                    current, _, _ = reading.now_mode_mix(now, evidence=evidence)
                    today, _, _ = reading.session_mode_mix(now, evidence=evidence)
                    mode_prior = (current, now_gain) if current and now_gain else (today or {}, today_gain)
    members = live_group_queries.member_keys(store.conn, keys) if head and keys else {}
    current, _, _ = group_viz.reading(now, plays.current, members, minimum, play_weights=plays.current_weights)
    today, _, _ = group_viz.reading(now, plays.today, members, minimum, half=half_life,
                                     play_weights=plays.today_weights)
    group_weights, group_gain = (current, now_gain) if current and now_gain else (today, today_gain)
    last = plays.today | {key: at for key, at in plays.current.items() if at > plays.today.get(key, 0.)}
    recent_keys = sorted(last, key=last.__getitem__)[-2:]
    genres = store.rec_query.track_genres(recent_keys)
    axes = store.genres.feature_axes(genres.values()) if genres else {}
    trajectory = [axes.get(genres.get(key), (None, None))[0] for key in recent_keys]
    direction_inputs = {space: hashlib.sha256(json.dumps([current, today, now if today is not None else None])
                                             .encode()).hexdigest()
                        for space, (current, today) in spaces.items()}
    return {'checkpoint': checkpoint, 'at': now, 'expires_at': window.expires_at, 'direction_inputs': direction_inputs,
            'basis': _basis(store), 'parameters': params, 'spaces': spaces,
            'group_weights': group_weights, 'group_gain': group_gain,
            'supported_now': bool(current) or any(directions[0] is not None for directions in spaces.values()),
            'session_started_at': window.active.started_at if window.active else None,
            'session_plays': len(plays.current), 'last_play_at': last[recent_keys[-1]] if recent_keys else None,
            'trajectory': trajectory,
            'mode_prior': mode_prior}


def _valid(value, now):
    return value is not None and value['at'] <= now < value['expires_at']


def prepare(store, now):
    """Refresh after source changes or the next local midnight or session expiry."""
    with maintenance_job(PHASE), store.read_snapshot() as snapshot:
        reader = snapshot.store
        previous = getattr(reader, '_prepared_mix_listening', None)
        checkpoint = previous['checkpoint'] if _valid(previous, now) else now
        result = reader.memoized_read(checkpoint, lambda: _capture(reader, now, checkpoint), owner=SURFACE)
        if group_viz.prepared(reader, shared=True):
            result = {**result, 'recent_group_leans': transient.prepared_facet_leans(
                reader, now, include_groups=True)}
        if result == previous:
            return False
        return _publish(store, snapshot, previous, result)


@finalizer
def _publish(store, snapshot, previous, result):
    with store._lock:
        if getattr(store, '_prepared_mix_listening', None) is not previous or not snapshot.is_current():
            return False
        store._prepared_mix_listening = result
        store.maintenance_diagnostics.record('completed', phase=PHASE)
    return True


def _read(store, now):
    value = getattr(store, '_prepared_mix_listening', None)
    if not _valid(value, now) or value['parameters'] != _parameters(store):
        return {}
    return value


def read(store, now):
    value = _read(store, now)
    if not value or not value['spaces']:
        return MixListening()
    _, now_gain, half_life, today_gain = value['parameters']
    spaces = {name: value['spaces'][name] for name in _compatible_spaces(store, value)}
    return MixListening(value['at'], now_gain, today_gain, half_life, spaces)


def _compatible_spaces(store, value):
    basis = _basis(store)
    return [name for name in value['spaces'] if value['basis'].get(name) == basis[name]]


def rank_input(store, now):
    """Identify the currently usable directions without reloading plays or vectors."""
    value = _read(store, now)
    if not value or not value['spaces']:
        return ()
    return tuple((name, value['direction_inputs'][name]) for name in _compatible_spaces(store, value))


def ranking_policy(reading, now):
    """Identify the compatible directions as applied at ranking time."""
    directions = {}
    for space, (current, today) in reading.spaces.items():
        size = len(current if current is not None else today)
        direction = reading.direction(space, now, size)
        directions[space] = hashlib.sha256(np.asarray(direction, dtype='<f8').tobytes()).hexdigest()
    return {'horizons': ['NOW', 'TODAY'], 'directions': directions}


def group_prior(store, head, now):
    value = _read(store, now)
    weights = value.get('group_weights', {})
    return {group['group_id']: weights[group['group_id']] for group in head['groups']
            if group['group_id'] in weights}, value.get('group_gain', 0.)


def recent_group_leans(store, now):
    """Keep the last prepared Recent preferences across NOW and TODAY expiry."""
    value = getattr(store, '_prepared_mix_listening', None)
    if value is None or now < value['at']:
        return {}
    return value.get('recent_group_leans', {})


def observed_context(store, now):
    value = _read(store, now)
    return {key: value[key] for key in ('supported_now', 'session_started_at', 'session_plays', 'last_play_at', 'trajectory')
            if key in value}


def mode_prior(store, now):
    value = _read(store, now)
    if value and value['mode_prior'][0] and value['basis']['content'] == _basis(store)['content']:
        return value['mode_prior']
    return {}, 0.
