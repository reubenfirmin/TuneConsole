import json
import re
from copy import deepcopy
from html import unescape

import numpy as np
import pytest
from yt_playlist.rec import home_cards, journeys, taste_analysis, mode_rules as mode_surfaces
from yt_playlist.composition import pool_composition
from tests.conftest import FakeClient
from tests.store_fixture_support import bounded_consumer_schema, uncontended_file_consumer_store as store
from tests.home_fixture_support import home_control_routes, home_routes_only, prepared_client, publish_cards, publish_menu, without_metadata_providers
from tests.recommendation_support import current_lists
from tests.recommendation_support import publish_bundles, seed_publication_subjects
from tests.web_support import account_client

pytestmark = pytest.mark.usefixtures('unlocked_home_controls', 'home_control_routes', 'without_metadata_providers',
                                    'native_sql_calls')


@pytest.fixture(scope='session')
def _pristine_current_schema():
    with bounded_consumer_schema((('house', 'House'), ('techno', 'Techno'))) as schema:
        yield schema


def _client(store, now=1000.0):
    iid = store.accounts.upsert_account("main", None, True)
    prepare_home(store, now)
    return account_client(store, now=now, background_work=False)[0]


def prepare_home(store, now=1000.0):
    """Seed eligible subjects, then prepare candidate pools before Home as the worker does."""
    if (not store.recommendations.pool('home', 'all', 'wheelhouse') and not store.recommendations.available('fresh')
            and store.rec_query.library_keys()):
        assert pool_composition.scheduled(store, now) is not None
    taste_analysis.prepare_library_summary(store, now)


def _seed_bundles(store):
    from yt_playlist.rec import mode_rules as ms
    def items(p, g):
        return [{"key": f"{p}{i}", "video_id": "v", "title": f"Song {p}{i}", "artist": f"Art {p}{i}",
                 "album": "", "thumbnail": None, "plays": 0, "reason": "", "lane": "", "genre": g}
                for i in range(20)]
    payload = {"1": {}, "2": {}}
    for surf in ms.CARD_SURFACES:
        payload["1"][surf] = items(f"{surf}h", "house")
        payload["2"][surf] = items(f"{surf}t", "techno")
    # All 160 original candidates remain. Consume completed catalog ingestion
    # without replaying metadata delivery and artist inference for every row.
    subjects = [item for bucket in payload.values() for items in bucket.values() for item in items]
    seed_publication_subjects(store,
        [{**item, 'video_id': 'v' if index == 0 else 'fixture-' + item['key']}
         for index, item in enumerate(subjects)],
        discoveries=[item['key'] for bucket in payload.values() for item in bucket['fresh']])
    publish_bundles(store, payload, 1.0)
    return payload


def serve_ranked_result(monkeypatch, protos):
    def cards(service, request):
        detached = deepcopy(protos)
        for proto in detached:
            proto['experiment_id'] = home_cards.experiment_id(proto)
        return home_cards.CardsResult(detached, [{'proto': proto, 'pool': None} for proto in detached],
            None, None, [], [], home_cards._epoch(service.store, 'cards'), '')

    monkeypatch.setattr(home_cards.HomeCards, 'cards', cards)


def test_cards_route_renders_mode_cards(store, home_routes_only, monkeypatch):
    payload = publish_menu(store, prefix='song', count=2, mode_ids=(1, 2))
    serve_ranked_result(monkeypatch, payload['menus'][0]['protos'])
    # A discovery inside a mix must not acquire individual track exposure when
    # only the mix descriptor becomes visible. Keep this assertion nonempty.
    track = payload['menus'][0]['protos'][0]['tracks'][0]
    store.discovery.upsert_discovered_track(track['key'], track['video_id'], track['title'],
        track['artist'], '', None, track['genre'], None, None, 1000)
    with prepared_client(store, background_work=False) as client:
        r = client.get("/home/cards")
        assert r.status_code == 200
        assert "Song" in r.text
        recipes = [json.loads(unescape(value)) for value in re.findall(r"data-recipe='([^']*)'", r.text)]
        assert recipes
        from tests.test_rating_capture import eventually
        from yt_playlist.composition.playback_feedback import drain
        eventually(lambda: (client.app.state.ctx.work.command(drain, store), not store.playback_feedback.pending())[1])
        offers = store.rec_ledger.evidence().records('opportunity')
        assert len(offers) == 1 and offers[0]['format'] == 'mixes'
        assert {recipe['opportunity_id'] for recipe in recipes} == {offers[0]['id']}
        assert not store.rec_ledger.evidence().records('response')
        # A real visibility response records the menu descriptor, without
        # attributing exposure to the tracks hidden inside that mix.
        assert client.post('/home/listening-response', json={
            'opportunity_id': recipes[0]['opportunity_id'],
            'option_id': recipes[0]['option_id'], 'kind': 'visible'}).status_code == 204
        eventually(lambda: (client.app.state.ctx.work.command(drain, store), not store.playback_feedback.pending())[1])
    responses = store.rec_ledger.evidence().records('response')
    assert len(responses) == 1 and responses[0]['kind'] == 'visible'
    assert responses[0]['option_id'] == recipes[0]['option_id']
    assert store.rec_ledger.repository.impression_count() == 0
    discoveries = store.discovery.get_discovered_tracks()
    assert discoveries and all(row['offered_count'] == 0 for row in discoveries)


def test_mix_choice_capture_failure_keeps_playable_cards_and_logs(
        store, monkeypatch, caplog):
    from yt_playlist.rec import choice_evidence

    payload = publish_menu(store, prefix='song', count=2, mode_ids=(1, 2))
    serve_ranked_result(monkeypatch, payload['menus'][0]['protos'])
    calls = []

    def unavailable(writer, format, options, now, **kwargs):
        calls.append((format, options))
        raise OSError('controlled mix-choice capture failure')

    monkeypatch.setattr(choice_evidence, 'present', unavailable)
    with prepared_client(store, background_work=False) as client:
        response = client.get('/home/cards')
    assert len(calls) == 1 and calls[0][0] == 'mixes'
    assert calls[0][1] and all(option['id'] for option in calls[0][1])
    assert response.status_code == 200
    assert 'Song' in response.text and 'class="gen-play"' in response.text
    from html import unescape
    selections = re.findall(r"data-tracks='([^']+)'", response.text)
    assert selections and all(json.loads(unescape(selected)) for selected in selections)
    assert 'controlled mix-choice capture failure' not in response.text
    failures = [record for record in caplog.records if record.message == 'Mix choice capture failed']
    assert len(failures) == 1
    assert isinstance(failures[0].exc_info[1], OSError)
    assert store.rec_ledger.repository.impression_count() == 0


def test_mix_regeneration_submits_and_closes_the_requesting_views_offer(store, monkeypatch):
    from html import unescape
    from yt_playlist.rec import choice_evidence
    payload = publish_menu(store, prefix='song', count=2, mode_ids=(1, 2))
    serve_ranked_result(monkeypatch, payload['menus'][0]['protos'])
    with prepared_client(store, background_work=False) as client:
        first = client.get('/home/cards')
        match = re.search(r'hx-vals=\'([^\']*opportunity_id[^\']*)\'', first.text)
        assert match, 'Regeneration must send the ID from the rendered recipe'
        held = json.loads(unescape(match[1]))['opportunity_id']
        other = choice_evidence.present(store, 'mixes', [{'id': 'other'}], 1000,
                                       context={}, window='another-tab')
        assert client.post('/home/refresh-cards', data={'opportunity_id': held}).status_code == 200
        assert client.post('/home/refresh-cards', data={'opportunity_id': held}).status_code == 200
        assert client.post('/home/refresh-cards').status_code == 200
        from tests.test_rating_capture import eventually
        from yt_playlist.composition.playback_feedback import drain
        eventually(lambda: (client.app.state.ctx.work.command(drain, store), not store.playback_feedback.pending())[1])
    closes = [row for row in store.rec_ledger.evidence().records('response') if row['kind'] == 'close']
    assert [row['opportunity_id'] for row in closes] == [held]
    assert all(row['opportunity_id'] != other for row in closes)


def test_mode_card_recipe_carries_a_journey(store, monkeypatch):
    # A saved mode card must record a DJ journey in its recipe so the playlist page can show + tune
    # the Flow lever (parity with the per-lane _carded cards). Regression: the mode-card recipe was
    # just {"model": "mode", "mode_id": N} with no journey, so the saved playlist showed no Flow.
    # Keep real card completion and its recipe constructor, then exercise HTTP
    # serialization. Whole-menu ranking and preparation have their own owners.
    tracks = [{'key': f'song {i}|artist {i}', 'video_id': f'v{i}',
               'title': f'Song {i}', 'artist': f'Artist {i}', 'genre': 'house'}
              for i in range(4)]
    seed_publication_subjects(store, tracks)
    protos = [home_cards._complete_card(store, {
        'lane': lane, 'mode_id': mid, 'label': 'Mode mix',
        'ranker': 'cosine', 'tracks': tracks[index*2:index*2+2]}, 1000, 0, None, None)
        for index, (mid, lane) in enumerate(((1, 'wheelhouse'), (2, 'explore')))]
    publish_cards(store, home_cards.CardsResult(protos,
        [{'proto': proto, 'pool': None} for proto in protos], None, None, [], [], 0, None), 1000)
    serve_ranked_result(monkeypatch, protos)
    with prepared_client(store, background_work=False) as client:
        r = client.get("/home/cards")
    assert r.status_code == 200
    recipes = [json.loads(m.replace("&#34;", '"').replace("&quot;", '"'))
               for m in re.findall(r"data-recipe='([^']*)'", r.text)]
    assert recipes, "no mode cards rendered"
    for rec in recipes:
        if rec["model"] == "mode":
            assert rec.get("mode_id") is not None
            assert rec.get("lane") in {"wheelhouse", "explore", "comfort", "fresh", "temporal"}
        else:
            assert rec["model"] == "fresh"  # a thin menu can add a prepared Fresh fallback
        assert rec.get("journey") in journeys.JOURNEYS


def test_fresh_mode_card_recipe_retains_lane(store, monkeypatch):
    fresh = [{'key': f'fresh {i}|artist {i}', 'video_id': f'v{i}',
              'title': f'Fresh {i}', 'artist': f'Artist {i}', 'genre': 'house'}
             for i in range(4)]
    seed_publication_subjects(store, fresh, discoveries=[track['key'] for track in fresh])
    proto = home_cards._complete_card(store, {
        'lane': 'fresh', 'group_id': 'house-group', 'mode_id': 1,
        'label': 'Fresh songs', 'ranker': 'lane', 'tracks': fresh}, 1, 0, None, None)
    serve_ranked_result(monkeypatch, [proto])
    with prepared_client(store, now=1, background_work=False) as client:
        response = client.get("/home/cards")
    assert response.status_code == 200
    recipe = json.loads(re.search(r"data-recipe='([^']*)'", response.text)[1])
    assert recipe["model"] == "musical-group" and recipe["lane"] == "fresh"
    assert recipe["group_id"] == "house-group"


def test_cards_route_ok_when_empty(store):
    with _client(store) as client:
        r = client.get("/home/cards")
    assert r.status_code == 200      # falls back / empty, never 500


def test_live_tuning_renders_object_tracks_and_captures_the_offer(store, monkeypatch):
    from html import unescape
    from yt_playlist.rec import choice_evidence, stored_home
    from yt_playlist.rec.surfaces import ForYouItem
    proto = {"lane": "wheelhouse", "label": "More in your wheelhouse", "name": "Mix", "note": "",
             "tracks": [ForYouItem(f"Song {i}", f"Artist {i}", "", f"v{i}", "artwork" if i == 0 else None,
                                  0, "reason", key=f"k{i}")
                        for i in range(4)],
             "feedback_surface": None}
    seed_publication_subjects(store, [dict(key=f'k{i}', title=f'Song {i}', artist=f'Artist {i}',
                                          video_id=f'v{i}') for i in range(4)])
    calls = []

    def candidates(store, now, **kwargs):
        calls.append('wheelhouse')
        return [deepcopy(proto)]

    monkeypatch.setattr(stored_home, "unmodeled_cards", candidates)
    context = choice_evidence.freeze_context(store, choice_evidence.model_context(store, 1000))
    empty = home_cards.CardsResult([], [], None, None, [], [], 0, None, choice_context=context)
    publish_cards(store, empty, 1000)
    with prepared_client(store, background_work=False) as client:
        assert client.get("/home/cards").status_code == 200
        assert calls == ['wheelhouse']
        r = client.post("/home/breadth", data={"breadth_bias": "0.5"})
        assert r.status_code == 200
        assert "Song" in r.text and "Mix" in r.text
        assert calls == ['wheelhouse', 'wheelhouse']
        selection = json.loads(unescape(re.search(r"data-tracks='([^']+)'", r.text)[1]))
        assert [track['key'] for track in selection] == [f'k{i}' for i in range(4)]
        recipe = json.loads(unescape(re.search(r"data-recipe='([^']*)'", r.text)[1]))
        offered = choice_evidence.opportunity(store, recipe['opportunity_id'])
        assert recipe['option_id'] == recipe['experiment_id']
        assert [option['id'] for option in offered['options']] == [recipe['experiment_id']]
        assert offered['options'][0]['assignment'] is None
        assert offered['recurring']['options'][recipe['option_id']]['cues'] is not None
        r = client.get("/home/cards")
        assert r.status_code == 200
        assert "Song" in r.text and "Mix" in r.text
        assert calls == ['wheelhouse'] * 3


def test_prepared_mode_card_copies_keep_sql_and_files_private(
        store, _pristine_current_schema, mode_cards_inputs_template, mode_cards_home_template):
    from contextlib import closing
    from pathlib import Path
    from tests.store_fixture_support import initialize_consumer
    from yt_playlist.composition.store import Store

    template = mode_cards_home_template
    bundles = mode_cards_inputs_template.result
    assert set(bundles) == {'1', '2'}
    assert all(set(bucket) == set(mode_surfaces.CARD_SURFACES) for bucket in bundles.values())
    assert all(len(items) == 20 for bucket in bundles.values() for items in bucket.values())
    template.restore(store)
    other = Store(':memory:')
    with closing(other.conn):
        initialize_consumer(other, _pristine_current_schema)
        template.restore(other)
        assert len({id(owner.conn) for owner in (store, other, template.source)}) == 3
        assert len({owner._evidence_key for owner in (store, other, template.source)}) == 3
        expected = taste_analysis.library_summary(template.source)
        assert taste_analysis.library_summary(store) == expected
        assert taste_analysis.library_summary(other) == expected

        heads = current_lists(template.source)
        assert heads == current_lists(store) == current_lists(other)
        store.settings.set_setting('mode_cards_private', 'changed')
        store.rec_proposals.publish_library_taste_summary({**expected, 'private': True}, 1001)
        assert taste_analysis.library_summary(store)['private']
        for owner in (other, template.source):
            assert owner.settings.get_setting('mode_cards_private') is None
            assert taste_analysis.library_summary(owner) == expected
        assert current_lists(template.source) == current_lists(other) == heads


def test_listening_response_accepts_batched_visible_exposures(store, monkeypatch):
    from html import unescape
    from tests.test_rating_capture import eventually
    from yt_playlist.composition.playback_feedback import drain

    prepared = publish_menu(store, prefix='batch', count=2, mode_ids=(1, 2))
    serve_ranked_result(monkeypatch, prepared['menus'][0]['protos'])
    for track in [track for proto in prepared['menus'][0]['protos'] for track in proto['tracks']]:
        store.discovery.upsert_discovered_track(
            track['key'], track['video_id'], track['title'], track['artist'], '', None, track['genre'], None, None, 1000)
    with prepared_client(store, background_work=False) as client:
        r = client.get('/home/cards')
        assert r.status_code == 200
        recipes = [json.loads(unescape(value)) for value in re.findall(r"data-recipe='([^']*)'", r.text)]
        assert len(recipes) >= 2
        eventually(lambda: (client.app.state.ctx.work.command(drain, store), not store.playback_feedback.pending())[1])
        bad = client.post('/home/listening-response', json={
            'items': [
                {'opportunity_id': recipes[0]['opportunity_id'], 'option_id': recipes[0]['option_id'], 'kind': 'visible'},
                {'opportunity_id': recipes[1]['opportunity_id'], 'option_id': recipes[1]['option_id'], 'kind': 'bogus'},
            ],
        })
        assert bad.status_code == 400
        good = client.post('/home/listening-response', json={
            'items': [
                {'opportunity_id': recipe['opportunity_id'], 'option_id': recipe['option_id'], 'kind': 'visible'}
                for recipe in recipes
            ],
        })
        assert good.status_code == 204
        eventually(lambda: (client.app.state.ctx.work.command(drain, store), not store.playback_feedback.pending())[1])
    responses = store.rec_ledger.evidence().records('response')
    assert {row['option_id'] for row in responses} == {recipe['option_id'] for recipe in recipes}


def test_cards_fragment_preloads_artist_links(store, monkeypatch):
    from yt_playlist.web import artist_links

    prepared = publish_menu(store, prefix='preload', count=1, mode_ids=(1,))
    serve_ranked_result(monkeypatch, prepared['menus'][0]['protos'])
    for track in [track for proto in prepared['menus'][0]['protos'] for track in proto['tracks']]:
        store.discovery.upsert_discovered_track(
            track['key'], track['video_id'], track['title'], track['artist'], '', None, track['genre'], None, None, 1000)

    preload_calls = []
    orig_preload = artist_links.preload

    def counted_preload(request, artists, *, tracks=(), albums=(), artist_ids=()):
        preload_calls.append((request.url.path, len(tracks)))
        return orig_preload(request, artists, tracks=tracks, albums=albums, artist_ids=artist_ids)

    monkeypatch.setattr(artist_links, 'preload', counted_preload)

    with prepared_client(store, background_work=False) as client:
        assert client.get('/home/cards').status_code == 200
        assert any(path == '/home/cards' and count > 0 for path, count in preload_calls)
