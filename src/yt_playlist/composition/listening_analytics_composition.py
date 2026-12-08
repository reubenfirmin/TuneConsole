"""Application wiring for analytics snapshot capture and worker publication."""
from contextlib import contextmanager
from types import SimpleNamespace

from yt_playlist.controllers.analytics_preparation import ListeningPreparation, calculate
from yt_playlist.core.paths import logs_dir
from yt_playlist.core.worker_ledger import WorkerLedger


def preparation(store):
    @contextmanager
    def snapshot():
        with store.read_snapshot() as source:
            reader = source.store
            yield SimpleNamespace(analytics=reader.listening_analytics, playlists=reader.playlists,
                player_events=reader.player_events,
                settings=reader.settings, revision=source._changes, publish=source.publish,
                history_counts=reader.listening_analytics.history_counts())

    def capture_destination(source):
        return (
            source.settings.get_setting('listening_timezone'),
            source.analytics.encoded(),
            source.history_counts,
        )

    def destination_valid(captured):
        timezone, previous_manifest, (captured_plays, captured_obs) = captured
        if store.settings.get_setting('listening_timezone') != timezone:
            return False
        if store.listening_analytics.encoded() != previous_manifest:
            return False
        plays, observations = store.listening_analytics.history_counts()
        return plays >= captured_plays and observations >= captured_obs

    return ListeningPreparation(snapshot=snapshot, prepare=store.listening_analytics.prepare_generation,
                                publish=store.listening_analytics.publish_generation,
                                discard=getattr(store.listening_analytics, 'discard_generation', None),
                                worker_runs=WorkerLedger(logs_dir() / 'worker-executions').records,
                                capture_destination=capture_destination,
                                destination_valid=destination_valid)


def calculate_from_reader(reader, now):
    return calculate(reader.listening_analytics, reader.playlists, reader.settings, reader.player_events, now,
                     worker_runs=WorkerLedger(logs_dir() / 'worker-executions').records())
