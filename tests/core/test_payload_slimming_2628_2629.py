"""Regression coverage for #2628 and #2629 compact payload serialization and legacy reads."""
import hashlib
import json

import numpy as np
import pytest

from yt_playlist.controllers.choice_context import ChoiceContexts
from yt_playlist.controllers.choice_evidence import response_record
from yt_playlist.core import (
    choice_contexts,
    enrichment_state_policy,
    fao,
    metadata_file_contract as contract,
    native_metadata_policy as native,
)
from tests.rec.evidence_files import EvidenceLedger
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core.file_paths import profile_record_path
from yt_playlist.rec import choice_evidence, measurement, musical_profiles, scorecard
from yt_playlist.repos import (
    association_work,
    metadata_native,
    metadata_runtime_files,
    profile_files,
    recording_relationships,
    recording_work_references,
    served_facts,
)
from yt_playlist.repos.metadata_observations import MetadataObservation
from yt_playlist.repos.served_impression_facts import FIELDS as SERVED_FIELDS
from yt_playlist.web.radio_listening import _evidence_track


def test_metadata_runtime_v2_drops_sha256_wrapper_and_reads_v1_2628():
    data = {'value': 'Rock'}
    encoded = contract.encode('choices', (42,), 1, data)
    decoded = json.loads(encoded)
    assert decoded == {'format': 2, 'kind': 'choices', 'owner': [42], 'revision': 1, 'data': data}
    assert 'body' not in decoded and 'sha256' not in decoded
    assert metadata_runtime_files.verified_data(encoded, 'choices', (42,), 1) == data

    # Legacy v1 envelope remains readable (#2628 # XXX marker).
    v1_body = {'format': 1, 'kind': 'choices', 'owner': [42], 'revision': 1, 'data': data}
    v1_raw = canonical({'body': v1_body, 'sha256': hashlib.sha256(canonical(v1_body)).hexdigest()})
    assert metadata_runtime_files.verified_data(v1_raw, 'choices', (42,), 1) == data


def test_native_skips_empty_misses_strips_raw_and_preserves_retraction_and_legacy_read_2628(store):
    entry = store.tracks.upsert_track('v', 'Song', 'Artist', None, 200)
    empty_tags = MetadataObservation(
        'tags', [], 'recording', 'mb-empty', 'reported',
        unit='provider_tag_count_or_order', match_evidence={'method': 'title_artist_match'},
    )
    store.enrichment_state.record_metadata_observations(entry, 'musicbrainz', [empty_tags], run_id='r0', now=10)
    assert store.conn.execute('SELECT count(*) FROM rec_musical_sources').fetchone()[0] == 0

    found_tags = MetadataObservation(
        'tags', [{'name': 'Ambient', 'count': 10}], 'recording', 'mb-real', 'reported',
        unit='provider_tag_count_or_order', match_evidence={'method': 'title_artist_match', 'input_title': 'Song'},
    )
    store.enrichment_state.record_metadata_observations(entry, 'musicbrainz', [found_tags], run_id='r1', now=20)
    key = native.source_key('musicbrainz', 'recording', 'mb-real')
    doc = metadata_runtime_files.read(store.conn, 'native', (key,), 1)
    assert 'raw' not in doc and 'history' not in doc
    obs_prov = doc['observations']['tags']['provenance']
    assert set(obs_prov).isdisjoint({'schema', 'scope', 'entity_id', 'delivery_id', 'model_version', 'provider_version'})

    # Empty tags on an existing source must still retract previously retained tags.
    retract_tags = MetadataObservation('tags', [], 'recording', 'mb-real', 'reported',
                                       unit='provider_tag_count_or_order')
    store.enrichment_state.record_metadata_observations(entry, 'musicbrainz', [retract_tags], run_id='r2', now=30)
    retracted_doc = metadata_runtime_files.read(store.conn, 'native', (key,), 2)
    assert retracted_doc['observations']['tags']['value'] == []

    # Legacy v1 native document with `raw` still yields complete provenance fields.
    legacy_doc = {
        'observations': {'mood_party': {'value': 0.5, 'provenance': {'kind': 'prediction'}}},
        'raw': [{'field': 'mood_party', 'value': 0.5, 'kind': 'prediction', 'unit': 'classifier_probability'}],
        'entry_id': entry, 'recording_id': 1, 'run_id': 'r-old', 'at': 5,
    }
    rows = list(enrichment_state_policy.runtime_observations(
        {'provider': 'native', 'scope': 'recording', 'entity_id': 'mb-old', 'cursor': 0}, legacy_doc, 0))
    assert rows[0]['provenance']['schema'] == 1
    assert rows[0]['provenance']['scope'] == 'recording'
    assert rows[0]['provenance']['unit'] == 'classifier_probability'
    assert rows[0]['provenance']['delivery_id'] == 'r-old'


def test_alternatives_skip_empty_miss_files_and_avoid_history_duplication_2628(file_backed_store):
    store = file_backed_store
    track = store.tracks.upsert_track('v', 'Song', 'Artist', None, 200)
    recording = store.tracks.catalog_subject(track)['recording_id']

    store.enrichment_state.record_enrichment_attempt('song|artist', 'lastfm', {}, video_id='v', run_id='r0', now=10)
    files_written = list(store.enrichment_state.files.root.rglob('*.json'))
    assert files_written == []
    state = store.enrichment_state.enrichment_provider_state(recording)['lastfm']
    assert state['status'] == 'no_match' and state['evidence_available'] is True

    store.enrichment_state.record_enrichment_attempt('song|artist', 'deezer', {'genre': 'Ambient'},
                                                     video_id='v', run_id='r1', now=20)
    pid = store.enrichment_state.repository.reserve_provider_identity('deezer')
    alt_doc = metadata_runtime_files.read(store.conn, 'alternatives', (recording, pid), 20.0)
    assert 'history' not in alt_doc and 'error' not in alt_doc and 'genre_tags' in alt_doc
    # Empty miss after no prior fields removes any stale receipt and writes no file.
    store.enrichment_state.record_enrichment_attempt('song|artist', 'deezer', {'genre': 'Ambient'},
                                                     video_id='v', run_id='r2', now=30)
    alt_doc2 = metadata_runtime_files.read(store.conn, 'alternatives', (recording, pid), 30.0)
    assert 'history' not in alt_doc2


def test_profiles_v2_eliminate_double_encoding_and_slim_musical_profiles_2628(tmp_path):
    source = musical_profiles.source_profile({
        'provider': 'acousticbrainz', 'scope': 'recording', 'entity_id': 'mbid-1',
        'observations': {
            'mood_aggressive': {'value': 1 / 3, 'provenance': {'match_evidence': {'method': 'supplied_recording_mbid'}}},
            'tags': {'value': [{'name': 'Ambient'}], 'provenance': {'match_evidence': {'method': 'title_artist_match'}}},
        },
    })
    resolved = musical_profiles.resolve([source], genre='Metal')
    # Unknown dimensions and false conflict flags are omitted; floats are rounded.
    assert 'acoustic' not in resolved['dimensions']
    agg = resolved['dimensions']['aggression']
    assert 'conflict' not in agg and agg['value'] == 0.333333
    assert 'provenance' not in json.dumps(resolved)
    assert 'engineering-priors-1' not in json.dumps(resolved)

    raw = musical_profiles.canonical(resolved)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    files = profile_files.ProfileFiles(tmp_path)
    pack, = files.describe('recording', [('song|artist', 1, raw, resolved['version'], digest)])
    pack['file_id'] = 1
    files.write_reserved([pack])
    chunk = json.loads(fao.read(tmp_path / profile_record_path('recording', 1)).bytes)
    assert chunk['format'] == 'musical-profile-2'
    assert isinstance(chunk['profiles']['1']['body'], dict)
    head = ('song|artist', '', resolved['version'], digest, 1, (pack['digest'], 1), len(raw.encode()))
    assert files.read_page('recording', [head])['song|artist'] == resolved

    # Legacy musical-profile-1 chunk with escaped JSON string body still decodes identically.
    v1_chunk = canonical({
        'format': 'musical-profile-1', 'kind': 'recording',
        'profiles': {'1': {'body': raw, 'version': resolved['version'], 'digest': digest}},
    })
    v1_pub = hashlib.sha256(v1_chunk).digest()
    fao.write(tmp_path / profile_record_path('recording', 2), v1_chunk)
    v1_head = ('song|artist', '', resolved['version'], digest, 1, (v1_pub, 2), len(raw.encode()))
    assert files.read_page('recording', [v1_head])['song|artist'] == resolved


def test_evidence_slimming_radio_tracks_f32_centroids_and_response_tracks_2629(tmp_path):
    stripped = _evidence_track({
        'key': 's|a', 'video_id': 'vid1', 'recording_id': 9, 'genre': 'Techno',
        '_radio_fresh': True, '_radio_catalog_score': 0.99, 'musical': {'dimensions': {}},
        'serving_context': {'intensity': 0.8}, 'thumbnail': 'https://example/img.jpg',
    })
    assert stripped == {'key': 's|a', 'video_id': 'vid1', 'recording_id': 9, 'genre': 'Techno'}

    # Dense centroids encode to compact base64 $f32 and round-trip alongside legacy plain lists.
    ledger = EvidenceLedger(tmp_path, byte_budget=4 * 1024 * 1024)
    matrix = np.linspace(-0.5, 0.5, 574 * 64, dtype=np.float32).reshape(574, 64)
    import base64
    encoded = {'$f32': base64.b64encode(matrix.tobytes()).decode('ascii'), 'shape': [574, 64]}
    assert len(canonical(encoded)) < len(canonical(matrix.tolist())) / 3
    manifest = ChoiceContexts(ledger).manifest({'permanent': {'collaborative': {'centroids': encoded}}})
    artifact_ref = manifest['permanent']['collaborative']['centroids']
    assert set(artifact_ref) == {'$artifact'}
    restored = ChoiceContexts(ledger).resolve(manifest)
    np.testing.assert_allclose(restored['permanent']['collaborative']['centroids'], matrix, rtol=1e-6, atol=1e-6)

    legacy_id = ledger.artifact(matrix[:4, :4].tolist())
    legacy_restored = choice_contexts.resolve_context({'c': {'$artifact': legacy_id}},
                                                      {legacy_id: ledger.get('artifact', legacy_id)})
    np.testing.assert_allclose(legacy_restored['c'], matrix[:4, :4], rtol=1e-6, atol=1e-6)

    resp = response_record(
        {'id': 'opp1', 'format': 'albums', 'at': 100, 'options': [{'id': 'alb1'}]},
        'choice', 110, option_id='alb1', action_id=None, visible=(),
        details={'playlist': 'PL1', 'tracks': [
            {'video_id': 'v1', 'key': 'k1', 'thumbnail': 'https://thumb', 'artist': 'A', 'title': 'T'}]},
    )
    assert resp['details'] == {'playlist': 'PL1', 'tracks': [{'video_id': 'v1', 'key': 'k1'}]}


def test_served_v2_drops_wrapper_sql_columns_and_ensemble_and_reads_v1_2629(store):
    trace = {
        'policy_kind': 'live', 'ranker': 'ppr', 'propensity': 0.5, 'menu_id': 'm1',
        'candidate': {
            'artist': 'Artist', 'genre': 'Techno', 'ownership': 'owned', 'video_id': 'v1',
            'last_played': 90, 'coverage': {'genre': True, 'year': True, 'audio': True},
        },
        'experiment': {'comparison_id': 'cmp1', 'cluster': 'cl1', 'cohort': 'a', 'ranker_controlled': True},
    }
    encoded = served_facts._encoded(1, 100.0, trace)
    raw_doc = json.loads(encoded)
    assert raw_doc['format'] == 2 and 'body' not in raw_doc and 'sha256' not in raw_doc
    assert 'candidate' not in raw_doc['extra'] and 'experiment' not in raw_doc['extra']

    fact_vals = served_facts.extract(trace)
    row = {'id': 1, 'served_at': 100.0, **dict(zip(SERVED_FIELDS, fact_vals, strict=True))}
    assert served_facts._verified_diagnostic(encoded, row) == trace

    # Legacy v1 envelope remains readable (#2629 # XXX marker).
    v1_body = {'format': 1, 'impression_id': 1, 'served_at': 100.0, 'provenance': trace}
    v1_encoded = canonical({'body': v1_body, 'sha256': hashlib.sha256(canonical(v1_body)).hexdigest()})
    assert served_facts._verified_diagnostic(v1_encoded, row) == trace

    # impression_facts excludes intensity_ensemble from served provenance.
    facts = measurement.impression_facts(
        [{'key': 'k1', 'score': 0.8, 'serving_context': {
            'intensity': 0.7, 'intensity_ensemble': {'selected': 'energize', 'components': {}}}}],
        ['k1'], [{'artist': 'Artist', 'genre': 'Techno', 'video_id': 'v1'}],
        {'k1': {'genre': 'Techno'}}, {}, {}, {'Techno': ('Techno', 1)},
        audio_cols=(), lane='explore', mode_id=None, ranker='lane', provenance=None,
        policy_kind='live', propensity=1.0, experiment=None,
    )
    assert 'intensity_ensemble' not in facts[0]['provenance']
    assert facts[0]['provenance']['intensity'] == 0.7


def test_catalog_redirects_slimming_drops_candidates_and_empty_fields_2629(store):
    store.tracks.upsert_track('vid-a', 'Song A', 'Artist A', 'Album A', 200)
    store.tracks.upsert_track('vid-b', 'Song B', 'Artist B', 'Album B', 200)
    with store.conn.atomic():
        row = store.conn.execute("SELECT id, recording_id FROM track_sources WHERE video_id='vid-a'").fetchone()
        association_work.append(store.conn, 'vid-a', row['recording_id'], None, 'musicbrainz_upload_review',
                                {'review_id': 77}, 100.0)
        assert association_work.REDIRECTS.read(store.conn, f"association-events:{row['id']}") is None
        hist = association_work.history(store.conn, 'vid-a')
        assert hist[-1]['evidence'] == {'review_id': 77}

        association_work.append(
            store.conn, 'vid-b', row['recording_id'], None, 'local_audio',
            {'verification': {'matcher': 'chromaprint', 'candidates': {'x': {'big': 1}, 'y': {'big': 2}}, 'empty': []}},
            101.0,
        )
        hist_b = association_work.history(store.conn, 'vid-b')
        assert hist_b[-1]['evidence'] == {'verification': {'matcher': 'chromaprint', 'candidate_count': 2}}

        recording_relationships._add(
            store.conn, row['recording_id'], 'version_group', 'version_group_id', 'vg-test', 'accepted',
            {'reason': 'ok', 'inference_group': None, 'unused': [], 'nothing': None}, 'chg-1', 102.0,
        )
        rel_row = store.conn.execute(
            "SELECT id, inference_group_recorded FROM recording_relationships WHERE change_id='chg-1'"
        ).fetchone()
        assert rel_row['inference_group_recorded'] == 1
        assert recording_work_references.relationship_evidence(store.conn, row['recording_id'], rel_row['id']) == {'reason': 'ok'}


def test_direct_native_readers_hydrate_scope_and_entity_id_for_acousticbrainz_2628(file_backed_store):
    from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_CLASSIFIER_FIELDS
    from yt_playlist.rec import acousticbrainz_vibes
    from yt_playlist.repos.audio_metadata_files import AudioMetadataFiles

    store = file_backed_store
    entry = store.tracks.upsert_track('ab-vid', 'AB Song', 'AB Artist', None, 200)
    mbid = '11111111-2222-3333-4444-555555555555'
    observations = [
        MetadataObservation(
            field, 0.5, 'recording', mbid, 'prediction',
            unit='classifier_probability',
        )
        for field in ACOUSTICBRAINZ_CLASSIFIER_FIELDS
    ]
    store.enrichment_state.record_metadata_observations(entry, 'acousticbrainz', observations, run_id='r-ab', now=10)

    key = native.source_key('acousticbrainz', 'recording', mbid)
    on_disk = metadata_runtime_files.read(store.conn, 'native', (key,), 1)['observations']
    first_field = ACOUSTICBRAINZ_CLASSIFIER_FIELDS[0]
    assert 'scope' not in on_disk[first_field]['provenance']
    assert 'entity_id' not in on_disk[first_field]['provenance']

    direct_obs = metadata_native.source_values(store.conn, ('acousticbrainz', 'recording', mbid))
    ref = metadata_native.source_reference(store.conn, ('acousticbrainz', 'recording', mbid))
    audio_obs = AudioMetadataFiles(metadata_runtime_files.directory(store.conn)).source_values(ref)
    for hydrated in (direct_obs, audio_obs):
        assert hydrated[first_field]['provenance']['scope'] == 'recording'
        assert hydrated[first_field]['provenance']['entity_id'] == mbid
        sources = [{'provider': 'acousticbrainz', 'scope': 'recording', 'entity_id': mbid, 'observations': hydrated}]
        assert acousticbrainz_vibes.input_values(sources, mbid) == [0.5] * len(ACOUSTICBRAINZ_CLASSIFIER_FIELDS)


def test_tempo_precision_and_replaced_provenance_history_defaults_2628(store):
    from yt_playlist.rec import eclecticism

    same = eclecticism.calculate(
        ['a', 'b'], {}, {},
        {'a': musical_profiles.resolve([], overrides={'bpm': 60}),
         'b': musical_profiles.resolve([], overrides={'bpm': 120})},
    )
    assert same['score'] == pytest.approx(0)

    entry = store.tracks.upsert_track('hist-vid', 'History Song', 'History Artist', None, 200)
    obs1 = MetadataObservation(
        'bpm', 120, 'recording', 'mb-hist', 'measurement',
        unit='bpm', source_path='rhythm.bpm',
        match_evidence={'method': 'supplied_recording_mbid', 'mbid': 'mb-hist'},
    )
    obs2 = MetadataObservation(
        'bpm', 132, 'recording', 'mb-hist', 'measurement',
        unit='bpm', source_path='rhythm.bpm',
        match_evidence={'method': 'title_artist_match'},
    )
    store.enrichment_state.record_metadata_observations(entry, 'acousticbrainz', [obs1], run_id='run-1', now=10)
    store.enrichment_state.record_metadata_observations(entry, 'acousticbrainz', [obs2], run_id='run-2', now=20)
    key = native.source_key('acousticbrainz', 'recording', 'mb-hist')
    on_disk = metadata_runtime_files.read(store.conn, 'native', (key,), 2)['observations']['bpm']['provenance']
    assert 'dependencies' not in on_disk and 'provider_version' not in on_disk

    rows = store.enrichment_state.metadata_observations('history song|history artist')
    assert len(rows) == 2
    for item in rows:
        for default_key in ('dependencies', 'provider_version', 'model_version', 'derivation_version'):
            assert default_key in item['provenance']
    assert rows[0]['delivery_id'] == 'run-1'
    assert rows[0]['provenance']['source_path'] == 'rhythm.bpm'
    assert rows[0]['provenance']['match_evidence'] == {'method': 'supplied_recording_mbid', 'mbid': 'mb-hist'}
