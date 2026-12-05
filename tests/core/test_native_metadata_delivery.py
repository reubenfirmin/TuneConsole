"""Native evidence keeps source scope, bounded history and current dependencies."""
from dataclasses import replace
import json

import pytest

from tests.metadata_catalog_support import catalog
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.repos.metadata_observations import MetadataObservation


def _entry(store):
    return store.tracks.upsert_track('video', 'Song', 'Artist', None, 200)


def _observation(value=.2, **changes):
    return replace(MetadataObservation('mood_party', value, 'recording', 'source-recording', 'prediction',
                                      unit='classifier_probability'), **changes)


def _record(store, entry, observations, run='one', provider='native', now=20):
    store.enrichment_state.record_metadata_observations(entry, provider, observations, run_id=run, now=now)


def test_native_delivery_replay_preserves_history_and_does_not_roll_current_source_back(catalog):
    store, entry = catalog, _entry(catalog)
    first = _observation()
    _record(store, entry, [first])
    _record(store, entry, [first])
    _record(store, entry, [_observation(.8)], run='two', now=21)
    selection = 'SELECT source_key,revision FROM rec_musical_sources'
    selected = list(map(tuple, store.conn.execute(selection)))
    revision = store.conn.execute('SELECT revision FROM rec_musical_sources').fetchone()[0]
    _record(store, entry, [first])
    assert list(map(tuple, store.conn.execute(selection))) == selected
    assert store.conn.execute('SELECT revision FROM rec_musical_sources').fetchone()[0] == revision
    history = store.enrichment_state.metadata_observations('song|artist')
    assert [row['value'] for row in history] == [.2, .8]
    assert [row['provenance']['delivery_id'] for row in history] == ['one', 'two']
    key = store.musical_profiles.pending()
    source, _, _ = store.musical_profiles.source_input(key)
    assert source['observations']['mood_party']['value'] == .8
    assert not store.conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='metadata_findings'").fetchone()
    with pytest.raises(WorkBudgetExceeded):
        store.musical_profiles.source_input(key, max_bytes=1)
    with pytest.raises(ValueError, match='cannot change'):
        _record(store, entry, [_observation(.9)], run='two', now=21)
    assert store.enrichment_state.metadata_observations('song|artist') == history


def test_native_source_scopes_remain_distinct_and_repeated_field_observations_page(catalog):
    store, entry = catalog, _entry(catalog)
    tag = _observation([{'name': 'Jazz', 'count': 7}], field='tags', kind='reported', unit='provider_tag_count_or_order')
    observations = [replace(tag, scope=scope, entity_id=scope)
                    for scope in ('recording', 'release', 'artist', 'genre', 'item')]
    _record(store, entry, observations)
    _record(store, entry, [_observation(.1), _observation(.3), _observation(.5)], run='repeated', now=21)
    first = store.enrichment_state.metadata_observations('song|artist', limit=6)
    second = store.enrichment_state.metadata_observations('song|artist', after_id=first[-1]['id'], limit=6)
    rows = first + second
    assert {row['provenance']['scope'] for row in rows} == {'recording', 'release', 'artist', 'genre', 'item'}
    assert [row['value'] for row in rows if row['field'] == 'mood_party'] == [.1, .3, .5]
    assert store.enrichment_state.metadata_observations('song|artist', after_id=second[-1]['id']) == []
    assert store.conn.execute('SELECT count(*) FROM rec_musical_sources').fetchone()[0] == 6
    assert store.conn.execute('SELECT genre_key FROM recordings').fetchone()[0] is None
    assert store.conn.execute('SELECT mood_happy FROM recordings').fetchone()[0] is None
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchone()


def test_native_sources_keep_distinct_provider_entities(catalog):
    store, entry = catalog, _entry(catalog)
    _record(store, entry, [_observation()])
    _record(store, entry, [_observation(entity_id='other-recording')], run='other')
    key = json.dumps(['native', 'recording', 'source-recording'], separators=(',', ':'))
    other = json.dumps(['native', 'recording', 'other-recording'], separators=(',', ':'))
    assert {row[0] for row in store.conn.execute('SELECT source_key FROM rec_musical_sources')} == {key, other}


def test_interrupted_native_publication_preserves_selection(catalog, monkeypatch):
    store, entry = catalog, _entry(catalog)
    _record(store, entry, [_observation()])
    tables = ('rec_musical_sources', 'rec_musical_links')
    before = {table: list(map(tuple, store.conn.execute('SELECT * FROM ' + table))) for table in tables}
    repository = store.enrichment_state.repository
    publish = repository.store_native_source

    def interrupt(*args, **kwargs):
        publish(*args, **kwargs)
        raise RuntimeError('interrupted native source publication')

    monkeypatch.setattr(repository, 'store_native_source', interrupt)
    with pytest.raises(RuntimeError, match='interrupted native'):
        _record(store, entry, [_observation(.7)], run='interrupted', now=21)
    assert {table: list(map(tuple, store.conn.execute('SELECT * FROM ' + table))) for table in tables} == before
    assert [row['value'] for row in store.enrichment_state.metadata_observations('song|artist')] == [.2]
    monkeypatch.setattr(repository, 'store_native_source', publish)
    _record(store, entry, [_observation(.7)], run='interrupted', now=21)
    assert [row['value'] for row in store.enrichment_state.metadata_observations('song|artist')] == [.2, .7]


@pytest.mark.parametrize('unit', [True, 42, {}, '', 'x' * 257])
def test_native_unit_is_validated_before_publishing_delivery_or_history(catalog, unit):
    store, entry = catalog, _entry(catalog)
    before = list(store.conn.iterdump())
    with pytest.raises(ValueError, match='unit must be bounded text'):
        _record(store, entry, [_observation(unit=unit)])
    assert list(store.conn.iterdump()) == before
