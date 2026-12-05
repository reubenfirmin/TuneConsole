"""Independent served selections after ordinary actual-library catalog grooming."""
from collections import Counter
from contextlib import closing
import json
from time import monotonic

from fastapi.testclient import TestClient
import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.repos import catalog_grooming, worker_settings
from yt_playlist.web.app import create_app


@pytest.fixture
def groomed_catalog(monkeypatch):
    report = {'controlled_inputs': ['No provider connection; playing acknowledgements are controlled']}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
    store = Store(path)
    try:
        store.init_schema()
        keys = {row['id']: row['identity_key'] for row in store.conn.execute(
            'SELECT id,identity_key FROM recordings WHERE id IN (558,6783,3891,6678)')}
        assert set(keys) == {558, 6783, 3891, 6678}
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
        began = monotonic()
        while catalog_grooming._state(store.conn).get('next_at', 0) <= 10**12:
            assert monotonic() - began < 180, 'Review sweep incomplete; retain the acceptance gap'
            store.tracks.groom_catalog_batch(10**12)
        memberships = store.tracks.version_policy()['confirmed_memberships']
        for first, second in ((558, 6783), (3891, 6678)):
            assert set(memberships[keys[first]]) & set(memberships[keys[second]])
        assert set(memberships[keys[558]]).isdisjoint(memberships[keys[3891]])
        report['named_memberships'] = {str(identity): memberships[key] for identity, key in keys.items()}
        yield store, keys, memberships, report
    finally:
        store.conn.close()
        report_file('groomed-served-selection.json').write_text(json.dumps(report, indent=2, default=str))


def _unique_songs(rows, memberships):
    seen = {}
    for row in rows:
        for group in memberships.get(row['key'], ()):
            assert group not in seen, {'group': group, 'first': seen.get(group), 'second': row}
            seen[group] = row


def test_actual_road_trip_build_redraw_save_and_reopen_use_groomed_groups(groomed_catalog, monkeypatch):
    store, keys, memberships, report = groomed_catalog
    report['entry_points'] = ['/road_trip/recipes', '/road_trip/recipes/{id}/build',
        '/road_trip/draft/{id}/shuffle', '/road_trip/draft/{id}/save']
    at = report['managed_library']['created_at']
    complete_library = store.rec_query.library_songs()
    assert set(keys.values()).issubset(row['key'] for row in complete_library)
    selected_keys = set(keys.values())
    query_type = type(store.rec_query)
    original_library = query_type.library_songs

    def named_library(query):
        return [row for row in original_library(query) if row['key'] in selected_keys]

    # Force both competing named songs into the selection without changing
    # their real metadata, ranking, relationships or normal HTTP workflow.
    monkeypatch.setattr(query_type, 'library_songs', named_library)
    library = store.rec_query.library_songs()
    assert {row['key'] for row in library} == selected_keys
    report['controlled_inputs'].append('Road Trip candidate population restricted to the four named actual Library recordings')
    candidate_groups = Counter(group for row in library for group in memberships.get(row['key'], ()))
    report['complete_library_candidates'] = len(complete_library)
    report['library_candidates'] = [{field: row.get(field) for field in (
        'key', 'recording_id', 'video_id', 'title', 'artist', 'genre')} for row in library]
    report['competing_groups'] = {group: count for group, count in candidate_groups.items() if count > 1}
    app = create_app(store, dict, now_fn=lambda: at, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        before = {recipe['id'] for recipe in store.road_trip.list_road_trip_recipes()}
        created = client.post('/road_trip/recipes', data={
            'name': 'Actual Library song versions', 'own_pct': '100', 'familiarity_pct': '50',
            'target_minutes': '120', 'artists': '[]', 'genres': '[]', 'blacklist_genres': '[]',
        })
        assert created.status_code == 200, created.text
        added = [recipe for recipe in store.road_trip.list_road_trip_recipes() if recipe['id'] not in before]
        recipe, = added
        assert recipe['own_pct'] == 100 and recipe['target_minutes'] == 120
        rid = recipe['id']
        built = client.post(f'/road_trip/recipes/{rid}/build')
        assert built.status_code == 200, built.text
        report['drafts'] = []
        for label in ('built', 'redrawn'):
            if label == 'redrawn':
                redrawn = client.post(f'/road_trip/draft/{rid}/shuffle')
                assert redrawn.status_code == 200, redrawn.text
            state = store.road_trip.get_road_trip_draft(rid)
            report['drafts'].append({'label': label, 'state': state})
            assert state and not state['building'] and state['picked']
            _unique_songs(state['picked'], memberships)
            assert len(state['picked']) == 2
            assert any(candidate_groups[group] > 1 for row in state['picked']
                       for group in memberships.get(row['key'], ())), \
                'The observed selection must include a song whose other versions were eligible'
        saved = client.post(f'/road_trip/draft/{rid}/save', data={
            'draft_revision': state['revision'],
            'membership_revision': state['version_policy']['membership_revision'],
        })
        assert saved.status_code == 200 and "Couldn't save" not in saved.text, saved.text
        saved_reference = store.road_trip.get_road_trip_recipe(rid)['last_playlist_id']
        assert saved_reference
        playlist_id = int(saved_reference.split(':')[1])
        expected = [store.tracks.recording_for_source(row.get('local_id') or row['video_id'])
                    for row in state['picked']]
        assert all(identity is not None for identity in expected)
        entries = store.playlists.device_playlist(playlist_id)['entries']
        assert [entry['recording_id'] for entry in entries] == expected
        report['saved'] = {'playlist_id': playlist_id, 'recordings': expected}
    store.conn.close()
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        assert [entry['recording_id'] for entry in
                reopened.playlists.device_playlist(playlist_id)['entries']] == expected
        report['restart_preserves_saved_selection'] = True


def test_actual_on_air_previews_append_and_resume_use_groomed_groups(groomed_catalog):
    from tests.schema.check_radio_chill_review_actual import _wait_for_menu

    store, keys, memberships, report = groomed_catalog
    report['entry_points'] = ['/radio/start', '/radio/playing', '/radio/select',
        '/radio/continue', '/radio/resume']
    at = report['managed_library']['created_at']
    assert set(keys.values()).issubset(row['key'] for row in store.rec_query.library_songs())
    with store.conn.atomic():
        store.conn.execute('UPDATE radio_sessions SET selected=0 WHERE selected=1')
    app = create_app(store, dict, now_fn=lambda: at, background_work=False)
    with TestClient(app, base_url='http://localhost') as client:
        radio = app.state.ctx.radio

        def post(url, data):
            response = client.post(url, json=data)
            assert response.status_code == 200, (url, response.text)
            result = response.json()
            assert result.get('ok'), (url, result)
            return result

        started = post('/radio/start', {'recording_key': keys[558], 'launch_id': 'review-groomed-radio'})
        report['started'] = started
        current, = started['entries']
        assert current['recordingId'] == 558
        episode, playlist_id = started['episode_id'], started['local_id']
        post('/radio/playing', {'episode_id': episode, 'occurrence_id': current['occurrenceId']})
        menu = _wait_for_menu(client, radio, report, 'groomed start', filename='groomed-served-selection.json')
        report['initial_menu'] = menu
        for branch in menu['directions']:
            _unique_songs([radio.session.heard[0], *branch['tracks']], memberships)
            assert keys[6783] not in {row['key'] for row in branch['tracks']}
        selected = menu['directions'][0]
        post('/radio/select', {'proposal_id': selected['id'], 'menu_id': menu['menu_id']})
        report['served'] = []
        # Follow six ordinary continuation actions through their saved occurrences.
        for _ in selected['tracks']:
            reply = post('/radio/continue', {'episode_id': episode, 'occurrence_id': current['occurrenceId']})
            current, = reply['entries']
            post('/radio/playing', {'episode_id': episode, 'occurrence_id': current['occurrenceId']})
            _wait_for_menu(client, radio, report, 'groomed continuation', filename='groomed-served-selection.json')
            report['served'].append(current)
            _unique_songs(radio.session.heard, memberships)
            entries = store.playlists.device_playlist(playlist_id)['entries']
            assert 558 in {entry['recording_id'] for entry in entries}
            assert 6783 not in {entry['recording_id'] for entry in entries}
            rows = [{'key': store.tracks.recording_detail(entry['recording_id'])['identity_key']}
                    for entry in entries]
            _unique_songs(rows, memberships)
        before_reopen = store.playlists.device_playlist(playlist_id)
        position = radio.session.position
        report['before_reopen'] = before_reopen
    store.conn.close()
    reopened = Store(store._db_path)
    with closing(reopened.conn):
        reopened.init_schema()
        app = create_app(reopened, dict, now_fn=lambda: at, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            resumed = client.post('/radio/resume', json={
                'playlist_id': playlist_id, 'episode_id': episode, 'position': position})
            assert resumed.status_code == 200 and resumed.json().get('ok'), resumed.text
            assert resumed.json()['entries'][0]['recordingId'] == current['recordingId']
            assert reopened.playlists.device_playlist(playlist_id) == before_reopen
            following = client.post('/radio/continue', json={
                'episode_id': episode, 'occurrence_id': current['occurrenceId']})
            assert following.status_code == 200 and following.json().get('ok'), following.text
            acknowledged = client.post('/radio/playing', json={
                'episode_id': episode, 'occurrence_id': following.json()['entries'][0]['occurrenceId']})
            assert acknowledged.status_code == 200 and acknowledged.json().get('ok'), acknowledged.text
            _unique_songs(app.state.ctx.radio.session.heard, memberships)
            report['resumed'] = resumed.json()
            report['after_reopen_continuation'] = following.json()
