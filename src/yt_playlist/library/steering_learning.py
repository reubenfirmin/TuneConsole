"""Turn deliberate adjustments into independent listening-session observations."""
from collections import Counter

from yt_playlist.repos.listening_writes import machine_timezone
from yt_playlist.core.listening_calendar import day_at
from yt_playlist.core.rec_model_policy import SESSION_IDLE_S
from yt_playlist.library import listening_window
from yt_playlist.rec.layers import PlaybackSession


SOURCE_LABELS = {'mix_tapes': 'Mix Tapes steering', 'taste_genres': 'Taste Model steering'}


def repeated(store, start, end, *, include_active=True):
    rows = store.player_events.steering_observations(start, end)
    return repeated_observations(store, rows, end, include_active=include_active)


def repeated_observations(store, rows, end, *, include_active=True):
    if not rows:
        return []
    active = None if include_active else listening_window.active_session(store, end)
    latest = {}
    for row in rows:
        if row['axis'].startswith('vibe:'):
            # Explicit Home Vibe choices inform contextual patterns, not the
            # standing genre/artist steering weights learned here.
            continue
        at = row['at']
        account = row['account_id']
        if account is None:
            session = listening_window.first_steering_session(store, at, min(end, at + SESSION_IDLE_S))
        else:
            session = PlaybackSession(account, row['session_started_at'], at)
        if session and session.account is not None and (active is None or session.episode != active.episode):
            latest[row['axis'], session.episode, row['source']] = (row, session)
    votes = {}
    for row, session in latest.values():
        if not row['direction']:
            continue
        key = row['axis'], session.episode
        if key not in votes or (votes[key][0]['at'], votes[key][0]['id']) < (row['at'], row['id']):
            votes[key] = row, session
    agreement = Counter((row['axis'], row['direction']) for row, _ in votes.values())
    repeated_axes = {axis for (axis, _), count in agreement.items() if count > 1}
    if not repeated_axes:
        return []
    calendars = store.history.listening_calendars()
    default_timezone = machine_timezone()
    return [{**dict(row), 'account_id': session.account, 'source': SOURCE_LABELS[row['source']],
             'episode': session.episode,
             'day': day_at(row['at'], calendars.get(int(session.account), default_timezone))}
            for row, session in votes.values() if row['axis'] in repeated_axes]
