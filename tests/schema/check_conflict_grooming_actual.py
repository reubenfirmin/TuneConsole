"""Replay one complete worker conflict pass on a private actual-library copy.

Saved responses are real. Provider transports return controlled confirmed misses
for unavailable evidence; this is not a claim about current provider coverage.
"""
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
import json
import logging
from time import perf_counter, time
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import metadata_runtime_files as files
from yt_playlist.enrich.enrich_worker import EnrichWorker
from yt_playlist.core.store import Store
from yt_playlist.providers.base import EnrichmentResult
from yt_playlist.providers.waterfall import REGISTRY, run_waterfall


def test_complete_actual_library_conflict_pass(monkeypatch):
    report = {'at': datetime.now(timezone.utc).isoformat()}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        subjects = store.enrichment.repository.open_conflict_subjects()
        before = {row['runtime_id']: dict(row) for row in store.conn.execute(
            "SELECT * FROM metadata_conflicts WHERE status='unresolved' AND runtime_id IS NOT NULL")}
        evidence = {identity: files.read(store.conn, 'conflicts', (identity,), row['runtime_revision'])
                    for identity, row in before.items()}
        sources = {row['id']: row['recording_id'] for row in store.conn.execute(
            'SELECT id,recording_id FROM track_sources')}
        expected = {(row['entry_id'], sources.get(row['entry_id']), row['field']) for row in before.values()
                    if row['entry_id'] in sources}
        recording_sources = {}
        for entry, recording in sources.items():
            recording_sources[recording] = min(entry, recording_sources.get(recording, entry))
        expected.update((recording_sources[row['recording_id']], row['recording_id'], row['field'])
                        for row in before.values() if row['entry_id'] is None
                        and row['recording_id'] in recording_sources)
        assert {(row['entry_id'], row['recording_id'], row['field']) for row in subjects} == expected
        assert subjects and any(len(document.get('candidates', ())) < 2 for document in evidence.values())
        histories = dict(store.conn.execute('SELECT id,enrichment_run_history FROM recordings'))
        chosen_entry = next(entry for entry, recording in sources.items() if recording == 2631)
        chosen = store.tracks.get_track_enrichment(chosen_entry)
        calls = []

        class Provider:
            def __init__(self, name):
                self.name = name

            def available(self, _store):
                return True

            def tripped(self):
                return False

            def probe(self, track, _store):
                calls.append((track['recording_id'], self.name))
                return EnrichmentResult(self.name, {})

        registry = {name: Provider(name) for name in REGISTRY}
        # Damage one real saved miss to verify the worker distinguishes absence
        # from a completed empty answer and actually writes its replacement.
        removed = store.conn.execute("""SELECT s.recording_id,s.provider,s.at,p.metadata_provider_id
            FROM enrichment_provider_state s JOIN enrichment_provider_config p USING(provider)
            JOIN metadata_conflicts c ON c.recording_id=s.recording_id
            WHERE c.status='unresolved' AND s.status='no_match' AND p.status='available'
                AND s.provider<>'wikidata' ORDER BY s.recording_id,s.provider LIMIT 1""").fetchone()
        assert removed is not None
        removed = dict(removed)
        files.reference_path(store.conn, 'alternatives',
            (removed['recording_id'], removed['metadata_provider_id']), float(removed['at'])).unlink()
        context = SimpleNamespace(store=store, now_fn=time, logger=logging.getLogger(__name__),
            rec_worker=SimpleNamespace(trigger_content_update=lambda keys: None))
        worker = EnrichWorker(context, waterfall_fn=partial(run_waterfall, registry=registry))
        # Keep normal new-track lookups out of this replay. The real public drain
        # still owns every conflict selection, admission, lookup and publication.
        monkeypatch.setattr(worker.commands, 'drain', lambda **kwargs: (0, set()))
        started = perf_counter()
        turns = 0
        total = len({(row['entry_id'], row['recording_id']) for row in subjects})
        print(f'Conflict grooming: visiting {total} subjects', flush=True)
        while True:
            assert worker.drain_once() == 1
            turns += 1
            if turns % 250 == 0:
                print(f'Conflict grooming: {turns}/{total} subjects, '
                      f'{perf_counter() - started:.1f}s', flush=True)
            if not worker.conflicts.pending:
                break
        report['pass_seconds'] = perf_counter() - started
        assert turns == total
        assert (removed['recording_id'], removed['provider']) in calls
        restored = store.enrichment_state.enrichment_provider_state(removed['recording_id'], include_previous=True)[
            removed['provider']]
        assert restored['status'] == 'no_match' and restored['evidence_available']
        assert histories == dict(store.conn.execute('SELECT id,enrichment_run_history FROM recordings'))
        assert store.tracks.get_track_enrichment(chosen_entry) == chosen
        after = {row['runtime_id']: dict(row) for row in store.conn.execute(
            'SELECT runtime_id,status,runtime_revision FROM metadata_conflicts WHERE runtime_id IS NOT NULL')}
        changes, examples = Counter(), []
        for identity, prior in before.items():
            current = after[identity]
            changes[current['status']] += 1
            if current['runtime_revision'] != prior['runtime_revision']:
                document = files.read(store.conn, 'conflicts', (identity,), current['runtime_revision'])
                if len(evidence[identity].get('candidates', ())) < 2 and document.get('candidates'):
                    changes['sparse_reconstructed'] += 1
                if len(examples) < 12:
                    examples.append({'id': identity, 'before': evidence[identity], 'after': document,
                                     'status': current['status']})
        report.update(open_before=len(before), subjects=len(subjects), worker_turns=turns,
            after=dict(changes), controlled_miss_requests=len(calls),
            requests_by_provider=dict(Counter(provider for _, provider in calls)),
            removed_answer=removed, explicit_choice_preserved=True, enrichment_history_unchanged=True,
            all_addressable_conflicts_visited=True, examples=examples,
            limitations='Private snapshot. Ordinary queue suppressed; missing/queued providers return controlled misses. '
                        'Saved metadata and conflict decisions use production readers and waterfall. No live requests.')
        report_file('conflict-grooming-actual.json').write_text(json.dumps(report, indent=2))
        print(json.dumps({key: value for key, value in report.items()
                          if key not in ('examples', 'managed_library')}, indent=2), flush=True)


def test_named_actual_agreements_and_disagreements_through_worker_and_review_reader(monkeypatch):
    report = {'entry_point': 'EnrichWorker.drain_once, then ordinary conflict-review reader'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        # Literal matching provider offers were found independently by a
        # read-only scan, without using the application's agreement policy.
        expected = {976: 'provider_converged', 1498: 'provider_converged',
                    76: 'unresolved', 129: 'unresolved'}
        rows = {row['runtime_id']: dict(row) for row in store.conn.execute(
            'SELECT * FROM metadata_conflicts WHERE runtime_id IN (976,1498,76,129)')}
        assert set(rows) == set(expected)
        sources = {row['recording_id']: row['entry_id'] for row in store.enrichment.repository.open_conflict_subjects()
                   if row['field'] == 'genre'}
        before = {}
        for identity, row in rows.items():
            assert row['status'] == 'unresolved'
            entry = sources[row['recording_id']]
            state = store.enrichment_state.enrichment_provider_state(
                row['recording_id'], include_previous=True, entry_id=entry)
            before[identity] = {'row': row, 'entry': entry,
                'subject': store.tracks.catalog_subject(entry),
                'selected': store.tracks.get_track_enrichment(entry),
                'offers': {name: value['fields'].get('genre') for name, value in state.items()},
                'evidence': files.read(store.conn, 'conflicts', (identity,), row['runtime_revision'])}
        assert before[976]['offers']['discogs'] == before[976]['offers']['itunes'] == 'Alternative Rock'
        assert before[1498]['offers']['lastfm'] == before[1498]['offers']['itunes'] == 'Electronic'
        assert {item['value'] for item in before[76]['evidence']['candidates']} >= {
            'Funk', 'Jazz', 'Psychedelic Rock'}
        assert before[76]['offers']['itunes'] == 'Jazz'
        assert before[129]['evidence']['candidates'] == []
        assert before[129]['offers']['itunes'] == 'Electronic'

        class ConfirmedMiss:
            def __init__(self, name):
                self.name = name

            def available(self, _store):
                return True

            def tripped(self):
                return False

            def probe(self, track, _store):
                return EnrichmentResult(self.name, {})

        registry = {name: ConfirmedMiss(name) for name in REGISTRY}
        context = SimpleNamespace(store=store, now_fn=time, logger=logging.getLogger(__name__),
            rec_worker=SimpleNamespace(trigger_content_update=lambda keys: None))
        worker = EnrichWorker(context, waterfall_fn=partial(run_waterfall, registry=registry))
        monkeypatch.setattr(worker.commands, 'drain', lambda **kwargs: (0, set()))
        chosen_subjects = [{'entry_id': item['entry'], 'recording_id': item['row']['recording_id'],
                           'field': 'genre'} for item in before.values()]
        # Isolate these actual records; the preceding full-pass check proves
        # production population selection, rather than this controlled subset.
        monkeypatch.setattr(store.enrichment.repository, 'open_conflict_subjects', lambda: chosen_subjects)
        for _ in chosen_subjects:
            assert worker.drain_once() == 1
        assert not worker.conflicts.pending
        after = {}
        for identity, prior in before.items():
            row = dict(store.conn.execute('SELECT * FROM metadata_conflicts WHERE runtime_id=?',
                                         (identity,)).fetchone())
            assert row['status'] == expected[identity]
            document = files.read(store.conn, 'conflicts', (identity,), row['runtime_revision'])
            selected = store.tracks.get_track_enrichment(prior['entry'])
            review = store.enrichment_reports.unresolved_conflicts_for_entries([prior['entry']])
            genre_rows = [item for item in review if item['field'] == 'genre']
            assert bool(genre_rows) == (expected[identity] == 'unresolved')
            if identity == 129:
                assert any(item['provider'] == 'itunes' and item['value'] == 'Electronic'
                           for item in document['candidates'])
            elif identity == 76:
                assert {item['value'] for item in document['candidates']} >= {'Funk', 'Jazz', 'Psychedelic Rock'}
            else:
                assert selected[0] == ('Alternative Rock' if identity == 976 else 'Electronic')
            after[identity] = {'row': row, 'evidence': document, 'selected': selected, 'review_rows': review}
        report.update(before=before, after=after,
            limits='Private actual records and retained answers; controlled subject subset and missing-provider misses; no live requests.')
        report_file('conflict-grooming-named-decisions.json').write_text(json.dumps(report, indent=2, default=str))
