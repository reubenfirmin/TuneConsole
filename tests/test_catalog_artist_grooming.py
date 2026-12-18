"""Artist names nominate candidates; complete credits and provider links decide."""
from contextlib import closing, nullcontext
import json
from yt_playlist.core import sqlite as sqlite3
from threading import Event, Thread
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from tests.store_fixture_support import file_consumer_store as store  # noqa: F401
from tests.test_catalog_song_versions import official, sweep, grouped
from yt_playlist.composition.store import Store
from yt_playlist.providers import artist_identity
from yt_playlist.rec import catalog_artist_grooming, catalog_work_grooming
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.repos import catalog_grooming, worker_settings
from yt_playlist.repos.artists import ArtistRepo


CHANNEL = 'UC' + 'A' * 22


def clients(channel=CHANNEL):
    return {1: SimpleNamespace(get_artist=lambda identity: {'name': 'Artist',
        'channelId': channel if identity == 'artist-one' else CHANNEL})}


def test_independent_sweep_checks_provider_only_after_matching_aliases(store, monkeypatch):
    official(store, 'one', 'First', artist_id='artist-one')
    official(store, 'two', 'Second', artist_id='artist-two')
    first = store.artists.repository.provider_id('youtube', 'artist-one')
    peer = store.artists.repository.provider_id('youtube', 'artist-two')
    with store.artists.repository.transaction():
        store.artists.repository.add_provider(peer, 'discogs', '123')

    statements = []
    with store.read_snapshot() as snapshot:
        monkeypatch.setattr(store, 'read_snapshot', lambda: nullcontext(snapshot))
        snapshot.store.conn.set_trace_callback(statements.append)
        try:
            subject = store.artists.next_groom_subject(100, independent_only=True)
        finally:
            snapshot.store.conn.set_trace_callback(None)
    assert subject['artist_id'] == first
    query, = [sql for sql in statements if 'SELECT DISTINCT a.id FROM artists a' in sql]
    plan = [row[-1] for row in store.conn.execute('EXPLAIN QUERY PLAN ' + query)]
    # SQLite 3.55 can put a scan of every other artist inside the provider
    # loop, even when every artist has a unique name.
    peer_lookup = next(i for i, step in enumerate(plan) if 'SEARCH peer ' in step)
    provider_lookup = next(i for i, step in enumerate(plan) if 'SEARCH available ' in step)
    assert peer_lookup < provider_lookup, plan
    assert 'artist_id=?' in plan[provider_lookup], plan


@pytest.mark.parametrize('kind', ['artist', 'work', 'batch'])
def test_catalog_investigation_reads_leave_the_serving_writer_available(store, monkeypatch, kind):
    official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    official(store, 'two', 'Song', artist_id='artist-two')
    acquired = Event()

    def probe(conn):
        assert conn is not store.conn

        def acquire():
            if store._lock.acquire(blocking=False):
                acquired.set()
                store._lock.release()

        thread = Thread(target=acquire)
        thread.start()
        thread.join(timeout=1)
        assert acquired.is_set()

    if kind == 'artist':
        original = ArtistRepo._groom_subject

        def subject(reader, identity):
            probe(reader.conn)
            return original(reader, identity)

        monkeypatch.setattr(ArtistRepo, '_groom_subject', subject)
        assert store.artists.next_groom_subject(100) is not None
    elif kind == 'work':
        original = catalog_grooming._work_subject

        def subject(conn, identity):
            probe(conn)
            return original(conn, identity)

        monkeypatch.setattr(catalog_grooming, '_work_subject', subject)
        assert store.tracks.next_catalog_work_subject(100) is not None
    else:
        original = catalog_grooming.prepare_batch

        def prepare(conn, now):
            probe(conn)
            return original(conn, now)

        monkeypatch.setattr(catalog_grooming, 'prepare_batch', prepare)
        store.tracks.groom_catalog_batch(100)
        assert acquired.is_set()


def test_shared_subscription_channel_reconciles_attributed_artists_and_versions(store):
    first = official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    second = official(store, 'two', 'Song', artist_id='artist-two')
    sweep(store)
    assert not grouped(store, first, second)
    assert not store.tracks.catalog_groom_due(101)
    original = [(row['id'], row['recording_id'], row['video_id']) for row in store.conn.execute(
        'SELECT id,recording_id,video_id FROM track_sources ORDER BY id')]
    assert catalog_artist_grooming.run_one(store, 100, clients())
    assert store.tracks.catalog_groom_due(101)
    assert store.artists.repository.provider_id('youtube', 'artist-one') == \
        store.artists.repository.provider_id('youtube', 'artist-two')
    from yt_playlist.repos.state_document_files import REDIRECTS
    retired = store.conn.execute('SELECT id FROM artists WHERE redirect_artist_id IS NOT NULL').fetchone()[0]
    redirect = REDIRECTS.read(store.conn, f'artist:{retired}')['source']
    proof = json.loads(redirect)
    assert proof['source'] == 'catalog_artist_identity'
    assert proof['shared_references'] == [['youtube_channel', CHANNEL]]
    assert {lookup['identity'] for artist in proof['artists'] for lookup in artist['lookups']} == {
        'artist-one', 'artist-two'}
    sweep(store)
    assert grouped(store, first, second)
    assert [(row['id'], row['recording_id'], row['video_id']) for row in store.conn.execute(
        'SELECT id,recording_id,video_id FROM track_sources ORDER BY id')] == original
    # Raw provider credits survive; only the current projection is reconciled.
    assert store.conn.execute("SELECT count(*) FROM artist_credit_observations WHERE source='youtube'").fetchone()[0] == 2


def test_matching_names_and_different_provider_channels_remain_unresolved(store):
    first = official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    second = official(store, 'two', 'Song', artist_id='artist-two')
    assert catalog_artist_grooming.run_one(store, 100, clients('UC' + 'B' * 22))
    sweep(store)
    assert not grouped(store, first, second)


def test_artist_investigation_keeps_progress_with_an_active_shared_reader(store):
    first = official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    second = official(store, 'two', 'Song', artist_id='artist-two')
    with closing(store.conn.execute('SELECT id FROM artists ORDER BY id')) as cursor:
        assert cursor.fetchone() is not None
        initial = store.artists.next_groom_subject(100)
        assert initial is not None
        assert catalog_artist_grooming.run_one(store, 101, clients())
    assert store.artists.repository.provider_id('youtube', 'artist-one') == \
        store.artists.repository.provider_id('youtube', 'artist-two')
    state = json.loads(worker_settings.read(store.conn, 'catalog_artist_identity_sweep'))
    assert state['cursor'] == initial['artist_id']
    sweep(store, 102)
    assert grouped(store, first, second)


def test_conflicting_independent_ids_prevent_channel_reconciliation(store, monkeypatch):
    first = official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    second = official(store, 'two', 'Song', artist_id='artist-two')
    with store.artists.repository.transaction():
        for identity, ref in (('artist-one', 'one'), ('artist-two', 'two')):
            artist = store.artists.repository.provider_id('youtube', identity)
            store.artists.repository.add_provider(artist, 'musicbrainz', ref)
    monkeypatch.setattr(artist_identity.musicbrainz, 'artist_details',
                        lambda ref, **_: {'id': ref, 'name': 'Artist', 'relations': []})
    catalog_artist_grooming.run_one(store, 100, clients())
    sweep(store)
    assert not grouped(store, first, second)


def test_provider_failure_keeps_artist_cursor_for_restart(store):
    official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    official(store, 'two', 'Song', artist_id='artist-two')
    def unavailable(identity):
        raise TimeoutError('provider unavailable')
    with pytest.raises(TimeoutError):
        catalog_artist_grooming.run_one(store, 100, {1: SimpleNamespace(get_artist=unavailable)})
    assert worker_settings.read(store.conn, 'catalog_artist_identity_sweep') is None
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert catalog_artist_grooming.run_one(restarted, 101, clients())


def test_unparseable_youtube_artist_does_not_stall_identity_sweep(store):
    first = official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    second = official(store, 'two', 'Song', artist_id='artist-two')
    subject = store.artists.next_groom_subject(100)
    client = clients()[1]

    def get_artist(identity):
        if identity == 'artist-one':
            raise KeyError('musicImmersiveHeaderRenderer')
        return {'name': 'Artist', 'channelId': CHANNEL}

    client.get_artist = get_artist
    assert catalog_artist_grooming.run_one(store, 100, {1: client})
    assert json.loads(worker_settings.read(store.conn, 'catalog_artist_identity_sweep')) == {
        'cursor': subject['artist_id']}
    sweep(store)
    assert not grouped(store, first, second)


@pytest.mark.parametrize('error', [KeyError('musicImmersiveHeaderRenderer'),
    KeyError('twoColumnBrowseResultsRenderer'),
    IndexError('empty artist header'), TypeError('invalid header'), ValueError('invalid response')])
def test_artist_parse_failure_advances_and_retries_after_restart(store, error, caplog):
    first = official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    second = official(store, 'two', 'Song', artist_id='artist-two')
    initial = store.artists.next_groom_subject(100)
    requested = []

    def get_artist(identity):
        requested.append(identity)
        if identity == 'artist-one':
            raise error
        return {'name': 'Artist', 'channelId': CHANNEL}

    broken = {1: SimpleNamespace(get_artist=get_artist)}
    assert catalog_artist_grooming.run_one(store, 100, broken)
    later = store.artists.next_groom_subject(100)
    assert later is not None and later['artist_id'] > initial['artist_id']
    assert catalog_artist_grooming.run_one(store, 100, broken)
    assert store.artists.next_groom_subject(100) is None
    assert set(requested) == {'artist-one', 'artist-two'}
    assert 'Unparseable YouTube artist response for artist-one' in caplog.text
    diagnostics = [record for record in caplog.records if record.name == artist_identity.__name__]
    assert diagnostics and all(record.exc_info is None for record in diagnostics)
    assert 'YouTubeMusicResponseError: YouTube Music response could not be read' in caplog.text
    sweep(store)
    assert not grouped(store, first, second)

    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert restarted.artists.next_groom_subject(3699) is None
        assert restarted.artists.next_groom_subject(3700) == initial
        assert catalog_artist_grooming.run_one(restarted, 3700, clients())
        sweep(restarted, 3700)
        assert grouped(restarted, first, second)


@pytest.mark.parametrize('data', [None, [], 'not an artist', {'name': 'Artist'},
    {'name': 'Artist', 'channelId': []}])
def test_invalid_youtube_artist_response_supplies_no_identity(data):
    youtube = SimpleNamespace(get_artist=lambda identity: data)
    assert artist_identity.lookup('youtube', 'artist-one', store=None, youtube=youtube) is None


def test_unparseable_youtube_artist_allows_independent_identity_proof(store, monkeypatch):
    other = 'UC' + 'B' * 22
    first = official(store, 'one', 'Song (Mixed)', artist_id=CHANNEL)
    second = official(store, 'two', 'Song', artist_id=other)
    artist = store.artists.repository.provider_id('youtube', CHANNEL)
    with store.artists.repository.transaction():
        store.artists.repository.add_provider(artist, 'discogs', '123')
    monkeypatch.setattr(artist_identity.discogs, 'artist_details', lambda identity, **kwargs:
        {'id': 123, 'name': 'Artist', 'urls': ['https://youtube.com/channel/' + other]})

    def get_artist(identity):
        raise KeyError('musicImmersiveHeaderRenderer')

    assert catalog_artist_grooming.run_one(store, 100, {1: SimpleNamespace(get_artist=get_artist)})
    sweep(store)
    assert grouped(store, first, second)


def test_absent_catalog_client_keeps_youtube_artist_evidence_due(store):
    first = official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    second = official(store, 'two', 'Song', artist_id='artist-two')
    assert not catalog_artist_grooming.run_one(store, 100, {})
    assert store.artists.next_groom_subject(100)['artist_id'] == \
        store.artists.repository.provider_id('youtube', 'artist-one')
    assert catalog_artist_grooming.run_one(store, 101, clients())
    sweep(store)
    assert grouped(store, first, second)


def test_absent_catalog_client_does_not_hide_later_independent_artist_proof(store, monkeypatch):
    first_channel = 'UC' + 'A' * 22
    second_channel = 'UC' + 'B' * 22
    for video, name, channel in (
        ('a-one', 'Alpha', 'alpha-one'), ('a-two', 'Alpha', 'alpha-two'),
        ('b-one', 'Beta', first_channel), ('b-two', 'Beta', second_channel),
    ):
        store.tracks.upsert_track(video, video, name, video, 200, True,
            video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id=channel,
            album_browse_id='release-' + video, library=True)
    beta = store.artists.repository.provider_id('youtube', first_channel)
    with store.artists.repository.transaction():
        store.artists.repository.add_provider(beta, 'discogs', '123')
    monkeypatch.setattr(artist_identity.discogs, 'artist_details', lambda identity, **kwargs:
        {'id': 123, 'name': 'Beta', 'urls': ['https://youtube.com/channel/' + second_channel]})
    assert store.artists.repository.provider_id('youtube', first_channel) != \
        store.artists.repository.provider_id('youtube', second_channel)
    blocked = store.artists.next_groom_subject(100)
    assert blocked['artist_id'] < beta

    # Alpha needs a missing catalog client. Beta's already-attributed Discogs
    # reference can independently establish its link during the same sweep.
    for now in (100, 101):
        catalog_artist_grooming.run_one(store, now, {})
    assert store.artists.repository.provider_id('youtube', first_channel) == \
        store.artists.repository.provider_id('youtube', second_channel)
    assert store.artists.next_groom_subject(102) == blocked


@pytest.mark.parametrize('failure', ['http', 'availability'])
def test_independent_provider_outage_does_not_hide_later_provider_proof(store, monkeypatch, failure):
    first_channel = 'UC' + 'C' * 22
    second_channel = 'UC' + 'D' * 22
    for video, name, channel in (
        ('a-one', 'Alpha', 'alpha-one'), ('a-two', 'Alpha', 'alpha-two'),
        ('b-one', 'Beta', first_channel), ('b-two', 'Beta', second_channel),
    ):
        store.tracks.upsert_track(video, video, name, video, 200, True,
            video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id=channel,
            album_browse_id='release-' + video, library=True)
    alpha = store.artists.repository.provider_id('youtube', 'alpha-one')
    beta = store.artists.repository.provider_id('youtube', first_channel)
    with store.artists.repository.transaction():
        store.artists.repository.add_provider(alpha, 'musicbrainz', 'provider-alpha')
        store.artists.repository.add_provider(beta, 'discogs', '123')

    unavailable = True
    requested = []

    def lookup(provider, identity, **kwargs):
        if provider == 'musicbrainz':
            requested.append(identity)
            if unavailable:
                if failure == 'http':
                    raise HTTPError('https://musicbrainz.org', 503, 'unavailable', None, None)
                raise IntegrationUnavailable('musicbrainz', 'unavailable', 1000)
            return {'provider': provider, 'identity': identity, 'name': 'Alpha',
                    'links': [['youtube', 'alpha-two']]}
        if provider == 'discogs':
            return {'provider': 'discogs', 'identity': identity, 'name': 'Beta',
                    'links': [['youtube', second_channel]]}
        return None

    monkeypatch.setattr(artist_identity, 'lookup', lookup)
    assert store.artists.next_groom_subject(100, independent_only=True)['artist_id'] == alpha
    connected = store.artists.next_groom_subject(100)
    # Each Alpha identity is investigated before Beta. All three ordinary
    # passes must progress without manually advancing either position.
    for now in (100, 101, 102):
        assert catalog_artist_grooming.run_one(store, now, {})
    assert store.artists.repository.provider_id('youtube', first_channel) == \
        store.artists.repository.provider_id('youtube', second_channel)
    assert store.artists.next_groom_subject(103) == connected
    assert store.artists.repository.provider_id('youtube', 'alpha-one') != \
        store.artists.repository.provider_id('youtube', 'alpha-two')
    assert store.artists.next_groom_subject(103, independent_only=True) is None

    # The next hourly sweep retries the failed identity after restart and can
    # reconcile it using the provider's now-available exact link.
    unavailable = False
    requested.clear()
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert catalog_artist_grooming.run_one(restarted, 3704, {})
        assert requested == ['provider-alpha']
        assert restarted.artists.repository.provider_id('youtube', 'alpha-one') == \
            restarted.artists.repository.provider_id('youtube', 'alpha-two')


@pytest.mark.parametrize('failure', ['http', 'availability'])
def test_connected_provider_outage_does_not_hide_later_provider_proof(store, monkeypatch, failure):
    first_channel = 'UC' + 'C' * 22
    second_channel = 'UC' + 'D' * 22
    for video, name, channel in (
        ('a-one', 'Alpha', 'alpha-one'), ('a-two', 'Alpha', 'alpha-two'),
        ('b-one', 'Beta', first_channel), ('b-two', 'Beta', second_channel),
    ):
        store.tracks.upsert_track(video, video, name, video, 200, True,
            video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id=channel,
            album_browse_id='release-' + video, library=True)
    alpha = store.artists.repository.provider_id('youtube', 'alpha-one')
    beta = store.artists.repository.provider_id('youtube', first_channel)
    with store.artists.repository.transaction():
        store.artists.repository.add_provider(alpha, 'musicbrainz', 'provider-alpha')
        store.artists.repository.add_provider(beta, 'discogs', '123')

    unavailable = True

    def lookup(provider, identity, **kwargs):
        if provider == 'musicbrainz':
            if unavailable:
                if failure == 'http':
                    raise HTTPError('https://musicbrainz.org', 503, 'unavailable', None, None)
                raise IntegrationUnavailable('musicbrainz', 'unavailable', 1000)
            return {'provider': provider, 'identity': identity, 'name': 'Alpha',
                    'links': [['youtube', 'alpha-two']]}
        if provider == 'discogs':
            return {'provider': provider, 'identity': identity, 'name': 'Beta',
                    'links': [['youtube', second_channel]]}
        return None

    monkeypatch.setattr(artist_identity, 'lookup', lookup)
    connected_clients = {1: SimpleNamespace(get_artist=lambda identity: {})}
    connected = store.artists.next_groom_subject(100)
    assert connected['artist_id'] == alpha
    for now in (100, 101, 102):
        assert catalog_artist_grooming.run_one(store, now, connected_clients)
    assert store.artists.repository.provider_id('youtube', first_channel) == \
        store.artists.repository.provider_id('youtube', second_channel)
    assert store.artists.repository.provider_id('youtube', 'alpha-one') != \
        store.artists.repository.provider_id('youtube', 'alpha-two')
    assert store.artists.next_groom_subject(103) == connected
    with pytest.raises((HTTPError, IntegrationUnavailable)):
        catalog_artist_grooming.run_one(store, 103, connected_clients)
    unavailable = False
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert restarted.artists.next_groom_subject(104) == connected
        assert catalog_artist_grooming.run_one(restarted, 104, connected_clients)
        assert restarted.artists.repository.provider_id('youtube', 'alpha-one') == \
            restarted.artists.repository.provider_id('youtube', 'alpha-two')


def test_independent_artist_position_survives_restart_without_delaying_youtube(store, monkeypatch):
    first = official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    second = official(store, 'two', 'Song', artist_id='artist-two')
    pending = store.artists.next_groom_subject(100)
    with store.artists.repository.transaction():
        store.artists.repository.add_provider(pending['artist_id'], 'discogs', '123')
    pending = store.artists.next_groom_subject(100)
    monkeypatch.setattr(artist_identity.discogs, 'artist_details', lambda identity, **kwargs:
        {'id': 123, 'name': 'Artist', 'urls': []})
    assert catalog_artist_grooming.run_one(store, 100, {})
    later = store.artists.next_groom_subject(101, independent_only=True)
    assert later['artist_id'] > pending['artist_id']
    assert not grouped(store, first, second)

    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert restarted.artists.next_groom_subject(101, independent_only=True) == later
        assert catalog_artist_grooming.run_one(restarted, 101, {})
        assert restarted.artists.next_groom_subject(102, independent_only=True) is None
        assert restarted.artists.next_groom_subject(103, independent_only=True) is None
        assert restarted.artists.next_groom_subject(103) == pending
        assert catalog_artist_grooming.run_one(restarted, 103, clients())
        sweep(restarted)
        assert grouped(restarted, first, second)


def test_artist_provider_outage_does_not_block_independent_channel_evidence(store, monkeypatch):
    first = official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    second = official(store, 'two', 'Song', artist_id='artist-two')
    artist = store.artists.repository.provider_id('youtube', 'artist-one')
    with store.artists.repository.transaction():
        store.artists.repository.add_provider(artist, 'musicbrainz', 'provider-one')

    lookup = artist_identity.lookup

    def intermittent(provider, identity, **kwargs):
        if provider == 'musicbrainz':
            raise HTTPError('https://musicbrainz.org', 503, 'unavailable', None, None)
        return lookup(provider, identity, **kwargs)

    monkeypatch.setattr(artist_identity, 'lookup', intermittent)
    assert catalog_artist_grooming.run_one(store, 100, clients())
    assert store.artists.repository.provider_id('youtube', 'artist-one') == \
        store.artists.repository.provider_id('youtube', 'artist-two')
    sweep(store)
    assert grouped(store, first, second)


def test_artist_http_outage_without_proof_retains_cursor_across_restart(store, monkeypatch):
    first = official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    second = official(store, 'two', 'Song', artist_id='artist-two')
    pending = store.artists.next_groom_subject(100)
    checkpoint = worker_settings.read(store.conn, 'catalog_artist_identity_sweep')
    lookup = artist_identity.lookup
    requested = []

    def unavailable(provider, identity, **kwargs):
        requested.append((provider, identity))
        raise HTTPError('https://music.youtube.com', 503, 'unavailable', None, None)

    monkeypatch.setattr(artist_identity, 'lookup', unavailable)
    with pytest.raises(HTTPError) as failure:
        catalog_artist_grooming.run_one(store, 100, clients())
    assert failure.value.code == 503
    assert set(requested) == {('youtube', 'artist-one'), ('youtube', 'artist-two')}
    after = json.loads(worker_settings.read(store.conn, 'catalog_artist_identity_sweep'))
    before = json.loads(checkpoint or '{}')
    assert {key: after.get(key) for key in ('cursor', 'next_at')} == \
        {key: before.get(key) for key in ('cursor', 'next_at')}
    assert after['independent_next_at'] == 3700
    assert store.artists.next_groom_subject(101) == pending
    assert not grouped(store, first, second)

    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert restarted.artists.next_groom_subject(101) == pending
        monkeypatch.setattr(artist_identity, 'lookup', lookup)
        assert catalog_artist_grooming.run_one(restarted, 101, clients())
        sweep(restarted)
        assert grouped(restarted, first, second)


def test_provider_backed_credit_supports_versions_without_scalar_youtube_ids(store):
    first = official(store, 'one', 'Song (Mixed)')
    second = official(store, 'two', 'Song')
    artist = store.artists.repository.provider_id('youtube', 'artist')
    with store.conn.atomic():
        store.artists.repository.add_provider(artist, 'discogs', '123')
        store.conn.execute('UPDATE track_sources SET artist_browse_id=NULL')
        store.conn.execute("DELETE FROM artist_provider_ids WHERE provider='youtube'")
    sweep(store)
    assert grouped(store, first, second)


def test_unidentified_matching_name_does_not_establish_version_identity(store):
    first = official(store, 'one', 'Song (Mixed)', artist_id='identified-artist')
    second = official(store, 'two', 'Song', artist_id=None)
    sweep(store)
    assert not grouped(store, first, second)


def test_unidentified_video_stays_separate_without_suppressing_supported_versions(store):
    first = official(store, 'one', 'Song (Mixed)', artist_id='identified-artist')
    second = official(store, 'two', 'Song', artist_id='identified-artist')
    unidentified = official(store, 'unknown', 'Song (Unmixed)', artist_id=None)
    sweep(store)
    assert grouped(store, first, second)
    assert not grouped(store, first, unidentified)
    assert not grouped(store, second, unidentified)


@pytest.mark.parametrize('paired_homonym', [False, True])
def test_identified_homonym_does_not_suppress_supported_versions(store, paired_homonym):
    first = official(store, 'one', 'Song (Mixed)', artist_id='actual-artist')
    second = official(store, 'two', 'Song', artist_id='actual-artist')
    homonym = official(store, 'three', 'Song (Unmixed)', artist_id='other-artist')
    peer = official(store, 'four', 'Song', artist_id='other-artist') if paired_homonym else None
    identities = [tuple(row) for row in store.conn.execute('SELECT * FROM artist_provider_ids ORDER BY provider,provider_id')]
    redirects = [tuple(row) for row in store.conn.execute('SELECT id,redirect_artist_id FROM artists ORDER BY id')]
    sweep(store)
    assert grouped(store, first, second)
    assert not grouped(store, first, homonym)
    assert not grouped(store, second, homonym)
    if peer:
        assert grouped(store, homonym, peer)
        assert not grouped(store, first, peer)
        assert not grouped(store, second, peer)
    assert [tuple(row) for row in store.conn.execute('SELECT * FROM artist_provider_ids ORDER BY provider,provider_id')] == identities
    assert [tuple(row) for row in store.conn.execute('SELECT id,redirect_artist_id FROM artists ORDER BY id')] == redirects
    assert not store.conn.execute('SELECT 1 FROM recordings WHERE redirect_recording_id IS NOT NULL').fetchone()


@pytest.mark.parametrize('url', ['https://youtube.com.evil/channel/' + CHANNEL,
    'https://youtube.com/@Artist', 'https://discogs.com/artist/name',
    'https://musicbrainz.org/artist/not-an-id', 'https://youtube.com:bad/channel/' + CHANNEL])
def test_unattributed_urls_cannot_identify_an_artist(url):
    assert artist_identity.external_reference(url) is None


def test_only_exact_provider_entity_links_supply_identity():
    assert artist_identity.external_reference('https://www.youtube.com/channel/' + CHANNEL) == ('youtube', CHANNEL)
    assert artist_identity.external_reference('https://www.discogs.com/artist/123-Artist') == ('discogs', '123')


def collaboration(store, video, title, *, first='first', second='second', scalar='first', display='First & Second'):
    entry = store.tracks.upsert_track(video, title, display, video, 200, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id=scalar, album_browse_id='release-' + video,
        credits=[{'name': 'First', 'id': first}, {'name': 'Second', 'id': second}], library=True)
    return store.tracks.catalog_subject(entry)


def test_scalar_id_can_identify_either_collaborator_and_other_credit_can_omit_id(store):
    first = collaboration(store, 'one', 'Song (Mixed)')
    second = collaboration(store, 'two', 'Song', scalar='second')
    # A later response can omit a raw ID without losing the identity already
    # established for this exact video. No other video's name supplies it.
    store.artists.observe(second['id'], 'First & Second',
        [{'name': 'First', 'id': None}, {'name': 'Second', 'id': 'second'}], now=99)
    sweep(store)
    assert grouped(store, first, second)
    # Matching the established full credit does not merge artist identities.
    assert not store.conn.execute('SELECT 1 FROM artists WHERE redirect_artist_id IS NOT NULL').fetchone()


def test_shared_collaborator_cannot_identify_an_unidentified_performer_by_name(store):
    first = collaboration(store, 'one', 'Song (Mixed)')
    second = collaboration(store, 'two', 'Song', first=None, scalar='second')
    sweep(store)
    assert not grouped(store, first, second)


def test_shared_collaborator_does_not_prove_the_other_performers_identity(store):
    first = collaboration(store, 'one', 'Song (Mixed)')
    second = collaboration(store, 'two', 'Song', first='another-first', scalar='second')
    sweep(store)
    assert not grouped(store, first, second)


def test_later_shortened_source_credits_cannot_erase_known_collaborators(store):
    first = collaboration(store, 'one', 'Song (Mixed)')
    second = collaboration(store, 'two', 'Song', second='third')
    for video, title in [('one', 'Song (Mixed)'), ('two', 'Song')]:
        store.tracks.upsert_track(video, title, 'First & Second', video, 200, True,
            video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='first',
            album_browse_id='release-' + video,
            credits=[{'name': 'First', 'id': 'first'}], library=True)
    sweep(store)
    assert not grouped(store, first, second)


@pytest.mark.parametrize('provider,credit', [
    ('deezer', [{'name': 'Artist', 'id': 'main'}, {'name': 'Remixer', 'id': 'remixer'}]),
    ('discogs', [{'name': 'One', 'id': 'one'}, {'name': 'Two', 'id': 'two'}]),
])
def test_enriched_display_credit_does_not_replace_exact_youtube_performing_credit(store, provider, credit):
    first = official(store, 'one', 'Song (Mixed)')
    second = official(store, 'two', 'Song')
    store.artists.observe(first['id'], ' & '.join(member['name'] for member in credit), credit,
                          source=provider, now=99)
    selected = [tuple(row) for row in store.conn.execute(
        'SELECT entry_id,position,artist_id,credit,source FROM entry_artists ORDER BY entry_id,position')]
    assert len(store.artists.track_credits(first['id'])) == 2
    bindings = [tuple(row) for row in store.conn.execute(
        'SELECT * FROM artist_provider_ids ORDER BY provider,provider_id')]
    sweep(store)
    assert grouped(store, first, second)
    assert [tuple(row) for row in store.conn.execute(
        'SELECT entry_id,position,artist_id,credit,source FROM entry_artists ORDER BY entry_id,position')] == selected
    assert [tuple(row) for row in store.conn.execute(
        'SELECT * FROM artist_provider_ids ORDER BY provider,provider_id')] == bindings
    assert not store.conn.execute('SELECT 1 FROM artists WHERE redirect_artist_id IS NOT NULL').fetchone()


def test_enriched_matching_display_cannot_hide_conflicting_youtube_collaborators(store):
    first = collaboration(store, 'one', 'Song (Mixed)')
    second = collaboration(store, 'two', 'Song', second='third')
    for source in (first, second):
        store.artists.observe(source['id'], 'First', [{'name': 'First', 'id': 'first-enriched'}],
                              source='deezer', now=99)
    sweep(store)
    assert not grouped(store, first, second)


@pytest.mark.parametrize('same_performers', [True, False])
def test_retained_complete_credit_controls_versions_after_restart(store, monkeypatch, same_performers):
    monkeypatch.setattr(catalog_grooming, 'BATCH_SIZE', 1)
    first = collaboration(store, 'one', 'Song (Mixed)')
    second = collaboration(store, 'two', 'Song', second='second' if same_performers else 'third')
    identities = [tuple(row) for row in store.conn.execute(
        'SELECT * FROM artist_provider_ids ORDER BY provider,provider_id')]
    for video, title in [('one', 'Song (Mixed)'), ('two', 'Song')]:
        store.tracks.upsert_track(video, title, 'First & Second', video, 200, True,
            video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='first',
            album_browse_id='release-' + video,
            credits=[{'name': 'First', 'id': 'first'}], library=True)
    assert [len(store.artists.track_credits(source['id'])) for source in (first, second)] == [1, 1]
    assert store.conn.execute("SELECT count(*) FROM artist_credit_observations WHERE source='youtube'").fetchone()[0] == 4
    store.tracks.groom_catalog_batch(100)
    restarted = Store(store._db_path)
    with closing(restarted.conn):
        restarted.init_schema()
        sweep(restarted)
        assert grouped(restarted, first, second) == same_performers
        assert [tuple(row) for row in restarted.conn.execute(
            'SELECT * FROM artist_provider_ids ORDER BY provider,provider_id')] == identities
        assert not restarted.conn.execute('SELECT 1 FROM artists WHERE redirect_artist_id IS NOT NULL').fetchone()


def test_conflicting_retained_credits_cannot_be_combined_into_an_invented_collaboration(store):
    first = collaboration(store, 'one', 'Song (Mixed)')
    second = collaboration(store, 'two', 'Song')
    sweep(store)
    assert grouped(store, first, second)
    # Both videos acquire the same contradictory full-credit history. Matching
    # the latest credit or unioning the history would link an unsupported pair.
    collaboration(store, 'one', 'Song (Mixed)', second='third')
    collaboration(store, 'two', 'Song', second='third')
    sweep(store, 100 + catalog_grooming.REVISIT_SECONDS)
    assert not grouped(store, first, second)


def test_older_complete_credit_cannot_hide_a_current_unidentified_contributor(store):
    first = official(store, 'one', 'Song (Mixed)', artist_id='first')
    second = official(store, 'two', 'Song', artist_id='first')
    store.tracks.upsert_track('two', 'Song', 'Artist & Unknown', 'two', 200, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='first',
        album_browse_id='release-two',
        credits=[{'name': 'Artist', 'id': 'first'}, {'name': 'Unknown'}], library=True)
    sweep(store)
    assert not grouped(store, first, second)


def test_shortened_credit_cannot_hide_a_retained_unidentified_contributor(store):
    first = official(store, 'one', 'Song (Mixed)', artist_id='first')
    second = collaboration(store, 'two', 'Song', second=None)
    store.tracks.upsert_track('two', 'Song', 'First & Second', 'two', 200, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='first',
        album_browse_id='release-two', credits=[{'name': 'First', 'id': 'first'}], library=True)
    sweep(store)
    assert not grouped(store, first, second)


def test_full_performing_credit_is_independent_of_display_order(store):
    first = collaboration(store, 'one', 'Song (Mixed)')
    entry = store.tracks.upsert_track('two', 'Song', 'Second & First', 'two', 200, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='second', album_browse_id='release-two',
        credits=[{'name': 'Second', 'id': 'second'}, {'name': 'First', 'id': 'first'}], library=True)
    sweep(store)
    assert grouped(store, first, store.tracks.catalog_subject(entry))


@pytest.mark.parametrize('same_credit', [True, False])
def test_full_credit_can_identify_two_distinct_performers_with_same_name(store, same_credit):
    def entry(video, title, second='second-alex'):
        source = store.tracks.upsert_track(video, title, 'Alex & Alex', video, 200, True,
            video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='first-alex',
            album_browse_id='release-' + video,
            credits=[{'name': 'Alex', 'id': 'first-alex'},
                     {'name': 'Alex', 'id': second}], library=True)
        return store.tracks.catalog_subject(source)

    mixed = entry('one', 'Song (Mixed)')
    original = entry('two', 'Song', second='second-alex' if same_credit else 'third-alex')
    assert len({row['artist_id'] for row in store.artists.track_credits(mixed['id'])}) == 2
    assert len({row['artist_id'] for row in store.artists.track_credits(original['id'])}) == 2
    identities = [tuple(row) for row in store.conn.execute('SELECT * FROM artist_provider_ids ORDER BY provider,provider_id')]
    redirects = [tuple(row) for row in store.conn.execute('SELECT id,redirect_artist_id FROM artists ORDER BY id')]
    sweep(store)
    assert grouped(store, mixed, original) == same_credit
    assert [tuple(row) for row in store.conn.execute('SELECT * FROM artist_provider_ids ORDER BY provider,provider_id')] == identities
    assert [tuple(row) for row in store.conn.execute('SELECT id,redirect_artist_id FROM artists ORDER BY id')] == redirects
    assert mixed['recording_id'] != original['recording_id']


def test_corroborated_artist_spelling_variants_can_link_versions(store):
    first = official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    entry = store.tracks.upsert_track('two', 'Song', 'A.r.t.i.s.t.', 'two', 200, True,
        video_type='MUSIC_VIDEO_TYPE_ATV', artist_browse_id='artist-two', album_browse_id='release-two', library=True)
    second = store.tracks.catalog_subject(entry)
    assert catalog_artist_grooming.run_one(store, 100, clients())
    sweep(store)
    assert grouped(store, first, second)


def test_name_only_reconciliation_request_cannot_merge_identified_artists(store):
    official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    official(store, 'two', 'Song', artist_id='artist-two')
    subject = store.artists.next_groom_subject(100)
    redirects = [tuple(row) for row in store.conn.execute('SELECT id,redirect_artist_id FROM artists')]
    first, second = [artist['id'] for artist in subject['artists']]
    assert not store.artists.reconcile_provider_identities(subject, first, second, {}, now=100)
    assert [tuple(row) for row in store.conn.execute('SELECT id,redirect_artist_id FROM artists')] == redirects


def test_provider_identity_changes_during_lookup_are_reexamined(store, monkeypatch):
    official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    official(store, 'two', 'Song', artist_id='artist-two')
    redirects = [tuple(row) for row in store.conn.execute('SELECT id,redirect_artist_id FROM artists WHERE redirect_artist_id IS NOT NULL')]
    lookup = artist_identity.lookup
    changed = False
    def changing(provider, identity, **kwargs):
        nonlocal changed
        if not changed:
            changed = True
            store.artists.ensure_artist('Artist', provider='youtube', provider_id='third-identity')
        return lookup(provider, identity, **kwargs)
    monkeypatch.setattr(artist_identity, 'lookup', changing)
    assert catalog_artist_grooming.run_one(store, 100, clients())
    assert worker_settings.read(store.conn, 'catalog_artist_identity_sweep') is None
    assert [tuple(row) for row in store.conn.execute('SELECT id,redirect_artist_id FROM artists WHERE redirect_artist_id IS NOT NULL')] == redirects


@pytest.mark.parametrize('error', [RuntimeError('interrupted reconciliation'),
                                 sqlite3.OperationalError('disk I/O error')])
def test_failed_reconciliation_rolls_back_provider_moves_and_cursor(store, monkeypatch, error):
    official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    official(store, 'two', 'Song', artist_id='artist-two')
    original = [tuple(row) for row in store.conn.execute('SELECT * FROM artist_provider_ids ORDER BY 1,2')]
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(store.artists.repository, 'reconcile_identity', fail)
    with pytest.raises(type(error), match=str(error)):
        catalog_artist_grooming.run_one(store, 100, clients())
    assert [tuple(row) for row in store.conn.execute('SELECT * FROM artist_provider_ids ORDER BY 1,2')] == original
    assert worker_settings.read(store.conn, 'catalog_artist_identity_sweep') is None


def test_direct_discogs_artist_link_can_reconcile_without_connected_youtube(store, monkeypatch):
    other = 'UC' + 'B' * 22
    first = official(store, 'one', 'Song (Mixed)', artist_id=CHANNEL)
    second = official(store, 'two', 'Song', artist_id=other)
    artist = store.artists.repository.provider_id('youtube', CHANNEL)
    with store.artists.repository.transaction():
        store.artists.repository.add_provider(artist, 'discogs', '123')
    monkeypatch.setattr(artist_identity.discogs, 'artist_details', lambda identity, **kwargs:
        {'id': 123, 'name': 'Artist', 'urls': ['https://youtube.com/channel/' + other]})
    assert catalog_artist_grooming.run_one(store, 100, {})
    sweep(store)
    assert grouped(store, first, second)


def test_musicbrainz_ended_urls_and_wrong_entity_response_supply_no_identity(monkeypatch):
    identity = '8ab9a62f-b8e6-4719-8e0a-0f9ea94b1955'
    monkeypatch.setattr(artist_identity.musicbrainz, 'artist_details', lambda identity, **kwargs:
        {'id': identity, 'name': 'Artist', 'relations': [
            {'ended': True, 'url': {'resource': 'https://discogs.com/artist/123'}},
            {'ended': False, 'url': {'resource': 'https://discogs.com/artist/456'}}]})
    assert artist_identity.lookup('musicbrainz', identity, store=None)['links'] == [['discogs', '456']]
    monkeypatch.setattr(artist_identity.discogs, 'artist_details', lambda identity, **kwargs:
        {'id': 999, 'name': 'Artist', 'urls': ['https://youtube.com/channel/' + CHANNEL]})
    assert artist_identity.lookup('discogs', '123', store=None) is None


def test_work_provider_outage_does_not_block_independent_artist_evidence(store, monkeypatch):
    official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    official(store, 'two', 'Song', artist_id='artist-two')
    def unavailable(*args, **kwargs):
        raise IntegrationUnavailable('musicbrainz', 'unavailable', 1000)
    monkeypatch.setattr(catalog_work_grooming, '_run_work_one', unavailable)
    connected = clients()
    # The source-year pass also uses this connected client. Complete empty
    # responses leave that evidence unresolved while artist work proceeds.
    connected[1].get_watch_playlist = lambda **kwargs: {}
    connected[1].get_album = lambda browse: {}
    connected[1].get_song = lambda video: {}
    assert catalog_work_grooming.run_one(store, 100, clients=lambda: connected)
    assert store.artists.repository.provider_id('youtube', 'artist-one') == \
        store.artists.repository.provider_id('youtube', 'artist-two')


def test_source_watch_outage_does_not_block_independent_artist_evidence(store):
    official(store, 'one', 'Song (Mixed)', artist_id='artist-one')
    official(store, 'two', 'Song', artist_id='artist-two')
    store.tracks.upsert_track('source-without-type', 'Other song', 'Other artist',
        'Other album', 200, None, artist_browse_id='other-artist',
        album_browse_id='other-release', library=True)

    def unavailable(**kwargs):
        raise HTTPError('https://music.youtube.com', 503, 'unavailable', None, None)

    client = clients()[1]
    client.get_watch_playlist = unavailable
    client.get_song = lambda video: {}
    source = store.tracks.next_catalog_source_subject(100)
    assert catalog_work_grooming.run_one(store, 100, clients=lambda: {1: client})
    assert store.artists.repository.provider_id('youtube', 'artist-one') == \
        store.artists.repository.provider_id('youtube', 'artist-two')
    assert store.tracks.next_catalog_source_subject(101)['id'] == source['id']


def test_source_watch_outage_without_independent_work_is_reported_for_retry(store, monkeypatch):
    store.tracks.upsert_track('incomplete', 'Song', 'Artist', 'Album', 200, None,
        artist_browse_id='artist', album_browse_id='release', library=True)
    source = store.tracks.next_catalog_source_subject(100)

    def unavailable(**kwargs):
        raise HTTPError('https://music.youtube.com', 503, 'unavailable', None, None)

    client = clients()[1]
    client.get_watch_playlist = unavailable
    monkeypatch.setattr(catalog_work_grooming, '_run_work_one', lambda *args, **kwargs: False)
    with pytest.raises(HTTPError) as failure:
        catalog_work_grooming.run_one(store, 100, clients=lambda: {1: client})
    assert failure.value.code == 503
    assert store.tracks.next_catalog_source_subject(101)['id'] == source['id']


@pytest.mark.parametrize('source', ['matching name', '{}', '{"source":"catalog_artist_identity"}',
    '{"source":"catalog_artist_identity","shared_references":[],"artists":[{},{}]}'])
def test_database_rejects_identified_redirect_without_retained_provider_proof(store, source):
    previous = store.artists.ensure_artist('Artist', provider='youtube', provider_id='one')
    target = store.artists.ensure_artist('Artist', provider='youtube', provider_id='two')
    with store.conn.atomic():
        store.conn.execute('DELETE FROM artist_provider_ids WHERE artist_id=?', (previous,))
        with pytest.raises(sqlite3.IntegrityError, match='identity evidence'):
            from yt_playlist.repos.artist_catalog import redirect
            redirect(store.conn, previous, target, source, 1)
