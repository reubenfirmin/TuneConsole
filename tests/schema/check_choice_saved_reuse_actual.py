"""Replay the named retained menu response through the app's scheduled journal."""
from contextlib import closing
import hashlib
from itertools import islice
import json
from threading import Event

from fastapi.testclient import TestClient
import pytest

from tests.conftest import FakeClient
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import playback_feedback, updatecheck
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core.store import Store
from yt_playlist.library import observation_projection
from yt_playlist.library.choice_composition import responses
from yt_playlist.library.local_music import LocalMusic
from yt_playlist.web.app import create_app


def test_scheduled_journal_passes_saved_menu_response_and_later_duplicate(monkeypatch):
    report = {'scope': 'Private C283 library snapshot; normal startup journal; no audio',
              'turns': [], 'errors': [], 'durations': {}}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a managed actual-library snapshot')
    output = report_file('saved-menu-replay.json')
    try:
        with closing((store := Store(path)).conn):
            store.init_schema()
            queue = store.choice_capture
            head = store.playback_feedback.next_observation()
            assert head['capture_id'] == 'dee7dc1bbac74c12a313709201000997'
            data = head['body']['data']
            identity = data['opportunity_id']
            ledger = store.rec_ledger.evidence()
            original = ledger.get('opportunity', identity)
            assert original is not None and original['at'] < head['observed_at']
            context = ledger.get('artifact', original['context'])
            duplicate = next(row for row in queue.file.rows(kind='choice_offer')
                             if row['body']['data']['record']['id'] == identity)
            assert duplicate['sequence'] > head['sequence']
            early = list(islice(queue.file.rows(), 12))
            player = next(row for row in early if row['kind'] == 'player')
            assert responses(store).opportunity(identity) == original
            response_id = data['action_id'] or f"{identity}:{data['kind']}:{data['option_id'] or ''}"
            original_response = ledger.get('response', response_id)
            report.update(pending_before=queue.pending(), head_sequence=head['sequence'],
                duplicate_sequence=duplicate['sequence'], original_at=original['at'],
                duplicate_at=duplicate['observed_at'], response_id=response_id,
                original_response=original_response,
                original_sha256=hashlib.sha256(canonical(original)).hexdigest(),
                player_capture=player['capture_id'], player_kind=player['body']['kind'])
            done = Event()
            drain = playback_feedback.drain
            apply = observation_projection.apply

            def observe(subject, **kwargs):
                before = subject.playback_feedback.next_observation()
                try:
                    count = drain(subject, **kwargs)
                    after = subject.playback_feedback.next_observation()
                    report['turns'].append({'before': before['sequence'] if before else None,
                        'after': after['sequence'] if after else None, 'completed': count,
                        'query_only': subject.conn.execute('PRAGMA query_only').fetchone()[0]})
                    if after is None or after['sequence'] > duplicate['sequence']:
                        done.set()
                    return count
                except Exception as error:
                    report['errors'].append({'type': type(error).__name__, 'message': str(error)})
                    done.set()
                    raise

            def applied(subject, row):
                result = apply(subject, row)
                if row['kind'] == 'duration' and result is not None:
                    video = row['body']['data']['video_id']
                    report['durations'][video] = {'sequence': row['sequence'], 'saved': result}
                return result

            monkeypatch.setattr(playback_feedback, 'drain', observe)
            monkeypatch.setattr(observation_projection, 'apply', applied)
            monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.0.0.dev0')
            monkeypatch.setattr(LocalMusic, 'schedule_identification', lambda _: None)
            clients = {account.id: FakeClient() for account in store.accounts.get_accounts()}
            app = create_app(store, lambda: clients, background_work=False)
            with TestClient(app, base_url='http://localhost') as http:
                assert http.get('/track/recording/4965/rating').status_code == 200
                assert done.wait(120), 'Scheduled journal did not pass the retained duplicate'
            report['pending_after'] = queue.pending()
            report['head_after'] = store.playback_feedback.next_observation()
            if report['head_after']:
                report['head_after'] = {key: report['head_after'][key]
                                        for key in ('sequence', 'capture_id', 'kind')}
            assert not report['errors']
            assert all(turn['query_only'] == 1 for turn in report['turns'])
            assert not list(queue.file.records.glob(f"*-{head['capture_id']}.json"))
            assert not list(queue.file.records.glob(f"*-{duplicate['capture_id']}.json"))
            response = ledger.get('response', response_id)
            assert response is not None
            if original_response is not None:
                assert response == original_response
            else:
                assert (response['opportunity_id'], response['kind'], response['option_id'], response['at']) == (
                    identity, data['kind'], data['option_id'], head['observed_at'])
                assert response['visible'] == sorted(data['visible'])
            assert ledger.get('opportunity', identity) == original
            assert ledger.get('artifact', original['context']) == context
            receipt = store.playback_feedback.repository.receipt_result(player['capture_id'])
            assert receipt is not None
            report['response'] = response
            report['saved_player_receipt'] = receipt
            assert report['durations'], 'No later duration was saved'
            for video, observation in report['durations'].items():
                actual = store.tracks.duration_for_video(video)
                observation['read_back'] = actual
                assert actual == observation['saved']
    finally:
        output.write_text(json.dumps(report, indent=2))
