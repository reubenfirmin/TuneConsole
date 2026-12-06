"""Independent current-library acceptance through ordinary On Air HTTP actions."""
from collections import Counter
from contextlib import closing
import json
from time import monotonic
import time

from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core import vibe_provenance
from yt_playlist.core.store import Store
from yt_playlist.rec import musical_character, musical_preparation, radio_intensity, vibe_preparation
from yt_playlist.rec.progressive import Preparation
from yt_playlist.repos.vibe_model_queries import album_facts
from yt_playlist.web.app import create_app


def _rows(conn, table):
    # A new prediction may retain an original as a lineage root. That mutable
    # ownership flag is separate from the original measurement's contents.
    columns = [row[1] for row in conn.execute(f'PRAGMA table_info({table})') if row[1] != 'used_by_model']
    return {row['id']: tuple(row) for row in conn.execute(f'SELECT {",".join(columns)} FROM {table}')}


def _queue(store):
    return [dict(row) for row in store.conn.execute(
        'SELECT group_key,revision,cursor FROM rec_vibe_pending WHERE position>0 ORDER BY position')]


def _firestarter(store):
    target = dict(store.conn.execute('''SELECT r.* FROM recordings r JOIN track_sources s
        ON s.recording_id=r.id WHERE s.video_id='jqBSCRPkUow' ''').fetchone())
    fits = []
    for row in store.conn.execute('SELECT * FROM recording_vibes WHERE recording_id=?', (target['id'],)):
        fit = dict(row)
        if fit['prediction_id']:
            fit['receipt'] = vibe_provenance.read(store.conn, fit['prediction_id'])
        fits.append(fit)
    return {'recording': target['id'], 'key': target['identity_key'], 'fits': fits}


def _verify_mean(store, firestarter):
    observations = []
    for fit in firestarter['fits']:
        if fit['vibe'] not in ('energize', 'release') or not fit['prediction_id']:
            continue
        receipt = fit['receipt']
        identities = receipt['inputs']
        assert identities
        sources = [dict(store.conn.execute('''SELECT m.*,r.genre_key,v.artist_key,v.subgenre_key
            FROM measurements m JOIN recordings r ON r.id=m.recording_id
            JOIN recording_vibes v ON v.recording_id=r.id AND v.vibe=m.vibe
            WHERE m.id=? AND v.measurement_id=m.id''', (identity,)).fetchone()) for identity in identities]
        albums = album_facts(store.conn, [firestarter['recording'], *(row['recording_id'] for row in sources)])
        target_album, target_count = albums.get(firestarter['recording'], (None, 0))
        artists = set(receipt['artists'])
        for source in sources:
            credited = set(json.loads(source['artist_key']))
            overlap = len(artists & credited) / max(len(artists), len(credited))
            same_genre = bool(fit['subgenre_key']) and source['subgenre_key'] == fit['subgenre_key']
            weight = source['support'] * overlap * (1. if same_genre else .7)
            album, count = albums.get(source['recording_id'], (None, 0))
            if count == target_count == 1 and album == target_album:
                weight *= 1.25
            source['independent_weight'] = weight
        mass = sum(source['independent_weight'] for source in sources)
        expected = sum(source['score'] * source['independent_weight'] for source in sources) / mass
        assert fit['score'] == pytest.approx(expected)
        observations.append({'vibe': fit['vibe'], 'expected_mean': expected,
                             'stored_score': fit['score'], 'support': fit['support'], 'sources': sources})
    assert observations, 'The named artist estimate must actually be republished'
    return observations


def _evidence(store, tracks):
    profiles = musical_character.load(store, [track['key'] for track in tracks])
    result = []
    for track in tracks:
        complete = {**track, 'musical': profiles.get(track['key'], {})}
        result.append({**{field: track.get(field) for field in (
            'key', 'title', 'artist', '_radio_rotation_slot', '_radio_last_started', '_radio_last_offered')},
            'intensity': radio_intensity.evidence(complete),
            'calm_evidence': radio_intensity.chill_evidence(complete),
            'profile': profiles.get(track['key'], {})})
    return result


def _wait_for_menu(client, radio, report, label, *, filename='chill-http-acceptance.json'):
    """Observe usable previews without waiting for unrelated application work."""
    started = monotonic()
    last_report = started
    while True:
        state = client.get('/radio/status').json()
        branches = state.get('directions', [])
        ready = (len(branches) == 4 and not state.get('updating')
                 and all(len(branch['tracks']) == 6 and not branch.get('filling') for branch in branches))
        elapsed = monotonic() - started
        if ready:
            report.setdefault('menu_readiness', []).append({
                'label': label, 'seconds': elapsed, 'other_work': radio.work.active})
            return state
        report['waiting_for_menu'] = {'label': label, 'seconds': elapsed,
            'preview_lengths': [len(branch['tracks']) for branch in branches],
            'filling': [branch.get('filling') for branch in branches],
            'active_work': radio.work.active, 'updating': state.get('updating')}
        if monotonic() - last_report >= 10:
            report_file(filename).write_text(json.dumps(report, indent=2, default=str) + '\n')
            last_report = monotonic()
        # This bounds review resources, not an owner-defined response target.
        assert elapsed < 300, 'Review did not observe a completed menu; inspect saved state'
        time.sleep(.1)


@pytest.mark.parametrize('complete_upgrade', [True, False],
                         ids=['complete-upgrade', 'retained-refresh'])
def test_automatic_refresh_and_served_chill_workflow_actual_library(monkeypatch, complete_upgrade):
    from tests.audio_model_support import enable_models
    from yt_playlist.library.vibe_composition import prediction

    report = {'entry_points': ['/radio/seeds', '/radio/start', '/radio/rotate', '/radio/tune',
                               '/radio/select', '/radio/continue'], 'cases': []}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires the private managed actual-library snapshot')
    # Ordinary pytest deliberately disables every specialist. This opt-in
    # acceptance run must use the shipped models, while keeping capture and
    # network background work disabled in its private library.
    enable_models(monkeypatch)
    selected_models = prediction().capture()
    assert len(selected_models.specialists) == 6
    report['models'] = [{'vibe': vibe, 'mode': mode, 'artifact': model['sha256']}
                        for vibe, mode, model, _ in selected_models.specialists]
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    worker = None
    try:
        before_measurements = _rows(store.conn, 'measurements')
        before_predictions = _rows(store.conn, 'predictions')
        report['before_firestarter'] = _firestarter(store)
        report['before_schema'] = store.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0]
        store.init_schema()
        report['startup_queue'] = _queue(store)
        if complete_upgrade:
            assert any(row['group_key'] in ('*', '*next') for row in report['startup_queue'])
        # This is the real content preparation worker with its production budget.
        # The deadline bounds the review process; incomplete work stays an acceptance gap.
        worker = Preparation(store) if complete_upgrade else None
        started = monotonic()
        deadline = started + 1800
        turns = 0
        while complete_upgrade:
            pending = _queue(store)
            # Continuing artist fanout is normal background maintenance. The
            # upgrade's sweeps and captured inputs, plus the named corrected
            # estimate, establish the required refresh without draining every
            # independently generated artist job.
            if (not any(row['group_key'] in ('*', '*next') for row in pending)
                    and not store.prepared_content.has_pending()):
                current = _firestarter(store)
                changed = {fit['vibe']: fit.get('prediction_id') for fit in current['fits']}
                previous = {fit['vibe']: fit.get('prediction_id')
                            for fit in report['before_firestarter']['fits']}
                if changed.get('energize') != previous.get('energize'):
                    try:
                        report['mean_reconstruction'] = _verify_mean(store, current)
                    except (AssertionError, TypeError) as error:
                        report['waiting_for_named_mean'] = str(error)
                    else:
                        break
            assert monotonic() < deadline, 'Background refresh remains incomplete; inspect saved progress'
            worker.capture(report['managed_library']['created_at'])
            turns += 1
            if turns % 100 == 0:
                report['refresh_progress'] = {'turns': turns, 'seconds': monotonic() - started,
                    'queue': _queue(store), 'content': store.prepared_content.progress()}
                report_file('chill-http-acceptance.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
        if worker is not None:
            worker.close()
        worker = None
        report['refresh'] = {'kind': 'ordinary upgrade processing' if complete_upgrade
                             else 'existing actual-library calculation; no review refresh',
                             'turns': turns, 'seconds': monotonic() - started, 'queue': _queue(store)}
        report['other_preparation'] = {'source_profiles_pending': store.conn.execute(
            'SELECT count(*) FROM rec_musical_sources WHERE pending_position IS NOT NULL').fetchone()[0],
            'content': store.prepared_content.progress()}
        after_measurements = _rows(store.conn, 'measurements')
        after_predictions = _rows(store.conn, 'predictions')
        assert all(after_measurements.get(identity) == row for identity, row in before_measurements.items())
        assert all(after_predictions.get(identity) == row for identity, row in before_predictions.items())
        report['preserved'] = {'measurements': len(before_measurements), 'predictions': len(before_predictions)}
        report['after_firestarter'] = _firestarter(store)
        report['mean_reconstruction'] = _verify_mean(store, report['after_firestarter'])
        # Reopening is ordinary startup again; a completed upgrade must not queue itself again.
        store.conn.close()
        store = Store(path)
        store.init_schema()
        report['reopened_queue'] = _queue(store)
        if complete_upgrade:
            assert not any(row['group_key'] in ('*', '*next') for row in report['reopened_queue'])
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

            offer = client.get('/radio/seeds').json()
            assert offer['tracks']
            report['seed_offer'] = offer
            started = post('/radio/start', {'recording_key': offer['tracks'][0]['key'],
                                           'menu_id': offer['menu_id'], 'launch_id': 'review-current-chill'})
            episode = started['episode_id']
            current, = started['entries']
            post('/radio/rotate', {'episode_id': episode, 'occurrence_id': current['occurrenceId']})
            _wait_for_menu(client, radio, report, 'initial menu')
            assert radio.session.app_owned
            for share in (.1, .5, .85):
                before = radio.status()
                current_key = before['tracks'][before['position']]['key']
                history = [track['key'] for track in radio.session.heard]
                case = {'share': share, 'before': before}
                report['cases'].append(case)
                tuned = post('/radio/tune', {'comfort': .5, 'energy': share, 'theme': .5})
                assert tuned['tracks'][tuned['position']]['key'] == current_key
                assert [track['key'] for track in radio.session.heard] == history
                heads = [[track['key'] for track in branch['tracks']] for branch in tuned['directions']]
                state = _wait_for_menu(client, radio, report, f'tuned {share}')
                assert len(state['directions']) == 4
                assert all(len(branch['tracks']) == 6 for branch in state['directions'])
                case['previews'] = []
                for index, branch in enumerate(state['directions']):
                    keys = [track['key'] for track in branch['tracks']]
                    assert keys[:len(heads[index])] == heads[index]
                    internal = next(slot for slot in radio.session.directions.slots if slot['id'] == branch['id'])
                    observed = _evidence(store, internal['tracks'])
                    case['previews'].append({'id': branch['id'], 'tracks': observed,
                        'rotation': dict(Counter(track['_radio_rotation_slot'] for track in observed))})
                    if share == .1:
                        assert all(radio_intensity.allows(track, share) for track in internal['tracks'])
                        assert all(track['intensity'] is None or track['intensity'] <= .6 for track in observed)
                case['streams'] = []
                # Follow each ordinary visible stream control, then consume its real playlist occurrences.
                for index in range(4):
                    visible = client.get('/radio/status').json()
                    branch = visible['directions'][index]
                    post('/radio/select', {'proposal_id': branch['id'], 'menu_id': visible['menu_id']})
                    _wait_for_menu(client, radio, report, f'selected {share}/{index}')
                    stream = {'index': index, 'served': []}
                    case['streams'].append(stream)
                    # Six rotations cover the complete visible preview, not an invented repeat gate.
                    for _ in range(6):
                        reply = post('/radio/continue', {'episode_id': episode,
                                                        'occurrence_id': current['occurrenceId']})
                        current, = reply['entries']
                        post('/radio/rotate', {'episode_id': episode,
                                                              'occurrence_id': current['occurrenceId']})
                        _wait_for_menu(client, radio, report, f'continued {share}/{index}')
                        track = radio.session.tracks[radio.session.position]
                        visible = client.get('/radio/status').json()
                        assert track['key'] == visible['tracks'][visible['position']]['key']
                        persisted = store.playlists.device_playlist(radio.session.local_id)
                        occurrence = next(entry for entry in persisted['entries']
                                          if entry['id'] == current['occurrenceId'])
                        assert occurrence['recording_id'] == current['recordingId']
                        stream['served'].extend(_evidence(store, [track]))
                        if share == .1:
                            assert radio_intensity.allows(track, share)
                            assert radio_intensity.evidence(track) is None or radio_intensity.evidence(track) <= .6
                    stream['rotation'] = dict(Counter(track['_radio_rotation_slot'] for track in stream['served']))
                case['checkpoint'] = radio.persistence.load()
                case['after'] = client.get('/radio/status').json()
                report_file('chill-http-acceptance.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
            post('/radio/stop', {'episode_id': episode})
    finally:
        if worker is not None:
            worker.close()
        store.conn.close()
        report_file('chill-http-acceptance.json').write_text(json.dumps(report, indent=2, default=str) + '\n')
