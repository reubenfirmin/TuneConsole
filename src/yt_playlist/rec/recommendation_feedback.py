"""Interpret More/less like this requests, ordering votes and playlist-specific feedback."""
from collections import Counter, defaultdict

from yt_playlist.repos import playlist_scopes
from yt_playlist.repos.listening_writes import machine_timezone
from yt_playlist.core.listening_calendar import day_at
from yt_playlist.core.rec_model_policy import PERMANENT_SURFACE, SESSION_IDLE_S, WEIGHT_MAX, WEIGHT_MIN, steering_remaining
from yt_playlist.library import listening_window
from yt_playlist.rec import group_viz, layers, transient
from yt_playlist.rec.rec_params import get_param


LABELS = {
    'song_sound': 'More/less like this song',
    'playlist_sound': 'More/less like this playlist',
    'playlist_flow': 'Playlist flow feedback',
    'playlist_vibe': 'Wrong vibe',
    'playlist_era': 'Wrong era',
    'playlist_artist': 'Not this artist',
    'playlist_mainstream': 'Too mainstream',
}


def _scope(row):
    remote = row['playlist_ytm_id']
    return playlist_scopes.key(row['account_id'], remote) if remote is not None else None


def repeated(store, through, *, since=-float('inf')):
    rows = store.player_events.recommendation_feedback(since, through)
    return repeated_observations(store, rows, through)


def repeated_observations(store, rows, through):
    if not rows:
        return []
    axes_for = defaultdict(list)
    for axis, keys in transient.facets_for(store, (key for row in rows for key in row['keys']),
                                          include_groups=True).items():
        for key in keys:
            axes_for[key].append(axis)

    calendars = store.history.listening_calendars()
    default_timezone = machine_timezone()
    interaction_sessions, votes = {}, {}
    for row in rows:
        at, account = row['at'], row['account_id']
        session = layers.advance_session(interaction_sessions, {'account_id': account, 'at': at})
        started = row['session_started_at']
        if started is None:
            audible = listening_window.first_steering_session(store, at, min(through, at + SESSION_IDLE_S))
            started = audible.started_at if audible is not None and audible.account == account else session.started_at
        episode = layers.PlaybackSession(account, started, at).episode
        scope = _scope(row)
        direction = 1 if row['direction'] > 0 else -1
        day = day_at(at, calendars.get(account, default_timezone))
        axes = {row['axis']} if row['axis'] else {axis for key in row['keys'] for axis in axes_for[key]}
        for axis in axes:
            votes[scope, axis, episode] = {'axis': axis, 'scope': scope, 'account_id': account,
                'inferred': not row['axis'], 'direction': direction,
                'at': at, 'day': day, 'episode': episode, 'source': LABELS[row['source']]}

    agreement = Counter((scope, axis, row['direction']) for (scope, axis, _), row in votes.items())
    repeating = {(scope, axis) for (scope, axis, _), count in agreement.items() if count > 1}
    return [row for (scope, axis, _), row in votes.items() if (scope, axis) in repeating]


def playlist_weights(store, playlist, now):
    """Combine the published preference and this playlist's ordinary session adjustment."""
    scope = playlist.playlist_scope_id
    published = store.rec_proposals.get_proposals(PERMANENT_SURFACE) or {}
    weights = dict(published.get('playlist_feedback', {}).get(scope, {}).get('weights', {}))
    active = listening_window.active_session(store, now)
    start = active.started_at if active else now
    rows = store.player_events.recommendation_feedback(start - SESSION_IDLE_S, now,
                                                       playlist=playlist.provider_playlist_id)
    for row in rows:
        if _scope(row) != scope:
            continue
        session = None if row['session_started_at'] is None else [row['account_id'], row['session_started_at']]
        if steering_remaining(row['at'], session, active, now,
                lambda at, until: listening_window.first_steering_session(store, at, until)) > 0:
            axis = row['axis']
            factor = 1.15 if row['direction'] > 0 else .85
            weights[axis] = max(WEIGHT_MIN, min(WEIGHT_MAX, weights.get(axis, 1.) * factor))
    return weights


def playlist_candidate_weights(store, candidates, weights):
    if not weights:
        return {}
    keys = {row['key'] for row in candidates if row.get('key')}
    multipliers = defaultdict(lambda: 1.)
    head = group_viz.prepared(store)
    facets = transient.facets_for(store, keys, include_groups=bool(head))
    if 'pop:mainstream' in weights:
        cutoff = get_param(store, 'pop_mainstream_min')
        facets['pop:mainstream'] = [key for key, popularity in store.rec_query.track_popularity(keys).items()
                                    if popularity >= cutoff]
    for axis, weight in weights.items():
        for key in facets.get(axis, ()):
            multipliers[key] *= weight
    return dict(multipliers)
