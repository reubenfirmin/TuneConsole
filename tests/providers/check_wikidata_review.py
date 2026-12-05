"""Independent acceptance of work evidence obtained by ordinary recording search."""
from contextlib import closing
import io
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from yt_playlist.core.store import Store
from yt_playlist.integrations.musicbrainz import MusicBrainzIAO
from yt_playlist.providers import musicbrainz, waterfall
from tests.providers.test_wikidata import RECORDING, OTHER, binding, details, install
from tests.providers.test_wikidata_work import WORK, performance

pytestmark = pytest.mark.usefixtures('canonical_genre_matcher')


@pytest.mark.parametrize('relationships', ['whole', 'absent', 'ambiguous'])
def test_recording_search_then_details_retains_work_result_for_wikidata_after_restart(
        file_backed_store, monkeypatch, relationships):
    store = file_backed_store
    title = 'Song (Mixed)'
    relations = {'whole': [performance()], 'absent': [],
                 'ambiguous': [performance(), performance(OTHER)]}[relationships]
    payload = details(title=title, relations=relations, disambiguation='part of a DJ mix')
    musicbrainz_requests = []

    def brainz(request, **kwargs):
        url = urlsplit(request.full_url)
        musicbrainz_requests.append(url.path)
        value = {'recordings': [payload]} if url.path.rstrip('/').endswith('/recording') else payload
        response = io.BytesIO(json.dumps(value).encode())
        response.headers = {}
        return response

    monkeypatch.setattr(musicbrainz, '_iao', MusicBrainzIAO(open_fn=brainz,
        pacer=SimpleNamespace(wait=lambda: None)))
    entry_id = store.tracks.upsert_track('review-search-work', title, 'Artist', None, 200)
    track = store.tracks.track_for_waterfall(entry_id)
    assert not track.get('mb_recording_id')
    assert waterfall.run_waterfall(store, [track], [{'name': 'musicbrainz', 'enabled': True}],
        lambda event: None, run_id='review-normal-search') == [entry_id]
    assert len(musicbrainz_requests) == 2
    assert musicbrainz_requests[0].rstrip('/').endswith('/recording')
    assert musicbrainz_requests[1].endswith('/recording/' + RECORDING)

    def unexpected_brainz(*args, **kwargs):
        pytest.fail('Restarted Wikidata requested MusicBrainz after ordinary search saved its work result')

    monkeypatch.setattr(musicbrainz, '_iao', MusicBrainzIAO(open_fn=unexpected_brainz,
        pacer=SimpleNamespace(wait=lambda: None)))
    queries = []

    def claims(request, **kwargs):
        query = parse_qs(urlsplit(request.full_url).query)['query'][0]
        queries.append(query)
        return [binding(WORK, entity='Q2')] if 'wdt:P435' in query else []

    install(monkeypatch, claims)
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        track = reopened.tracks.track_for_waterfall(entry_id)
        assert track['mb_recording_id'] == RECORDING
        assert track['title'] == title
        assert waterfall.run_waterfall(reopened, [track], [{'name': 'wikidata', 'enabled': True}],
            lambda event: None, run_id='review-search-restarted') == [entry_id]
        genre = reopened.tracks.get_track_enrichment(entry_id)[0]
        assert (genre or None) == ('Rock' if relationships == 'whole' else None)
        assert len(queries) == (2 if relationships == 'whole' else 1)
        state = reopened.enrichment_state.enrichment_provider_state(track['recording_id'])
        assert set(state) == {'musicbrainz', 'wikidata'}
        assert state['musicbrainz']['status'] != 'retry'
