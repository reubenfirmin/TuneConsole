"""Observe the existing Search playback journey without changing capture results."""
import json
from pathlib import Path

import pytest

from tests import test_music_search as journey
from tests.test_music_search import _pristine_current_schema, routes, store, without_query_timing
from yt_playlist.controllers.choice_responses import ChoiceResponses
from yt_playlist.rec import choice_evidence


@pytest.mark.usefixtures('without_metadata_providers', 'without_query_timing', 'routes')
def test_confirmed_library_search_start_capture(store, monkeypatch, request):
    responses = []
    original = ChoiceResponses.respond

    def observed(self, opportunity_id, kind, now, **kwargs):
        result = original(self, opportunity_id, kind, now, **kwargs)
        responses.append({'opportunity': opportunity_id, 'kind': kind,
                          'synchronous': kwargs.get('synchronous', False), 'result': result})
        return result

    monkeypatch.setattr(ChoiceResponses, 'respond', observed)
    original_failure = None
    try:
        journey.test_search_play_uses_the_shared_recording_player_and_only_counts_confirmed_starts(
            store, monkeypatch, 'library', 'playing')
    except AssertionError as error:
        original_failure = str(error)

    report = choice_evidence.compile_report(store, 1002)
    ledger = store.rec_ledger.evidence()
    evidence = {'original_assertion_failure': original_failure, 'response_calls': responses,
                'pending_after_app_shutdown': list(store.choice_capture.file.rows()),
                'saved_responses': ledger.records('response'),
                'search_intent_after_app_shutdown': report['intent']['rows']['search']}
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)
    (output / 'search-start-accounting.json').write_text(json.dumps(evidence, indent=2) + '\n')

    assert report['intent']['rows']['search']['chosen'] == 1
    assert report['intent']['rows']['search']['played'] == 1, evidence
