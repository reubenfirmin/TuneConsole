"""Capture the current listener's eclecticism inputs through shared readers."""
from yt_playlist.rec import eclecticism


def _read(store, now):
    likes = store.listening_analytics.eclecticism_likes(now)
    plays = store.history.listening_window_plays(now-eclecticism.YEAR_S, now)
    # A common corpus defines musical ranks for all taste comparisons. Reading
    # only the selected layer would stretch even a narrow taste to full range.
    metadata = store.listening_analytics.eclecticism_catalog()
    # Apply Library-plus-Discovery scope before reading any musical feature.
    profiles = store.musical_profiles.by_keys(list(metadata))
    events = store.listening_analytics.eclecticism_player(now-eclecticism.YEAR_S-5, now)
    listening, evidence = eclecticism.listening_weights(plays, events, now,
        zone=store.settings.get_setting('listening_timezone'),
        durations={key: row['duration'] for key, row in metadata.items()})
    return eclecticism.calculate(likes, listening,
        {key: row['genre'] for key, row in metadata.items()}, profiles, evidence=evidence)


def read(store, now):
    if not getattr(store, '_read_only', False) and not store._lock.held_by_current_thread:
        with store.read_view() as reader:
            return _read(reader, now)
    return _read(store, now)
