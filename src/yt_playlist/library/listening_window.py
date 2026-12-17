"""Read playback continuity and local-day boundaries from listener evidence."""
from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.repos.listening_writes import machine_timezone
from yt_playlist.rec import layers, rec_params


def active_session(store, now):
    return store.memoized_read(('active-playback-session', now), lambda: _active_session(store, now))


def _playback_activity(store, start, end):
    return store.history.live_play_activity(start, end) + store.player_events.playback_activity(start, end)


def playback_page(store, sessions, before, rows, time_of):
    """Walk one ordered page, including continuity across its first observation.

    Apply same-time closes after the observation. A subsequent page can resume
    at that timestamp without opening a new episode or replaying earlier starts.
    """
    if not rows:
        return
    first, last = time_of(rows[0]), time_of(rows[-1])
    lookback = 2 * layers.SESSION_IDLE_S
    while True:
        start = max(before, first - lookback)
        history = _playback_activity(store, start, first)
        prior = [row for row in history if row['at'] != first or row.get('kind') != 'bye']
        if start == before or all(session.started_at >= start + layers.SESSION_IDLE_S
                                  for session in layers.playback_sessions(prior, first)):
            break
        lookback *= 2
    if last > first:
        history.extend(row for row in _playback_activity(store, first, last) if row['at'] > first)
    activity = iter(sorted(history, key=layers.playback_order))
    event = next(activity, None)
    for row in rows:
        check_cancellable_work()
        at = time_of(row)
        while event and layers.playback_order(event) <= (at, False):
            if event['at'] > before or event.get('kind') == 'bye':
                layers.advance_session(sessions, {**event, 'account_id': str(event['account_id'])})
            event = next(activity, None)
        yield row


def choice_playback_episodes(store, moments):
    if not moments:
        return {}
    episodes, sessions = {}, {}
    with store.read_view() as reader:
        def time_of(moment):
            return moment[1]
        ordered = sorted(moments, key=time_of)
        for account, at in playback_page(reader, sessions, -float('inf'), ordered, time_of):
            session = sessions.get(str(account))
            if session and at < session.expires_at:
                episodes[account, at] = session.episode
    return episodes


def first_steering_session(store, at, until):
    def find():
        activity = _playback_activity(store, at, until)
        return layers.first_session(activity, at + layers.SESSION_IDLE_S)

    return store.memoized_read(('first-steering-session', at, until), find)


def _active_session(store, now):
    lookback = 2 * layers.SESSION_IDLE_S
    while True:
        start = now - lookback
        session = layers.active_session(_playback_activity(store, start, now), now)
        if session is None or session.started_at >= start + layers.SESSION_IDLE_S:
            return session
        lookback *= 2


def listening_window(store, now):
    return store.memoized_read(('listener-window', now), lambda: _listening_window(store, now))


def _listening_window(store, now):
    calendars = {None: machine_timezone(), **store.history.listening_calendars()}
    days = {account: layers.calendar_window(now, name) for account, name in calendars.items()}
    return layers.ListeningWindow(now, active_session(store, now), days, rec_params.get_param(store, 'now_window_h'))


def choice_timezone(store):
    calendars = set(store.history.listening_calendars().values())
    return next(iter(calendars)) if len(calendars) == 1 else machine_timezone()
