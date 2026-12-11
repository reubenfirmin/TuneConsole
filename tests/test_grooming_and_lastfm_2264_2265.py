"""Focused regression checks for #2264 (catalog grooming) and #2265 (Last.fm 403 backoff)."""
from contextlib import closing
import gc
import logging
from types import SimpleNamespace
import urllib.error

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.integrations.base import Availability, IntegrationUnavailable
from yt_playlist.integrations.lastfm import LastFmIAO
from yt_playlist.integrations.musicbrainz import MusicBrainzIAO
from yt_playlist.providers import artist_identity, lastfm as lastfm_provider, musicbrainz
from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming, catalog_work_grooming


def test_2264_private_upload_release_and_artist_ids_are_skipped(store, caplog):
    owned_release = 'FEmusic_library_privately_owned_release_detailb_po_abc123'
    owned_artist = 'FEmusic_library_privately_owned_artist_detaila_po_xyz789'

    entry = store.tracks.upsert_track(
        'priv-vid', 'Uploaded Song', 'Uploaded Artist', None, 200, True,
        artist_browse_id=owned_artist, album_browse_id=owned_release,
        video_type='MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK', created_at=10,
    )
    get_album_calls = []
    get_artist_calls = []
    client = SimpleNamespace(
        get_watch_playlist=lambda videoId, **kw: {'tracks': []},
        get_album=lambda browse_id: get_album_calls.append(browse_id) or {},
        get_artist=lambda browse_id: get_artist_calls.append(browse_id) or {},
    )
    with caplog.at_level(logging.WARNING):
        catalog_source_grooming.run_one(store, 100, {1: client})
        # Second pass (including year_only) must not select or query the private-upload release.
        assert not catalog_source_grooming.run_one(store, 101, {1: client})
        assert artist_identity.lookup('youtube', owned_artist, store=store, youtube=client) is None

    assert get_album_calls == []
    assert get_artist_calls == []
    assert store.conn.execute('SELECT metadata_checked_at FROM track_sources WHERE id=?', (entry,)).fetchone()[0] == 100
    assert not any('FEmusic_library_privately_owned_' in r.getMessage() for r in caplog.records)


def test_2264_musicbrainz_outage_stops_work_churn_and_connected_artist_youtube_loop(store, tmp_path, monkeypatch, caplog):
    now = 5000.0
    store.tracks.upsert_track('v1', 'Track One', 'Shared Name', 'Album', 200, True,
                              artist_browse_id='artist-one', created_at=10)
    store.tracks.upsert_track('v2', 'Track One (Remix)', 'Shared Name', 'Album', 200, True,
                              artist_browse_id='artist-two', created_at=11)
    a1 = store.artists.repository.provider_id('youtube', 'artist-one')
    with store.artists.repository.transaction():
        store.artists.repository.add_provider(a1, 'musicbrainz', '11111111-1111-1111-1111-111111111111')

    # Put MusicBrainz in active host outage cooldown on this store with a matching IAO clock.
    store.enrichment_state.defer_integration('musicbrainz', now=now, retry_after=now + 300.0,
                                             error='MusicBrainz HTTP 503')
    mb_iao = MusicBrainzIAO(now_fn=lambda: now, monotonic_fn=lambda: now)
    monkeypatch.setattr(musicbrainz, '_iao', mb_iao)
    youtube_artist_calls = []
    client = SimpleNamespace(
        get_artist=lambda browse_id: youtube_artist_calls.append(browse_id) or {'name': 'Shared Name'},
    )
    with caplog.at_level(logging.WARNING):
        with pytest.raises(IntegrationUnavailable) as exc_info:
            catalog_work_grooming._run_work_one(store, now, clients=lambda: {1: client})
        assert exc_info.value.provider == 'musicbrainz'
        assert exc_info.value.outage is True
        assert exc_info.value.deferred is True

        # First artist turn tries YouTube once per provider on the subject, hits MB cooldown, remembers deferral.
        with pytest.raises(IntegrationUnavailable):
            catalog_artist_grooming.run_one(store, now, {1: client})
        first_count = len(youtube_artist_calls)
        assert first_count >= 1
        # Subsequent turns during the same cooldown must NOT hammer youtube.get_artist again.
        with pytest.raises(IntegrationUnavailable):
            catalog_artist_grooming.run_one(store, now + 5.0, {1: client})
        with pytest.raises(IntegrationUnavailable):
            catalog_artist_grooming.run_one(store, now + 10.0, {1: client})

    assert len(youtube_artist_calls) == first_count
    assert not any('Composition lookup deferred' in r.getMessage() for r in caplog.records)

    # Provider changes on the same store invalidate the cached deferral key.
    store.artists.ensure_artist('Shared Name', provider='youtube', provider_id='artist-three')
    with pytest.raises(IntegrationUnavailable):
        catalog_artist_grooming.run_one(store, now + 15.0, {1: client})
    assert len(youtube_artist_calls) > first_count

    # A separate Store instance must not inherit deferrals or cooldowns from the first store.
    other = Store(tmp_path / 'isolated.db')
    with closing(other.conn):
        other.init_schema()
        other.tracks.upsert_track('o1', 'Other One', 'Shared Name', 'Album', 200, True,
                                  artist_browse_id='other-one', created_at=10)
        other.tracks.upsert_track('o2', 'Other One (Remix)', 'Shared Name', 'Album', 200, True,
                                  artist_browse_id='other-two', created_at=11)
        other_calls = []
        other_client = SimpleNamespace(
            get_artist=lambda browse_id: other_calls.append(browse_id) or {'name': 'Shared Name'},
        )
        assert catalog_artist_grooming.run_one(other, 100.0, {1: other_client})
        assert other_calls == ['other-one', 'other-two']
        # A tripped global _availability with a mismatched wall-clock timestamp must not break
        # _run_work_one when mocked/local recording lookups handle the subject.
        monkeypatch.setattr(mb_iao, '_availability', Availability(9999999999.0, 'MusicBrainz URLError'))
        monkeypatch.setattr(catalog_work_grooming.musicbrainz, 'recording_candidates', lambda *a, **kw: [])
        assert catalog_work_grooming._run_work_one(other, 30.0, clients=lambda: {})
        assert catalog_work_grooming._run_work_one(other, 31.0, clients=lambda: {})
        assert not catalog_work_grooming._run_work_one(other, 32.0, clients=lambda: {})


def test_2264_connected_artist_deferrals_release_with_store_lifetime(tmp_path):
    now = 5000.0
    transient = Store(tmp_path / 'transient.db')
    try:
        transient.init_schema()
        transient.tracks.upsert_track('v1', 'Track One', 'Shared Name', 'Album', 200, True,
                                      artist_browse_id='artist-one', created_at=10)
        transient.tracks.upsert_track('v2', 'Track Two', 'Shared Name', 'Album', 200, True,
                                      artist_browse_id='artist-two', created_at=11)
        a1 = transient.artists.repository.provider_id('youtube', 'artist-one')
        with transient.artists.repository.transaction():
            transient.artists.repository.add_provider(a1, 'musicbrainz', '11111111-1111-1111-1111-111111111111')
        transient.enrichment_state.defer_integration('musicbrainz', now=now, retry_after=now + 300.0,
                                                     error='MusicBrainz HTTP 503')
        client = SimpleNamespace(get_artist=lambda browse_id: {'name': 'Shared Name'})
        with pytest.raises(IntegrationUnavailable):
            catalog_artist_grooming.run_one(transient, now, {1: client})
        assert transient in catalog_artist_grooming._CONNECTED_DEFERRALS
    finally:
        transient.conn.close()
    del transient
    gc.collect()
    assert len(catalog_artist_grooming._CONNECTED_DEFERRALS) == 0


def test_2265_lastfm_http_403_backs_off_exponentially_and_suppresses_deferred_warnings(monkeypatch, caplog):
    clock = [1000.0]
    calls = []

    def fail_403(request, timeout=None):
        calls.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 403, 'Forbidden', {}, None)

    iao = LastFmIAO(now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0], open_fn=fail_403)
    # 1st 403 -> +30s
    with pytest.raises(IntegrationUnavailable) as first:
        iao.get({'method': 'artist.gettoptags', 'artist': 'Artist A', 'api_key': 'bad-key', 'format': 'json'})
    assert first.value.outage is False
    assert first.value.deferred is False
    assert first.value.retry_at == pytest.approx(1030.0)
    assert iao.availability('api').ready(clock[0])

    # Locally deferred during cooldown -> deferred=True, no extra network call.
    with pytest.raises(IntegrationUnavailable) as deferred:
        iao.get({'method': 'artist.gettoptags', 'artist': 'Artist B', 'api_key': 'bad-key', 'format': 'json'})
    assert deferred.value.deferred is True
    assert len(calls) == 1

    # 2nd 403 after 30s -> +60s; 3rd -> +120s.
    clock[0] = 1031.0
    with pytest.raises(IntegrationUnavailable) as second:
        iao.get({'method': 'artist.gettoptags', 'artist': 'Artist A', 'api_key': 'bad-key', 'format': 'json'})
    assert second.value.retry_at == pytest.approx(1091.0)

    clock[0] = 1092.0
    with pytest.raises(IntegrationUnavailable) as third:
        iao.get({'method': 'artist.gettoptags', 'artist': 'Artist A', 'api_key': 'bad-key', 'format': 'json'})
    assert third.value.retry_at == pytest.approx(1212.0)
    assert len(calls) == 3

    # Batch caller using provider emits 1 WARNING for the fresh failure and 0 WARNINGs for deferred items.
    clock[0] = 2000.0
    monkeypatch.setattr(lastfm_provider, '_iao', LastFmIAO(
        now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0], open_fn=fail_403))
    with caplog.at_level(logging.WARNING, logger='yt_playlist.providers.lastfm'):
        for artist in ('Rena Jones', 'Flowerpulse', 'Tripswitch', 'Shpongle'):
            assert lastfm_provider.artist_genre(artist, 'bad-key') is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and 'Last.fm artist top tags failed' in r.getMessage()]
    assert len(warnings) == 1
