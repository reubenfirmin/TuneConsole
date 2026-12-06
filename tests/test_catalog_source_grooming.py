"""Source repair preserves evidence, corrections and exact recording boundaries."""
from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from ytmusicapi.exceptions import YTMusicGatedError, YTMusicServerError
from ytmusicapi.mixins.browsing import BrowsingMixin
from ytmusicapi.mixins.watch import WatchMixin

from tests.store_fixture_support import file_consumer_store as store  # noqa: F401
from tests.conftest import FakeClient
from tests.test_catalog_song_versions import official, sweep, grouped
from yt_playlist.core.store import Store
from yt_playlist.controllers.discovery_catalog import DiscoveryCatalog
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.integrations.youtube_music_access import YouTubeMusicAccess
from yt_playlist.integrations.youtube_music_errors import YouTubeMusicError, YouTubeMusicResponseError
from yt_playlist.library.album_catalog import remember_album
from yt_playlist.library import executor
from yt_playlist.rec import catalog_source_grooming, catalog_work_grooming, catalog_artist_grooming
from yt_playlist.repos import catalog_source_grooming as source_repo
from yt_playlist.repos.catalog_grooming import REVISIT_SECONDS
from yt_playlist.util.music_catalog import song, source_fields


ARTIST = 'UCcgCr-JIQTaasUxUewAjheQ'
ATV = 'MUSIC_VIDEO_TYPE_ATV'
TURN_SECONDS = catalog_source_grooming.TURN_SECONDS


@pytest.fixture(autouse=True)
def single_source_turns(monkeypatch):
    """Step one source at a time to observe resume points between sources."""
    monkeypatch.setattr(catalog_source_grooming, 'TURN_SECONDS', 0)


@pytest.fixture
def timed_turns(monkeypatch):
    monkeypatch.setattr(catalog_source_grooming, 'TURN_SECONDS', TURN_SECONDS)


def youtube_video(video='original', **extra):
    return {'videoId': video, 'title': 'Song', 'artists': [{'name': 'Artist', 'id': ARTIST}],
            'album': {'name': 'Album', 'id': 'release-original'}, 'length': '3:20',
            'isAvailable': True, 'videoType': ATV, 'year': '2001', **extra}


def provider(row=None, album=None):
    return {1: SimpleNamespace(get_watch_playlist=lambda **kwargs: {'tracks': [row or youtube_video()]},
                               get_album=lambda browse: album or {})}


def missing_album_contents(browse_id):
    """Run the installed SDK parser on YouTube's missing-contents response."""
    return BrowsingMixin.get_album(SimpleNamespace(_send_request=lambda *_args: {}), browse_id)


def missing_watch_contents(videoId, **kwargs):
    """Reproduce the SDK's no-content watch response without a network call."""
    response = {'contents': {'singleColumnMusicWatchNextResultsRenderer': {
        'tabbedRenderer': {'watchNextTabbedResultsRenderer': {'tabs': []}}}}}
    client = SimpleNamespace(_send_request=lambda *_args: response)
    return WatchMixin.get_watch_playlist(client, videoId=videoId, **kwargs)


@pytest.mark.parametrize('field', ['isAvailable', 'available'])
@pytest.mark.parametrize('value', [True, False, None, 0, 1])
def test_provider_availability_is_numeric_without_inventing_unknown_values(field, value):
    supplied = source_fields({field: value})['available']
    assert supplied == value
    assert type(supplied) is (type(None) if value is None else int)
    assert source_fields({})['available'] is None


@pytest.mark.parametrize('normalized', [False, True])
def test_playlist_ingestion_preserves_source_fields_and_full_credits(store, normalized):
    raw = youtube_video(artists=[{'name': 'Artist', 'id': ARTIST}, {'name': 'Guest', 'id': 'guest'}])
    raw['duration_seconds'] = 200
    row = song(raw) if normalized else raw
    if normalized:
        assert type(row['available']) is int
    playlist = store.playlists.create_video_playlist('Selected source', [row], now=100)
    saved, = store.playlists.device_playlist(playlist)['entries']
    entry = saved['track_source_id']
    source = store.tracks.repository.catalog_source_subject(entry)
    assert saved['recording_id'] == source['recording_id']
    assert source['artist_browse_id'] == ARTIST
    assert source['video_type'] == ATV
    assert source['album_browse_id'] == 'release-original'
    assert source['album'] == 'Album'
    assert source['available'] == 1
    assert source['duration_s'] == 200
    assert [row[0] for row in store.conn.execute('SELECT credit FROM entry_artists WHERE entry_id=? ORDER BY position',
                                                (entry,))] == ['Artist', 'Guest']


@pytest.mark.parametrize('typed', [False, True])
def test_album_ingestion_keeps_supplied_identity_without_inventing_official_status(store, typed):
    row = youtube_video()
    if not typed:
        row.pop('videoType')
        row.pop('isAvailable')
    remember_album(store, 'release-original', {'title': 'Album', 'artists': row['artists'], 'tracks': [row]})
    source = store.conn.execute('SELECT * FROM track_sources WHERE video_id=?', ('original',)).fetchone()
    assert source['artist_browse_id'] == ARTIST
    assert source['video_type'] == (ATV if typed else None)
    assert source['available'] == (1 if typed else None)
    assert source['duration_s'] == 200


def test_discovery_album_adapter_keeps_source_evidence_through_admission(store):
    raw = youtube_video('discovered', artists=[{'name': 'Artist', 'id': ARTIST},
                                         {'name': 'Guest', 'id': 'guest'}])
    data = {'title': 'Album', 'artists': raw['artists'], 'tracks': [raw]}
    access = YouTubeMusicAccess(SimpleNamespace(get_album=lambda browse: data))
    _, rows = access.album_tracks('release-original')
    row = next(rows)
    DiscoveryCatalog._put(SimpleNamespace(discovery=store.discovery), row, 'release-original', 100,
                          album={'title': 'Album', 'browse_id': 'release-original'})
    source = store.conn.execute(
        'SELECT artist_browse_id,album_browse_id,video_type,available FROM track_sources WHERE video_id=?',
        ('discovered',)).fetchone()
    assert tuple(source) == (ARTIST, 'release-original', ATV, 1)
    entry = store.tracks.track_ids_for_videos(['discovered'])['discovered']
    assert [(credit['credit'], credit['browse_ids']) for credit in store.artists.track_credits(entry)] == [
        ('Artist', [ARTIST]), ('Guest', ['guest'])]


def test_direct_playlist_add_retains_supplied_source_fields(store):
    account = store.accounts.upsert_account('Main', None, True)
    playlist = store.playlists.upsert_playlist(account, 'PL', 'Mix', 0, '', 100)
    client = FakeClient(tracks={'PL': []})
    row = youtube_video('selected', artists=[{'name': 'Artist', 'id': ARTIST},
                                      {'name': 'Guest', 'id': 'guest'}])
    row['artist'] = 'Artist'
    row['duration'] = '3:20'
    executor.add_tracks_to_playlist(store, playlist, [row], client, 100)
    source = store.conn.execute(
        'SELECT artist_browse_id,album_browse_id,video_type,available FROM track_sources WHERE video_id=?',
        ('selected',)).fetchone()
    assert tuple(source) == (ARTIST, 'release-original', ATV, 1)
    entry = store.tracks.track_ids_for_videos(['selected'])['selected']
    assert [(credit['credit'], credit['browse_ids']) for credit in store.artists.track_credits(entry)] == [
        ('Artist', [ARTIST]), ('Guest', ['guest'])]


def incomplete(store, *, artist=ARTIST, album='Album', available=True):
    entry = store.tracks.upsert_track('original', 'Song', 'Artist', album, 200, available,
        artist_browse_id=artist, album_browse_id='release-original')
    return store.tracks.catalog_subject(entry)


def test_retained_structured_credit_repairs_scalar_without_provider_guess(store):
    source = incomplete(store, artist=None)
    store.artists.observe(source['id'], 'Artist', [{'name': 'Artist', 'id': ARTIST}], source='youtube', now=99)
    assert catalog_source_grooming.run_one(store, 100, {})
    repaired = store.tracks.repository.catalog_source_subject(source['id'])
    assert repaired['artist_browse_id'] == ARTIST
    assert repaired['video_type'] is None
    assert repaired['recording_id'] == source['recording_id']


def test_exact_watch_evidence_repairs_and_revisits_versions(store):
    version = official(store, 'mixed', 'Song (Mixed)', artist_id=ARTIST)
    original = incomplete(store, available=None)
    sweep(store)
    assert not grouped(store, original, version)
    assert catalog_source_grooming.run_one(store, 101, provider())
    source = store.tracks.repository.catalog_source_subject(original['id'])
    assert source['video_type'] == ATV
    assert source['available'] == 1
    assert store.tracks.catalog_groom_due(102)
    sweep(store, now=102)
    assert grouped(store, original, version)
    history = json.loads(store.conn.execute('SELECT metadata_provider_history FROM recordings WHERE id=?',
                                          (original['recording_id'],)).fetchone()[0])
    proof = next(event[8] for event in reversed(history) if event[2] == 'video_type')
    assert proof['video_id'] == 'original'
    assert proof['endpoint'] == 'get_watch_playlist'
    assert proof['video_type'] == ATV


@pytest.mark.parametrize('groomed', [False, True])
def test_source_repair_does_not_replace_sql_function_during_active_read(store, groomed):
    """A shared-connection reader must not make an ordinary repair roll back."""
    original = incomplete(store, available=None)
    version = official(store, 'mixed', 'Song (Mixed)', artist_id=ARTIST)
    if groomed:
        sweep(store)
    with closing(store.conn.execute('SELECT id FROM track_sources ORDER BY id')) as cursor:
        assert cursor.fetchone() is not None
        assert catalog_source_grooming.run_one(store, 101, provider())
        sweep(store, 102)
        assert grouped(store, original, version)
    repaired = store.tracks.catalog_source_subject(original['id'])
    assert repaired['video_type'] == ATV
    assert repaired['available'] == 1


@pytest.mark.parametrize('row', [youtube_video('unrelated'), youtube_video(videoType=None), youtube_video(videoType='MUSIC_VIDEO_TYPE_UGC')])
def test_missing_or_unofficial_source_evidence_cannot_create_official_version_link(store, row):
    original = incomplete(store)
    version = official(store, 'mixed', 'Song (Mixed)', artist_id=ARTIST)
    catalog_source_grooming.run_one(store, 100, provider(row))
    sweep(store)
    assert not grouped(store, original, version)


def test_release_lookup_requires_exact_video_membership(store):
    original = incomplete(store, album=None)
    row = youtube_video(album={'id': 'different-release', 'name': 'Wrong album'})
    catalog_source_grooming.run_one(store, 100, provider(row, {'title': 'Wrong album', 'tracks': [youtube_video('unrelated')]}))
    source = store.tracks.repository.catalog_source_subject(original['id'])
    assert source['album'] is None
    assert source['album_browse_id'] == 'release-original'
    # The response still proves the exact video's type.
    assert source['video_type'] == ATV


def test_exact_release_lookup_can_supply_missing_title(store):
    original = incomplete(store, album=None)
    catalog_source_grooming.run_one(store, 100, provider(youtube_video(album=None),
        {'title': 'Correct album', 'tracks': [youtube_video()]}))
    assert store.tracks.repository.catalog_source_subject(original['id'])['album'] == 'Correct album'


def test_listener_blank_choice_and_known_source_values_survive_repair(store):
    original = incomplete(store)
    store.metadata_choices.choose(original['id'], 'artist_browse_id', '')
    store.metadata_choices.choose(original['id'], 'album', '')
    catalog_source_grooming.run_one(store, 100, provider(youtube_video(album={'id': 'wrong-release', 'name': 'Wrong'})))
    row = store.conn.execute('SELECT effective_artist_browse_id,effective_album,album_browse_id FROM track_sources WHERE id=?',
                             (original['id'],)).fetchone()
    assert tuple(row) == ('', '', 'release-original')


def test_listener_cleared_only_missing_field_does_not_consume_hourly_source_sweep(store):
    source = store.tracks.upsert_track('original', 'Song', 'Artist', None, 200, True,
        video_type=ATV, artist_browse_id=ARTIST, album_browse_id='release-original', year='2001')
    store.metadata_choices.choose(source, 'album', '')
    client = {1: SimpleNamespace(
        get_watch_playlist=lambda **kwargs: pytest.fail('Listener cleared the only missing field'),
        get_album=lambda browse: pytest.fail('Listener cleared the only missing field'),
    )}
    assert not catalog_source_grooming.run_one(store, 100, client)
    assert not catalog_source_grooming.run_one(store, 3701, client)


def test_corrected_missing_field_does_not_hide_another_repairable_field(store):
    original = incomplete(store, album=None)
    store.metadata_choices.choose(original['id'], 'album', '')
    assert catalog_source_grooming.run_one(store, 100, provider())
    repaired = store.tracks.catalog_source_subject(original['id'])
    assert repaired['video_type'] == ATV
    row = store.conn.execute('SELECT album,effective_album FROM track_sources WHERE id=?',
                             (original['id'],)).fetchone()
    assert tuple(row) == (None, '')
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert not catalog_source_grooming.run_one(restarted, 3701, provider())


def test_listener_cleared_source_does_not_delay_a_later_repairable_source(store):
    blocked = store.tracks.upsert_track('blocked', 'Other song', 'Artist', None, 200, True,
        video_type=ATV, artist_browse_id=ARTIST, album_browse_id='release-original')
    store.metadata_choices.choose(blocked, 'album', '')
    original = incomplete(store)
    assert store.tracks.next_catalog_source_subject(100)['id'] == original['id']
    assert catalog_source_grooming.run_one(store, 100, provider())
    assert store.tracks.catalog_source_subject(original['id'])['video_type'] == ATV


@pytest.mark.parametrize('field', ['artist', 'orig_artist'])
def test_changed_artist_does_not_leave_an_unrepairable_provider_id_subject(store, field):
    source = store.tracks.upsert_track('original', 'Song', 'Artist', 'Album', 200, True,
        video_type=ATV, album_browse_id='release-original', year='2001')
    store.metadata_choices.choose(source, field, 'Correct artist')
    client = {1: SimpleNamespace(get_watch_playlist=lambda **kwargs:
        pytest.fail('Listener changed the performer'))}
    assert not catalog_source_grooming.run_one(store, 100, client)
    assert not catalog_source_grooming.run_one(store, 3701, client)


def test_provider_failure_preserves_cursor_and_restart_can_retry(store):
    original = incomplete(store)
    def fail(**kwargs):
        raise TimeoutError('Unavailable')
    with pytest.raises(TimeoutError):
        catalog_source_grooming.run_one(store, 100, {1: SimpleNamespace(get_watch_playlist=fail)})
    assert store.tracks.next_catalog_source_subject(101)['id'] == original['id']
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert catalog_source_grooming.run_one(restarted, 101, provider())
        assert restarted.tracks.repository.catalog_source_subject(original['id'])['video_type'] == ATV


def test_absent_catalog_client_keeps_unresolved_source_due_for_connection(store):
    original = incomplete(store)
    assert not catalog_source_grooming.run_one(store, 100, {})
    assert store.tracks.next_catalog_source_subject(101)['id'] == original['id']
    assert catalog_source_grooming.run_one(store, 101, provider())
    assert store.tracks.catalog_source_subject(original['id'])['video_type'] == ATV


def test_absent_catalog_client_keeps_partial_retained_repair_due(store):
    original = incomplete(store, artist=None)
    store.artists.observe(original['id'], 'Artist', [{'name': 'Artist', 'id': ARTIST}],
                          source='youtube', now=99)
    assert catalog_source_grooming.run_one(store, 100, {})
    repaired = store.tracks.catalog_source_subject(original['id'])
    assert repaired['artist_browse_id'] == ARTIST
    assert repaired['video_type'] is None
    assert store.tracks.next_catalog_source_subject(101)['id'] == original['id']
    assert catalog_source_grooming.run_one(store, 101, provider())
    assert store.tracks.catalog_source_subject(original['id'])['video_type'] == ATV


def test_unavailable_catalog_client_does_not_hide_later_retained_repairs(store):
    first = incomplete(store)
    later_id = store.tracks.upsert_track('later', 'Later song', 'Artist', 'Album', 200, True,
        album_browse_id='release-later')
    store.artists.observe(later_id, 'Artist', [{'name': 'Artist', 'id': ARTIST}],
                          source='youtube', now=99)
    assert first['id'] < later_id

    # The first video needs a provider for its missing official type. The
    # later video already has attributable retained artist evidence and can
    # make progress while the provider is absent.
    for now in (100, 101):
        catalog_source_grooming.run_one(store, now, {})
    assert store.tracks.catalog_source_subject(later_id)['artist_browse_id'] == ARTIST
    assert store.tracks.catalog_source_subject(first['id'])['video_type'] is None


@pytest.mark.parametrize('failure', ['http', 'availability'])
def test_provider_outage_does_not_hide_later_retained_source_repair(store, failure):
    first = incomplete(store)
    later = store.tracks.upsert_track('later', 'Later song', 'Artist', 'Album', 200, True,
        album_browse_id='release-later')
    store.artists.observe(later, 'Artist', [{'name': 'Artist', 'id': ARTIST}], source='youtube', now=99)

    def unavailable(**kwargs):
        if failure == 'availability':
            raise IntegrationUnavailable('youtube_music', 'unavailable', 1000)
        raise HTTPError('https://music.youtube.com', 503, 'unavailable', None, None)

    clients = {1: SimpleNamespace(get_watch_playlist=unavailable)}
    assert store.tracks.next_catalog_source_subject(100)['id'] == first['id']
    for now in (100, 101):
        assert catalog_source_grooming.run_one(store, now, clients)
    assert store.tracks.catalog_source_subject(later)['artist_browse_id'] == ARTIST
    assert store.tracks.catalog_source_subject(later)['video_type'] is None
    assert store.tracks.next_catalog_source_subject(102)['id'] == first['id']
    # Exhausting independent evidence restores the provider's ordinary retry
    # signal; it must not claim progress forever or consume its pending lookup.
    with pytest.raises((HTTPError, IntegrationUnavailable)):
        catalog_source_grooming.run_one(store, 102, clients)
    recovered = provider(youtube_video(first['video_id']))
    assert catalog_source_grooming.run_one(store, 103, recovered)
    assert store.tracks.catalog_source_subject(first['id'])['video_type'] == 'MUSIC_VIDEO_TYPE_ATV'


def test_disconnected_source_scan_keeps_recurring_worker_moving_past_unrepairable_rows(store, monkeypatch):
    first = incomplete(store)
    later = store.tracks.upsert_track('later', 'Later song', 'Artist', 'Album', 200, True,
        album_browse_id='release-later')
    store.artists.observe(later, 'Artist', [{'name': 'Artist', 'id': ARTIST}], source='youtube', now=99)
    monkeypatch.setattr(catalog_work_grooming, '_run_work_one', lambda *_args, **_kwargs: False)
    monkeypatch.setattr(catalog_artist_grooming, 'run_one', lambda *_args: False)

    # The recurring worker sleeps for a minute when this wrapper returns False.
    # Scanning the first source makes cursor progress even without a field repair,
    # so the later retained repair should remain immediately eligible.
    first_worked = catalog_work_grooming.run_one(store, 100, clients=lambda: {})
    assert store.tracks.catalog_source_subject(first['id'])['video_type'] is None
    assert catalog_work_grooming.run_one(store, 101, clients=lambda: {})
    assert store.tracks.catalog_source_subject(later)['artist_browse_id'] == ARTIST
    assert first_worked, 'The worker sleeps for 60 seconds despite a pending next source'


def test_retained_scan_restarts_without_delaying_pending_provider_lookup(store):
    first = incomplete(store)
    later = store.tracks.upsert_track('later', 'Later song', 'Artist', 'Album', 200, True,
        video_type=ATV, album_browse_id='release-later')
    store.artists.observe(later, 'Artist', [{'name': 'Artist', 'id': ARTIST}], source='youtube', now=99)
    assert catalog_source_grooming.run_one(store, 100, {})
    assert store.tracks.catalog_source_subject(later)['artist_browse_id'] is None

    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert catalog_source_grooming.run_one(restarted, 101, {})
        assert restarted.tracks.catalog_source_subject(later)['artist_browse_id'] is None
        assert catalog_source_grooming.run_one(restarted, 102, {})
        assert restarted.tracks.catalog_source_subject(later)['artist_browse_id'] == ARTIST
        assert not catalog_source_grooming.run_one(restarted, 103, {})
        calls = []
        client = {1: SimpleNamespace(get_watch_playlist=lambda **kwargs:
            calls.append(kwargs['videoId']) or {'tracks': [youtube_video()]})}
        assert catalog_source_grooming.run_one(restarted, 104, client)
        assert calls == [first['video_id']]
        assert restarted.tracks.catalog_source_subject(first['id'])['video_type'] == ATV
        assert not catalog_source_grooming.run_one(restarted, 105, {})


def test_release_outage_keeps_exact_watch_proof_for_restart(store):
    version = official(store, 'mixed', 'Song (Mixed)', artist_id=ARTIST)
    original = incomplete(store, album=None)

    def unavailable_release(*args, **kwargs):
        raise TimeoutError('Release unavailable')

    clients = {1: SimpleNamespace(
        get_watch_playlist=lambda **kwargs: {'tracks': [youtube_video(album=None)]},
        get_album=unavailable_release,
    )}
    with pytest.raises(TimeoutError, match='Release unavailable'):
        catalog_source_grooming.run_one(store, 100, clients)

    repaired = store.tracks.catalog_source_subject(original['id'])
    assert repaired['video_type'] == ATV
    assert repaired['album'] is None
    assert store.tracks.next_catalog_source_subject(101)['id'] == original['id']
    assert store.tracks.catalog_groom_due(101)
    sweep(store)
    assert not grouped(store, original, version)

    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        album = {'title': 'Correct album', 'tracks': [youtube_video()]}
        def watch_should_not_repeat(**kwargs):
            raise AssertionError('Exact watch proof was already retained')
        retry = {1: SimpleNamespace(get_watch_playlist=watch_should_not_repeat,
                                    get_album=lambda browse: album)}
        assert catalog_source_grooming.run_one(restarted, 101, retry)
        assert restarted.tracks.catalog_source_subject(original['id'])['album'] == 'Correct album'
        sweep(restarted, now=102)
        assert grouped(restarted, original, version)


def test_malformed_album_does_not_starve_later_sources_or_artists_after_restart(store, monkeypatch, caplog):
    from tests.test_catalog_artist_grooming import clients as artist_clients

    broken = store.tracks.upsert_track('broken', 'Song', 'Artist', None, 200, True,
        artist_browse_id='artist-one', album_browse_id='MPREbroken', year='2001')
    later = store.tracks.upsert_track('later', 'Other song', 'Artist', None, 200, True,
        artist_browse_id='artist-two', album_browse_id='MPRElater', year='2001')
    monkeypatch.setattr(catalog_work_grooming, '_run_work_one', lambda *_args, **_kwargs: False)
    calls = []

    def watch(videoId, **kwargs):
        calls.append(videoId)
        return {'tracks': [youtube_video(videoId,
            artists=[{'name': 'Artist', 'id': 'artist-one' if videoId == 'broken' else 'artist-two'}],
            album=None if videoId == 'broken' else {'id': 'MPRElater', 'name': 'Later album'})]}

    client = artist_clients()[1]
    client.get_watch_playlist = watch
    client.get_album = missing_album_contents
    # Establish the actual parser failure, rather than substituting a generic
    # KeyError in the worker. No network request or SDK bootstrap is involved.
    with pytest.raises(KeyError, match='contents'):
        client.get_album('MPREbroken')
    assert catalog_work_grooming.run_one(store, 100, clients=lambda: {1: client})
    repaired = store.tracks.catalog_source_subject(broken)
    assert repaired['video_type'] == ATV and repaired['album'] is None
    assert store.tracks.next_catalog_source_subject(101)['id'] == later
    assert store.artists.repository.provider_id('youtube', 'artist-one') == \
        store.artists.repository.provider_id('youtube', 'artist-two')
    assert 'MPREbroken' in caplog.text and str(broken) in caplog.text
    diagnostic, = [record for record in caplog.records
                   if record.name == catalog_source_grooming.__name__]
    assert diagnostic.exc_info is None
    assert 'YouTubeMusicResponseError: YouTube Music response could not be read' in diagnostic.getMessage()

    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert catalog_work_grooming.run_one(restarted, 101, clients=lambda: {1: client})
        assert restarted.tracks.catalog_source_subject(later)['album'] is None
        assert catalog_work_grooming.run_one(restarted, 102, clients=lambda: {1: client})
        assert calls == ['broken', 'later']
        assert restarted.tracks.catalog_source_subject(later)['album'] == 'Later album'
        assert not catalog_work_grooming.run_one(restarted, 103, clients=lambda: {1: client})
        deadline = 103 + REVISIT_SECONDS
        assert not catalog_work_grooming.run_one(restarted, deadline - 1, clients=lambda: {1: client})
        # A completed but unparseable response remains eligible next sweep;
        # the good watch proof survived restart and is not requested again.
        client.get_album = lambda browse: {'title': 'Recovered album', 'tracks': [{'videoId': 'broken'}]}
        assert catalog_work_grooming.run_one(restarted, deadline, clients=lambda: {1: client})
        assert restarted.tracks.catalog_source_subject(broken)['album'] == 'Recovered album'
        assert calls == ['broken', 'later']


def test_empty_watch_does_not_starve_later_sources_or_artists_after_restart(store, monkeypatch, caplog):
    from tests.test_catalog_artist_grooming import clients as artist_clients

    broken = store.tracks.upsert_track('broken', 'Song', 'Artist', None, 200, True,
        artist_browse_id='artist-one', album_browse_id='MPREbroken', year='2001')
    later = store.tracks.upsert_track('later', 'Other song', 'Artist', None, 200, True,
        artist_browse_id='artist-two', album_browse_id='MPRElater', year='2001')
    monkeypatch.setattr(catalog_work_grooming, '_run_work_one', lambda *_args, **_kwargs: False)
    calls = []

    def watch(videoId, **kwargs):
        calls.append(videoId)
        if videoId == 'broken':
            return missing_watch_contents(videoId, **kwargs)
        return {'tracks': [youtube_video(videoId,
            artists=[{'name': 'Artist', 'id': 'artist-two'}],
            album={'id': 'MPRElater', 'name': 'Later album'})]}

    client = artist_clients()[1]
    client.get_watch_playlist = watch
    client.get_album = lambda browse: {}
    with pytest.raises(YTMusicServerError, match='No content returned by the server'):
        missing_watch_contents('broken', limit=1)

    assert catalog_work_grooming.run_one(store, 100, clients=lambda: {1: client})
    unchanged = store.tracks.catalog_source_subject(broken)
    assert unchanged['album'] is None and unchanged['video_type'] is None
    assert store.tracks.next_catalog_source_subject(101)['id'] == later
    assert 'get_watch_playlist' in caplog.text and str(broken) in caplog.text
    diagnostic, = [record for record in caplog.records
                   if record.name == catalog_source_grooming.__name__]
    assert diagnostic.exc_info is None
    assert 'YouTubeMusicResponseError: YouTube Music response has no content' in diagnostic.getMessage()
    assert store.artists.repository.provider_id('youtube', 'artist-one') == \
        store.artists.repository.provider_id('youtube', 'artist-two')

    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert catalog_work_grooming.run_one(restarted, 101, clients=lambda: {1: client})
        assert restarted.tracks.catalog_source_subject(later)['album'] is None
        assert catalog_work_grooming.run_one(restarted, 102, clients=lambda: {1: client})
        assert calls == ['broken', 'broken', 'later']
        repaired = restarted.tracks.catalog_source_subject(later)
        assert repaired['album'] == 'Later album' and repaired['video_type'] == ATV
        assert not catalog_work_grooming.run_one(restarted, 103, clients=lambda: {1: client})
        deadline = 103 + REVISIT_SECONDS
        client.get_watch_playlist = lambda videoId, **kwargs: {'tracks': [youtube_video(videoId,
            artists=[{'name': 'Artist', 'id': 'artist-one'}],
            album={'id': 'MPREbroken', 'name': 'Recovered album'})]}
        assert catalog_work_grooming.run_one(restarted, deadline, clients=lambda: {1: client})
        recovered = restarted.tracks.catalog_source_subject(broken)
        assert recovered['album'] == 'Recovered album' and recovered['video_type'] == ATV


@pytest.mark.parametrize('error,expected', [
    (YTMusicServerError('Server returned HTTP 503: Service Unavailable'), HTTPError),
    (TimeoutError('Timed out'), TimeoutError)])
def test_unrelated_provider_failures_keep_the_pending_source_and_completed_evidence(store, error, expected):
    original = incomplete(store, artist=None)
    store.artists.observe(original['id'], 'Artist', [{'name': 'Artist', 'id': ARTIST}], source='youtube', now=99)

    def fail(**kwargs):
        raise error

    with pytest.raises(expected):
        catalog_source_grooming.run_one(store, 100, {1: SimpleNamespace(get_watch_playlist=fail)})
    # An HTTP outage can finish an independent retained-evidence scan. It must
    # still leave the failed provider lookup pending, rather than advance it.
    source = store.tracks.catalog_source_subject(original['id'])
    assert source['artist_browse_id'] == ARTIST
    assert source['video_type'] is None
    assert store.tracks.next_catalog_source_subject(101)['id'] == original['id']


@pytest.mark.parametrize('response', [[], {'tracks': 'invalid'}, {'tracks': [None, 'invalid']}])
@pytest.mark.parametrize('endpoint', ['get_watch_playlist', 'get_album'])
def test_invalid_source_response_advances_without_inventing_metadata(store, endpoint, response):
    source = incomplete(store, album=None)
    client = SimpleNamespace(get_watch_playlist=lambda **kwargs: {}, get_album=lambda browse: {})
    setattr(client, endpoint, lambda *args, **kwargs: response)
    assert catalog_source_grooming.run_one(store, 100, {1: client})
    unchanged = store.tracks.catalog_source_subject(source['id'])
    assert unchanged['album'] is None and unchanged['video_type'] is None
    assert store.tracks.next_catalog_source_subject(101) is None


@pytest.mark.parametrize('error', [KeyError('contents'), IndexError('missing row'),
                                 TypeError('invalid renderer'), ValueError('invalid value')])
def test_unparseable_watch_allows_independent_exact_release_repair(store, error):
    source = incomplete(store, album=None)

    def malformed(**kwargs):
        raise error

    client = SimpleNamespace(get_watch_playlist=malformed,
        get_album=lambda browse: {'title': 'Exact release', 'tracks': [{'videoId': 'original'}]})
    assert catalog_source_grooming.run_one(store, 100, {1: client})
    repaired = store.tracks.catalog_source_subject(source['id'])
    assert repaired['album'] == 'Exact release' and repaired['video_type'] is None


def test_confirmed_provider_miss_is_revisited_when_evidence_arrives_later(store):
    version = official(store, 'mixed', 'Song (Mixed)', artist_id=ARTIST)
    store.tracks.retain_youtube_year(version['id'], 'mixed', '2001',
        album_browse_id='release-mixed', now=99)
    original = incomplete(store)
    assert catalog_source_grooming.run_one(store, 100, provider(youtube_video(videoType=None)))
    sweep(store)
    assert not grouped(store, original, version)

    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        # The provider already answered. Ordinary ingestion can still supply
        # the field later, without the source job asking again.
        catalog_source_grooming.run_one(restarted, 101, {1: SimpleNamespace(
            get_watch_playlist=lambda **kwargs: pytest.fail('The source was already answered'))})
        restarted.tracks.upsert_track('original', 'Song', 'Artist', 'Album', 200, True, video_type=ATV)
        assert restarted.tracks.repository.catalog_source_subject(original['id'])['video_type'] == ATV
        sweep(restarted, now=3702)
        assert grouped(restarted, original, version)


def test_provider_outage_does_not_discard_retained_credit_repair(store):
    original = incomplete(store, artist=None)
    store.artists.observe(original['id'], 'Artist', [{'name': 'Artist', 'id': ARTIST}], source='youtube', now=99)
    def fail(**kwargs):
        raise TimeoutError('Unavailable')
    with pytest.raises(TimeoutError):
        catalog_source_grooming.run_one(store, 100, {1: SimpleNamespace(get_watch_playlist=fail)})
    assert store.tracks.catalog_source_subject(original['id'])['artist_browse_id'] == ARTIST
    assert store.tracks.next_catalog_source_subject(101)['id'] == original['id']


@pytest.mark.parametrize('error', [RuntimeError('Interrupted'), sqlite3.OperationalError('disk I/O error')])
def test_failed_repair_commit_keeps_source_pending_and_rolls_back_history(store, monkeypatch, error):
    original = incomplete(store)
    before = store.conn.execute('SELECT metadata_provider_history FROM recordings WHERE id=?',
                               (original['recording_id'],)).fetchone()[0]
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(source_repo, 'finish', fail)
    with pytest.raises(type(error), match=str(error)):
        catalog_source_grooming.run_one(store, 100, provider())
    assert store.tracks.repository.catalog_source_subject(original['id'])['video_type'] is None
    assert store.tracks.next_catalog_source_subject(101)['id'] == original['id']
    assert store.conn.execute('SELECT metadata_provider_history FROM recordings WHERE id=?',
                             (original['recording_id'],)).fetchone()[0] == before


def test_changed_source_is_reexamined_instead_of_overwriting_a_new_correction(store):
    original = incomplete(store)
    def lookup(**kwargs):
        store.metadata_choices.choose(original['id'], 'video_type', 'MUSIC_VIDEO_TYPE_UGC')
        return {'tracks': [youtube_video()]}
    assert not catalog_source_grooming.run_one(store, 100, {1: SimpleNamespace(get_watch_playlist=lookup)})
    assert store.conn.execute('SELECT effective_video_type FROM track_sources WHERE id=?',
                             (original['id'],)).fetchone()[0] == 'MUSIC_VIDEO_TYPE_UGC'


def test_source_sweep_uses_shared_library_scope_and_revisits_hourly(store):
    official(store, 'outside', 'Song', video_type=None, library=False)
    assert not catalog_source_grooming.run_one(store, 100, {})
    assert not catalog_source_grooming.run_one(store, 101, provider())
    inside = incomplete(store)
    assert catalog_source_grooming.run_one(store, 3701, provider())
    assert store.tracks.repository.catalog_source_subject(inside['id'])['video_type'] == ATV


@pytest.mark.parametrize('population', ['saved', 'listening', 'collection', 'discovery'])
@pytest.mark.parametrize('independent', [False, True])
def test_catalog_subject_queries_keep_the_shared_scope(population, independent, store):
    account = store.accounts.upsert_account('main', None, True)
    for video in ('outside-one', 'outside-two'):
        store.tracks.upsert_track(video, video, 'Outside', 'Outside album', 200, True,
            video_type=ATV if video == 'outside-two' else None,
            artist_browse_id=video, album_browse_id='release-' + video, library=False)
    first = official(store, 'original', 'Song', artist_id='artist-one', video_type=None, library=False)
    official(store, 'peer', 'Other song', artist_id='artist-two', library=False)
    if population == 'saved':
        official(store, 'original', 'Song', artist_id='artist-one', video_type=None)
    elif population == 'listening':
        store.history.record_history_plays(account, 10 * 86400,
            [(first['identity_key'], 'Today')], source_timezone='UTC')
    elif population == 'collection':
        store.collection.cache_album_tracklist('collection', 'Collection', 'Artist', None, [],
            entries=[{'entry_id': first['id']}])
        album = store.collection.album_id('collection')
        with store.conn:
            store.conn.execute("INSERT INTO account_albums(account_id,album_id,source) VALUES(?,?,'test')",
                               (account, album))
    else:
        store.discovery.upsert_discovered_track(first['identity_key'], 'original', 'Song', 'Artist',
            None, None, None, None, None, 1)
    if independent:
        with store.artists.repository.transaction():
            for identity in ('outside-one', 'artist-one'):
                artist = store.artists.repository.provider_id('youtube', identity)
                store.artists.repository.add_provider(artist, 'musicbrainz', identity)

    # Earlier incomplete sources and matching-name artists outside both
    # populations must not displace any of the four eligible recording kinds.
    source = store.tracks.next_catalog_source_subject(100, retained_only=independent)
    assert source['id'] == first['id']
    artist = store.artists.next_groom_subject(100, independent_only=independent)
    assert artist['artist_id'] == store.artists.repository.provider_id('youtube', 'artist-one')
    assert catalog_source_grooming.run_one(store, 100, provider(youtube_video(
        artists=[{'name': 'Artist', 'id': 'artist-one'}])))
    assert store.tracks.repository.catalog_source_subject(first['id'])['video_type'] == ATV
    assert store.conn.execute("SELECT video_type FROM track_sources WHERE video_id='outside-one'").fetchone()[0] is None
    work = store.tracks.next_catalog_work_subject(100)
    assert work['recording_id'] == first['recording_id']


def test_unknown_availability_does_not_repeat_unproductive_watch_lookup(store):
    store.tracks.upsert_track('original', 'Song', 'Artist', 'Album', 200, None,
        video_type=ATV, artist_browse_id=ARTIST, album_browse_id='release-original', year='2001')
    row = youtube_video()
    row.pop('isAvailable')
    calls = []
    client = {1: SimpleNamespace(
        get_watch_playlist=lambda **kwargs: calls.append(kwargs) or {'tracks': [row]},
        get_album=lambda browse: {},
    )}
    # No useful watch field is missing, so even the initial lookup is redundant.
    assert not catalog_source_grooming.run_one(store, 100, client)
    assert not catalog_source_grooming.run_one(store, 101, client)
    assert not catalog_source_grooming.run_one(store, 3701, client)
    assert not calls


def test_repaired_video_type_does_not_leave_hourly_availability_requests(store):
    source = store.tracks.upsert_track('original', 'Song', 'Artist', 'Album', 200, None,
        artist_browse_id=ARTIST, album_browse_id='release-original')
    row = youtube_video()
    row.pop('isAvailable')
    calls = []
    client = {1: SimpleNamespace(get_watch_playlist=lambda **kwargs: calls.append(kwargs) or {'tracks': [row]})}
    assert catalog_source_grooming.run_one(store, 100, client)
    assert not catalog_source_grooming.run_one(store, 101, client)
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert not catalog_source_grooming.run_one(restarted, 3701, client)
    assert len(calls) == 1
    repaired = store.tracks.catalog_source_subject(source)
    assert repaired['video_type'] == ATV
    assert repaired['available'] is None

    # A cleared projection is restored from its retained YouTube selection.
    with store.conn.atomic():
        store.conn.execute('UPDATE track_sources SET video_type=NULL WHERE id=?', (source,))
    assert catalog_source_grooming.run_one(store, 7302, client)
    assert len(calls) == 1
    assert store.tracks.catalog_source_subject(source)['video_type'] == ATV


def test_retained_repair_does_not_fetch_for_remaining_unknown_availability(store):
    source = store.tracks.upsert_track('original', 'Song', 'Artist', 'Album', 200, None,
        video_type=ATV, album_browse_id='release-original')
    store.artists.observe(source, 'Artist', [{'name': 'Artist', 'id': ARTIST}], source='youtube', now=99)
    client = {1: SimpleNamespace(get_watch_playlist=lambda **kwargs: pytest.fail('No watch field remains missing'))}
    assert catalog_source_grooming.run_one(store, 100, client)
    repaired = store.tracks.catalog_source_subject(source)
    assert repaired['artist_browse_id'] == ARTIST
    assert repaired['available'] is None


def counted(watch, album=lambda browse: {}):
    calls = []

    def lookup(videoId, **kwargs):
        calls.append(videoId)
        return watch(videoId, **kwargs)

    return calls, {1: SimpleNamespace(get_watch_playlist=lookup, get_album=album)}


def not_found(videoId, **kwargs):
    raise HTTPError('https://music.youtube.com', 404, 'missing', None, None)


@pytest.mark.parametrize('answer', [
    lambda videoId, **_: {'tracks': [youtube_video(videoType=None)]},
    lambda videoId, **_: {'tracks': [youtube_video('another')]},
    lambda videoId, **_: {},
    lambda videoId, **_: None,
    not_found,
], ids=['field-not-supplied', 'video-not-included', 'empty', 'none', 'not-found'])
def test_complete_answer_is_not_requested_again_after_the_next_sweep_or_restart(store, answer):
    original = incomplete(store)
    # Isolate the source's own gaps from the separately recorded release year.
    store.tracks.retain_youtube_year(original['id'], 'original', '2001',
                                     album_browse_id='release-original', now=99)
    calls, client = counted(answer)
    assert catalog_source_grooming.run_one(store, 100, client)
    for now in (101, 3701, 7302):
        catalog_source_grooming.run_one(store, now, client)
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        catalog_source_grooming.run_one(restarted, 10902, client)
    assert calls == [original['video_id']]


@pytest.mark.parametrize('failure', [
    missing_watch_contents,
    lambda videoId, **_: {'tracks': 'unreadable'},
    lambda videoId, **_: {'tracks': ['unreadable']},
], ids=['unparseable', 'invalid-response', 'invalid-rows'])
def test_unreadable_answer_is_requested_again(store, failure):
    original = incomplete(store)
    calls, client = counted(failure)
    catalog_source_grooming.run_one(store, 100, client)
    for now in (101, 3701, 7302):
        catalog_source_grooming.run_one(store, now, client)
    assert calls.count(original['video_id']) > 1


def test_unfinished_release_lookup_does_not_mark_the_source_checked(store):
    original = incomplete(store, album=None)

    def unavailable(browse):
        raise IntegrationUnavailable('youtube_music', 'unavailable', 1000)

    calls, client = counted(lambda videoId, **_: {'tracks': [youtube_video(album=None)]}, unavailable)
    with pytest.raises(IntegrationUnavailable):
        catalog_source_grooming.run_one(store, 100, client)
    assert store.tracks.next_catalog_source_subject(101)['id'] == original['id']


def test_saved_proof_arriving_after_a_complete_answer_still_repairs_without_a_request(store):
    original = incomplete(store, artist=None)
    store.tracks.retain_youtube_year(original['id'], 'original', '2001',
                                     album_browse_id='release-original', now=99)
    calls, client = counted(lambda videoId, **_: {})
    catalog_source_grooming.run_one(store, 100, client)
    store.artists.observe(original['id'], 'Artist', [{'name': 'Artist', 'id': ARTIST}],
                          source='youtube', now=101)
    for now in (3701, 3702, 3703):
        catalog_source_grooming.run_one(store, now, client)
    assert store.tracks.catalog_source_subject(original['id'])['artist_browse_id'] == ARTIST
    assert calls == [original['video_id']]


def several_incomplete(store, *videos):
    for video in videos:
        entry = store.tracks.upsert_track(video, video, 'Artist', 'Album', 200, True,
            artist_browse_id=ARTIST, album_browse_id='release-original')
        store.tracks.retain_youtube_year(entry, video, '2001', album_browse_id='release-original', now=99)


def answer_for(videoId, **_):
    return {'tracks': [youtube_video(videoId)]}


def test_one_turn_repairs_several_sources_in_order(store, timed_turns):
    several_incomplete(store, 'first', 'second', 'third')
    calls, client = counted(answer_for)
    assert catalog_source_grooming.run_one(store, 100, client)
    assert calls == ['first', 'second', 'third']


def test_turn_starts_no_further_source_after_its_time_limit(store, timed_turns, monkeypatch):
    several_incomplete(store, 'first', 'second', 'third')
    clock = [0.0]
    monkeypatch.setattr(catalog_source_grooming, 'monotonic', lambda: clock[0])

    def slow(videoId, **_):
        clock[0] += catalog_source_grooming.TURN_SECONDS * .6
        return answer_for(videoId)

    calls, client = counted(slow)
    assert catalog_source_grooming.run_one(store, 100, client)
    assert calls == ['first', 'second']
    assert catalog_source_grooming.run_one(store, 101, client)
    assert calls == ['first', 'second', 'third']


def test_outage_ends_the_turn_after_completed_sources(store, timed_turns):
    several_incomplete(store, 'first', 'second', 'third')

    def watch(videoId, **_):
        if videoId != 'first':
            raise IntegrationUnavailable('youtube_music', 'unavailable', 1000)
        return answer_for(videoId)

    calls, client = counted(watch)
    assert catalog_source_grooming.run_one(store, 100, client)
    assert calls == ['first', 'second']
    assert store.tracks.next_catalog_source_subject(101)['video_id'] == 'second'


def release_failing_for_first(store):
    for video, release in (('first', 'release-bad'), ('second', 'release-ok')):
        entry = store.tracks.upsert_track(video, video, 'Artist', None, 200, True,
            artist_browse_id=ARTIST, album_browse_id=release)
        store.tracks.retain_youtube_year(entry, video, '2001', album_browse_id=release, now=99)
    calls = []

    def album(browse):
        calls.append(browse)
        if browse == 'release-bad':
            raise YTMusicServerError('Server returned something unexpected')
        return {'title': 'Album', 'tracks': [youtube_video('second')]}

    def watch(videoId, **_):
        release = 'release-bad' if videoId == 'first' else 'release-ok'
        return {'tracks': [youtube_video(videoId, album={'name': None, 'id': release})]}

    return calls, {1: SimpleNamespace(get_watch_playlist=watch, get_album=album)}


def checked(store, video):
    return store.conn.execute('SELECT metadata_checked_at FROM track_sources WHERE video_id=?',
                              (video,)).fetchone()[0]


def test_release_that_keeps_failing_does_not_hold_back_later_sources(store):
    calls, client = release_failing_for_first(store)
    for now in (100, 160):
        assert catalog_source_grooming.run_one(store, now, client)
    assert not catalog_source_grooming.run_one(store, 220, client)
    assert calls == ['release-bad', 'release-ok']
    assert store.tracks.catalog_source_subject(
        store.conn.execute("SELECT id FROM track_sources WHERE video_id='second'").fetchone()[0])['album'] == 'Album'
    assert checked(store, 'first') is None and checked(store, 'second') is not None


def test_failed_lookup_ends_the_turn_and_the_next_turn_continues(store, timed_turns):
    calls, client = release_failing_for_first(store)
    assert catalog_source_grooming.run_one(store, 100, client)
    assert calls == ['release-bad']
    assert catalog_source_grooming.run_one(store, 160, client)
    assert calls == ['release-bad', 'release-ok']
