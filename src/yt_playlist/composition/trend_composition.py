"""Bind recap preparation to the existing private snapshot and SQL publication owners."""
from contextlib import contextmanager
from types import MappingProxyType, SimpleNamespace

from yt_playlist.controllers import trend_preparation
from yt_playlist.core.db_revisions import column_group_reads
from yt_playlist.util import genre_family_data


def capture_family_adjacency():
    _, adjacency, _, _ = genre_family_data.load()
    return MappingProxyType({family: MappingProxyType(dict(neighbors))
                             for family, neighbors in adjacency.items()})


def inputs(reader):
    return SimpleNamespace(trends=reader.trends, settings=reader.settings, genres=reader.genres,
                           charts=reader.charts, recap=reader.recap, musical_profiles=reader.musical_profiles,
                           family_adjacency=capture_family_adjacency())


def _history_counts(conn):
    plays = conn.execute('SELECT COUNT(*) FROM play_events').fetchone()[0]
    observations = conn.execute('SELECT COUNT(*) FROM listening_observations').fetchone()[0]
    return plays, observations


def preparation(store):
    @contextmanager
    def snapshot():
        with (store.read_snapshot() as source,
              column_group_reads(source.store, 'recordings', 'catalog'),
              column_group_reads(source.store, 'playlists', 'recap'),
              column_group_reads(source.store, 'playlist_scopes', 'recap')):
            facts = inputs(source.store)
            facts.is_current, facts.publish_ordered = source.is_current, source.publish_ordered
            facts.previous_rollup = source.store.rec_proposals.get_proposals('trend_rollups')
            facts.account_calendars = source.store.recap.repository.calendars()
            facts.history_counts = _history_counts(source.store.conn)
            yield facts

    def capture_destination(source):
        return (
            source.settings.get_setting('listening_timezone'),
            source.account_calendars,
            source.previous_rollup,
            source.history_counts,
        )

    def destination_valid(captured):
        timezone, calendars, previous_rollup, (captured_plays, captured_ledger) = captured
        if store.settings.get_setting('listening_timezone') != timezone:
            return False
        if store.recap.repository.calendars() != calendars:
            return False
        if store.rec_proposals.get_proposals('trend_rollups') != previous_rollup:
            return False
        plays, ledger = _history_counts(store.conn)
        return plays >= captured_plays and ledger >= captured_ledger

    return trend_preparation.TrendPreparation(snapshot=snapshot, publish=store.trends.publish_rollup,
                                              capture_destination=capture_destination,
                                              destination_valid=destination_valid)


def calculate(reader, now):
    return trend_preparation.calculate(inputs(reader), now)


def review(reader, months, now, day_counts=(), meta=None):
    return trend_preparation.review(inputs(reader), months, now, day_counts, meta)


def assemble(reader, now, day_counts, meta, months):
    return trend_preparation.assemble(inputs(reader), now, day_counts, meta, months)
