import io
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from yt_playlist.providers import musicbrainz
from yt_playlist.integrations import musicbrainz as access
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.util import net


def recording_genre(identity):
    data = musicbrainz._get(f'recording/{identity}', {'inc': 'genres+tags', 'fmt': 'json'})
    return musicbrainz._ranked_tags(data)[0]


@pytest.fixture
def recording_cache(monkeypatch):
    def install(fetch):
        clock = [100.0]
        def open_request(request, **kwargs):
            from urllib.parse import urlsplit
            identity = urlsplit(request.full_url).path.rsplit('/', 1)[1]
            return io.StringIO(json.dumps({'id': identity, 'title': 'Song', **fetch(request, clock)}))
        iao = access.MusicBrainzIAO(now_fn=lambda: clock[0], monotonic_fn=lambda: clock[0],
            open_fn=open_request, pacer=SimpleNamespace(wait=lambda: None))
        monkeypatch.setattr(musicbrainz, '_iao', iao)
        return iao, clock
    return install


def test_recording_metadata_refreshes_after_its_ttl(recording_cache):
    responses = iter([{"genres": [{"name": "Old"}]}, {"genres": [{"name": "Updated"}]}])
    calls = []

    def get(request, clock):
        calls.append(request.full_url)
        clock[0] += 20  # A slow response does not shorten the retention interval.
        return next(responses)

    iao, clock = recording_cache(get)
    first = recording_genre("recording")
    clock[0] = 120 + access.POSITIVE_TTL - 1
    assert recording_genre("recording") == first
    assert len(calls) == 1
    clock[0] += 1
    assert recording_genre("recording") == "Updated"
    assert len(calls) == 2


def test_eviction_retains_recently_used_recordings(monkeypatch, recording_cache):
    monkeypatch.setattr(access, "CACHE_SIZE", 2)
    calls = []

    def get(request, clock):
        calls.append(request.full_url)
        return {"genres": [{"name": request.full_url}]}

    recording_cache(get)
    for recording in ("a", "b", "a", "c", "a", "b"):
        recording_genre(recording)
    assert len(calls) == 4
    assert calls[-1].split('?')[0].endswith('/recording/b')


def test_transport_failure_is_deferred_without_negative_caching(recording_cache):
    calls = []

    def get(request, clock):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise TimeoutError("temporary outage")
        return {"genres": [{"name": "Recovered"}]}

    iao, clock = recording_cache(get)
    with net.probe_errors() as errors:
        with pytest.raises(IntegrationUnavailable):
            recording_genre("recording")
    assert len(errors) == 1
    with pytest.raises(IntegrationUnavailable):
        recording_genre("recording")
    assert len(calls) == 1
    clock[0] = errors[0].retry_at
    assert recording_genre("recording") == "Recovered"
    assert len(calls) == 2


def test_failed_refresh_retains_last_good_recording_and_reports_retry(recording_cache):
    calls = []
    def get(request, clock):
        calls.append(request.full_url)
        if len(calls) == 2:
            raise TimeoutError('temporary outage')
        return {'genres': [{'name': 'Old' if len(calls) == 1 else 'Updated'}]}
    iao, clock = recording_cache(get)
    assert recording_genre('recording') == 'Old'
    clock[0] += access.POSITIVE_TTL
    with net.probe_errors() as errors:
        assert recording_genre('recording') == 'Old'
    assert errors and errors[0].provider == 'musicbrainz'
    assert recording_genre('recording') == 'Old'
    assert len(calls) == 2
    clock[0] = errors[0].retry_at
    assert recording_genre('recording') == 'Updated'
    assert len(calls) == 3


def test_overlapping_requests_share_one_refresh(recording_cache):
    entered, release, second_started = Event(), Event(), Event()
    calls = []

    def get(request, clock):
        calls.append(request.full_url)
        entered.set()
        assert release.wait(5)
        return {"genres": [{"name": "Shared"}]}

    def second():
        second_started.set()
        return recording_genre("recording")

    recording_cache(get)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(recording_genre, "recording")
        try:
            assert entered.wait(5)
            other = pool.submit(second)
            assert second_started.wait(5)
        finally:
            release.set()
        assert first.result(5) == other.result(5) == "Shared"
    assert len(calls) == 1
