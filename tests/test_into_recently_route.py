from contextlib import closing
from threading import Event

from fastapi import Request
from tests.enrichment_support import seed_enrichment
from fastapi.testclient import TestClient
import pytest

from yt_playlist.web.app import create_app
from yt_playlist.composition import into_recently
from yt_playlist.controllers.story_preparation import StoryPreparation
from yt_playlist.providers import wikipedia
from tests.conftest import FakeClient
from tests.store_fixture_support import (
    _file_consumer_store, bounded_consumer_schema, initialize_consumer,
    native_sql_calls, reuse_reporting_reader,
)
from yt_playlist.repos import schema_inspection
from yt_playlist.composition.store import Store
from tests.web_support import make_client

NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def story_routes(monkeypatch):
    from yt_playlist.web import app as webapp
    from yt_playlist.web.routes import app_update, audio_vibes, home

    monkeypatch.setattr(webapp, 'build_all', lambda ctx: [module.build(ctx)
        for module in (app_update, audio_vibes, home)])


@pytest.fixture
def empty_story_store(_pristine_empty_schema):
    database = Store(':memory:')
    try:
        initialize_consumer(database, _pristine_empty_schema)
        yield database
    finally:
        database.conn.close()


def _client(store):
    return make_client(store, lambda: FakeClient(), now=lambda: NOW)


def _fragment_client(store):
    """Exercise thin/empty prepared content below the independently tested gate."""
    from yt_playlist.web.routes.home_discovery import story_fragment

    client = _client(store)

    @client.app.get('/test/story-fragment')
    def fragment(request: Request):
        return story_fragment(client.app.state.ctx, request)

    return client


def _heard(store, *videos):
    listener = store.accounts.upsert_account('story-listener', None, True)
    events = [(store.tracks.identity_key_for_video(video), None, NOW - 86400) for video in videos]
    store.history.import_listening_events(listener, events, source='spotify_export', source_timezone='UTC')


def _prepare_usable_stories(store, monkeypatch, count):
    from tests.conftest import seed_catalog_track

    subjects = [{'kind': 'artist', 'subject': 'artist:' + name, 'display': name}
                for name in ['Band', 'Second artist', 'Third artist'][:count]]
    for index, subject in enumerate(subjects):
        seed_catalog_track(store, f'story{index}', f'Song {index}', subject['display'],
                           video_id=f'story{index}', thumbnail='http://cover')
        store.wiki.put(subject['subject'], 'artist', subject['display'], {
            'title': subject['display'], 'extract': 'A complete story.',
            'thumbnail': 'http://portrait', 'url': f'http://wiki/Artist_{index}'}, NOW)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: subjects)
    into_recently.prepare(store, NOW)


@pytest.mark.parametrize('count', [0, 1, 2, 3])
def test_recent_http_access_requires_three_usable_story_groups(store, monkeypatch, count):
    from tests.home_fixture_support import returning_listener

    returning_listener(store, 'vibes')
    _prepare_usable_stories(store, monkeypatch, count)
    response = _client(store).get('/home/into-recently')
    assert response.status_code == (200 if count == 3 else 409)
    if count == 3:
        assert len(response.context['groups']) == 3
        assert all(any(card['songs'] for card in group) for group in response.context['groups'])
    assert _client(store).post('/home/into-recently/impressions',
        json={'subjects': ['artist:Band']}).status_code == (204 if count == 3 else 409)


@pytest.mark.parametrize('cached_playable', [True, False], ids=['cached', 'uncached'])
def test_story_preparation_backfills_playable_groups_past_early_songless_articles(store, monkeypatch, cached_playable):
    from tests.home_fixture_support import returning_listener

    returning_listener(store, 'vibes')
    subjects = []
    first_playable = into_recently.MAX_CANDIDATES
    for i in range(first_playable + into_recently.PREWARM_POOL):
        name = f'Band {i}'
        subject = {'kind': 'artist', 'subject': f'artist:{name}', 'display': name}
        subjects.append(subject)
        if i < first_playable or cached_playable:
            store.wiki.put(subject['subject'], 'artist', name, {
                'title': name, 'extract': f'A story about {name}.',
                'thumbnail': 'http://portrait', 'url': f'http://wiki/Band_{i}'}, NOW)
        if i >= first_playable:
            store.tracks.upsert_track(f'band-{i}', f'Song {i}', name, '', 180)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: subjects)

    fetched = []

    def fetch(kind, display):
        fetched.append(display)
        return {'title': display, 'extract': f'A story about {display}.',
                'thumbnail': 'http://portrait', 'url': f'http://wiki/{display}'}

    for _ in range(into_recently.PREWARM_POOL):
        previous = len(fetched)
        pending = into_recently.prepare(store, NOW, fetch_fn=fetch)
        assert len(fetched) - previous <= into_recently.MAX_SUMMARY_FETCHES
        if not pending:
            break
    assert not pending
    assert fetched == ([] if cached_playable else [s['display'] for s in subjects[first_playable:]])
    prepared = store.rec_proposals.get_proposals(into_recently.SURFACE)['cards']
    assert [c['subject'] for c in prepared] == [s['subject'] for s in subjects[first_playable:]]

    response = _client(store).get('/home/into-recently')
    assert response.status_code == 200
    assert [g[0]['songs'][0]['title'] for g in response.context['groups']] == [
        f'Song {i}' for i in range(first_playable, first_playable + into_recently.MAX_STORIES)]


def test_article_fetch_plan_keeps_songless_companions_in_a_playable_group(store, monkeypatch):
    from tests.conftest import seed_catalog_track

    unavailable = store.tracks.upsert_track('old', 'Old song', 'Companion', '', 180, available=False)
    seed_enrichment(store, unavailable, 'Dub Techno', None)
    seed_catalog_track(store, 'current', 'Current song', 'Playable', video_id='current', genre='Dub Techno')
    _heard(store, 'old', 'current')
    subjects = [{'kind': kind, 'subject': f'{kind}:{name}', 'display': name}
                for kind, name in [('genre', 'dub techno'), ('artist', 'Companion'), ('artist', 'Playable')]]
    store.wiki.put('genre:dub techno', 'genre', 'dub techno', {
        'title': 'Dub techno', 'extract': 'A musical scene.', 'url': 'http://wiki/Dub_techno'}, NOW)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: subjects)
    fetched = []

    def fetch(kind, display):
        fetched.append(display)
        return {'title': display, 'extract': f'About {display}.',
                'thumbnail': 'http://portrait', 'url': f'http://wiki/{display}'}

    assert not into_recently.prepare(store, NOW, fetch_fn=fetch)
    assert fetched == ['Companion', 'Playable']
    cards, pending = into_recently.load(store, NOW)
    assert not pending
    assert len(into_recently.story_groups(cards)) == 1
    by_subject = {card['subject']: card for card in cards}
    assert set(by_subject) == {subject['subject'] for subject in subjects}
    assert by_subject['artist:Companion']['songs'] == []
    assert by_subject['artist:Playable']['songs'][0]['video_id'] == 'current'


def test_story_artist_songs_follow_recent_identity_when_the_display_name_is_ambiguous(store, monkeypatch):
    from yt_playlist.rec import transient
    from tests import catalog_write_support as catalog_writes

    store.tracks.upsert_track('heard-act', 'The act I heard', 'Band & Guest', '', 180,
        credits=[{'name': 'Band', 'id': 'UC_heard'}, {'name': 'Guest', 'id': 'UC_guest'}])
    store.tracks.upsert_track('other-act', 'A different act', 'Band', '', 180, artist_browse_id='UC_other')
    with store.conn:
        extra = catalog_writes.upsert(store.conn, 'catalog-only', 'Scored outside Library', 'Band',
                                      artist_browse_id='UC_heard', library=False)
        store.conn.execute(
            "INSERT INTO recording_vibes(recording_id,vibe,score,support,source) "
            "SELECT recording_id,'relax',.9,1,'heuristic' FROM track_sources WHERE id=?", (extra,))
    assert store.artists.resolve('Band') is None
    _heard(store, 'heard-act')
    monkeypatch.setattr(transient, 'facet_leans', lambda *a: {'artist:Band': 1})
    monkeypatch.setattr(type(store.charts), 'top_artists', lambda *a, **kw: [])
    store.wiki.put('artist:Band', 'artist', 'Band', {
        'title': 'Band', 'extract': 'A complete story.', 'thumbnail': 'http://portrait',
        'url': 'http://wiki/Band', 'matched_genres': []}, NOW)

    assert not into_recently.prepare(store, NOW)
    card, = into_recently.load(store, NOW)[0]
    assert [song['video_id'] for song in card['songs']] == ['heard-act']

    _heard(store, 'other-act')
    assert not into_recently.prepare(store, NOW)
    assert into_recently.load(store, NOW) == ([], False)


def test_card_renders_from_fetched_summary(store, monkeypatch):
    from tests.conftest import seed_catalog_track

    seed_catalog_track(store, 'shoegaze-song', 'A song', 'Band', video_id='shoegaze-song', genre='Shoegaze')
    monkeypatch.setattr(StoryPreparation, 'ranked',
                        lambda s, now, epoch=0: [{"kind": "genre", "subject": "genre:shoegaze",
                                                  "display": "shoegaze"}])
    monkeypatch.setattr(wikipedia, "fetch_summary",
                        lambda kind, display: {"display": "shoegaze", "title": "Shoegaze",
                                               "extract": "Shoegaze is a subgenre of indie rock.\n\nThe second paragraph finishes here.",
                                               "thumbnail": "http://img", "url": "http://wiki/Shoegaze"})
    into_recently.prepare(store, NOW)
    html = _fragment_client(store).get('/test/story-fragment').text
    assert "Into recently" in html
    assert "shoegaze" in html
    assert "Shoegaze is a subgenre" in html
    assert "http://wiki/Shoegaze" in html
    assert 'class="into-read" href="http://wiki/Shoegaze"' in html
    assert '>Read more</a>' in html
    assert '<p>The second paragraph finishes here.</p>' in html
    assert 'aria-label="Read more about shoegaze on Wikipedia"' in html


@pytest.mark.parametrize(('candidates', 'genre', 'expected'), [
    (('british', 'american'), 'Grunge', 'american'),
    (('american', 'british'), 'Grunge', 'american'),
    (('british',), 'Grunge', None),
    (('british', 'american'), 'Rock', None),
])
def test_nirvana_story_resolves_the_recordings_and_replaces_a_cached_homonym(
        store, monkeypatch, candidates, genre, expected):
    from io import BytesIO
    import json
    from types import SimpleNamespace
    from urllib.parse import parse_qs, unquote, urlsplit

    from tests.conftest import seed_catalog_track
    from yt_playlist.controllers.charts import Charts
    from yt_playlist.integrations.wikipedia import WikipediaIAO

    songs = ('Floyd The Barber (Live In Del Mar, California/1991)',
             'About A Girl (Live In Amsterdam, Netherlands/1991)')
    for i, title in enumerate(songs):
        seed_catalog_track(store, f'grunge{i}', title, 'Nirvana', video_id=f'grunge{i}', genre=genre)
    _heard(store, 'grunge0', 'grunge1')
    monkeypatch.setattr(Charts, 'top_artists', lambda *a, **kw: [])
    monkeypatch.setattr(into_recently.transient, 'facet_leans', lambda *a: {'artist:Nirvana': 1})

    articles = {
        'british': {'title': 'Nirvana (British band)',
                    'extract': 'Nirvana formed in London in 1966 and played psychedelic pop. '
                               'Its members later sued the American grunge band with the same name.',
                    'thumbnail': 'https://upload.wikimedia.org/british.jpg',
                    'url': 'https://en.wikipedia.org/wiki/Nirvana_(British_band)'},
        'american': {'title': 'Nirvana (band)',
                     'extract': 'Nirvana was a rock band from Aberdeen, Washington, founded in 1987.',
                     'thumbnail': 'https://upload.wikimedia.org/american.jpg',
                     'url': 'https://en.wikipedia.org/wiki/Nirvana_(band)'},
    }
    british = articles['british']
    store.wiki.put('artist:Nirvana', 'artist', 'Nirvana', british, NOW)
    store.rec_proposals.put_proposals(into_recently.SURFACE, {
        'schema': into_recently.SCHEMA - 1, 'built_at': NOW, 'pending': False,
        'cards': [{**british, 'display': 'Nirvana', 'kind': 'artist', 'subject': 'artist:Nirvana',
                   'color': 'red', 'seed': 'Nirvana', 'genre': None, 'depth': 2}],
    }, NOW)
    assert into_recently.load(store, NOW) == ([], True)

    category_requests = []

    def response(url):
        parts = urlsplit(url)
        params = parse_qs(parts.query)
        if params.get('list') == ['search']:
            return {'query': {'search': [{'title': articles[key]['title']} for key in candidates]}}
        if params.get('prop') == ['categories']:
            titles = params['titles'][0].split('|')
            category_requests.append(titles)
            labels = {'british': 'English psychedelic pop music groups', 'american': 'American grunge groups'}
            return {'query': {'pages': {str(i): {'title': articles[key]['title'],
                'categories': [{'title': 'Category:' + labels[key]}]} for i, key in enumerate(candidates)}}}
        title = unquote(parts.path.rsplit('/', 1)[1]).replace('_', ' ')
        article = next(article for article in articles.values() if article['title'] == title)
        return {'type': 'standard', 'title': title, 'extract': article['extract'],
                'thumbnail': {'source': article['thumbnail']}, 'content_urls': {'desktop': {'page': article['url']}}}

    def fetch(request, *, timeout):
        return BytesIO(json.dumps(response(request.full_url)).encode())

    monkeypatch.setattr(wikipedia, '_iao', WikipediaIAO(open_fn=fetch, pacer=SimpleNamespace(wait=lambda: None)))
    assert not into_recently.prepare(store, NOW)
    assert category_requests == ([[articles[key]['title'] for key in candidates]] if genre == 'Grunge' else [])
    cached = store.wiki.get('artist:Nirvana')
    fragment = _fragment_client(store).get('/test/story-fragment')
    assert british['thumbnail'] not in fragment.text and british['url'] not in fragment.text
    if expected is None:
        assert cached['found'] == 0
        assert into_recently.load(store, NOW) == ([], False)
        return

    article = articles[expected]
    assert cached['matched_genres'] == ['grunge']
    assert all(cached[field] == value for field, value in article.items())
    assert all(article[field] in fragment.text for field in ('extract', 'thumbnail', 'url'))
    card, = fragment.context['cards']
    assert {song['title'] for song in card['songs']} == set(songs)


def test_genre_without_article_image_has_text_layout_instead_of_album_art(store, monkeypatch):
    from tests.conftest import seed_catalog_track
    seed_catalog_track(store, 'ritmo|artist', 'Ritmo', 'Artist', video_id='ritmo', genre='Shoegaze',
                       thumbnail='http://local/ritmo.jpg')
    _heard(store, 'ritmo')
    subject = {"kind": "genre", "subject": "genre:shoegaze", "display": "shoegaze"}
    artist = {'kind': 'artist', 'subject': 'artist:Artist', 'display': 'Artist'}
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: [subject, artist])
    monkeypatch.setattr(wikipedia, 'fetch_summary', lambda kind, display: {
        'title': display, 'extract': f'About {display}.',
        'thumbnail': None if kind == 'genre' else 'http://local/portrait.jpg',
        'url': f'http://wiki/{display}'})
    into_recently.prepare(store, NOW)
    response = _fragment_client(store).get('/test/story-fragment')
    assert len(response.context['cards']) == 2
    assert response.context['cards'][0]['kind'] == 'artist'
    genre = response.context['cards'][1]
    assert genre['thumbnail'] is None
    assert 'into-text-only' in response.text
    assert genre['songs'][0]['title'] == 'Ritmo'
    assert response.text.count('class="into-art"') == 1
    assert 'http://local/ritmo.jpg' in response.text  # Its cover belongs to the song, not the genre.
    assert '>Read more</a>' in response.text


def test_worker_prepares_three_matching_song_cards_and_request_uses_only_the_cache(store, monkeypatch):
    from tests.conftest import seed_catalog_track
    from yt_playlist.controllers.charts import Charts

    subject = {'kind': 'genre', 'subject': 'genre:dub techno', 'display': 'dub techno'}
    for i in range(4):
        seed_catalog_track(store, f'song{i}|band', f'Song {i}', 'Band & Guest', video_id=f'video{i}',
                           genre='Dub Techno', thumbnail=f'http://local/song{i}.jpg')
    seed_catalog_track(store, 'unrelated|band', 'Unrelated', 'Band', video_id='unrelated', genre='Rock')
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: [subject])
    monkeypatch.setattr(wikipedia, 'fetch_summary', lambda *a: {
        'title': 'Dub techno', 'extract': 'A particular scene.', 'thumbnail': 'http://genre/art.jpg',
        'url': 'http://wiki/Dub_techno'})
    assert not into_recently.prepare(store, NOW)

    def forbidden(*a, **kw):
        raise AssertionError('The request must not select or rank story songs')

    monkeypatch.setattr(Charts, 'story_tracks', forbidden)
    response = _fragment_client(store).get('/test/story-fragment')
    assert [song['title'] for song in response.context['cards'][0]['songs']] == ['Song 0', 'Song 1', 'Song 2']
    assert response.text.count('class="into-song"') == 3
    assert response.text.count('data-thumbnail-kind="track"') == 3
    assert response.text.count('class="pl-play"') == 3
    assert 'href="https://music.youtube.com/watch?v=video0"' in response.text
    assert f'href="/artist?artist_id={store.artists.resolve("Band & Guest")}"' in response.text
    assert 'Unrelated' not in response.text
    assert 'into-heading' not in response.text


def test_worker_connects_genre_and_artist_articles_using_recorded_credits(store, monkeypatch):
    from tests.conftest import seed_catalog_track
    from yt_playlist.controllers.recommendation_query import RecommendationQuery

    subjects = [{'kind': kind, 'subject': f'{kind}:{name}', 'display': name} for kind, name in [
        ('artist', 'Rrose'), ('artist', 'Slowdive'), ('genre', 'minimal'),
        ('artist', 'Tin Man'), ('genre', 'shoegaze')]]
    entry = store.tracks.upsert_track('collab', 'Together', 'Rrose & Guest', '', 180,
        credits=[{'name': 'Rrose', 'id': 'UC_rrose'}, {'name': 'Guest', 'id': 'UC_guest'}])
    seed_enrichment(store, entry, 'Minimal', None)
    seed_catalog_track(store, 'slow|slowdive', 'Slow', 'Slowdive', video_id='slow', genre='Shoegaze')
    seed_catalog_track(store, 'acid|tinman', 'Acid', 'Tin Man', video_id='acid', genre='Acid')
    _heard(store, 'collab', 'slow', 'acid')
    for subject in subjects:
        store.wiki.put(subject['subject'], subject['kind'], subject['display'],
            {'extract': f"About {subject['display']}.", 'thumbnail': 'http://img',
             'url': f"http://wiki/{subject['display']}"}, NOW)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: subjects)
    assert not into_recently.prepare(store, NOW)

    def forbidden(*a, **kw):
        raise AssertionError('Connections must be prepared by the worker')

    monkeypatch.setattr(RecommendationQuery, 'artist_genre_years_for', forbidden)
    response = _fragment_client(store).get('/test/story-fragment')
    assert [[c['display'] for c in group] for group in response.context['groups']] == [
        ['Rrose', 'minimal'], ['shoegaze', 'Slowdive'], ['Tin Man']]
    assert response.context['groups'][0][0]['songs'][0]['title'] == 'Together'
    assert response.text.count('into-linked') == 2


@pytest.mark.parametrize('genre,historical', [('Goa Trance', False), ('Shoegaze', True)])
def test_common_or_familiar_genre_supports_an_artist_instead_of_leading(store, monkeypatch, genre, historical):
    from tests.conftest import seed_catalog_track

    seed_catalog_track(store, 'song|band', 'Song', 'Band', video_id='song', genre=genre)
    _heard(store, 'song')
    if historical:
        identity = store.accounts.get_master_account().id
        events = [('song|band', None, NOW - (100 + i) * 86400) for i in range(12)]
        store.history.import_listening_events(identity, events, source='spotify_export', source_timezone='UTC')
    subjects = [{'kind': 'genre', 'subject': f'genre:{genre.lower()}', 'display': genre},
                {'kind': 'artist', 'subject': 'artist:Band', 'display': 'Band'}]
    for subject in subjects:
        store.wiki.put(subject['subject'], subject['kind'], subject['display'],
            {'title': subject['display'], 'extract': f"About {subject['display']}.",
             'thumbnail': 'http://image', 'url': f"http://wiki/{subject['display']}"}, NOW)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: subjects)

    assert not into_recently.prepare(store, NOW)
    response = _fragment_client(store).get('/test/story-fragment')
    group, = response.context['groups']
    assert [card['display'] for card in group] == ['Band', genre]
    assert not group[1]['lead_allowed']
    assert 'data-thread="artist:Band"' in response.text
    assert group[1]['thumbnail'] == 'http://image'


@pytest.mark.parametrize('genre,thumbnail', [('Goa Trance', 'http://genre/image'), ('Dub Techno', None)])
def test_a_common_or_imageless_genre_cannot_be_a_standalone_story(store, monkeypatch, genre, thumbnail):
    subject = {'kind': 'genre', 'subject': f'genre:{genre.lower()}', 'display': genre}
    store.wiki.put(subject['subject'], 'genre', genre,
        {'title': genre, 'extract': 'A complete paragraph.', 'thumbnail': thumbnail,
         'url': 'http://wiki/genre'}, NOW)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: [subject])

    assert not into_recently.prepare(store, NOW)
    assert into_recently.load(store, NOW) == ([], False)


def test_story_rotation_keeps_connected_spreads_whole_within_nine_story_limit(store):
    cards = []
    for i in range(4):
        for j in range(3):
            subject = f'artist:Band {i}-{j}'
            cards.append({'kind': 'artist', 'subject': subject, 'display': f'Band {i}-{j}',
                          'group': f'artist:Band {i}-0', 'extract': 'A complete paragraph.',
                          'thumbnail': 'http://img', 'color': 'var(--accent)', 'seed': subject,
                          'genre': None, 'depth': 2, 'songs': [{'video_id': subject}] if j == 0 else []})
    store.rec_proposals.put_proposals(into_recently.SURFACE, {
        'schema': into_recently.SCHEMA, 'built_at': NOW, 'pending': False, 'cards': cards}, NOW)
    for epoch in range(4):
        selected, pending = into_recently.load(store, NOW, epoch=epoch)
        assert not pending and len(selected) == 9
        groups = into_recently.story_groups(selected)
        assert len(groups) == 3 and all(len(group) == 3 for group in groups)
        assert selected[0]['subject'] == f'artist:Band {epoch}-0'


def test_story_display_skips_songless_groups_and_retains_playable_groups_with_companions(store):
    cards = []
    for i in range(4):
        for j in range(3):
            subject = f'artist:Band {i}-{j}'
            cards.append({'kind': 'artist', 'subject': subject, 'display': f'Band {i}-{j}',
                          'group': f'artist:Band {i}-0', 'extract': 'A complete paragraph.',
                          'thumbnail': 'http://img', 'color': 'var(--accent)', 'seed': subject,
                          'genre': None, 'depth': 2, 'songs': [{'video_id': subject}] if i and j == 1 else []})
    store.rec_proposals.put_proposals(into_recently.SURFACE, {
        'schema': into_recently.SCHEMA, 'built_at': NOW, 'pending': False, 'cards': cards}, NOW)
    selected, pending = into_recently.load(store, NOW)
    assert [c['subject'] for c in selected] == [c['subject'] for c in cards[3:]]
    assert pending and into_recently.refresh_due(store, NOW)


def test_wrong_fresh_articles_are_replaced_before_building_a_related_spread(store, monkeypatch):
    from tests.conftest import seed_catalog_track

    # Broad track tags cannot establish this connection. The corrected artist
    # article explicitly identifies the narrower scene discussed by the genre.
    seed_catalog_track(store, 'hood|hood', 'Untitled', 'Robert Hood', video_id='hood', genre='Techno')
    _heard(store, 'hood')
    subjects = [{'kind': 'artist', 'subject': 'artist:Robert Hood', 'display': 'Robert Hood'},
                {'kind': 'genre', 'subject': 'genre:minimal', 'display': 'minimal'}]
    for subject, wrong in zip(subjects, ['Robert Scott (musician)', 'Minimal music']):
        store.wiki.put(subject['subject'], subject['kind'], subject['display'],
            {'title': wrong, 'extract': 'A story about the wrong subject.',
             'thumbnail': 'http://img', 'url': 'http://wiki/wrong'}, NOW)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: subjects)
    calls = []

    def fetch(kind, display):
        calls.append(display)
        return {'title': 'Minimal techno' if kind == 'genre' else display,
                'extract': 'Minimal techno is a subgenre.' if kind == 'genre' else
                           'Robert Hood is a producer known for minimal techno.',
                'thumbnail': None if kind == 'genre' else 'http://img',
                'url': 'http://wiki/' + display}

    # The first bounded pass corrects the artist; its newly available article
    # then establishes the narrower connection for the following worker pass.
    assert into_recently.prepare(store, NOW, fetch_fn=fetch)
    assert not into_recently.prepare(store, NOW, fetch_fn=fetch)
    assert calls == ['Robert Hood', 'minimal']
    response = _fragment_client(store).get('/test/story-fragment')
    assert [[c['display'] for c in group] for group in response.context['groups']] == [
        ['Robert Hood', 'minimal']]
    assert 'wrong subject' not in response.text
    assert 'Robert Scott' not in response.text


def test_genre_list_articles_do_not_become_stories(store, monkeypatch):
    from tests.conftest import seed_catalog_track

    seed_catalog_track(store, 'dub', 'A song', 'Band', video_id='dub', genre='Dub Techno')
    subject = {"kind": "genre", "subject": "genre:dub techno", "display": "dub techno"}
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: [subject])
    monkeypatch.setattr(wikipedia, 'fetch_summary', lambda *a: {
        'title': 'List of dub techno artists', 'extract': 'This is a list.',
        'thumbnail': None, 'url': 'http://wiki/List'})
    into_recently.prepare(store, NOW)
    assert into_recently.load(store, NOW) == ([], False)
    assert 'This is a list.' not in _fragment_client(store).get('/test/story-fragment').text


def test_specific_topic_redirecting_to_a_genre_primer_is_not_published(store, monkeypatch):
    store.tracks.upsert_track('new-band', 'A song', 'New band', '', 180)
    subjects = [
        {'kind': 'genre', 'subject': 'genre:dub techno', 'display': 'dub techno'},
        {'kind': 'artist', 'subject': 'artist:New band', 'display': 'New band'},
    ]
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: subjects)
    monkeypatch.setattr(wikipedia, 'fetch_summary', lambda *a: None)
    for subject, title in zip(subjects, ['Techno', 'New band']):
        store.wiki.put(subject['subject'], subject['kind'], subject['display'],
            {'title': title, 'extract': f'About {title}.', 'thumbnail': 'http://img',
             'url': f'http://wiki/{title}'}, NOW)
    into_recently.prepare(store, NOW)
    cards, pending = into_recently.load(store, NOW)
    assert [card['display'] for card in cards] == ['New band']
    assert not pending


def test_previous_story_selection_is_reprepared_before_serving(store):
    store.rec_proposals.put_proposals(into_recently.SURFACE, {
        'schema': into_recently.SCHEMA - 1, 'built_at': NOW, 'pending': False,
        'cards': [{'kind': 'genre', 'subject': 'genre:techno', 'display': 'techno',
                   'extract': 'A genre primer.', 'thumbnail': None, 'color': 'var(--accent)',
                   'seed': 'Someone', 'genre': 'techno', 'depth': 2}],
    }, NOW)
    assert into_recently.load(store, NOW) == ([], True)
    assert into_recently.refresh_due(store, NOW)


def test_cached_indie_rock_and_redirected_primers_are_filtered_before_display(store):
    cards = []
    for name, title in [('indie rock', 'Indie rock'), ('shoegaze', 'Alternative rock'),
                        ('dub techno', 'Dub techno')]:
        cards.append({'kind': 'genre', 'subject': f'genre:{name}', 'display': name, 'title': title,
                      'extract': f'About {title}.', 'thumbnail': 'http://genre.jpg' if name == 'dub techno' else None,
                      'lead_allowed': name == 'dub techno', 'color': 'var(--accent)',
                      'seed': None, 'genre': name, 'depth': 2, 'songs': [{'video_id': f'genre-{name}'}]})
    store.rec_proposals.put_proposals(into_recently.SURFACE, {
        'schema': into_recently.SCHEMA, 'built_at': NOW, 'pending': False, 'cards': cards,
    }, NOW)
    result, pending = into_recently.load(store, NOW)
    assert [card['display'] for card in result] == ['dub techno']
    assert pending and into_recently.refresh_due(store, NOW)


def test_card_caches_and_does_not_refetch(store, monkeypatch):
    store.tracks.upsert_track('khruangbin', 'A song', 'Khruangbin', '', 180)
    monkeypatch.setattr(StoryPreparation, 'ranked',
                        lambda s, now, epoch=0: [{"kind": "artist", "subject": "artist:khruangbin",
                                                  "display": "Khruangbin"}])
    calls = {"n": 0}

    def fetch(kind, display):
        calls["n"] += 1
        return {"display": display, "title": "Khruangbin", "extract": "A trio.",
                "thumbnail": None, "url": "http://wiki/K"}
    monkeypatch.setattr(wikipedia, "fetch_summary", fetch)
    into_recently.prepare(store, NOW)
    c = _fragment_client(store)
    c.get('/test/story-fragment')
    c.get('/test/story-fragment')
    assert calls["n"] == 1


def test_prepared_stories_fill_the_collection_without_duplicate_articles(store, monkeypatch):
    subjects = [{"kind": "artist", "subject": f"artist:Band {i}", "display": f"Band {i}"}
                for i in range(12)]
    for i, subject in enumerate(subjects):
        # Two related facets may resolve to the same article. It remains one story.
        page = 0 if i == 1 else i
        store.tracks.upsert_track(f'band-{i}', f'Song {i}', subject['display'], '', 180)
        store.wiki.put(subject["subject"], subject["kind"], subject["display"],
                       {"extract": f"About band {i}.", "thumbnail": f"http://img/{i}",
                        "url": f"http://wiki/Band_{page}"}, 1e12)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a, **kw: subjects)

    def forbidden(*a):
        raise AssertionError("Already cached")

    monkeypatch.setattr(wikipedia, "fetch_summary", forbidden)
    into_recently.prepare(store, NOW)
    cards = _fragment_client(store).get('/test/story-fragment').context['cards']
    assert [card["display"] for card in cards] == ["Band 0", *[f"Band {i}" for i in range(2, 10)]]


def test_worker_lookups_are_bounded_and_do_not_hide_later_cached_stories(store, monkeypatch):
    subjects = [{"kind": "artist", "subject": f"artist:Band {i}", "display": f"Band {i}"}
                for i in range(10)]
    for i, subject in enumerate(subjects):
        store.tracks.upsert_track(f'band-{i}', 'A song', subject['display'], '', 180)
    store.wiki.put(subjects[-1]["subject"], "artist", "Band 9",
                   {"extract": "A cached band.", "thumbnail": "http://img/9", "url": "http://wiki/9"}, 1e12)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a, **kw: subjects)
    lookups = []

    def miss(kind, display):
        lookups.append(display)
        return None

    monkeypatch.setattr(wikipedia, "fetch_summary", miss)
    assert into_recently.prepare(store, NOW)  # another small worker pass will handle the remaining subjects
    cards = _fragment_client(store).get('/test/story-fragment').context['cards']
    assert lookups == ["Band 0", "Band 1", "Band 2"]
    assert [card["display"] for card in cards] == ["Band 9"]


def test_empty_when_no_subject(empty_story_store, monkeypatch):
    store = empty_story_store
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda s, now: [])
    into_recently.prepare(store, NOW)
    r = _fragment_client(store).get('/test/story-fragment')
    assert r.status_code == 200
    assert "Into recently" not in r.text


def test_empty_when_wikipedia_misses(store, monkeypatch):
    store.tracks.upsert_track('nobody', 'A song', 'Nobody', '', 180)
    monkeypatch.setattr(StoryPreparation, 'ranked',
                        lambda s, now, epoch=0: [{"kind": "artist", "subject": "artist:nobody",
                                                  "display": "Nobody"}])
    monkeypatch.setattr(wikipedia, "fetch_summary", lambda kind, display: None)
    into_recently.prepare(store, NOW)
    r = _fragment_client(store).get('/test/story-fragment')
    assert "Into recently" not in r.text


def test_falls_back_to_next_subject_when_first_fails(store, monkeypatch):
    from tests.conftest import seed_catalog_track

    seed_catalog_track(store, 'shoegaze-song', 'A song', 'Band', video_id='shoegaze-song', genre='Shoegaze')
    # The reported bug: a rotation landed on a subject with no Wikipedia page and the card blanked.
    # Now the route walks past the dead subject to the next one that resolves.
    monkeypatch.setattr(StoryPreparation, 'ranked',
                        lambda s, now, epoch=0: [
                            {"kind": "artist", "subject": "artist:nopage", "display": "NoPage"},
                            {"kind": "genre", "subject": "genre:shoegaze", "display": "shoegaze"}])

    def fetch(kind, display):
        if display == "shoegaze":
            return {"display": "shoegaze", "title": "Shoegaze", "extract": "A genre.",
                    "thumbnail": "http://img", "url": "http://wiki/Shoegaze"}
        return None
    monkeypatch.setattr(wikipedia, "fetch_summary", fetch)
    into_recently.prepare(store, NOW)
    html = _fragment_client(store).get('/test/story-fragment').text
    assert "shoegaze" in html and "A genre." in html    # fell through the failed first subject


def test_artist_card_uses_local_thumbnail_color_and_cta(store, monkeypatch):
    from tests.conftest import seed_catalog_track
    seed_catalog_track(store, 'k|khruangbin', 'T', 'Khruangbin', track_id=1, video_id='khruangbin',
                       thumbnail='http://local/k.jpg')
    store.conn.commit()
    monkeypatch.setattr(StoryPreparation, 'ranked',
                        lambda s, now, epoch=0: [{"kind": "artist", "subject": "artist:Khruangbin",
                                                  "display": "Khruangbin"}])
    monkeypatch.setattr(wikipedia, "fetch_summary",
                        lambda kind, display: {"display": "Khruangbin", "title": "Khruangbin",
                                               "extract": "A trio.", "thumbnail": None, "url": "http://wiki/K"})
    into_recently.prepare(store, NOW)
    html = _fragment_client(store).get('/test/story-fragment').text
    assert "http://local/k.jpg" in html                 # fell back to the local thumbnail
    assert 'class="into-subject"' in html and "--subj" in html
    assert "/clusters?seed=Khruangbin" in html and "depth=2" in html  # explore CTA deep-link
    assert "label=Khruangbin" in html                   # names the new canvas (switcher badge)


def test_card_hidden_when_no_thumbnail_anywhere(store, monkeypatch):
    monkeypatch.setattr(StoryPreparation, 'ranked',
                        lambda s, now, epoch=0: [{"kind": "artist", "subject": "artist:Ghost",
                                                  "display": "Ghost"}])
    monkeypatch.setattr(wikipedia, "fetch_summary",
                        lambda kind, display: {"display": "Ghost", "title": "Ghost",
                                               "extract": "Spooky.", "thumbnail": None, "url": "u"})
    into_recently.prepare(store, NOW)
    assert "Into recently" not in _fragment_client(store).get('/test/story-fragment').text


def test_refresh_failure_preserves_stale_card_and_retries(store, monkeypatch):
    store.tracks.upsert_track('khruangbin', 'A song', 'Khruangbin', '', 180)
    subj = {"kind": "artist", "subject": "artist:Khruangbin", "display": "Khruangbin"}
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a, **kw: [subj])
    store.wiki.put(subj["subject"], "artist", "Khruangbin",
                   {"extract": "A trio.", "thumbnail": "http://img", "url": "http://wiki"}, 0)
    calls = []

    def failed(*args):
        calls.append(args)
        raise wikipedia.LookupUnavailable("offline")

    monkeypatch.setattr(wikipedia, "fetch_summary", failed)
    assert not into_recently.prepare(store, NOW)  # an outage uses retry backoff, not a busy worker loop
    client = _fragment_client(store)
    assert "A trio." in client.get('/test/story-fragment').text
    assert "A trio." in client.get('/test/story-fragment').text
    assert len(calls) == 1
    assert store.wiki.get(subj["subject"])["fetched_at"] == 0
    deadline = store.wiki._retry_after[subj["subject"]]
    assert not store.wiki.should_refresh(subj["subject"], store.wiki.get(subj["subject"]), deadline - 1)
    assert store.wiki.should_refresh(subj["subject"], store.wiki.get(subj["subject"]), deadline)
    into_recently.refresh_summary(store, subj, deadline,
                                  lambda *a: {"extract": "Recovered", "thumbnail": "http://new"})
    assert store.wiki.get(subj["subject"])["extract"] == "Recovered"
    assert subj["subject"] not in store.wiki._retry_after


def test_cold_fragment_and_prepared_reads_do_no_ranking_or_schedule_work(store, monkeypatch):
    client = _fragment_client(store)

    def forbidden(*a, **kw):
        raise AssertionError("Story preparation must stay in the worker")

    monkeypatch.setattr(StoryPreparation, 'ranked', forbidden)
    monkeypatch.setattr(StoryPreparation, 'decorate', forbidden)
    monkeypatch.setattr(wikipedia, "fetch_summary", forbidden)
    monkeypatch.setattr(client.app.state.ctx.rec_worker, '_schedule', forbidden)
    response = client.get('/test/story-fragment')
    assert response.status_code == 200
    assert 'aria-label="Preparing your stories"' in response.text
    card = {"kind": "artist", "subject": "artist:Band", "display": "Band", "extract": "A band.",
            "thumbnail": "http://img", "url": "http://wiki/Band", "color": "var(--accent)",
            "seed": "Band", "genre": None, "depth": 2,
            "songs": [{"video_id": "band-song", "title": "A song", "artist": "Band"}]}
    store.rec_proposals.put_proposals(into_recently.SURFACE,
        {"schema": into_recently.SCHEMA, "built_at": NOW, "cards": [card], "pending": False}, NOW)
    response = client.get('/test/story-fragment')
    assert "A band." in response.text
    assert 'aria-label="Read about Band on Wikipedia"' in response.text


def test_worker_drains_small_story_batches_without_rebuilding_home_or_models(store, monkeypatch):
    import logging
    from types import SimpleNamespace
    from yt_playlist.core.activity import Activity
    from yt_playlist.rec import home_prepared, rec_worker
    from yt_playlist.rec.worker_queue import Job

    subjects = [{"kind": "artist", "subject": f"artist:Band {i}", "display": f"Band {i}"}
                for i in range(9)]
    for i, subject in enumerate(subjects):
        store.tracks.upsert_track(f'band-{i}', f'Song {i}', subject['display'], '', 180)
    store.tracks.upsert_track('new-band', 'A new song', 'New band', '', 180)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: subjects)
    calls = []
    now, monotonic = NOW, 100
    previous = None

    def fetch(kind, display):
        calls.append(display)
        assert not store.conn.in_transaction
        if previous is not None:
            assert store.rec_proposals.get_proposals(into_recently.SURFACE) == previous
        return {"extract": "About the band.", "thumbnail": "http://img", "url": "http://wiki/" + display}

    monkeypatch.setattr(wikipedia, "fetch_summary", fetch)
    monkeypatch.setattr(rec_worker, 'time', SimpleNamespace(monotonic=lambda: monotonic))
    worker = rec_worker.RecWorker(SimpleNamespace(store=store, work=Activity(), logger=logging.getLogger(__name__),
                                                 now_fn=lambda: now))
    launches = []
    monkeypatch.setattr(worker, "_start_loop", lambda: launches.append(True))

    def drain():
        while True:
            before = len(calls)
            again = worker.work.coordinator.call(worker._advance)
            assert len(calls) - before <= into_recently.MAX_SUMMARY_FETCHES
            if again is None:
                break

    def forbidden(*a, **kw):
        raise AssertionError("Article work must not rebuild recommendation collections")

    monkeypatch.setattr(home_prepared, "prepare_discovery", forbidden)
    monkeypatch.setattr(home_prepared, "prepare_revisit", forbidden)
    monkeypatch.setattr(worker, "_rebuild", forbidden)
    assert worker.tasks.stories_due()
    for _ in range(10):
        worker._schedule(full=False, stories=True)
    assert launches == [True] and worker.jobs.has(Job.STORIES)
    try:
        drain()
        cards, pending = into_recently.load(store, NOW)
        assert len(cards) == 9 and not pending
        assert calls == [subject["display"] for subject in subjects]
        assert not worker.busy
        previous = store.rec_proposals.get_proposals(into_recently.SURFACE)

        interval = worker.groom_interval_s
        monotonic += interval
        now += interval
        assert not worker.tasks.stories_due() and not worker.jobs

        subjects.insert(0, {'kind': 'artist', 'subject': 'artist:New band', 'display': 'New band'})
        monotonic += into_recently.MAX_AGE_S
        now += into_recently.MAX_AGE_S
        assert worker.tasks.stories_due()
        worker._schedule(full=False, stories=True)
        assert launches == [True, True] and worker.jobs.has(Job.STORIES)
        assert store.rec_proposals.get_proposals(into_recently.SURFACE) == previous
        drain()
        cards, pending = into_recently.load(store, now)
        assert len(cards) == 9 and cards[0]['display'] == 'New band' and not pending
        assert calls[-1] == 'New band'
    finally:
        worker.shutdown()
        worker.work.close_admission()
        worker.work.coordinator.shutdown()
        assert worker.work.coordinator.join(5)
        assert worker.work.wait(5)
        worker.finish_shutdown()


def test_readable_genre_clusters_survive_misses_and_keep_developed_article_near_the_top(store, monkeypatch):
    from tests.conftest import seed_catalog_track

    subjects = []
    # The first two minimal artists have no article; they must not occupy the
    # companion slots ahead of a readable artist after the old twelve-item cutoff.
    for i in range(14):
        name = f'No article {i}'
        subjects.append({'kind': 'artist', 'subject': f'artist:{name}', 'display': name})
        store.wiki.put(f'artist:{name}', 'artist', name, None, NOW)
        if i < 2:
            seed_catalog_track(store, f'empty{i}', 'Empty', name, video_id=f'empty{i}', genre='Minimal')
    for genre, artist, words in [('Minimal', 'Minimal artist', 45),
                                  ('Indie Pop', 'Pop artist', 35),
                                  ('Alternative Rock', 'Developed artist', 149)]:
        seed_catalog_track(store, artist, 'A song', artist, video_id=artist, genre=genre)
        _heard(store, artist)
        for kind, name in [('genre', genre.lower()), ('artist', artist)]:
            subject = {'kind': kind, 'subject': f'{kind}:{name}', 'display': name}
            subjects.append(subject)
            store.wiki.put(subject['subject'], kind, name, {
                'title': 'Minimal techno' if name == 'minimal' else name,
                'extract': ('A complete paragraph. ' * (words // 3)) if kind == 'artist' else f'About {genre}.',
                'thumbnail': 'http://portrait' if kind == 'artist' else None,
                'url': f'http://wiki/{name}'}, NOW)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: subjects)

    def unexpected_fetch(*a):
        raise AssertionError('All candidates have a fresh confirmed answer')

    assert not into_recently.prepare(store, NOW, fetch_fn=unexpected_fetch)
    groups = _fragment_client(store).get('/test/story-fragment').context['groups']
    assert [[card['display'] for card in group] for group in groups] == [
        ['Developed artist', 'alternative rock'], ['Minimal artist', 'minimal'], ['Pop artist', 'indie pop']]
    assert all(not group[1]['lead_allowed'] for group in groups)


def test_cached_genre_list_is_replaced_with_an_actual_context_article(store, monkeypatch):
    from tests.conftest import seed_catalog_track

    seed_catalog_track(store, 'band', 'Song', 'Band', video_id='band', genre='Rock')
    _heard(store, 'band')
    subjects = [{'kind': kind, 'subject': f'{kind}:{name}', 'display': name}
                for kind, name in [('genre', 'rock'), ('artist', 'Band')]]
    store.wiki.put('genre:rock', 'genre', 'rock', {'title': 'List of rock genres',
        'extract': 'A list.', 'url': 'http://wiki/List'}, NOW)
    store.wiki.put('artist:Band', 'artist', 'Band', {'title': 'Band', 'extract': 'Band is a rock band.',
        'thumbnail': 'http://portrait', 'url': 'http://wiki/Band'}, NOW)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: subjects)
    calls = []

    def fetch(kind, display):
        calls.append(display)
        return {'title': 'Rock music', 'extract': 'An actual paragraph about rock music.',
                'thumbnail': None, 'url': 'http://wiki/Rock_music'}

    assert not into_recently.prepare(store, NOW, fetch_fn=fetch)
    assert calls == ['rock']
    cards, _ = into_recently.load(store, NOW)
    assert [card['display'] for card in cards] == ['Band', 'rock']
    assert not cards[1]['lead_allowed'] and 'A list.' not in cards[1]['extract']


def test_coarse_tags_and_original_artist_biographies_do_not_make_remixes_rock_examples(store, monkeypatch):
    from tests.conftest import seed_catalog_track

    artists = [
        ('suzuki', 'KEIICHI SUZUKI', "Satellite Serenade (The Orb's Transasianexpress Mix) [Mixed]",
         'A composer who co-founded a rock band and also wrote video game soundtracks.'),
        ('yuuf', 'Yuuf', 'Silky Spring', 'An instrumental group blending psychedelia and global sounds.'),
        ('band', 'Guitar band', 'Guitar song', 'A rock band known for its guitar songs.'),
    ]
    subjects = [{'kind': 'genre', 'subject': 'genre:rock', 'display': 'rock'}]
    store.wiki.put('genre:rock', 'genre', 'rock', {'title': 'Rock music', 'extract': 'About rock music.',
        'url': 'http://wiki/Rock'}, NOW)
    for video, artist, title, extract in artists:
        seed_catalog_track(store, video, title, artist, video_id=video, genre='Rock')
        subject = {'kind': 'artist', 'subject': f'artist:{artist}', 'display': artist}
        subjects.append(subject)
        store.wiki.put(subject['subject'], 'artist', artist, {'title': artist, 'extract': extract,
            'thumbnail': 'http://portrait', 'url': f'http://wiki/{video}'}, NOW)
    _heard(store, 'suzuki', 'yuuf', 'band')
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: subjects)

    assert not into_recently.prepare(store, NOW)
    cards, pending = into_recently.load(store, NOW)
    assert not pending
    groups = into_recently.story_groups(cards)
    rock_group, = [group for group in groups if any(c['kind'] == 'genre' for c in group)]
    assert [card['display'] for card in rock_group] == ['Guitar band', 'rock']
    assert [song['title'] for song in rock_group[1]['songs']] == ['Guitar song']
    assert {'KEIICHI SUZUKI', 'Yuuf'} <= {card['display'] for card in cards}


def test_story_connection_uses_recent_recording_instead_of_artists_dominant_old_genre(store, monkeypatch):
    from tests.conftest import seed_catalog_track

    for i in range(4):
        seed_catalog_track(store, f'old{i}', f'Old guitar song {i}', 'Changing artist',
                           video_id=f'old{i}', genre='Rock')
    seed_catalog_track(store, 'new', 'Current sound', 'Changing artist', video_id='new', genre='Dub Techno')
    _heard(store, 'new')
    subjects = [{'kind': kind, 'subject': f'{kind}:{name}', 'display': name}
                for kind, name in [('artist', 'Changing artist'), ('genre', 'rock'), ('genre', 'dub techno')]]
    for subject in subjects:
        store.wiki.put(subject['subject'], subject['kind'], subject['display'], {
            'title': subject['display'], 'extract': 'A complete paragraph.', 'thumbnail': 'http://portrait',
            'url': f"http://wiki/{subject['display']}"}, NOW)
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: subjects)

    assert not into_recently.prepare(store, NOW)
    cards, _ = into_recently.load(store, NOW)
    assert {card['display'] for card in cards} == {'Changing artist', 'dub techno'}


def test_only_visible_known_stories_count_and_fragment_polls_do_not_count_again(store, monkeypatch):
    from tests.home_fixture_support import returning_listener
    from tests.test_music_search import wait_for_projection

    returning_listener(store, 'vibes')
    _prepare_usable_stories(store, monkeypatch, 3)
    with _client(store) as client:
        for _ in range(2):
            assert client.get('/home/into-recently').status_code == 200
        assert store.rec_ledger.story_views() == {}
        for subjects in [['artist:Band'], ['artist:Band', 'artist:Unknown'], ['artist:Band']]:
            assert client.post('/home/into-recently/impressions', json={'subjects': subjects}).status_code == 204
        wait_for_projection(store.playback_feedback.pending, 0)
        assert store.rec_ledger.story_views() == {'artist:Band': {'views': 1, 'last_shown': NOW}}


@pytest.mark.parametrize('cache_failure', [False, True], ids=['delayed-cache', 'failed-cache'])
def test_new_stories_render_before_cache_save_finishes(
        file_backed_store, monkeypatch, caplog, cache_failure):
    from tests.home_fixture_support import returning_listener
    from yt_playlist.core.worker_coordinator import BACKGROUND, require_compute_phase

    store = file_backed_store
    returning_listener(store, 'vibes')
    subjects = [{'kind': 'artist', 'subject': 'artist:' + name, 'display': name}
                for name in ['Band', 'Second artist', 'Third artist']]
    for index, subject in enumerate(subjects):
        store.tracks.upsert_track(f'story{index}', f'Song {index}', subject['display'],
                                  thumbnail='http://cover')
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *_: subjects)
    entered, release = Event(), Event()
    put = store.wiki.put

    def save(*args, **kwargs):
        assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 0
        entered.set()
        assert release.wait(10)
        if cache_failure:
            raise OSError('Controlled unavailable article cache')
        return put(*args, **kwargs)

    def fetch(kind, display):
        require_compute_phase()
        assert store.conn.execute('PRAGMA query_only').fetchone()[0] == 1
        return {'title': display, 'extract': f'The newly fetched story about {display}.',
                'thumbnail': 'http://portrait', 'url': f'http://wiki/{display}'}

    monkeypatch.setattr(store.wiki, 'put', save)
    app = create_app(store, dict, now_fn=lambda: NOW, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        work = app.state.ctx.work
        preparation = work.start_worker(lambda: into_recently.prepare(store, NOW, fetch_fn=fetch))
        try:
            assert not preparation.result(5)
            assert entered.wait(5)
            response = client.get('/home/into-recently')
            assert response.status_code == 200
            assert len(response.context['groups']) == 3
            with store.read_view() as reader:
                for index, subject in enumerate(subjects):
                    assert f'The newly fetched story about {subject["display"]}.' in response.text
                    assert f'Song {index}' in response.text
                    assert reader.wiki.get(subject['subject']) is None
            assert not release.is_set()
        finally:
            release.set()
        work.coordinator.submit(lambda: None, priority=BACKGROUND).result(5)
        assert client.get('/home/into-recently').text == response.text
        assert all(bool(store.wiki.get(s['subject'])) == (not cache_failure) for s in subjects)
        assert any('Controlled unavailable article cache' in str(row.exc_info)
                   for row in caplog.records) == cache_failure


def test_visible_story_acknowledgement_returns_while_writer_is_busy(file_backed_store, monkeypatch):
    from tests.home_fixture_support import returning_listener
    from tests.test_rating_capture import eventually

    store = file_backed_store
    returning_listener(store, 'vibes')
    _prepare_usable_stories(store, monkeypatch, 3)
    app = create_app(store, dict, now_fn=lambda: NOW, background_work=False)
    entered, release = Event(), Event()

    def write():
        entered.set()
        assert release.wait(10)

    with TestClient(app, base_url='http://localhost') as client:
        writer = app.state.ctx.work.submit(write)
        try:
            assert entered.wait(5)
            response = client.get('/home/into-recently')
            assert response.status_code == 200 and 'A complete story.' in response.text
            assert client.post('/home/into-recently/impressions',
                json={'subjects': ['artist:Band']}).status_code == 204
            assert not writer.done()
            assert len(list(store.choice_capture.file.rows(kind='story'))) == 1
            with store.read_view() as reader:
                assert reader.rec_ledger.story_views() == {}
            assert client.get('/home/into-recently').text == response.text
        finally:
            release.set()
        writer.result(5)
        eventually(lambda: store.rec_ledger.story_views()
                   == {'artist:Band': {'views': 1, 'last_shown': NOW}})
        eventually(lambda: not list(store.choice_capture.file.rows(kind='story')))


def test_story_variety_waits_for_next_edition_and_survives_restart(
        tmp_path, monkeypatch, native_sql_calls):
    from tests.genre_catalog_support import bound_catalog
    from yt_playlist.composition.store import Store

    bound_catalog(monkeypatch, entries=())
    subjects = [{'kind': 'artist', 'subject': f'artist:Band {i}', 'display': f'Band {i}'} for i in range(15)]
    monkeypatch.setattr(StoryPreparation, 'ranked', lambda *a: subjects)
    # Bootstrap and reporting connection admission are below story selection.
    # Keep the private WAL file, actual publication guards, all fifteen stories
    # and the genuine close/reopen startup that proves persisted variety.
    with bounded_consumer_schema(()) as schema, _file_consumer_store(tmp_path, schema) as store:
        path = store._db_path
        with reuse_reporting_reader(store, monkeypatch):
            for i, subject in enumerate(subjects):
                store.tracks.upsert_track(f'band-{i}', f'Song {i}', subject['display'], '', 180)
                store.wiki.put(subject['subject'], 'artist', subject['display'], {
                    'title': subject['display'], 'extract': 'About the band.', 'thumbnail': 'http://portrait',
                    'url': 'http://wiki/' + subject['display']}, NOW)
            into_recently.prepare(store, NOW)
            original, _ = into_recently.load(store, NOW)
            assert [s['subject'] for s in original] == [s['subject'] for s in subjects[:9]]
            store.rec_ledger.record_story_views([s['subject'] for s in original], NOW)
            # More warming/polling must not replace an article while it is being read.
            into_recently.prepare(store, NOW + 60)
            assert into_recently.load(store, NOW + 60)[0] == original
    # A later edition uses persisted visible history, not only the top taste ranks.
    store = Store(path)
    with closing(store.conn), schema_inspection.reuse_tables(store.conn):
        store.conn.execute('PRAGMA synchronous=OFF')
        store.init_schema()
        with reuse_reporting_reader(store, monkeypatch):
            later = NOW + 2 * 86400
            into_recently.prepare(store, later)
            selected, _ = into_recently.load(store, later)
            assert {s['subject'] for s in subjects[9:]} <= {s['subject'] for s in selected}
            assert len(selected) == 9
