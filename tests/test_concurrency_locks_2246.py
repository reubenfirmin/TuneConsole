"""Concurrency and lock-order regression checks for #2246."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import io
import json
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from yt_playlist.controllers.tv_preparation import TVPoolPreparation
from yt_playlist.core.activity import WorkClosing, cancellable_work
from yt_playlist.integrations.base import RateLimiter
from yt_playlist.integrations.musicbrainz import MusicBrainzIAO
from yt_playlist.integrations.wikipedia import WikipediaIAO
from yt_playlist.library.local_music import LocalMusic


def _json_response(payload):
    return io.BytesIO(json.dumps(payload).encode())


def test_rate_limiter_releases_lock_across_sleep_and_checks_cancellation(monkeypatch):
    limiter = RateLimiter(0.5)
    lock_held = []
    sleeps = []

    def fake_sleep(seconds):
        lock_held.append(limiter._lock.locked())
        sleeps.append(seconds)

    monkeypatch.setattr('yt_playlist.integrations.base.time.sleep', fake_sleep)
    limiter.wait()
    limiter.wait()
    assert sleeps and all(not held for held in lock_held)

    stopped = Event()
    with pytest.raises(WorkClosing):
        with cancellable_work(stopped.is_set):
            stopped.set()
            limiter.wait()


def test_wikipedia_iao_serves_cache_and_availability_during_inflight_network():
    entered, release = Event(), Event()
    url_cached = 'https://en.wikipedia.org/api/rest_v1/page/summary/Cached_Artist?redirect=true'
    url_slow = 'https://en.wikipedia.org/api/rest_v1/page/summary/Slow_Artist?redirect=true'

    def fetch(request, timeout=None):
        if 'Slow_Artist' in request.full_url:
            entered.set()
            assert release.wait(5)
            return _json_response({'type': 'standard', 'title': 'Slow Artist', 'extract': 'Slow bio'})
        return _json_response({'type': 'standard', 'title': 'Cached Artist', 'extract': 'Cached bio'})

    iao = WikipediaIAO(open_fn=fetch, pacer=SimpleNamespace(wait=lambda: None))
    assert iao.get_url(url_cached)['title'] == 'Cached Artist'

    with ThreadPoolExecutor(max_workers=3) as pool:
        slow = pool.submit(iao.get_url, url_slow)
        try:
            assert entered.wait(5)
            # Cache hit and availability() must return immediately while Slow_Artist is in urlopen().
            assert pool.submit(iao.get_url, url_cached).result(2)['title'] == 'Cached Artist'
            assert pool.submit(iao.availability).result(2).ready(0)
        finally:
            release.set()
        assert slow.result(5)['title'] == 'Slow Artist'


def test_musicbrainz_iao_serves_cache_and_availability_during_inflight_network():
    entered, release = Event(), Event()

    def fetch(request, timeout=None):
        if 'slow' in request.full_url:
            entered.set()
            assert release.wait(5)
            return _json_response({'id': '00000000-0000-4000-8000-000000000001', 'name': 'Slow'})
        return _json_response({'id': '00000000-0000-4000-8000-000000000002', 'name': 'Cached'})

    iao = MusicBrainzIAO(open_fn=fetch, pacer=SimpleNamespace(wait=lambda: None))
    assert iao.get('artist/00000000-0000-4000-8000-000000000002', {'fmt': 'json'})['name'] == 'Cached'
    with ThreadPoolExecutor(max_workers=3) as pool:
        slow = pool.submit(iao.get, 'artist/00000000-0000-4000-8000-000000000001', {'fmt': 'json', 'q': 'slow'})
        try:
            assert entered.wait(5)
            # Cache hits and availability() must return immediately while another request is in urlopen().
            assert pool.submit(iao.get, 'artist/00000000-0000-4000-8000-000000000002',
                               {'fmt': 'json'}).result(2)['name'] == 'Cached'
            assert pool.submit(iao.availability).result(2).ready(0)
        finally:
            release.set()
        assert slow.result(5)['name'] == 'Slow'


def test_tv_pool_preparation_releases_lock_across_io_and_finalizer():
    entered, release = Event(), Event()
    state = {'pool': None, 'recorded': []}
    guard = SimpleNamespace(store=object(), is_current=lambda: True,
                            publish=lambda write: (write(), True)[1])

    def prepare(reader, client, now, previous, publish):
        assert not command.lock._is_owned()
        entered.set()
        assert release.wait(5)
        publish({'at': now, 'items': ['a']})
        return False

    def record(failed, now):
        assert not command.lock._is_owned()
        state['recorded'].append((failed, now))

    command = TVPoolPreparation(
        snapshot=lambda: nullcontext(guard),
        cached=lambda: state['pool'],
        requested=lambda: 0,
        publish=lambda payload, now: state.update(pool=payload),
        record=record,
        prepare=prepare,
        expiry=lambda *args: None,
        tuning=lambda *args: 0,
        max_age=lambda: 60,
        retry_seconds=lambda: 10,
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut = pool.submit(command.step, object(), 100)
        try:
            assert entered.wait(5)
            assert pool.submit(command.due, 100).result(2) is True
        finally:
            release.set()
        assert fut.result(5) is False
    assert state['recorded'] == [(False, 100)]


def test_local_music_start_scan_and_catalog_do_not_hold_lock_across_finalizer_or_io(store, tmp_path):
    from yt_playlist.core.activity import Activity
    from yt_playlist.core.worker_coordinator import require_unlocked

    work = Activity()
    work.coordinator.writer = store
    music = LocalMusic(store, work, lambda: False)
    missing = tmp_path / 'gone'
    music._publish({'folders': {str(missing): {'identity': (1, 2), 'available': True}}, 'files': {}})

    checked = []
    original_mark = music._mark_offline

    def checked_mark(root, **kwargs):
        require_unlocked()
        checked.append(root)
        return original_mark(root, **kwargs)

    music._mark_offline = checked_mark
    message = music.start_scan(str(missing))
    assert 'unavailable' in message.lower()
    assert checked == [str(missing)]

    orig_display = store.tracks.local_display_metadata

    def checked_display():
        require_unlocked()
        return orig_display()

    store.tracks.local_display_metadata = checked_display
    assert isinstance(music.catalog, dict)


def test_ctx_tv_commands_shares_refill_lock(store):
    from yt_playlist.web.app import create_app

    app = create_app(store, dict, background_work=False)
    ctx = app.state.ctx
    first = ctx.tv_commands()
    second = ctx.tv_commands()
    assert first is second
    assert first.refill_lock is second.refill_lock is ctx.tv_refill_lock
