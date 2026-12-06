"""Compare recent-repeat pressure through real four-stream HTTP workflows."""
from collections import Counter
from dataclasses import replace
import json
import random

from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.schema.check_radio_chill_review_actual import _evidence, _wait_for_menu
from yt_playlist.core.store import Store
from yt_playlist.rec import radio_intensity, radio_rotation
from yt_playlist.web.app import create_app


@pytest.mark.parametrize('rest_policy', ['prior', 'elapsed'])
def test_recent_singleton_bands_in_four_actual_streams(monkeypatch, rest_policy):
    report = {'rest_policy': rest_policy, 'streams': []}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    random_type = random.Random

    class ReplayRandom(random_type):
        def __init__(self, seed=None):
            super().__init__(1944 if seed is None else seed)

    # The initial default menu records offers before Apply. Fix those draws as
    # well, so the comparison does not inherit different prior visible songs.
    monkeypatch.setattr(random, 'Random', ReplayRandom)
    if rest_policy == 'prior':
        def prior(preference, items, now):
            if preference is None:
                return None
            penalties = {}
            for item in items:
                value = radio_intensity.selection_value(item, preference)
                if value is not None and radio_intensity.allows(item, preference.share):
                    band = radio_intensity.band(value)
                    penalty = radio_rotation.repetition(item, now)
                    penalties[band] = min(penalties.get(band, penalty), penalty)
            races = tuple(race / (1 - penalties.get(index, 0))
                          for index, race in enumerate(preference.band_races))
            return replace(preference, band_ranks=radio_intensity._band_ranks(races))
        monkeypatch.setattr(radio_intensity, 'rested', prior)
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.1.21.dev0')
    # A refreshed baseline contains listens after the reported screenshot.
    # Compare both policies at capture time, so future history cannot be
    # mistaken for a reconstruction of the screenshot's earlier state.
    now = float(report['managed_library']['created_at']) + 1
    report.update(at=now, random_seed=1944, clock_source='baseline capture + 1 second')
    store = Store(path)
    try:
        store.init_schema()
        seed = dict(store.conn.execute('SELECT id,identity_key,title,artist FROM recordings WHERE id=14038').fetchone())
        report['seed'] = seed
        with store.conn.atomic():
            store.conn.execute('UPDATE radio_sessions SET selected=0 WHERE selected=1')
        app = create_app(store, dict, now_fn=lambda: now, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            radio = app.state.ctx.radio

            def post(url, body):
                response = client.post(url, json=body)
                assert response.status_code == 200, (url, response.text)
                value = response.json()
                assert value.get('ok'), (url, value)
                return value

            started = post('/radio/start', {'recording_key': seed['identity_key'],
                'launch_id': 'recent-band-replay'})
            episode = started['episode_id']
            current, = started['entries']
            post('/radio/rotate', {'episode_id': episode, 'occurrence_id': current['occurrenceId']})
            _wait_for_menu(client, radio, report, 'initial menu', filename='recent-bands-http.json')
            report['initial_menu'] = [[track['key'] for track in slot['tracks']]
                                      for slot in radio.session.directions.slots]
            radio.session.candidates.rng.seed(1944)
            before = client.get('/radio/status').json()
            current_key = before['tracks'][before['position']]['key']
            tuned = post('/radio/tune', {'comfort': .5, 'energy': .07, 'theme': .5})
            assert tuned['tracks'][tuned['position']]['key'] == current_key == seed['identity_key']
            state = _wait_for_menu(client, radio, report, 'tuned Chill', filename='recent-bands-http.json')
            report['previews'] = []
            for slot in radio.session.directions.slots:
                observed = _evidence(store, slot['tracks'])
                report['previews'].append(dict(tracks=observed,
                    rotation=dict(Counter(track['_radio_rotation_slot'] for track in observed))))
                assert len(observed) == 6
                assert set(track['_radio_rotation_slot'] for track in observed) == set(radio_rotation.KINDS)
                assert all(radio_intensity.allows(track, .07) for track in slot['tracks'])

            candidates = radio.session.candidates
            ranks = candidates.prepared.tuning_ranks('membership', energy=True, include_fresh=True,
                                                    maximum_duration=candidates.maximum_length)
            report['generation'] = candidates.prepared.generation
            report['named_inputs'] = [row for row in ranks if row['recording_id'] in (8793, 18623, 12351)]
            report['eligible_supply'] = dict(Counter(radio_rotation.classify(
                dict(heard=row['heard'], owned=not row['_radio_fresh'])) for row in ranks
                if radio_intensity.allows(row, .07)))
            for index in range(4):
                visible = client.get('/radio/status').json()
                branch = visible['directions'][index]
                post('/radio/select', {'proposal_id': branch['id'], 'menu_id': visible['menu_id']})
                _wait_for_menu(client, radio, report, f'selected {index}', filename='recent-bands-http.json')
                stream = {'index': index, 'served': []}
                report['streams'].append(stream)
                for _ in range(6):
                    reply = post('/radio/continue', {'episode_id': episode,
                                                   'occurrence_id': current['occurrenceId']})
                    current, = reply['entries']
                    post('/radio/rotate', {'episode_id': episode,
                        'occurrence_id': current['occurrenceId']})
                    _wait_for_menu(client, radio, report, f'continued {index}', filename='recent-bands-http.json')
                    track = radio.session.tracks[radio.session.position]
                    visible = client.get('/radio/status').json()
                    assert track['key'] == visible['tracks'][visible['position']]['key']
                    saved = store.playlists.device_playlist(radio.session.local_id)
                    occurrence = next(entry for entry in saved['entries']
                                      if entry['id'] == current['occurrenceId'])
                    assert occurrence['recording_id'] == current['recordingId']
                    stream['served'].extend(_evidence(store, [track]))
                    assert radio_intensity.allows(track, .07)
                    assert radio_intensity.evidence(track) is None or radio_intensity.evidence(track) <= .57
                stream['rotation'] = dict(Counter(track['_radio_rotation_slot'] for track in stream['served']))
                assert set(stream['rotation']) == set(radio_rotation.KINDS)
                report_file('recent-bands-http.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
            post('/radio/stop', {'episode_id': episode})
    finally:
        store.conn.close()
        report_file('recent-bands-http.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
