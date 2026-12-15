"""Complete Home commands over bounded collaborators, with SQLite forbidden."""
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.repository_mock_support import no_database, repository_store
from yt_playlist.controllers.album_menu import AlbumMenu
from yt_playlist.controllers.home_board import HomeBoard
from yt_playlist.controllers.home_navigation import HomeNavigation
from yt_playlist.controllers.home_tuning import HomeTuning
from yt_playlist.rec import album_choices, album_tuning, home_cards, mix_tuning, vibe_readiness

pytestmark = pytest.mark.usefixtures('no_database')


def board(result):
    calls = []
    def effect(name, value=None):
        def run(*args, **kwargs):
            calls.append((name, args, kwargs))
            return value
        return run
    command = HomeBoard(load=effect('load', {'genre_options': [{'family': 'jazz'}]}),
        cards=effect('cards', result), starter=lambda value, now: value,
        present=effect('present'), audit=effect('audit'), tuning=lambda now: True, remaining=lambda now: 12,
        fingerprint=lambda payload, now: {}, modes=lambda: True, current_vibe=lambda now: 'relax',
        discovery=lambda payload, now: {}, artist_images=effect('images'), busy=lambda: False,
        pool=effect('pool'), refresh=effect('refresh', result.protos[0]), ledger=Mock(spec_set=['refresh_card']),
        parameter=lambda name: 5, close=effect('close'), epoch=lambda: 4, start_pool=effect('start_pool', 'job-1'))
    return command, calls


def test_live_board_captures_exposure_and_audit_for_an_explicit_adjustment():
    result = home_cards.CardsResult([{'lane': 'wheelhouse', 'tracks': [{'key': 'exact recording'}]}], [],
                                   None, None, [], [], 0, '')
    command, calls = board(result)
    model = command.query(None, 1000, changed=True, path='/home/vibe')
    assert [name for name, _, _ in calls] == ['cards', 'present', 'audit']
    assert calls[1][1] == (result, 1000)
    assert calls[-1][1] == (result.protos, 1000, '/home/vibe')
    assert model['protos'] == result.protos


def test_rotation_closes_current_window_and_rejects_stale_pool_epoch_without_starting_work():
    command, calls = board(home_cards.CardsResult([{'lane': 'comfort'}], [], None, None, [], [], 0, ''))
    command.refresh_all(1000, 'held')
    command.ledger.refresh_card.assert_called_once_with('cards', 5, 1000)
    assert calls[0] == ('close', (1000,), {'opportunity_id': 'held'})
    parameters = {'lane': 'comfort', 'epoch': 3, 'include_genres': ['jazz'], 'avoid_genres': []}
    with pytest.raises(ValueError):
        command.request_pool('library_pool', parameters, [], 1000)
    assert all(name != 'start_pool' for name, _, _ in calls)
    assert command.request_pool('library_pool', {**parameters, 'epoch': 4}, ['exact recording'], 1000) == 'job-1'
    assert calls[-1][1][2] == ['exact recording']


def test_album_query_selects_real_menu_and_captures_evidence_notes_listening():
    items = [{'browse_id': f'album-{i}', 'title': f'Album {i}', 'artist': f'Artist {i}',
              'genre': 'Jazz', 'score': 1, 'features': {}} for i in range(8)]
    payload = {'items': items, 'album_pool': {}, 'context': {'score_generation': 'ordinary'}}
    store = repository_store(rec_proposals={'get_proposals': {}, 'put_proposals': None},
        notes={'capture_request': set()}, ledger={}, genres={'feature_axes': {'Jazz': ('jazz', None)}}, settings={})
    present, capture, listening = Mock(return_value='held-menu'), Mock(), Mock(side_effect=lambda ids: {
        key: {'complete': True, 'tracks': 2, 'plays': 4} for key in ids})
    def select(pool, now, controls, epoch, genres, **kwargs):
        selected, policy = album_choices.menu(pool, controls, epoch, genres,
            exclude=kwargs['exclude'], genre_axes={'Jazz': ('jazz', None)})
        return pool, selected, policy
    command = AlbumMenu(store.rec_proposals, store.notes, store.ledger, store.genres, store.settings,
        prepared=lambda now: payload, current=lambda: {}, epoch=lambda: 2,
        tuning=lambda now: {'values': {'novelty': .5}, 'genres': [], 'remaining': 25},
        defaults=lambda: {'novelty': .5}, excluded=lambda epoch: [], select=select,
        listening=listening, read_notes=lambda album: 'Prepared note', present=present, close=Mock(),
        opportunity=Mock(), capture=capture, worker_available=True, logger=Mock())
    model = command.query(1000)
    assert model['albums'] and len(model['albums']) <= 8
    assert model['opportunity_id'] == 'held-menu'
    assert all(album['familiarity']['level'] == 'familiar' for album in model['albums'])
    assert all(album['notes'] == 'Prepared note' for album in model['albums'])
    offered = present.call_args.args[0]
    assert [row['id'] for row in offered] == [row['browse_id'] for row in model['albums']]
    assert present.call_args.kwargs['context']['album_menu']['temporary_until'] == 1025
    store.notes.capture_request.assert_called_once()
    assert present.call_args.kwargs['context']['score_generation'] == 'ordinary'
    store.rec_proposals.put_proposals.assert_not_called()


def test_tuning_changes_effective_weight_and_pinning_preserves_existing_lean():
    store = repository_store(settings={'get_setting': None}, model={'get_weights': {'genre:jazz': 2.},
        'set_lean': None, 'unhide_facet': None, 'get_lean': 1.4, 'get_leans': {'genre:jazz': 1.4}},
        proposals={}, ledger={}, genres={})
    command = HomeTuning(store.settings, store.model, store.proposals, store.ledger, store.genres,
        adjusting=lambda now: nullcontext(), parameter=lambda name: 30., set_parameter=Mock(), epoch=lambda: 0,
        prepared=Mock(), picker=Mock(), reset=Mock(), fingerprint=Mock())
    command.steer('genre:jazz', 3., 1000)
    store.model.set_lean.assert_called_once_with('genre:jazz', 1.5, 1000)
    command.pin('genre:jazz', 1001)
    assert store.model.set_lean.call_count == 1
    assert mix_tuning.expiry_values('0', None, mix_tuning.TTL_S)['vibe']
    independent = mix_tuning.expiry_values('0', str(mix_tuning.TTL_S), mix_tuning.TTL_S)
    assert independent['ordinary'] and not independent['vibe']


def test_navigation_bounds_story_visibility_and_rejects_unconfirmed_playback():
    store = repository_store(settings={'set_setting': None}, proposals={'get_proposals': {
        'cards': [{'subject': 'known'}]}}, ledger={'record_story_views': None})
    respond, capture = Mock(), Mock()
    command = HomeNavigation(store.settings, store.proposals, store.ledger, retained=lambda panel: False,
        stories=Mock(), epoch=lambda: 0, respond=respond, capture=capture)
    command.story_impressions(['known', 'forged'], 10)
    capture.record.assert_called_once_with('story', {'subjects': ['known']}, 10)
    store.ledger.record_story_views.assert_not_called()
    assert not command.response('held', 'option', 'start', 11)
    respond.assert_not_called()
    assert command.response('held', 'option', 'choice', 12)
    respond.assert_called_once_with('held', 'choice', 12, option_id='option', visible=())


def test_readiness_rule_requires_full_supported_and_distinct_menus():
    def menu(prefix):
        return [{'tracks': [{'key': f'{prefix}-{i}-{j}', 'supported': ['relax', 'energize']}
                            for j in range(4)]} for i in range(4)]
    first = menu('first')
    assert not vibe_readiness.ready_values([('relax', first), ('energize', first)])
    assert vibe_readiness.ready_values([('relax', first), ('energize', menu('second'))])
    first[0]['tracks'][0]['supported'] = []
    assert not vibe_readiness.ready_values([('relax', first), ('energize', menu('second'))])


def test_complete_home_query_captures_page_then_presenter_renders_supplied_model():
    from pathlib import Path
    from jinja2 import Environment, FileSystemLoader
    from yt_playlist.controllers.home_query import HomeQuery
    store = repository_store(settings={'get_setting': '1'}, accounts={'get_accounts': [1]},
                             model={'muted_artists': {'muted'}})
    feed = dict(protos=[], slots=[], genre_options=[{'family': 'jazz', 'label': 'Jazz'}],
                requested_genres=[], epoch=3, vibe='', vibe_request={}, preparing=False)
    board = Mock(spec_set=['load', 'artist_images', 'feed', 'busy'])
    board.load.return_value = {'generation': 'committed'}
    board.feed.return_value = feed
    board.busy.return_value = False
    albums, stories, radio_tracks = Mock(return_value={'albums': []}), Mock(return_value={'cards': []}), Mock()
    visit, growth, revisit, radio = Mock(), Mock(return_value={'nodes': []}), Mock(), Mock()
    command = HomeQuery(store.settings, store.accounts, store.model, board,
        artists_required=lambda: False, setup_completed=lambda: True, update=lambda: None,
        recap=lambda now: {'month': 'November'}, spotify=lambda **_: {'dismissed': True},
        radio=radio, radio_tracks=radio_tracks, revisit=revisit, access=lambda panel: False,
        earned=lambda: {'directions', 'radio', 'album-choices', 'recent', 'discover', 'rediscover', 'tv'}, visit=visit,
        growth=growth, reminders=Mock(return_value={}), albums=albums, stories=stories,
        preferred=lambda: 'directions', tv_minutes=lambda: 60, actions=lambda now: [],
        sync=lambda now: {}, writable=lambda: True, vibes_access=Mock(return_value=True))
    shell = command.page(1000)
    assert shell['home_panel_deferred'] is True
    assert shell['growth']['vibes_access'] is True
    board.feed.assert_not_called()
    visit.assert_not_called()
    for panel in ('directions', 'radio', 'album-choices', 'recent', 'discover', 'rediscover', 'tv'):
        shell = command.page(1000, requested=panel)
        assert shell['home_panel_deferred'] is True
        assert shell['growth']['vibes_access'] is True
    for hidden_query in (radio, radio_tracks, albums, stories, revisit):
        hidden_query.assert_not_called()
    board.load.assert_not_called()
    board.feed.assert_not_called()
    visit.assert_not_called()
    growth.reset_mock()
    model = command.page(1000, requested='directions', fragment=True)
    assert model['album_board'] is None and model['story_board'] is None
    assert model['spotify_library_job'] is None and model['muted_count'] == 1
    for hidden_query in (radio, radio_tracks, albums, stories, revisit):
        hidden_query.assert_not_called()
    growth.assert_not_called()
    visit.assert_called_once_with('directions')
    board.feed.assert_called_once_with({'generation': 'committed'}, 1000,
        lazy_tuning=True, record=True, path='/', attempt=0, complete_only=True)
    unlocks = command.page(1000, requested='unlocks', fragment=True)
    assert unlocks['home_panel_deferred'] is False
    growth.assert_called_once_with(1000)
    # Rendering has only detached values. Any accidental query after acquisition fails.
    for repository in (store.settings, store.accounts, store.model, board):
        for operation in repository._mock_children.values():
            operation.side_effect = AssertionError('Presenter acquired facts')
    from yt_playlist.web.routes.home_views import card_view
    supplied = card_view(model)
    templates = Path(__file__).parents[2] / 'src/yt_playlist/web/templates'
    environment = Environment(loader=FileSystemLoader(templates))
    html = environment.get_template('_partials/mode_cards.html').render(supplied)
    assert 'data-epoch="3"' in html and 'Jazz' in html and 'home-mode-cards' in html


def test_clicked_pool_plan_releases_capture_before_publishing():
    from yt_playlist.controllers.pool_preparation import LibraryPoolPreparation
    events = []
    recommendations = Mock(spec_set=['save_clicked_pool', 'available'])
    recommendations.available.return_value = True
    capture = SimpleNamespace(calculate=lambda now, parameters: [{'key': 'exact'}],
        recommendations=recommendations, serial=lambda: 42,
        release=lambda: events.append('release'), publish=lambda work, **kw: work())
    recommendations.save_clicked_pool.side_effect = lambda *args: events.append('publish') or True
    command = LibraryPoolPreparation(recommendations, vibe=lambda now: '',
        scheduled=Mock(), snapshot=lambda: nullcontext(capture))
    parameters = {'lane': 'comfort'}
    assert command.prepare(1000, parameters) == {'empty': False}
    assert events == ['release', 'publish']
    recommendations.save_clicked_pool.assert_called_once_with(
        'home_pool:comfort', {'parameters': parameters, 'tracks': [{'key': 'exact'}]}, 1000)


def test_active_radio_renders_inline_and_radio_fragment_skips_home_shell_queries():
    from yt_playlist.controllers.home_query import HomeQuery

    store = repository_store(settings={'get_setting': '1'}, accounts={'get_accounts': [1]},
                             model={'muted_artists': set()})
    board = Mock(spec_set=['load', 'artist_images', 'feed', 'busy'])
    update = Mock(return_value=None)
    spotify = Mock(return_value={'dismissed': True})
    spotify_history = Mock(return_value={'dismissed': True})
    sync = Mock(return_value={})
    reminders = Mock(return_value={})
    growth = Mock(return_value={'nodes': []})
    vibes_access = Mock(return_value=True)
    radio_tracks = Mock(return_value=[{'key': 'k1', 'title': 'Song'}])
    radio = Mock(return_value={'state': {'active': True, 'playlist_id': 7}})
    active = False
    command = HomeQuery(store.settings, store.accounts, store.model, board,
        artists_required=lambda: False, setup_completed=lambda: True, update=update,
        recap=lambda now: None, spotify=spotify, spotify_history=spotify_history,
        radio=radio, radio_tracks=radio_tracks, radio_active=lambda: active,
        revisit=Mock(), access=lambda panel: False, earned=lambda: {'directions', 'radio'},
        visit=Mock(), growth=growth, reminders=reminders, albums=Mock(), stories=Mock(),
        preferred=lambda: 'directions', tv_minutes=lambda: 60, actions=Mock(),
        sync=sync, writable=lambda: True, vibes_access=vibes_access)

    inactive = command.page(1000, requested='radio')
    assert inactive['home_panel_deferred'] is True
    radio.assert_not_called()

    active = True
    inline = command.page(1000, requested='radio')
    assert inline['home_panel_deferred'] is False
    assert inline['radio_tracks'] == [{'key': 'k1', 'title': 'Song'}]
    radio.assert_called_once_with(None)
    radio_tracks.assert_called_once_with({'active': True, 'playlist_id': 7})

    for fn in (update, spotify, spotify_history, sync, reminders, growth, radio, radio_tracks, vibes_access):
        fn.reset_mock()
    store.accounts.get_accounts.reset_mock()

    frag = command.page(1000, requested='radio', fragment=True)
    assert frag['home_panel_deferred'] is False
    assert frag['growth'] == {'vibes_access': True, 'open_areas': ['directions', 'notices', 'radio', 'unlocks']}
    for skipped in (update, spotify, spotify_history, sync, reminders, growth, store.accounts.get_accounts):
        skipped.assert_not_called()
    vibes_access.assert_called_once_with()
    radio.assert_called_once_with(None)
    radio_tracks.assert_called_once_with({'active': True, 'playlist_id': 7})
