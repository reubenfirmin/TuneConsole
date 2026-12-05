"""Release maintenance crosses the normal scheduled reader/finalizer boundary."""
from io import BytesIO
from threading import Event, get_ident
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from yt_playlist.core.activity import Activity
from yt_playlist.core import updatecheck
from yt_playlist.integrations.github import GitHubReleasesIAO
from yt_playlist.web.background_jobs import BackgroundJobs


@pytest.mark.parametrize('reply', ['release', 'missing', 'unavailable'])
def test_scheduled_release_check_publishes_outcome_without_acquisition_writer(
        file_backed_store, monkeypatch, record_property, reply):
    store = file_backed_store
    store.enrichment_state.record_release_check(0, '1.2.3')
    work = Activity()
    work.coordinator.writer = store
    completed = Event()
    requests, publications = [], []
    original_record = store.enrichment_state.repository.record_release_check

    class Response(BytesIO):
        headers = {}

    def opened(request, timeout):
        requests.append((request.full_url, store.conn.execute('PRAGMA query_only').fetchone()[0],
                         work.coordinator.current, get_ident()))
        if reply == 'missing':
            raise HTTPError(request.full_url, 404, 'No release', {}, None)
        if reply == 'unavailable':
            raise OSError('Controlled provider outage')
        return Response(b'{"tag_name":"v9.8.7","draft":false,"prerelease":false}')

    def record(*args):
        publications.append((store.conn.execute('PRAGMA query_only').fetchone()[0],
                             work.coordinator.current, get_ident()))
        original_record(*args)
        completed.set()

    monkeypatch.setattr(updatecheck, '_github', GitHubReleasesIAO(open_fn=opened, now_fn=lambda: 100000))
    monkeypatch.setattr(store.enrichment_state.repository, 'record_release_check', record)
    ctx = SimpleNamespace(store=store, work=work, now_fn=lambda: 100000,
                          update_checks=lambda: updatecheck.checks(store))
    jobs = BackgroundJobs(ctx)
    try:
        jobs.register('release check', jobs._update, 30)
        assert completed.wait(10), 'The scheduled release check did not record its outcome'
        assert work.wait(5)
        assert len(requests) == 1 and requests[0][1:3] == (1, True)
        assert publications == [(0, True, requests[0][3])]
        expected = '9.8.7' if reply == 'release' else '1.2.3'
        assert store.enrichment_state.release_check() == (100000, None, expected)
        record_property('entry_point', 'BackgroundJobs.register -> _update -> UpdateChecks.tick -> GitHubReleasesIAO')
        record_property('provider_query_only', requests[0][1])
        record_property('publication_query_only', publications[0][0])
        record_property('release_state', store.enrichment_state.release_check())
        record_property('controlled_reply', reply)
    finally:
        work.close_admission()
        work.coordinator.shutdown()
        assert work.coordinator.join(5)
