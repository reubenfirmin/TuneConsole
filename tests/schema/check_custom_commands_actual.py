"""Command input and file history using a private actual-library snapshot."""
from contextlib import closing
import hashlib
import json
import socket
import sys
from time import perf_counter
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi.testclient import TestClient
from playwright.sync_api import expect

from tests.live_server import LiveServer
from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.controllers.custom_commands import CustomCommands
from yt_playlist.controllers.music_api import MusicAPI
from yt_playlist.core.command_log import CommandLog
from yt_playlist.core.command_contract import PREFIX
from yt_playlist.core.music_api_contract import SearchMusic
from yt_playlist.core.store import Store
from yt_playlist.core import paths, updatecheck
from yt_playlist.library.music_api_composition import music_api
from yt_playlist.repos.commands import CommandsRepo
from yt_playlist.repos.music_api import MusicAPIRepo
from yt_playlist.web.app import create_app


def test_actual_library_command_metadata_and_file_audit(tmp_path):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        api = MusicAPI(MusicAPIRepo(store), profiles=store.musical_profiles, tracks=store.tracks,
            playlists=store.playlists, music=SimpleNamespace(catalog={'tracks': {}, 'albums': {}, 'copies': {}}))
        selected = api.search(SearchMusic(scope='library_discovery', limit=3))['results']
        tables = {row[0] for row in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # Never execute installed user commands while emitting test events.
        for key in store.settings.get_settings_with_prefix(PREFIX):
            store.settings.delete_setting(key)
        worker = CustomCommands(store.settings, CommandLog(tmp_path / 'commands.jsonl'),
            api.metadata, CommandsRepo(store).resolve, lock=store._lock)
        key = worker.save({'name': 'Read metadata', 'argv': [sys.executable, '-c',
            'import json,sys; p=json.load(sys.stdin); print(json.dumps({"track":p["metadata"]["track_id"],'
            '"title":p["metadata"].get("title"),"event":p["event"]["id"],"groups":len(p["metadata"]["groups"])}))'],
            'triggers': [{'kind': 'like'}, {'kind': 'enriched'}]})
        try:
            previews = []
            for row in selected:
                started = perf_counter()
                preview = worker.preview(worker.event('manual', recording_id=row['track_id']))
                encoded = json.dumps(preview)
                previews.append({'recording': row['track_id'], 'bytes': len(encoded.encode()),
                                 'milliseconds': round((perf_counter() - started) * 1000, 2)})
                assert preview['metadata']['sources']
            assert worker.manual(key, [{'recording_id': row['track_id']} for row in selected]) == len(selected)
            worker.pending.join()
            records = worker.history.page()['items']
            assert len(records) == len(selected) == 3
            assert all(row['status'] == 'finished' and row['exit_code'] == 0 for row in records), [
                (row['status'], row['exit_code'], row['stderr']) for row in records]
            assert {json.loads(row['stdout'])['track'] for row in records} == {row['track_id'] for row in selected}
            for kind in ('like', 'enriched'):
                worker.emit(kind, recording_id=selected[0]['track_id'])
            worker.pending.join()
            records = worker.history.page()['items']
            assert len(records) == 5
            assert [row['event']['kind'] for row in records[:2]] == ['enriched', 'like']
            assert all(row['exit_code'] == 0 for row in records)
            assert tables == {row[0] for row in store.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            report.update(previews=previews, completed=len(records), new_tables=0)
            report_file('commands.json').write_text(json.dumps(report, indent=2) + '\n')
            print(json.dumps(report, indent=2))
        finally:
            worker.shutdown()
            thread = worker.thread
            if thread:
                thread.join(5)


def test_actual_library_compact_command_contract(tmp_path, monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(paths, 'logs_dir', lambda: tmp_path / 'logs')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        app = create_app(store, dict, background_work=False)
        with TestClient(app, base_url='http://localhost') as client:
            api = music_api(app.state.ctx)
            worker = app.state.ctx.custom_commands
            shpongle = api.search(SearchMusic(query='Shpongle', scope='library_discovery', limit=1))['results']
            assert shpongle
            supplied = api.metadata(4966)
            assert supplied.title == 'A New Way to Say Hooray' and supplied.artist == 'Shpongle'
            subjects = [('shpongle-supplied', 4966), ('shpongle', shpongle[0]['track_id'])]
            local = store.conn.execute('''SELECT DISTINCT r.id,r.identity_key FROM track_sources s
                JOIN recordings r ON r.id=s.recording_id
                WHERE s.source_type='local' AND r.redirect_recording_id IS NULL ORDER BY r.id''').fetchall()
            matched = next(row for row in local if not row['identity_key'].startswith('@local-recording:'))
            unidentified = next(row for row in local if row['identity_key'].startswith('@local-recording:'))
            subjects.extend([('matched-local', matched['id']), ('unidentified-local', unidentified['id'])])
            capture = tmp_path / 'stdin.json'
            key = worker.save({'name': 'Read compact command input', 'argv': [sys.executable, '-c',
                'import hashlib,json,pathlib,sys; raw=sys.stdin.buffer.read(); p=json.loads(raw); '
                'assert p["contract_version"]=="tuneconsole.command.v2"; '
                'pathlib.Path(sys.argv[1]).write_bytes(raw); print(hashlib.sha256(raw).hexdigest())', str(capture)]})
            report['tracks'] = []
            for label, recording in subjects:
                response = client.post('/commands/preview', json={'track': {'recording_id': recording}})
                assert response.status_code == 200
                preview = response.json()
                full = api.metadata(recording).model_dump(mode='json')
                # Restore the former rank query solely to measure the old input.
                old_ranks = [dict(row) for row in store.conn.execute('''SELECT c.rank,c.score,p.pool_key,
                    p.purpose,link.surface FROM recommendation_candidates c
                    JOIN recommendation_pools p ON p.id=c.pool_id
                    JOIN recommendation_surface_pools link ON link.pool_id=p.id
                    JOIN recommendation_generation_surfaces h
                        ON h.generation_id=link.generation_id AND h.surface=link.surface
                    WHERE c.recording_id=? AND h.selected=1''', (recording,))]
                old_full = {**full, 'listening': {k: v for k, v in full['listening'].items() if k != 'events'},
                    'personalized_predictions': [
                    {**rank, 'kind': 'estimate', 'unit': 'ranking_score', 'scale': None} for rank in old_ranks]}
                old = {'contract_version': 'tuneconsole.command.v1', 'metadata': old_full,
                       'event': {**preview['event'], 'video_id': None, 'local_id': None}}
                worker._execute('compact-' + label, key, worker.definitions[key], preview['event'])
                actual = json.loads(capture.read_bytes())
                assert actual == preview
                record = worker.history.page()['items'][0]
                assert record['exit_code'] == 0
                assert record['stdout'].strip() == hashlib.sha256(capture.read_bytes()).hexdigest()
                metadata = actual['metadata']
                def previous_fields(item, names):
                    return {name: item[name] for name in names if item.get(name) is not None and item[name] != ''}

                prior_compact = {**metadata,
                    'identifiers': [previous_fields(item, ('scheme', 'entity_type', 'value', 'source', 'status'))
                                    for item in full['identifiers']],
                    'feedback': [previous_fields(item, ('kind', 'status', 'source', 'account_id', 'video_id',
                                 'surface', 'reason', 'scope', 'until', 'created_at', 'observed_at'))
                                 for item in full['feedback']],
                    'listening': previous_fields(old_full['listening'],
                                 ('account_listening_days', 'first_day', 'last_day', 'last_exact_at'))}
                prior = {**actual, 'metadata': prior_compact}
                assert metadata['track_id'] == recording and metadata['sources']
                assert metadata['title'] == full['title']
                for name in ('genres', 'artist_credits', 'playlists', 'groups', 'releases', 'listening', 'feedback'):
                    assert name in metadata
                expected_identifiers = sorted({item['value'] for item in full['identifiers']
                                               if item['scheme'] == 'musicbrainz'})
                assert metadata.get('identifiers') == (
                    {'scheme': 'musicbrainz', 'values': expected_identifiers} if expected_identifiers else None)
                expected_listens = [dict(row) for row in store.conn.execute('''
                    SELECT played_at AS timestamp,audible_s AS duration_seconds FROM play_events
                    WHERE recording_id=? OR (recording_id IS NULL AND unresolved_subject_key=?)
                    ORDER BY played_at,id''', (recording, full['identity_key']))]
                assert metadata['listening'] == expected_listens
                assert not {'like_grad', 'rating'} & {row['kind'] for row in metadata['feedback']}
                if label == 'shpongle-supplied':
                    assert expected_identifiers and expected_listens
                    assert sum(row['kind'] == 'like' for row in metadata['feedback']) == 1
                expected_vibes = {name: value for name, value in full['vibes'].items()
                                  if name in {'relax', 'concentrate', 'cruise', 'energize', 'uplift', 'release'}
                                  and value['value'] is not None}
                assert set(metadata.get('vibes', {})) == set(expected_vibes)
                for name, value in expected_vibes.items():
                    assert metadata['vibes'][name]['value'] == value['value']
                    assert metadata['vibes'][name]['kind'] == value['kind']
                assert not {'predictions', 'musical_character', 'source_metadata',
                            'playback_sources', 'personalized_predictions'} & metadata.keys()
                encoded = json.dumps(actual, ensure_ascii=False)
                for field in ('model_version', 'catalog', 'provenance'):
                    assert '"' + field + '"' not in encoded
                if label.endswith('local'):
                    source = next(source for source in metadata['sources'] if source['type'] == 'local')
                    assert source['local_id'] and source['path']
                    if label == 'unidentified-local':
                        assert not any(source['type'] == 'youtube' for source in metadata['sources'])
                report['tracks'].append({'subject': label, 'recording_id': recording, 'title': metadata['title'],
                    'before_bytes': len(json.dumps(old, ensure_ascii=False).encode()),
                    'after_bytes': len(encoded.encode()), 'old_candidate_rows': len(old_ranks),
                    'prior_compact_bytes': len(json.dumps(prior, ensure_ascii=False).encode()),
                    'identifier_values': len(expected_identifiers), 'listens': len(expected_listens),
                    'listens_with_duration': sum(row['duration_seconds'] is not None for row in expected_listens),
                    'current_candidate_rows': len(full['personalized_predictions']),
                    'vibes': {name: value['kind'] for name, value in metadata.get('vibes', {}).items()},
                    'sources': [source['type'] for source in metadata['sources']]})
                report_file('command-' + label + '-before.json').write_text(json.dumps(old, indent=2) + '\n')
                report_file('command-' + label + '-prior-compact.json').write_text(json.dumps(prior, indent=2) + '\n')
                report_file('command-' + label + '-after.json').write_text(json.dumps(actual, indent=2) + '\n')
            report_file('compact-command-results.json').write_text(json.dumps(report, indent=2) + '\n')
            print(json.dumps(report, indent=2))


def test_actual_library_command_workspace(page, tmp_path, monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    monkeypatch.setattr(paths, 'logs_dir', lambda: tmp_path / 'logs')
    monkeypatch.setattr(updatecheck, '_raw_version', lambda: '0.1.21.dev0')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        # Keep installed command definitions out of this private execution fixture.
        for key in store.settings.get_settings_with_prefix(PREFIX):
            store.settings.delete_setting(key)
        app = create_app(store, dict, background_work=False)
        worker = app.state.ctx.custom_commands
        worker.save({'name': 'Read track metadata', 'argv': [sys.executable, '-c',
            'import json,sys; print(json.load(sys.stdin)["metadata"]["title"])']})
        worker.save({'name': 'Export playlist', 'argv': ['/home/me/bin/export-playlist'],
                     'triggers': [{'kind': 'playlist_changed'}]})
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))
        with LiveServer(server):
            page.set_viewport_size({'width': 1440, 'height': 1050})
            page.goto(f'http://127.0.0.1:{port}/commands')
            expect(page.locator('.command-definition')).to_have_count(2)
            expect(page.get_by_role('button', name='Run on tracks', exact=True)).to_have_count(0)
            page.get_by_role('button', name='Preview inputs', exact=True).click()
            workspace = page.get_by_role('dialog', name='Preview inputs', exact=True)
            field = workspace.get_by_role('searchbox', name='Search music', exact=True)
            expect(field).to_be_focused()
            choices = workspace.locator('[aria-label="Matching tracks"] .music-search-entity')
            for index in (0, 1):
                field.fill('the')
                expect(choices).to_have_count(20)
                choices.nth(index).get_by_role('button').click()
                expect(page.locator('dialog:visible')).to_have_count(1)
                expect(workspace.get_by_role('region', name='Matching tracks')).to_be_hidden()
                expect(page.get_by_label('Command JSON preview')).to_be_visible()
            expect(page.get_by_label('Preview track', exact=True).locator('option')).to_have_count(2)
            preview = page.get_by_label('Command JSON preview')
            expect(page.get_by_role('button', name='Copy JSON', exact=True)).to_be_enabled()
            payload = json.loads(preview.text_content())
            assert payload['metadata']['title']
            expect(page.locator('.command-preview-track')).to_contain_text(payload['metadata']['title'])
            expect(preview).to_be_visible()
            expect(page.get_by_label('Extra event fields (JSON)', exact=True)).to_be_hidden()
            for width in (1440, 1024):
                page.set_viewport_size({'width': width, 'height': 1050})
                page.screenshot(path=report_file(f'command-preview-inline-{width}.png'))
            field.fill('the')
            expect(choices).to_have_count(20)
            page.screenshot(path=report_file('command-inline-search-1024.png'))
            workspace.get_by_role('button', name='Close', exact=True).click()
            expect(page.get_by_role('button', name='Preview inputs', exact=True)).to_be_focused()
            assert worker.history.page()['items'] == []
            page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
            page.screenshot(path=report_file('command-workspace-1440.png'), full_page=True)
            page.set_viewport_size({'width': 1024, 'height': 1000})
            page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
            page.screenshot(path=report_file('command-workspace-1024.png'), full_page=True)
            page.get_by_role('button', name='Edit Export playlist', exact=True).click()
            editor = page.get_by_role('dialog', name='Edit command', exact=True)
            expect(editor.get_by_label('Executable', exact=True)).to_have_value('/home/me/bin/export-playlist')
            page.screenshot(path=report_file('command-editor-1024.png'))
            editor.get_by_role('button', name='Cancel', exact=True).click()
            playlists = sorted((item for item in store.playlists.get_playlists()
                                if item.provider_playlist_id != 'LM' and item.track_count >= 2),
                               key=lambda item: (item.track_count, item.id))
            selected_playlist = next(item for item in playlists
                                     if len({row['recording_id'] for row in
                                             store.charts.playlist_tracks_detail(item.id)[:2]}) == 2)
            page.goto(f'http://127.0.0.1:{port}/playlist/{selected_playlist.id}')
            page.get_by_role('button', name='Select tracks', exact=True).click()
            selected_rows = page.locator('#playlist-track-body tr.srow')
            selected_rows.nth(0).get_by_role('checkbox').check()
            selected_rows.nth(1).get_by_role('checkbox').check()
            expect(page.locator('.playlist-selection-active [role="status"]')).to_have_text('2 selected')
            page.screenshot(path=report_file('command-playlist-selection-1024.png'))
            page.get_by_role('button', name='Run command', exact=True).click()
            dialog = page.get_by_role('dialog', name='Run command', exact=True)
            expect(dialog).to_contain_text('2 selected tracks; one run per track.')
            dialog.get_by_label('Command', exact=True).select_option(label='Read track metadata')
            dialog.get_by_role('button', name='Run', exact=True).click()
            expect(dialog).to_be_hidden()
            worker.pending.join()
            records = worker.history.page()['items']
            assert len(records) == 2
            assert len({record['event']['recording_id'] for record in records}) == 2
            assert all(record['exit_code'] == 0 and record['stdout'].strip() for record in records)
            assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
