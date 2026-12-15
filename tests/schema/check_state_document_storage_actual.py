"""Compare installed JSON payloads with their file publications on a private library."""
from contextlib import closing
import json
from yt_playlist.core import sqlite as sqlite3
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.composition import recurring_choice_composition
from yt_playlist.controllers.custom_commands import CustomCommands
from yt_playlist.core.command_log import CommandLog
from yt_playlist.core.migrations import state_document_storage as upgrade
from yt_playlist.rec import mix_tuning, rec_params, recurring_choices, permanent_taste
from yt_playlist.repos import choice_learning_publications, library_taste_summary, mix_choices
from yt_playlist.repos.commands import CommandsRepo
from yt_playlist.repos.state_document_files import COMMANDS, CONTEXTS, HISTORY, HOME, LISTENER, PATTERNS


def test_installed_state_documents_upgrade_refresh_and_restart(tmp_path):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    with closing(sqlite3.connect(path)) as conn:
        saved = {key: json.loads(raw) for key, raw in upgrade._rows(conn)}
        history = conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall()
        counts = {table: conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                  for table in ('recordings', 'track_sources', 'playlists')}
    store = Store(path)
    try:
        store.init_schema()
        assert [tuple(row) for row in store.conn.execute(
            'SELECT * FROM schema_changes ORDER BY version')][:len(history)] == history
        upgrade.validate(store.conn)
        contexts, commands = 0, []
        for key, old in saved.items():
            if key in upgrade.LISTENER_KEYS:
                expected = {**old, 'payload': json.loads(old['payload'])}
                data = expected['payload']
                for state in (data, data.get('current', {})):
                    inputs = state.get('inputs')
                    if isinstance(inputs, list) and len(inputs) == 8:
                        del inputs[1]
                        cutoff = state.get('through', state.get('until'))
                        if isinstance(inputs[1], list) and len(inputs[1]) == 4 and cutoff is not None:
                            inputs[1].extend(store.history.taste_play_signature(cutoff)[4:])
                assert LISTENER.read(store.conn, LISTENER.names[upgrade.LISTENER_KEYS.index(key)]) == expected
                assert store.rec_proposals.get_proposals(key) == expected['payload']
            elif key == 'library_taste_summary':
                assert library_taste_summary.read(store.conn) == json.loads(old['payload'])
            elif key == 'choice_learned:recurring_now':
                old['document'].pop('schema', None)
                if 'listening_inputs' in old['document']:
                    old['document']['listening_inputs'][:2] = [0] * 7
                assert PATTERNS.read(store.conn, 'current') == old
                assert recurring_choices.publication(store) == old
            elif key.startswith('choice_context:'):
                assert CONTEXTS.read(store.conn, key) == old
                if key.startswith('choice_context:independent:'):
                    assert mix_choices.projection_facts(store.conn, None, key.split(':', 2)[2],
                                                       mixes=False)['context'] == old['context']
                contexts += 1
            elif key.startswith('command_definition:'):
                if 'trigger' in old:
                    trigger = old.pop('trigger')
                    old['triggers'] = [] if trigger['kind'] == 'manual' else [trigger]
                commands.append({'id': key, **old})
            else:
                owner, name = upgrade.FIXED[key]
                assert owner.read(store.conn, name) == old
        assert (COMMANDS.read(store.conn, 'definitions') or []) == commands
        assert {table: store.conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                for table in counts} == counts
        patterns = recurring_choices.publication(store)
        with store.conn.atomic():
            choice_learning_publications.clear(store.conn)
        assert recurring_choices.publication(store) == patterns
        # Real worker paths retain/rebuild current output and advance replay.
        now = time.time()
        permanent_taste.prepare(store, now, page_size=25)
        recurring_choice_composition.prepare(store, now)
        refreshed = recurring_choices.publication(store)
        assert refreshed is not None and 'schema' not in refreshed['document']
        summary = library_taste_summary.read(store.conn)
        if summary is not None:
            with store.conn.atomic():
                library_taste_summary.publish(store.conn, summary, now)
        window = store.rec_proposals.get_proposals('home_shown') or {'epoch': 0, 'signatures': []}
        window['signatures'] = [*window['signatures'][:98], 'file-migration-check']
        store.rec_proposals.put_proposals('home_shown', window, now)
        repo = CommandsRepo(store)
        worker = CustomCommands(repo, CommandLog(tmp_path / 'commands.jsonl'), None, repo.resolve, work=object())
        original = worker.list()
        key = worker.save({'name': 'Migration check', 'argv': ['true'], 'triggers': [], 'enabled': False})
        assert worker.list()[-1]['id'] == key
        worker.delete(key)
        assert worker.list() == original
        listener = {name: LISTENER.read(store.conn, name) for name in LISTENER.names}
        with mix_tuning.adjusting(store, now):
            rec_params.set_param(store, 'breadth_bias', .5)
        with mix_tuning.adjusting_vibe(store, now):
            store.settings.set_setting('home_mix_vibe', 'relax')
        upgrade.validate_home_sessions(store.conn)
        remaining = mix_tuning.remaining(store, now)
        assert remaining > 0
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
    finally:
        store.conn.close()
    reopened = Store(path)
    try:
        reopened.init_schema()
        assert reopened.settings.get_setting('home_mix_vibe') == 'relax'
        assert rec_params.get_param(reopened, 'breadth_bias') == .5
        assert mix_tuning.remaining(reopened, now) == remaining
        assert recurring_choices.publication(reopened) == refreshed
        assert library_taste_summary.read(reopened.conn) == summary
        assert reopened.rec_proposals.get_proposals('home_shown') == window
        assert {name: LISTENER.read(reopened.conn, name) for name in LISTENER.names} == listener
        assert CommandsRepo(reopened).definitions() == original
        remaining_settings = dict(reopened.conn.execute('SELECT key, value FROM settings'))
        for key, value in remaining_settings.items():
            if value and value.lstrip().startswith(('{', '[')):
                raise AssertionError(f'Unexpected JSON setting remains on actual library: {key}')
        report.update(preserved_documents=len(saved), captured_contexts=contexts, command_count=len(commands),
                      remaining_settings_keys=sorted(remaining_settings),
                      preserved_counts=counts, patterns_before_id=patterns['id'] if patterns else None,
                      patterns_after_id=refreshed['id'], upgrade='passed', restart='passed', refresh='passed',
                      target_schema=reopened.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0])
        report_file('/tmp/state-document-storage-actual.json').write_text(json.dumps(report, indent=2))
        print(json.dumps(report, indent=2))
    finally:
        reopened.conn.close()
