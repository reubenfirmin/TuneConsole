"""Independent evidence checks through ordinary command/publication owners."""
from uuid import uuid4

import pytest

from tests.conftest import seed_catalog_track
from tests.test_artist_start import Catalog
from tests.test_into_recently_route import _prepare_usable_stories, NOW
from tests.test_local_source_storage import snapshot
from tests.test_tv import Videos, row
from yt_playlist.rec import account_growth, artist_start, paid_description_policy, tv


def test_configuration_actions_update_saved_facts_without_retaining_credentials(store):
    store.settings.set_values(paid_description_policy.configuration_change(
        key='sk-review-fixture-key', enabled=True, daily_limit=3))
    enabled = store.onboarding_progress.read()
    assert enabled['facts']['deep']['configured']
    assert enabled['facts']['deep']['enabled']
    assert enabled['facts']['deep']['daily_limit'] == 3
    store.settings.set_values(paid_description_policy.configuration_change(
        enabled=False, daily_limit=3))
    assert not store.onboarding_progress.read()['facts']['deep']['enabled']
    node = next(node for node in account_growth.view(store, NOW)['nodes'] if node['id'] == 'deepseek')
    assert node['detail'] == 'Paused in Setup'
    store.settings.set_values(paid_description_policy.configuration_change(disconnect=True))
    assert not store.onboarding_progress.read()['facts']['deep']['configured']
    assert 'sk-review-fixture-key' not in str(store.onboarding_progress.read())
    store.settings.set_setting('home_format', 'albums')
    assert store.onboarding_progress.read()['facts']['home_choice'] == 'albums'
    store.settings.set_setting('last_sync_at', '1000')
    assert store.onboarding_progress.read()['facts']['imported']


def test_artist_selection_and_confirmed_first_set_listen_publish_progress(store):
    from yt_playlist.library.playlist_generated import create_generated_playlist

    account = store.accounts.upsert_account('first listener', None, True)
    catalog = Catalog()
    for page in catalog._artists.values():
        for song in page['songs']['results']:
            catalog._catalog[song['videoId']] = song
    store.settings.set_setting('last_sync_at', '999')
    assert store.onboarding_progress.read()['facts']['artists_required']
    service = artist_start.ArtistCatalog(lambda: {account: catalog})
    for index in range(3):
        service.select(store, f'UCartist{index}', True, 1000)
    assert store.onboarding_progress.read()['facts']['has_artist_picks']
    tracks = store.discovery.starter_tracks()
    first = tracks[0]
    store.history.record_play_event(account, first['key'], first['video_id'], 1001)
    assert store.onboarding_progress.read()['facts']['artists_required']
    generated = create_generated_playlist(store, 'My first set', tracks, catalog, 1002, account)
    assert store.onboarding_progress.read()['facts']['artists_required']
    store.history.record_play_event(account, first['key'], first['video_id'], 1004,
                                   playlist_ytm_id=generated['new_ytm'])
    saved = store.onboarding_progress.read()
    assert not saved['facts']['artists_required']
    assert saved['facts']['has_starts']
    assert saved['facts']['first_live_at'] == 1001


def test_takeout_import_is_not_live_play_and_replay_does_not_inflate_evidence(store):
    account = store.accounts.upsert_account('import listener', None, True)
    seed_catalog_track(store, 'import|artist', 'Import', 'Artist', video_id='import')
    rows = [('import|artist', 'import', 1000)]
    assert store.history.import_listening_events(account, rows, source_timezone='UTC')[1] == 1
    imported = store.onboarding_progress.read()['facts']
    assert imported['takeout'] == 1 and imported['takeout_imported']
    assert not imported.get('has_starts')
    assert store.history.import_listening_events(account, rows, source_timezone='UTC')[1] == 0
    assert store.onboarding_progress.read()['facts']['takeout'] == 1
    store.history.record_play_event(account, 'import|artist', 'import', 2000)
    assert store.onboarding_progress.read()['facts']['has_starts']
    assert store.onboarding_progress.read()['facts']['first_live_at'] == 2000


def test_local_publication_and_confirmed_listen_publish_same_recording_progress(store, tmp_path):
    store.tracks.publish_local_music(snapshot(tmp_path), 1000)
    saved = store.onboarding_progress.read()
    assert saved['facts']['first_ready']
    assert saved['facts']['has_collection']
    assert saved['facts']['arrival']['songs'] == 2
    assert saved['unlocked'] == ['first']
    assert store.history.record_local_listen('local-file-0', str(uuid4()), str(uuid4()),
        1, False, True, 1100, 'UTC')
    listened = store.onboarding_progress.read()
    assert listened['facts']['has_starts']
    assert listened['facts']['first_live_at'] == 1100


def test_confirmed_playlist_import_publishes_arrival_and_saved_album_supplies_first_sounds(store):
    account = store.accounts.upsert_account('library listener', None, True)
    entry = store.tracks.upsert_track('saved', 'Saved song', 'Artist', created_at=1000)
    revision = store.playlists.playlist_revision(account, 'PL-saved')
    identity = store.playlists.publish_playlist_snapshot(account, 'PL-saved', 'My songs',
        [entry], 1100, expected_revision=revision)
    assert identity is not None
    saved = store.onboarding_progress.read()
    assert saved['facts']['arrival']['songs'] == 1
    assert saved['facts']['arrival']['playlists'] == 1
    store.collection.add_saved_album({'browse': 'MPREsaved', 'title': 'A saved record', 'artist': 'Artist'})
    assert 'first' in store.onboarding_progress.read()['unlocked']


@pytest.mark.parametrize('count', [2, 3])
def test_completed_story_publication_records_usable_groups_without_skipping_predecessors(store, monkeypatch, count):
    _prepare_usable_stories(store, monkeypatch, count)
    saved = store.onboarding_progress.read()
    assert saved['facts']['recent_ready'] is (count == 3)
    assert ('recent' in saved['usable']) is (count == 3)
    assert 'recent' not in saved['unlocked']


def test_tv_partial_failure_reconnection_and_confirmed_use_preserve_progress(store, monkeypatch):
    seeds = [{'key': f'key-{i}', 'title': f'Prepared {i}', 'artist': f'Artist {i}',
              'video_id': str(i), 'group': tv.GROUPS[i % 3]} for i in range(tv.QUEUE_SIZE)]
    monkeypatch.setattr(tv, 'seed_tracks', lambda *args: seeds)
    replies = {f'Artist {i} Prepared {i} ': row(i, title=f'Prepared {i} Visualizer',
               artists=[{'name': f'Artist {i}'}]) for i in range(tv.QUEUE_SIZE)}

    class QueriedVideos(Videos):
        def search(self, query, filter='songs'):
            self.results = [item for prefix, item in replies.items() if query.startswith(prefix)]
            return super().search(query, filter=filter)

    client = QueriedVideos()
    assert tv.prepare(store, client, 1000)
    partial = tv.cached(store)
    assert 0 < len(partial['items']) < tv.QUEUE_SIZE
    assert not store.onboarding_progress.read()['facts']['tv_ready']
    search = client.search

    def offline(*args, **kwargs):
        raise RuntimeError('controlled disconnected client')

    client.search = offline
    with pytest.raises(RuntimeError, match='controlled disconnected client'):
        tv.prepare(store, client, 1001)
    assert tv.cached(store) == partial
    assert not store.onboarding_progress.read()['facts']['tv_ready']
    client.search = search
    while tv.prepare(store, client, 1002):
        pass
    items = tv.queue(store, 1002)
    assert len(items) == tv.QUEUE_SIZE
    prepared = store.onboarding_progress.read()
    assert prepared['facts']['tv_ready']
    assert 'tv' in prepared['usable'] and 'tv' not in prepared['unlocked']
    tv.record_draw(store, items)
    assert 'tv' in store.onboarding_progress.read()['used']
