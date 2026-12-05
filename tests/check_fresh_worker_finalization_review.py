"""Independent Fresh HTTP workflow while its original provider reply is pending."""
import re
from threading import Event

import pytest

from tests.core.test_bridge import loop
from tests.enrichment_support import seed_discovered_enrichment
from tests.home_fixture_support import home_control_routes, home_routes_only, without_metadata_providers
from tests.recommendation_support import seed_publication_subjects
from tests.store_fixture_support import native_sql_calls, without_query_timing
from tests.test_fresh_pool import (
    fresh_routes, fresh_template_bytecode, fresh_workflow_home, fresh_workflow_schema,
    stub_acquisition,
)
from yt_playlist.core.bridge import Bridge
from yt_playlist.integrations.youtube_music import YouTubeMusicIAO
from yt_playlist.rec import surfaces
from yt_playlist.util.matching import identity_key


pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing', 'fresh_routes')


def test_fresh_http_refresh_rejoins_before_original_provider_reply(
        fresh_workflow_home, monkeypatch, loop, record_property):
    store, client = fresh_workflow_home
    ctx = client.app.state.ctx
    bridge, frames = Bridge(), []
    sent = Event()
    acquisitions, rankings, tracks = [], [], []

    async def send(frame):
        frames.append(frame)
        sent.set()

    bridge.connect(send, loop)
    access = YouTubeMusicIAO(bridge, min_interval=0)

    def populate(database, provider, now, **parameters):
        acquisitions.append((database.conn.execute('PRAGMA query_only').fetchone()[0],
                             tuple(parameters['include_genres'])))
        access.request('POST', 'https://music.youtube.com/youtubei/v1/browse', {}).json()

    stub_acquisition(monkeypatch, populate)
    monkeypatch.setattr(surfaces, 'cold_candidates', lambda *args, **kwargs: rankings.append(True) or tracks)
    try:
        preview = client.post('/home/mix-genres', data={'genres': ['jazz', 'techno']})
        assert preview.status_code == 200 and not acquisitions and not rankings
        first = client.post('/home/fresh-pool', data={'include_genres': ['jazz', 'techno']})
        assert sent.wait(5), 'Fresh did not reach its original provider request'
        job_id = re.search(r'hx-get="/home/fresh-pool/(\d+)"', first.text)[1]
        refreshed = client.get('/home/cards')
        second = client.post('/home/fresh-pool', data={'include_genres': ['jazz', 'techno']})
        assert refreshed.status_code == second.status_code == 200
        assert f'/home/fresh-pool/{job_id}' in refreshed.text
        assert re.search(r'hx-get="/home/fresh-pool/(\d+)"', second.text)[1] == job_id
        assert acquisitions == [(1, ('jazz', 'techno'))]
        assert len(frames) == 1 and bridge._pending and not rankings
        assert not ctx.jobs.get(int(job_id)).done

        tracks.extend(surfaces.ForYouItem(
            f'New {index}', f'Artist {index}', '', f'new{index}', None, 0, '',
            key=identity_key(f'New {index}', f'Artist {index}'),
            genre='Jazz' if index % 2 else 'Techno') for index in range(12))
        subjects = [dict(key=track.key, video_id=track.video_id, title=track.title,
                         artist=track.artist, genre=track.genre) for track in tracks]
        seed_publication_subjects(store, subjects, discoveries=[track.key for track in tracks], now=1000)
        for track in tracks:
            seed_discovered_enrichment(store, track.key, track.genre, None)
        bridge.resolve(frames[0]['id'], 200, '{}')
        assert ctx.work.wait(10), 'Fresh did not finish after its original provider reply'
        ready = client.get(f'/home/fresh-pool/{job_id}')
        assert ready.status_code == 200
        assert '"title": "New ' in ready.text
        assert 'hx-post="/home/generate"' in ready.text
        assert '"include": ["jazz", "techno"]' in ready.text
        assert 'hx-trigger="every 2s"' not in ready.text
        assert '"title": "New ' in client.get('/home/cards').text
        assert rankings == [True] and len(frames) == 1 and not bridge._pending
        head = store.recommendations.head('fresh')
        assert head is not None
        record_property('entry_point', 'POST /home/fresh-pool; GET /home/cards; repeated POST; original YouTube reply; GET status')
        record_property('provider_query_only', acquisitions[0][0])
        record_property('same_job_before_provider_reply', job_id)
        record_property('provider_dispatches', len(frames))
        record_property('published_fresh_generation', head['id'])
        record_property('ranking_calls', len(rankings))
    finally:
        bridge.disconnect()
        assert ctx.work.wait(10)
