"""Polling policy needs no catalog; actual startup recovery has two HTTP owners."""
import logging
from yt_playlist.core import sqlite as sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from starlette.requests import Request

from yt_playlist.rec.home_cards import CardsResult
from yt_playlist.web.routes.home_views import HomeViews


@pytest.mark.parametrize('attempt,next_attempt,interval', [
    (0, 1, 3), (10, 10, 30), (999, 10, 30), ('invalid', 1, 3),
])
def test_pending_polling_is_bounded_and_ready_offers_stop_it(
        monkeypatch, attempt, next_attempt, interval):
    def forbidden(*args, **kwargs):
        pytest.fail('Polling policy opened a database')

    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    store = SimpleNamespace(_read_only=True, rec_ledger=SimpleNamespace(),
                            taste_groups=SimpleNamespace(has_adaptive_head=lambda: False))
    context = SimpleNamespace(store=store, templates=None,
                              logger=logging.getLogger(__name__), rec_worker=None)
    view = HomeViews(context)
    result = CardsResult(protos=[{'label': 'Usable offer'}], slots=[{'proto': None}], genre_notice=None,
                         genre_warning=None, genre_options=[], requested_genres=[],
                         epoch=0, vibe=None, preparing=True)
    cards = Mock(return_value=result)
    monkeypatch.setattr(view.commands, 'load', Mock(return_value=None))
    monkeypatch.setattr(view.commands, 'calculate', cards)
    monkeypatch.setattr(view.commands, 'starter', lambda result, now: result)
    monkeypatch.setattr(view.commands, 'audit', Mock())
    request = Request({'type': 'http', 'method': 'GET', 'path': '/home/cards',
                       'headers': [],
                       'query_string': f'prepare_attempt={attempt}'.encode()})
    waiting = view.card_context(request, 1000)
    assert waiting['prepare_attempt'] == next_attempt
    assert waiting['prepare_interval'] == interval
    assert waiting['protos'] == result.protos

    result.protos *= 4
    ready = view.card_context(request, 1001)
    assert 'prepare_attempt' not in ready
    assert ready['protos'] == result.protos
    assert cards.call_count == 2
