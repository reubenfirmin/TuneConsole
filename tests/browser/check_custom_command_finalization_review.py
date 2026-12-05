"""Ordinary menu/selection entry with real subprocesses and retained outcomes."""
import json
from pathlib import Path
from socket import socket
import sys
from threading import Event, get_ident
import traceback

import pytest
from playwright.sync_api import expect
import uvicorn

from tests.live_server import LiveServer
from tests.test_song_actions import seed_song_actions
from yt_playlist.controllers import custom_commands
from yt_playlist.core.command_log import CommandLog
from yt_playlist.core.worker_coordinator import require_compute_phase


pytestmark = pytest.mark.browser


def test_selected_commands_keep_real_outcomes_on_reader_worker(
        file_backed_store, page, monkeypatch, request, record_property, caplog):
    store = file_backed_store
    data = seed_song_actions(store)
    second = store.tracks.upsert_track('second-song', 'Second Song', 'Other Artist', '', 200)
    store.playlists.set_playlist_tracks(data['source'], [
        *store.playlists.get_playlist_track_ids(data['source']), second])
    commands = data['app'].state.ctx.custom_commands
    work, writer = commands.work, store.conn
    script = ('import json,sys; data=json.load(sys.stdin); print(json.dumps(data)); '
              'sys.exit(7 if data["metadata"]["title"] == "Second Song" else 0)')
    primary = commands.save({'name': 'Inspect selected song',
        'argv': [sys.executable, '-c', script], 'triggers': []})
    followup = commands.save({'name': 'Inspect successful song',
        'argv': [sys.executable, '-c', 'import json,sys; print(json.dumps(json.load(sys.stdin)))'],
        'triggers': [{'kind': 'command_exit', 'command_id': primary, 'exit_code': 0}]})
    entered, release = Event(), Event()
    metadata, launches, appends, publications = [], [], [], []
    project, popen, append, finalize = (commands.metadata, custom_commands.subprocess.Popen,
                                      commands.history.append, work.coordinator.finalize)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    output = Path(request.config.getoption('output'))
    output.mkdir(parents=True, exist_ok=True)

    def phase(operation):
        require_compute_phase()
        return (operation, store.conn.execute('PRAGMA query_only').fetchone()[0],
                work.coordinator.current, store.conn is writer, get_ident())

    def observed_metadata(recording):
        metadata.append(phase(recording))
        value = project(recording)
        if len(metadata) == 1:
            entered.set()
            assert release.wait(15), 'Review did not release the private metadata check'
        return value

    def observed_popen(argv, *args, **kwargs):
        launches.append(phase(argv))
        return popen(argv, *args, **kwargs)

    def observed_append(record):
        appends.append(phase((record['command_name'], record['track_title'], record['exit_code'])))
        return append(record)

    def observed_finalize(callback, *args, **kwargs):
        def publish(*values, **options):
            publications.append((getattr(callback, '__qualname__', type(callback).__name__),
                store.conn.execute('PRAGMA query_only').fetchone()[0], get_ident()))
            return callback(*values, **options)
        return finalize(publish, *args, **kwargs)

    monkeypatch.setattr(commands, 'metadata', observed_metadata)
    monkeypatch.setattr(custom_commands.subprocess, 'Popen', observed_popen)
    monkeypatch.setattr(commands.history, 'append', observed_append)
    monkeypatch.setattr(work.coordinator, 'finalize', observed_finalize)
    with socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        server = uvicorn.Server(uvicorn.Config(data['app'], host='127.0.0.1',
                                              port=port, log_level='warning'))
        with LiveServer(server, sockets=[sock]):
            try:
                page.set_viewport_size({'width': 1440, 'height': 1050})
                page.goto(f'{base}/playlist/{data["source"]}')
                expect(page.get_by_role('heading', name='Source mix', exact=True)).to_be_visible()
                page.get_by_role('button', name='Tools', exact=True).click()
                link = page.get_by_role('link', name='Custom commands', exact=True)
                expect(link).to_be_visible()
                expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
                assert link.evaluate('''el => {
                  const box=el.getBoundingClientRect();
                  return el.contains(document.elementFromPoint(box.x+box.width/2, box.y+box.height/2));
                }''')
                page.screenshot(path=str(output / 'playlist-tools-custom-commands.png'))
                link.click()
                expect(page.get_by_role('heading', name='Custom commands', exact=True)).to_be_visible()
                expect(page.locator('.command-definition')).to_have_count(2)
                expect(page.locator('#app-page')).to_have_css('opacity', '1')
                page.screenshot(path=str(output / 'commands-discovered.png'), full_page=True)

                page.goto(f'{base}/playlist/{data["source"]}')
                page.get_by_role('button', name='Select tracks', exact=True).click()
                page.get_by_role('checkbox', name='Select track 1: Owned Song', exact=True).check()
                page.get_by_role('checkbox', name='Select track 2: Second Song', exact=True).check()
                page.get_by_role('button', name='Run command', exact=True).click()
                dialog = page.get_by_role('dialog', name='Run command', exact=True)
                expect(dialog).to_contain_text('2 selected tracks')
                dialog.get_by_label('Command', exact=True).select_option(label='Inspect selected song')
                page.screenshot(path=str(output / 'selected-song-command.png'))
                dialog.get_by_role('button', name='Run', exact=True).click()
                expect(dialog).to_be_hidden()
                assert entered.wait(5), 'Normal Run action did not enter command metadata'
                pending_response = page.request.get(base + '/commands/history')
                assert pending_response.ok
                pending = pending_response.json()
                record_property('history_while_compute_waits', pending)
                assert pending['pending'] is True and pending['items'] == []
            finally:
                release.set()

            assert work.wait(10), 'Private selected command queue did not drain'
            records = commands.history.page()['items']
            parents = [row for row in records if row['command_id'] == primary]
            children = [row for row in records if row['command_id'] == followup]
            failures = [(row.getMessage(), ''.join(traceback.format_exception(*row.exc_info)))
                        for row in caplog.records if row.exc_info and row.levelno >= 30]
            record_property('entry_point', 'Source mix > Tools > Custom commands; Source mix > Select tracks > Run command')
            record_property('saved_execution_records', records)
            record_property('metadata_phases', metadata)
            record_property('actual_subprocess_launches', launches)
            record_property('file_history_append_phases', appends)
            record_property('other_app_publications', publications)
            record_property('worker_exceptions', failures)
            assert len(records) == 3 and len(parents) == 2 and len(children) == 1
            assert {row['track_title']: row['exit_code'] for row in parents} == {
                'Owned Song': 0, 'Second Song': 7}
            assert all(row['status'] == 'finished' for row in records)
            assert {row['event']['kind'] for row in parents} == {'manual'}
            assert len({row['event']['id'] for row in parents}) == 2
            for row in records:
                envelope = json.loads(row['stdout'])
                assert envelope['contract_version'] == 'tuneconsole.command.v2'
                assert envelope['metadata']['title'] == row['track_title']
                assert envelope['metadata']['track_id'] == row['event']['recording_id']
                assert envelope['event'] == row['event']
            child = children[0]
            successful = next(row for row in parents if row['exit_code'] == 0)
            assert child['track_title'] == 'Owned Song'
            assert child['event']['kind'] == 'command_exit'
            assert child['event']['upstream'] == {'command_id': primary,
                'run_id': successful['id'], 'exit_code': 0}
            assert child['event']['original_event'] == successful['event']
            assert len(metadata) == len(launches) == len(appends) == 3
            assert all(row[1:4] == (1, True, False) for row in metadata + launches + appends)
            assert len({row[4] for row in metadata + launches + appends}) == 1
            assert not failures and not errors
            assert CommandLog(commands.history.path).page()['items'] == records
            record_property('reopened_file_history_exact', True)

            page.goto(f'{base}/playlist/{data["source"]}')
            page.get_by_role('button', name='Tools', exact=True).click()
            expect(page.locator('.tools-pop')).to_have_css('opacity', '1')
            page.get_by_role('link', name='Custom commands', exact=True).click()
            expect(page.locator('.command-execution')).to_have_count(3)
            expect(page.locator('.command-execution').filter(has_text='Second Song')).to_contain_text('Exit 7')
            expect(page.locator('#app-page')).to_have_css('opacity', '1')
            page.screenshot(path=str(output / 'commands-completed-outcomes.png'), full_page=True)
