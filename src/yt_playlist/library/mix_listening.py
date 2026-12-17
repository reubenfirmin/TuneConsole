"""Prepare the listening evidence used for Mix Tape group selection."""
from yt_playlist.core.work_diagnostics import maintenance_job
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.composition.listening_composition import layer_plays
from yt_playlist.library.listening_window import listening_window
from yt_playlist.rec import group_viz, rec_params, transient
from yt_playlist.repos import live_group_queries


SURFACE = 'mix_listening'
PHASE = 'prepare Mix Tape listening'
PARAMETERS = ('now_min_events', 'now_gain', 'session_halflife_h', 'session_alpha', 'now_window_h')


def _parameters(store):
    return [rec_params.get_param(store, name) for name in PARAMETERS]


def _capture(store, now, checkpoint):
    window = listening_window(store, now)
    plays = layer_plays(store, now)
    keys = plays.current.keys() | plays.today.keys()
    params = _parameters(store)
    minimum, now_gain, half_life, today_gain, _ = params
    head = group_viz.prepared(store, shared=True)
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
    return {'checkpoint': checkpoint, 'at': now, 'expires_at': window.refresh_at(plays.current.values()),
            'parameters': params, 'current': bool(current and now_gain),
            'group_weights': group_weights, 'group_gain': group_gain,
            'supported_now': len(plays.current) >= minimum,
            'session_started_at': window.active.started_at if window.active else None,
            'session_plays': len(plays.current), 'last_play_at': last[recent_keys[-1]] if recent_keys else None,
            'trajectory': trajectory}


def _valid(value, now):
    return value is not None and value['at'] <= now < value['expires_at']


def refresh_group_shares(store, now):
    """Retire the old partition's shares before the worker prepares their replacement."""
    with store._lock:
        previous = store._prepared_mix_listening
        if previous is None:
            return
        # Keep session context and non-group preferences available even if
        # the new read is interrupted or needs another maintenance turn.
        leans = {axis: weight for axis, weight in previous.get('recent_group_leans', {}).items()
                 if not axis.startswith('group:')}
        store._prepared_mix_listening = {**previous, 'group_weights': {}, 'group_gain': 0.,
                                         'recent_group_leans': leans}
    prepare(store, now)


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


def group_prior(store, head, now):
    value = _read(store, now)
    weights = value.get('group_weights', {})
    gain = value.get('group_gain', 0.)
    if value.get('current') is False:
        gain *= 2 ** ((value['at'] - now) / (3600 * value['parameters'][2]))
    return {group['group_id']: weights[group['group_id']] for group in head['groups']
            if group['group_id'] in weights}, gain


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
