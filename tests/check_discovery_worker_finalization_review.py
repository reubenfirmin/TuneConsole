"""Scheduled discovery must distinguish unfinished acquisition from an empty catalog."""
import logging
from threading import Event, get_ident
from types import SimpleNamespace

import pytest

from tests.conftest import FakeClient
from yt_playlist.controllers.discovery_catalog import DiscoveryCatalog
from yt_playlist.core import discovery_policy
from yt_playlist.core.store import Store
from yt_playlist.core.worker_coordinator import BACKGROUND, require_compute_phase
from yt_playlist.rec.rec_worker import RecWorker


@pytest.mark.parametrize('initial_reply', [
    'provider-failure', 'malformed-discography', 'disconnected', 'confirmed-empty'])
def test_scheduled_discovery_recovers_failed_attempts_after_existing_scan_window(
        file_backed_store, monkeypatch, record_property, initial_reply):
    store = file_backed_store
    account = store.accounts.upsert_account('Main', None, True)
    playlist = store.playlists.upsert_playlist(account, 'saved', 'Favorites', 2, '', 1.)
    sources = [store.tracks.upsert_track(label.lower(), label + ' saved song', label,
                                       None, 180, True, artist_browse_id='UC' + label)
               for label in ('Early', 'Later')]
    store.playlists.set_playlist_tracks(playlist, sources)
    store.history.record_history_plays(account, 10., ['early saved song|early'], source_timezone='UTC')
    database, recovered, current, clock = [store], [False], [None], [1000.]
    providers, publications, turns, profiles = [], [], [], []

    def phase(operation):
        return (operation, database[0].conn.execute('PRAGMA query_only').fetchone()[0],
                current[0].coordinator.current, get_ident())

    class Provider(FakeClient):
        def get_artist(self, browseId):
            require_compute_phase()
            providers.append(phase('artist:' + browseId))
            label = browseId.removeprefix('UC')
            if label == 'Early':
                if not recovered[0] and initial_reply == 'provider-failure':
                    raise OSError('Controlled temporary artist lookup failure')
                if not recovered[0] and initial_reply == 'malformed-discography':
                    return {'name': label, 'albums': {'results': [{'title': 'Missing release identity'}]}}
                if initial_reply == 'confirmed-empty':
                    return {'name': label, 'albums': {'results': []}}
            return {'name': label, 'albums': {'results': [
                {'title': label + ' new album', 'browseId': 'ALB_' + label, 'year': '2025'}]}}

        def get_album(self, browseId):
            require_compute_phase()
            providers.append(phase('album:' + browseId))
            label = browseId.removeprefix('ALB_')
            return {'title': label + ' new album', 'year': '2025', 'trackCount': 1,
                    'artists': [{'name': label, 'id': 'UC' + label}],
                    'tracks': [{'videoId': label.lower() + '-new', 'title': label + ' new song',
                                'artists': [{'name': label, 'id': 'UC' + label}],
                                'duration_seconds': 180, 'isExplicit': False}]}

        def search(self, *_args, **_kwargs):
            pytest.fail('Known artist identities must not require a provider search')

    provider = Provider()
    artist_profile = DiscoveryCatalog.artist

    def observed_profile(command, name, browse_id=None):
        profiles.append((clock[0], *phase('discography:' + str(browse_id))))
        return artist_profile(command, name, browse_id)

    monkeypatch.setattr(DiscoveryCatalog, 'artist', observed_profile)

    def run_discovery():
        now = clock[0]
        ctx = SimpleNamespace(store=database[0], now_fn=lambda: now,
                              client_provider=lambda: {} if initial_reply == 'disconnected' and not recovered[0]
                              else {account: provider}, logger=logging.getLogger(__name__))
        worker = RecWorker(ctx, discovery_tick_s=.01)
        work, finished = worker.work, Event()
        current[0] = work
        periodic, finalize = worker._periodic, work.coordinator.finalize

        def selected_periodic(name, target, interval, delay):
            if name == 'discovery':
                def turn():
                    turns.append(phase('normal scheduled discovery'))
                    result = target()
                    work.coordinator.cancel('rec: ' + name)
                    finished.set()
                    return result
                periodic(name, turn, interval, delay)

        def observed_finalize(target, *args, **kwargs):
            def publish(*values, **options):
                publications.append(phase(getattr(target, '__qualname__', type(target).__name__)))
                return target(*values, **options)
            return finalize(publish, *args, **kwargs)

        monkeypatch.setattr(worker, '_periodic', selected_periodic)
        monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
        try:
            worker.start_ticker()
            assert finished.wait(10), 'The ordinary discovery turn did not finish'
            work.coordinator.call(lambda: None, priority=BACKGROUND)
        finally:
            worker.shutdown()
            worker.join(5)
            work.close_admission()
            work.coordinator.shutdown()
            assert work.coordinator.join(5)

    run_discovery()
    interested = store.discovery.interested_artists()
    identities = {row['artist']: row['artist_id'] for row in interested}
    stamps = store.discovery.repository.artist_scan_times(list(identities.values()))
    first_due = store.discovery.artists_due_for_scan(1060., with_ids=True, require_channel=True)
    first_albums = {row['browse_id'] for row in store.discovery.get_discovered_albums()}
    first_tracks = store.discovery.discovered_track_keys()
    record_property('entry_point', 'RecWorker.start_ticker -> actual discovery turn -> DiscoveryPreparation.run / DiscoveryCatalog')
    record_property('initial_reply', initial_reply)
    record_property('interested_artists', interested)
    record_property('first_scan_timestamps', stamps)
    record_property('first_due_artists', first_due)
    record_property('first_albums', first_albums)
    record_property('first_discovered_tracks', first_tracks)
    path = store._db_path
    store.conn.close()
    reopened = Store(path)
    database[0], recovered[0] = reopened, True
    try:
        reopened.init_schema()
        clock[0] = 1060.
        before = len(providers)
        run_discovery()
        cached_albums = {row['browse_id'] for row in reopened.discovery.get_discovered_albums()}
        cached_tracks = reopened.discovery.discovered_track_keys()
        record_property('within_scan_window_albums', cached_albums)
        record_property('within_scan_window_tracks', cached_tracks)
        record_property('within_scan_window_provider_calls', [row[0] for row in providers[before:]])
        record_property('within_scan_window_discography_calls', [row for row in profiles if row[0] == 1060.])
        # Existing behavior uses a five-day attempt cadence, including failures.
        # A reconnect inside that window does not establish a new requirement
        # to change it. Challenge actual recovery once that existing window ends.
        assert cached_albums == first_albums and cached_tracks == first_tracks
        assert not [row for row in profiles if row[0] == 1060.]
        clock[0] = 1000. + discovery_policy.SCAN_DAYS * discovery_policy.DAY + 1
        before = len(providers)
        run_discovery()
        albums = {row['browse_id'] for row in reopened.discovery.get_discovered_albums()}
        tracks = reopened.discovery.discovered_track_keys()
        record_property('final_albums', albums)
        record_property('final_discovered_tracks', tracks)
        record_property('provider_calls_after_reopen', [row[0] for row in providers[before:]])
        record_property('provider_phases', providers)
        record_property('discography_lookup_phases', profiles)
        record_property('publication_phases', publications)
        record_property('scheduled_turns', turns)
        record_property('final_scan_timestamps', reopened.discovery.repository.artist_scan_times(list(identities.values())))
        assert set(identities) == {'Early', 'Later'}
        assert stamps == {identity: 1000. for identity in identities.values()}
        assert first_due == []
        assert all(row[1:3] == (1, True) for row in providers + turns)
        assert publications and all(row[1:3] == (0, True) for row in publications)
        if initial_reply == 'confirmed-empty':
            assert stamps[identities['Early']] == 1000.
            assert 'Early' not in {row['artist'] for row in first_due}
            assert albums == {'ALB_Later'}
            assert tracks == {'later new song|later'}
            assert {row[1] for row in profiles if row[0] == clock[0]} == {
                'discography:UCEarly', 'discography:UCLater'}
        else:
            if initial_reply != 'disconnected':
                assert first_albums == {'ALB_Later'}
                assert first_tracks == {'later new song|later'}
            assert albums == {'ALB_Early', 'ALB_Later'}
            assert tracks == {'early new song|early', 'later new song|later'}
            assert 'artist:UCEarly' in [row[0] for row in providers[before:]]
    finally:
        reopened.conn.close()
