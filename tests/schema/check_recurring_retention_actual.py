"""Replay the owner's retained evidence and keep its findings through maintenance."""
from contextlib import closing
import json
from time import perf_counter, time
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.controllers.recommendation_jobs import MaintenanceCommands
from yt_playlist.core.store import Store
from yt_playlist.rec import recurring_choice_display, recurring_choices, recurring_vibe_selections
from yt_playlist.rec.worker_tasks import ServingTasks
from yt_playlist.repos import recommendation_invalidation


def test_actual_missing_report_regenerates_and_survives_background_cleanup(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr('yt_playlist.rec.choice_evidence.daily_due', lambda *_: False)
    monkeypatch.setattr('yt_playlist.rec.daily_model_selection.due', lambda *_: False)
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = time()
        missing = recurring_choices.publication(store) is None
        # This captured library already lacks the report. Never delete one to
        # manufacture a missing-report recovery demonstration.
        assert missing
        assert MaintenanceCommands(store, lambda: now, None).choices_due()
        expected_vibes = recurring_vibe_selections.observations(store, now - 120 * 86400, now)
        started = perf_counter()
        tasks = ServingTasks(SimpleNamespace(store=store, now_fn=lambda: now),
                             lambda _name, fn, *args, **kwargs: fn(*args, **kwargs))
        tasks.choices()
        elapsed = perf_counter() - started
        saved = recurring_choices.publication(store)
        assert saved is not None
        assert saved['document']['vibe_selections']['choices'] == len(expected_vibes)
        assert saved['document']['vibe_selections']['developing']
        view = recurring_choice_display.view(store, now)
        assert view['sources']
        expired = now + 2 * 86400
        before = recurring_choice_display.view(store, expired)
        assert before['sources']
        with store.conn.atomic():
            recommendation_invalidation.artist_reconciled(store.conn)
        assert recurring_choices.publication(store) == saved
        assert recurring_choice_display.view(store, expired) == before
        store.rec_proposals.discard_learned_outputs()
        assert recurring_choices.publication(store) == saved
        assert recurring_choice_display.view(store, expired) == before
        report = {
            'calculated_at': now, 'elapsed_seconds': elapsed, 'missing_before': missing,
            'publication_id': saved['id'], 'expires_at': saved['document']['expires_at'],
            'vibe_choices': len(expected_vibes),
            'listening': {key: saved['document']['listening'][key] for key in ('direct', 'generated', 'days')},
            'sources': [{'title': source['title'], 'patterns': len(source['patterns']),
                         'developing': len(source['candidates'])} for source in view['sources']],
            'preserved_after_artist_reconciliation': True, 'preserved_after_broad_cleanup': True,
            'preserved_after_expiry': True,
        }
        report_file('recurring-retention.json').write_text(json.dumps(report, indent=2) + '\n')
