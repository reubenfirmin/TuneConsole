"""Independent named-song HTTP workflows while automatic refresh is unfinished."""

from collections import Counter
import json

from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.schema.check_radio_chill_review_actual import _evidence, _queue, _wait_for_menu
from yt_playlist.core.store import Store
from yt_playlist.rec import radio_intensity, radio_rotation, vibe_intensity
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('seed_id', [18623, 15744, 18631])
def test_named_chill_streams_work_during_automatic_refresh(monkeypatch, seed_id):
    report = {'seed_recording_id': seed_id, 'streams': []}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    try:
        store.init_schema()
        report['pending_before'] = _queue(store)
        assert any(row['group_key'] in ('*', '*next') for row in report['pending_before'])
        seed = dict(store.conn.execute('''
            SELECT id,identity_key,title,artist FROM recordings WHERE id=?
        ''', (seed_id,)).fetchone())
        report['seed'] = seed
        with store.conn.atomic():
            store.conn.execute('UPDATE radio_sessions SET selected=0 WHERE selected=1')
        at = report['managed_library']['created_at']
        app = create_app(store, dict, now_fn=lambda: at, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            radio = app.state.ctx.radio

            def post(url, body):
                response = client.post(url, json=body)
                assert response.status_code == 200, (url, response.text)
                value = response.json()
                assert value.get('ok'), (url, value)
                return value

            started = post('/radio/start', {'recording_key': seed['identity_key'],
                'launch_id': f'review-pending-{seed_id}'})
            episode = started['episode_id']
            current, = started['entries']
            assert current['recordingId'] == seed_id
            post('/radio/rotate', {'episode_id': episode, 'occurrence_id': current['occurrenceId']})
            _wait_for_menu(client, radio, report, 'initial menu', filename='pending-chill-http.json')
            before = client.get('/radio/status').json()
            current_key = before['tracks'][before['position']]['key']
            history = [track['key'] for track in radio.session.heard]
            tuned = post('/radio/tune', {'comfort': .5, 'energy': .1, 'theme': .5})
            assert tuned['tracks'][tuned['position']]['key'] == current_key == seed['identity_key']
            assert [track['key'] for track in radio.session.heard] == history
            state = _wait_for_menu(client, radio, report, 'tuned Chill', filename='pending-chill-http.json')
            assert len(state['directions']) == 4
            assert all(len(branch['tracks']) == 6 for branch in state['directions'])
            report['previews'] = []
            for branch in state['directions']:
                slot = next(item for item in radio.session.directions.slots if item['id'] == branch['id'])
                observed = _evidence(store, slot['tracks'])
                report['previews'].append({'id': branch['id'], 'tracks': observed,
                    'rotation': dict(Counter(track['_radio_rotation_slot'] for track in observed))})
                assert all(radio_intensity.allows(track, .1) for track in slot['tracks'])
                assert all(track['intensity'] is None or track['intensity'] <= .6 for track in observed)

            generation = radio.session.candidates.prepared.generation
            report['generation'] = generation
            fresh = store.conn.execute('''SELECT 1 FROM recommendation_surface_pools
                WHERE generation_id=? AND surface='fresh' AND mode_key='all' AND purpose='fresh'
            ''', (generation,)).fetchone()
            ranks = store.radio_catalog.tuning_ranks(generation, 'radio', 'membership',
                intensity=vibe_intensity.SOURCES, fresh_surface='fresh' if fresh else 'home',
                maximum_duration=radio.session.candidates.maximum_length)
            named_rank = next(row for row in ranks if row['recording_id'] == seed_id)
            named_facts = store.radio_catalog.rotation_facts([seed['identity_key']])[seed['identity_key']]
            report['named_rank'] = named_rank
            report['named_rotation_facts'] = named_facts
            report['named_rest'] = radio_rotation.repetition(radio_rotation.metadata(named_facts), at)
            report['same_group_fitting_alternatives'] = [row for row in ranks
                if row['mode_key'] == named_rank['mode_key'] and row['recording_id'] != seed_id
                and radio_intensity.allows(row, .1)]
            assert report['same_group_fitting_alternatives']
            report_file('pending-chill-http.json').write_text(json.dumps(report, indent=2, default=str) + '\n')

            for index in range(4):
                visible = client.get('/radio/status').json()
                branch = visible['directions'][index]
                post('/radio/select', {'proposal_id': branch['id'], 'menu_id': visible['menu_id']})
                _wait_for_menu(client, radio, report, f'selected {index}', filename='pending-chill-http.json')
                stream = {'index': index, 'served': [], 'occurrences': []}
                report['streams'].append(stream)
                for _ in range(6):
                    reply = post('/radio/continue', {'episode_id': episode,
                                                    'occurrence_id': current['occurrenceId']})
                    current, = reply['entries']
                    post('/radio/rotate', {'episode_id': episode,
                                                          'occurrence_id': current['occurrenceId']})
                    _wait_for_menu(client, radio, report, f'continued {index}', filename='pending-chill-http.json')
                    track = radio.session.tracks[radio.session.position]
                    visible = client.get('/radio/status').json()
                    assert track['key'] == visible['tracks'][visible['position']]['key']
                    persisted = store.playlists.device_playlist(radio.session.local_id)
                    occurrence = next(entry for entry in persisted['entries']
                                      if entry['id'] == current['occurrenceId'])
                    assert occurrence['recording_id'] == current['recordingId']
                    stream['occurrences'].append({'returned': current, 'saved': occurrence})
                    stream['served'].extend(_evidence(store, [track]))
                    assert radio_intensity.allows(track, .1)
                    assert radio_intensity.evidence(track) is None or radio_intensity.evidence(track) <= .6
                stream['rotation'] = dict(Counter(track['_radio_rotation_slot'] for track in stream['served']))
                report_file('pending-chill-http.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
            report['checkpoint'] = radio.persistence.load()
            report['after'] = client.get('/radio/status').json()
            report['pending_after'] = _queue(store)
            post('/radio/stop', {'episode_id': episode})
    finally:
        store.conn.close()
        report_file('pending-chill-http.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
