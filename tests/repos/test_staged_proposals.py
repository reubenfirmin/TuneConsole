"""Last-good typed publications survive interrupted staging and failed cutovers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.publication_support import plan, publish
from tests.store_fixture_support import (
    bounded_consumer_schema, file_consumer_store as file_backed_store,
    native_sql_calls, without_query_timing,
)
from yt_playlist.repos import schema_inspection
from yt_playlist.core.activity import WorkClosing, WorkBudgetExceeded
from yt_playlist.core.migrations import current
from yt_playlist.core.migrations.runner import MigrationError
from yt_playlist.composition.store import Store
from tests import publication_support as publication


pytestmark = pytest.mark.usefixtures('without_query_timing')


@pytest.fixture(scope='session')
def _pristine_current_schema(_pristine_empty_schema):
    return _pristine_empty_schema


@pytest.fixture
def database(file_backed_store):
    return file_backed_store


@pytest.mark.parametrize('kind,name', [('INDEX','uq_current_list'),
    ('INDEX', 'ix_recommendation_candidate_recording')])
def test_schema_validation_requires_publication_constraints(database, kind, name):
    database.conn.execute(f'DROP {kind} {name}')
    with pytest.raises(MigrationError, match=name):
        current.validate(database.conn)


def test_retired_replacement_cannot_replace_the_domain_owner(database):
    old = publish(database, plan(database, 'old'))
    with pytest.raises(ValueError, match='Unknown recommendation surface'):
        database.rec_proposals.put_proposals('mode_bundles', {'replacement': True}, 3)
    assert not database.conn.execute("SELECT 1 FROM sqlite_schema WHERE name='rec_proposals'").fetchone()
    assert database.recommendations.available('home')


@pytest.mark.parametrize('value,expected', [(None, False), ({}, False), ([], True), ({'all': {}}, True)])
def test_presence_matches_output_contract_without_reading_files(database, monkeypatch, value, expected):
    database.rec_proposals.put_proposals('trend_rollups', value, 1)
    from yt_playlist.repos import recommendation_outputs
    monkeypatch.setattr(recommendation_outputs, 'read', lambda *a, **k: pytest.fail('Presence loaded output bytes'))
    assert database.rec_proposals.has_proposals('trend_rollups') is expected


def test_independent_lists_preserve_order_without_decoding_a_bundle(database, monkeypatch):
    prepared = plan(database, 'shared', count=100)
    prepared = replace(prepared, slots=(*prepared.slots,
        publication.Slot('home', 'smaller-genre', 'wheelhouse', prepared.slots[0].pool)))
    publish(database, prepared)
    from yt_playlist.core import json_cache
    monkeypatch.setattr(json_cache, 'unpack', lambda *a: pytest.fail('Typed projection decoded a global bundle'))
    assert database.conn.execute('SELECT count(*) FROM recommendation_candidates').fetchone()[0] == 300
    assert database.recommendations.page('home', 'all', 'wheelhouse') == database.recommendations.page('home', 'smaller-genre', 'wheelhouse')
