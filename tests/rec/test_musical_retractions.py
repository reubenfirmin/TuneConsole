"""Source association retractions rebuild profiles without altering source history."""
import pytest

from yt_playlist.core.native_metadata_policy import source_key
from yt_playlist.repos import metadata_runtime_files
from yt_playlist.providers.base import MetadataObservation
from yt_playlist.rec import musical_preparation, vibe_preparation
from yt_playlist.rec.progressive import Preparation
from tests.musical_support import prepare_profiles
from yt_playlist.rec import musical_profiles
from yt_playlist.repos import metadata_native, profile_file_references


def deliver(store, entry, entities, run):
    store.enrichment_state.record_metadata_observations(entry, 'fixture-retraction', [
        MetadataObservation('tags', [{'name': 'Ambient' if entity == 'a' else 'Metal'}],
            'artist', entity, 'reported', match_evidence={'method': 'title_artist_match'})
        for entity in entities], run_id=run, now=10 if run == 'initial' else 11)


def settled(store):
    preparation = Preparation(store)
    for _ in range(32):
        prepare_profiles(store)
        if not vibe_preparation.due(store):
            break
        preparation.capture(1000)
    else:
        pytest.fail('Independent vibe preparation did not settle')
    assert not store.prepared_content.has_pending()
    assert not musical_preparation.due(store) and not vibe_preparation.due(store)


def source_rows(store):
    entities = dict(
        store.conn.execute(
            "SELECT id,entity_id FROM rec_musical_sources "
            "WHERE provider='fixture-retraction' AND scope='artist' AND entity_id IN ('a','b')"
        )
    )
    result = {}
    for source_id, _, version, digest, owner, publication, size in profile_file_references.reference_rows(
            store.conn, 'source', list(entities)):
        reference = metadata_native.source_reference(store.conn, source_id)
        document = metadata_runtime_files.read(store.conn, 'native', (reference['key'],), reference['revision'])
        result[entities[source_id]] = {'source_id': source_id, 'owner': owner, 'version': version, 'digest': digest,
            'publication': publication, 'size': size,
            'field_sources': document['field_sources']}
    return result


def versions(store):
    return store.musical_profiles.by_keys(['song|artist'])['song|artist']['source_versions']


def test_profiles_drain_after_a_bounded_capture_defers(store, monkeypatch):
    entry = store.tracks.upsert_track('video', 'Song', 'Artist', '', 200)
    deliver(store, entry, ('a',), 'initial')
    original = Preparation.capture
    calls = []

    def defer_once(self, now):
        calls.append(now)
        return False if len(calls) == 1 else original(self, now)

    monkeypatch.setattr(Preparation, 'capture', defer_once)
    settled(store)
    assert len(calls) > 1
    assert set(versions(store)) == {source_rows(store)['a']['digest']}


@pytest.mark.parametrize(('initial', 'corrected'), [(('a', 'b'), ('a',)), (('a',), ('b',))])
def test_delivery_contraction_and_replacement_rebuild_from_current_links(store, initial, corrected):
    entry = store.tracks.upsert_track('video', 'Song', 'Artist', '', 200)
    deliver(store, entry, initial, 'initial')
    settled(store)
    before, serial = source_rows(store), store.prepared_content.serial()
    assert set(versions(store)) == {row['digest'] for row in before.values()}
    deliver(store, entry, corrected, 'corrected')
    assert [row[0] for row in store.prepared_content.pending(32)] == ['song|artist']
    observations = store.enrichment_state.metadata_observations('song|artist')
    assert len(observations) == len(corrected)
    replacement = observations[0]
    assert replacement['field'] == 'tags'
    assert replacement['provenance']['delivery_id'] == ('initial' if len(initial) == 2 else 'corrected')
    assert replacement['provenance']['entity_id'] == corrected[0]
    expected = dict(before)
    if len(initial) == 2:
        assert before['a']['field_sources']['tags'][0] != 'corrected'
        assert source_rows(store) == expected
        assert store.musical_profiles.pending() is None
        assert store.vibe_predictions.pending() is None
    settled(store)
    current = source_rows(store)
    assert set(versions(store)) == {current[entity]['digest'] for entity in corrected}
    assert current[corrected[0]]['field_sources'] == {
        'tags': ['initial' if len(initial) == 2 else 'corrected', 10 if len(initial) == 2 else 11]}
    assert all(current[entity] == row for entity, row in expected.items())
    assert store.prepared_content.serial() == serial
    assert store.enrichment_state.metadata_observations('song|artist') == observations
