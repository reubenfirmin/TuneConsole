"""Conflict repair through the real recurring worker, without provider networking."""
import logging
from functools import partial
from types import SimpleNamespace

import pytest

from yt_playlist.repos import metadata_runtime_files as files
from yt_playlist.enrich.enrich_worker import EnrichWorker
from yt_playlist.providers import enrichment
from yt_playlist.providers.base import EnrichmentResult
from yt_playlist.providers.waterfall import run_waterfall
from yt_playlist.repos import metadata_runtime as runtime


class Provider:
    def __init__(self, name, answer):
        self.name, self.answer, self.calls = name, answer, []

    def available(self, store):
        return True

    def tripped(self):
        return False

    def probe(self, track, store):
        self.calls.append(track['id'])
        fields = self.answer(track) if callable(self.answer) else self.answer
        return EnrichmentResult(self.name, dict(fields))


def configured_worker(store, clock, providers):
    registry = {provider.name: provider for provider in providers}
    enrichment.save_config(store, [{'name': row['name'], 'enabled': row['name'] in registry}
                                   for row in enrichment.load_config(store)])
    store.enrichment_state.reconcile_provider_configuration(enrichment.provider_configuration(store, registry))
    context = SimpleNamespace(store=store, now_fn=lambda: clock[0], logger=logging.getLogger(__name__),
        rec_worker=SimpleNamespace(trigger_content_update=lambda keys: None))
    return EnrichWorker(context, waterfall_fn=partial(run_waterfall, registry=registry))


def subject(store, video, *, library=True):
    entry = store.tracks.upsert_track(video, video, 'Artist', None, 200, library=library)
    track = store.tracks.catalog_subject(entry)
    store.enrichment_queue.mark_recordings_enriched([track['recording_id']], 100.)
    return track


def answer(store, track, provider, fields, *, at=101., retry=False):
    store.enrichment_state.record_enrichment_attempt(track['identity_key'], provider, fields,
        video_id=track['video_id'], now=at, retry=retry)


def conflict(store, track, candidates):
    store.enrichment.upsert_conflict(track['id'], 'genre', candidates, now=102.)
    return runtime.conflict(store.conn, track['id'], 'genre')


def document(store, track):
    row = runtime.conflict(store.conn, track['id'], 'genre')
    return row, runtime.conflict_details(store.conn, row)


def remove_answer(store, track, provider):
    from yt_playlist.repos import metadata_file_writes
    state = store.conn.execute('SELECT s.at,c.metadata_provider_id FROM enrichment_provider_state s '
        'JOIN enrichment_provider_config c USING(provider) WHERE recording_id=? AND provider=?',
        (track['recording_id'], provider)).fetchone()
    owner = (track['recording_id'], state['metadata_provider_id'])
    revision = float(state['at'])
    if metadata_file_writes.reference(store.conn, 'alternatives', owner, revision) is None:
        # Empty misses no longer write new files (#2628); publish a legacy receipt first
        # so the test still verifies recovery when an on-disk no_match file goes missing.
        with store.conn:
            store.conn.execute('BEGIN IMMEDIATE')
            files.publish(store.conn, 'alternatives', owner, revision, {'fields': {}})
    files.reference_path(store.conn, 'alternatives', owner, revision).unlink()


def test_worker_rebuilds_sparse_conflict_from_saved_answers_and_keeps_confirmed_miss(file_backed_store):
    store, clock = file_backed_store, [1000.]
    providers = [Provider('musicbrainz', {}), Provider('deezer', {}), Provider('itunes', {})]
    worker = configured_worker(store, clock, providers)
    track = subject(store, 'sparse')
    for provider, fields in [('musicbrainz', {'genre': 'Jazz'}), ('deezer', {'genre': 'Rock'}), ('itunes', {})]:
        answer(store, track, provider, fields)
    conflict(store, track, [])
    history_count = len(store.enrichment_reports.repository.run_events())
    assert worker.drain_once() == 1
    row, saved = document(store, track)
    assert row['status'] == 0
    assert {(item['provider'], item['value']) for item in saved['candidates']} == {
        ('musicbrainz', 'Jazz'), ('deezer', 'Rock')}
    assert all(not provider.calls for provider in providers)
    assert store.enrichment_state.enrichment_provider_state(track['recording_id'], include_previous=True)['itunes'][
        'evidence_available'] is True
    assert len(store.enrichment_reports.repository.run_events()) == history_count
    assert worker.drain_once() == 0
    clock[0] += 3600
    assert worker.drain_once() == 1
    assert document(store, track)[0]['revision'] == row['revision']
    assert all(not provider.calls for provider in providers)


@pytest.mark.parametrize('prior_fields', [{}, {'genre': 'Rock'}])
def test_worker_fetches_missing_file_including_saved_no_match(file_backed_store, prior_fields):
    store, clock = file_backed_store, [1000.]
    providers = [Provider('musicbrainz', {}), Provider('deezer', {'genre': 'Rock'})]
    worker = configured_worker(store, clock, providers)
    track = subject(store, 'missing')
    answer(store, track, 'musicbrainz', {'genre': 'Jazz'})
    answer(store, track, 'deezer', prior_fields)
    conflict(store, track, [])
    remove_answer(store, track, 'deezer')
    assert not store.enrichment_state.enrichment_provider_state(track['recording_id'], include_previous=True)[
        'deezer']['evidence_available']
    assert worker.drain_once() == 1
    assert providers[0].calls == [] and providers[1].calls == [track['id']]
    row, saved = document(store, track)
    assert row['status'] == 0 and len(saved['candidates']) == 2
    restored = store.enrichment_state.enrichment_provider_state(track['recording_id'], include_previous=True)['deezer']
    assert restored['evidence_available'] and restored['fields']['genre'] == 'Rock'
    assert not restored['queued']


def test_saved_agreement_settles_but_silence_keeps_old_competing_offer(file_backed_store):
    store, clock = file_backed_store, [1000.]
    providers = [Provider('musicbrainz', {}), Provider('deezer', {})]
    worker = configured_worker(store, clock, providers)
    agreed, silent = [subject(store, video) for video in ('agreed', 'silent')]
    for track in (agreed, silent):
        answer(store, track, 'musicbrainz', {'genre': 'Rock' if track == agreed else 'Jazz'})
        answer(store, track, 'deezer', {'genre': 'Rock'} if track == agreed else {})
        conflict(store, track, [{'provider': 'musicbrainz', 'value': 'Jazz'},
                                {'provider': 'deezer', 'value': 'Rock'}])
    assert worker.drain_once() == 1
    assert worker.drain_once() == 1
    assert document(store, agreed)[0]['status'] == 2
    row, retained = document(store, silent)
    assert row['status'] == 0
    assert {item['value'] for item in retained['candidates']} == {'Jazz', 'Rock'}
    assert all(not provider.calls for provider in providers)


def test_unavailable_first_conflict_does_not_block_later_subject_and_restart_recovers(file_backed_store):
    store, clock = file_backed_store, [1000.]
    def temporarily_unavailable(track):
        if track['title'] == 'first':
            raise ValueError('temporary failure')
        return {'genre': 'Rock'}
    providers = [Provider('musicbrainz', {'genre': 'Rock'}), Provider('deezer', temporarily_unavailable)]
    worker = configured_worker(store, clock, providers)
    first, later = [subject(store, video, library=False) for video in ('first', 'later')]
    for track in (first, later):
        answer(store, track, 'musicbrainz', {'genre': 'Jazz'})
        conflict(store, track, [])
    assert worker.drain_once() == 1
    assert worker.drain_once() == 1
    assert providers[1].calls == [first['id'], later['id']]
    assert len(document(store, later)[1]['candidates']) == 2
    pending = store.enrichment_state.enrichment_provider_state(first['recording_id'], include_previous=True)['deezer']
    assert pending['status'] == 'retry' and pending['queued']
    restarted = configured_worker(store, clock, providers)
    restarted.drain_once()
    assert providers[1].calls == [first['id'], later['id']]
    providers[1].answer = {'genre': 'Rock'}
    clock[0] = pending['retry_at']
    # The failed early subject gets another turn after its saved retry deadline.
    restarted.drain_once()
    restarted.drain_once()
    assert providers[1].calls == [first['id'], later['id'], first['id']]
    assert len(document(store, first)[1]['candidates']) == 2


def test_grooming_preserves_explicit_choice(file_backed_store):
    store, clock = file_backed_store, [1000.]
    providers = [Provider('musicbrainz', {}), Provider('deezer', {})]
    worker = configured_worker(store, clock, providers)
    track = subject(store, 'choice')
    answer(store, track, 'musicbrainz', {'genre': 'Jazz'})
    answer(store, track, 'deezer', {'genre': 'Rock'})
    conflict(store, track, [])
    store.metadata_choices.choose(track['id'], 'genre', 'Blues', source='user', now=200.)
    worker.drain_once()
    assert store.tracks.get_track_enrichment(track['id'])[0] == 'Blues'
    assert document(store, track)[0]['status'] == 0


def test_single_answer_reconstructs_sparse_evidence_without_resolving(file_backed_store):
    store, clock = file_backed_store, [1000.]
    providers = [Provider('musicbrainz', {}), Provider('deezer', {})]
    worker = configured_worker(store, clock, providers)
    track = subject(store, 'single')
    answer(store, track, 'musicbrainz', {'genre': 'Jazz'})
    answer(store, track, 'deezer', {})
    conflict(store, track, [])
    assert worker.drain_once() == 1
    row, retained = document(store, track)
    assert row['status'] == 0
    assert [(item['provider'], item['value']) for item in retained['candidates']] == [('musicbrainz', 'Jazz')]
    assert not any(provider.calls for provider in providers)


def test_coordinated_enrichment_applies_retained_conflict_candidates(file_backed_store):
    store, clock = file_backed_store, [1000.]
    providers = [Provider('musicbrainz', {}), Provider('deezer', {})]
    worker = configured_worker(store, clock, providers)
    track = subject(store, 'admission')
    answer(store, track, 'musicbrainz', {'genre': 'Jazz'})
    answer(store, track, 'deezer', {'genre': 'Rock'})
    conflict(store, track, [])
    assert document(store, track)[1]['candidates'] == []
    assert worker.drain_once() == 1
    assert len(document(store, track)[1]['candidates']) == 2


def test_unreadable_early_evidence_does_not_starve_later_conflicts(file_backed_store, monkeypatch):
    store, clock = file_backed_store, [1000.]
    providers = [Provider('musicbrainz', {}), Provider('deezer', {})]
    worker = configured_worker(store, clock, providers)
    first, later = [subject(store, video) for video in ('unreadable', 'healthy')]
    for track in (first, later):
        answer(store, track, 'musicbrainz', {'genre': 'Jazz'})
        answer(store, track, 'deezer', {'genre': 'Rock'})
        conflict(store, track, [])
    read = store.enrichment_state.enrichment_provider_state
    def unreadable(recording, **kwargs):
        if recording == first['recording_id']:
            raise ValueError('damaged retained file')
        return read(recording, **kwargs)
    monkeypatch.setattr(store.enrichment_state, 'enrichment_provider_state', unreadable)
    with pytest.raises(ValueError, match='damaged retained file'):
        worker.drain_once()
    assert worker.drain_once() == 1
    assert document(store, first)[1]['candidates'] == []
    assert len(document(store, later)[1]['candidates']) == 2


def test_ordinary_waterfall_also_refetches_missing_no_match_document(file_backed_store):
    store, clock = file_backed_store, [1000.]
    provider = Provider('musicbrainz', {})
    configured_worker(store, clock, [provider])
    track = subject(store, 'ordinary')
    answer(store, track, provider.name, {})
    remove_answer(store, track, provider.name)
    assert run_waterfall(store, [track], enrichment.load_config(store), lambda event: None,
        registry={provider.name: provider}, reuse_completed=True, now_fn=lambda: clock[0]) == [track['id']]
    assert provider.calls == [track['id']]
    assert store.enrichment_state.enrichment_provider_state(track['recording_id'], include_previous=True)[
        provider.name]['evidence_available']


def test_release_conflict_looks_up_its_exact_source_without_borrowing_another_year(file_backed_store):
    store, clock = file_backed_store, [1000.]
    providers = [Provider('musicbrainz', {'year': '2001'}), Provider('deezer', {'year': '2002'})]
    worker = configured_worker(store, clock, providers)
    first, other = [subject(store, video) for video in ('original', 'other-upload')]
    store.tracks.associate_youtube_item(other['video_id'], first['recording_id'], source='verified',
        evidence={'same_recording': True}, same_recording=True, now=200.)
    other = store.tracks.catalog_subject(other['id'])
    for provider in providers:
        answer(store, other, provider.name, {'year': '1990'})
    store.enrichment.upsert_conflict(first['id'], 'year', [], now=102.)
    assert worker.drain_once() == 1
    assert all(provider.calls == [first['id']] for provider in providers)
    row = runtime.conflict(store.conn, first['id'], 'year')
    retained = runtime.conflict_details(store.conn, row)
    assert row['entry_id'] == first['id'] and row['recording_id'] is None and row['status'] == 0
    assert {item['value'] for item in retained['candidates']} == {'2001', '2002'}
    assert 'year' not in store.enrichment_state.enrichment_provider_state(first['recording_id'],
        include_previous=True, entry_id=other['id'])['musicbrainz']['fields']
