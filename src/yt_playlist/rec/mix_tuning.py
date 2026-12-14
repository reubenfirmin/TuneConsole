"""The Home mix controls are temporary, separate from learned taste."""
from contextlib import contextmanager
from dataclasses import dataclass

from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.core.rec_model_policy import SESSION_IDLE_S, session_identity, steering_remaining
from yt_playlist.repos.recommendation_requests import GENRE_RESET, HOME_GENRE, HOME_VIBE
from yt_playlist.repos.state_document_files import HOME
from yt_playlist.rec import rec_params

TTL_S = SESSION_IDLE_S
UPDATED_AT_SETTING = "home_mix_tuning_updated_at"
VIBE_UPDATED_AT_SETTING = 'home_mix_vibe_updated_at'
SESSION_FILES = {UPDATED_AT_SETTING: 'tuning-session', VIBE_UPDATED_AT_SETTING: 'vibe-session'}

PUBLICATION_INPUTS = frozenset({
    ('taste_axes', 'group:mix_controls'),
    ('collection_file_writes', 'key:owner:' + HOME_GENRE),
    ('collection_file_writes', 'key:owner:' + GENRE_RESET),
    ('collection_file_writes', 'key:owner:' + HOME_VIBE),
    ('collection_file_writes', 'key:owner:home_mix_vibe'),
    ('collection_file_writes', 'key:owner:' + UPDATED_AT_SETTING),
    ('collection_file_writes', 'key:owner:' + VIBE_UPDATED_AT_SETTING),
    *(('collection_file_writes', 'key:owner:' + name) for name in SESSION_FILES.values()),
    *(('settings', 'key:' + key) for key in (
        rec_params.SETTING_PREFIX + 'breadth_bias', rec_params.SETTING_PREFIX + 'erosion_view_cap')),
})


def card_epoch(store):
    cap = max(1, rec_params.get_param(store, 'erosion_view_cap'))
    return max(0, store.rec_ledger.card_views('cards') - 1) // cap


def lean_for_target(current_weight, target):
    """Pure: the temporary lean so permanent * lean == target, clamped to the genre lean range.

    The fingerprint bar shows the EFFECTIVE multiplier (permanent x lean); storing the lean
    rather than the target keeps long-term taste edits (the Taste Model page) untouched.
    """
    lean = target / current_weight if current_weight > 0 else target
    return max(rec_params.GENRE_MIN, min(rec_params.GENRE_MAX, lean))


def genre_active(store, request):
    return (request.get('epoch') == card_epoch(store)
            or (bool(store.settings.get_setting('home_mix_vibe'))
                and request.get('held_by_vibe', False)))


def genre_request(store, now):
    """Read current controls without cleaning storage or entering the writer queue."""
    expired = expiry(store, now)
    if expired['ordinary']:
        return {}
    request = store.rec_proposals.get_proposals('home_genre_request') or {}
    if expired['vibe'] and request.get('held_by_vibe'):
        # The expired Vibe releases its still-live genre selection. Expose the
        # same state that coordinator cleanup will persist, without a GET write.
        request = {**request, 'epoch': card_epoch(store), 'held_by_vibe': False}
    return request


def _hold_genres(store, now):
    request = store.rec_proposals.get_proposals('home_genre_request') or {}
    if request and genre_active(store, request) and not request.get('held_by_vibe'):
        store.rec_proposals.put_proposals('home_genre_request', {**request, 'held_by_vibe': True}, now)


def _resume_genres(store, now):
    request = store.rec_proposals.get_proposals('home_genre_request') or {}
    if request.pop('held_by_vibe', False):
        store.rec_proposals.put_proposals('home_genre_request', {**request, 'epoch': card_epoch(store)}, now)


def _left(store, key, now, get_session=None):
    with store._lock:
        raw = store.settings.get_setting(key)
        if raw is None:
            return None
        scope = HOME.read(store.conn, SESSION_FILES[key])
    from yt_playlist.library.listening_window import active_session, first_steering_session
    session = active_session(store, now) if get_session is None else get_session()
    return steering_remaining(float(raw), scope, session, now,
                              lambda at, until: first_steering_session(store, at, until))


def _set_clock(store, key, now):
    from yt_playlist.library.listening_window import active_session
    store.settings.set_setting(key, str(now))
    session = active_session(store, now)
    if session is None:
        HOME.clear(store.conn, SESSION_FILES[key])
    else:
        HOME.write(store.conn, SESSION_FILES[key], session_identity(session))
    return session


def _clear_clock(store, key):
    store.settings.delete_setting(key)
    HOME.clear(store.conn, SESSION_FILES[key])


def clock_left(raw, now):
    return None if raw is None else max(0.0, float(raw) + TTL_S - now)


def expiry_values(ordinary, vibe, now):
    ordinary, vibe = clock_left(ordinary, now), clock_left(vibe, now)
    return {'ordinary': ordinary == 0, 'vibe': vibe == 0 or (vibe is None and ordinary == 0),
            'resume_genres': ordinary != 0, 'has_vibe_clock': vibe is not None}


def expiry(store, now):
    """Calculate expiry from listening evidence; never perform maintenance on a read.

    Foreground readers must see expired controls as neutral even while a worker
    holds the writer. The scheduled groom and explicit control mutations own the
    eventual cleanup. Do not add an idle-writer shortcut or wait for cleanup here.
    """
    from yt_playlist.library.listening_window import active_session
    session = None
    loaded = False

    def current_session():
        nonlocal session, loaded
        if not loaded:
            session, loaded = active_session(store, now), True
        return session

    ordinary, vibe = (_left(store, key, now, current_session)
                      for key in (UPDATED_AT_SETTING, VIBE_UPDATED_AT_SETTING))
    return {'ordinary': ordinary == 0, 'vibe': vibe == 0 or (vibe is None and ordinary == 0),
            'resume_genres': ordinary != 0, 'has_vibe_clock': vibe is not None}


def remaining(store, now, *, get_session=None) -> float:
    values = [_left(store, key, now, get_session) for key in (UPDATED_AT_SETTING, VIBE_UPDATED_AT_SETTING)]
    # An expired clock awaiting worker cleanup cannot hide a newer adjustment.
    return min((value for value in values if value is not None and value > 0), default=0.0)


def reset(store, *, keep_vibe=False, selected_at=None) -> None:
    """Clear manual choices, keeping play history, feedback and learned weights."""
    with atomic_write(store):
        store.rec_model.clear_all_leans()
        store.rec_model.clear_hidden_facets()
        rec_params.reset_param(store, "breadth_bias")
        store.rec_proposals.put_proposals("home_genre_request", {}, 0.0)
        if not keep_vibe:
            if selected_at is not None:
                from yt_playlist.rec import recurring_vibe_selections
                recurring_vibe_selections.record(store, '', store.settings.get_setting('home_mix_vibe'), selected_at)
            store.settings.delete_setting("home_mix_vibe")
            _clear_clock(store, VIBE_UPDATED_AT_SETTING)
        _clear_clock(store, UPDATED_AT_SETTING)


@finalizer
def expire(store, now) -> bool:
    """Coordinator-owned cleanup, also used inside an explicit control mutation.

    Reading expiry is a separate pure operation. A caller reaching this function
    from a query-only request is an ownership bug, never permission to borrow the
    writer, disable query_only, or silently skip the mutation.
    """
    with store._lock:
        changed = False
        # Older saved vibes shared the ordinary deadline. Preserve that deadline
        # until the first explicit vibe change gives them their own clock.
        decision = expiry(store, now)
        if not decision['ordinary'] and not decision['vibe']:
            return False
        with atomic_write(store):
            if decision['vibe']:
                changed = bool(store.settings.get_setting('home_mix_vibe')) or decision['has_vibe_clock']
                store.settings.delete_setting('home_mix_vibe')
                _clear_clock(store, VIBE_UPDATED_AT_SETTING)
                if decision['resume_genres']:
                    _resume_genres(store, now)
            if decision['ordinary']:
                reset(store, keep_vibe=True)
                changed = True
        return changed


@contextmanager
def adjusting(store, now):
    """Bind a deliberate adjustment to playback, or hold it for the next session."""
    with store._lock:
        expire(store, now)
        with atomic_write(store):
            yield
            _set_clock(store, UPDATED_AT_SETTING, now)


@dataclass
class VibeAdjustment:
    remaining: float = 0.0


@contextmanager
def adjusting_vibe(store, now):
    """Bind explicit vibe changes to playback independently of other controls."""
    adjustment = VibeAdjustment()
    with store._lock:
        expire(store, now)
        # Readers must observe the preset, retained genre request and its
        # deadline together. Commit the deliberate adjustment once, including
        # when repository helpers normally finish their individual writes.
        with atomic_write(store):
            yield adjustment
            if store.settings.get_setting('home_mix_vibe'):
                _hold_genres(store, now)
                session = _set_clock(store, VIBE_UPDATED_AT_SETTING, now)
                adjustment.remaining = remaining(store, now, get_session=lambda: session)
            else:
                _resume_genres(store, now)
                _clear_clock(store, VIBE_UPDATED_AT_SETTING)
                adjustment.remaining = remaining(store, now)
