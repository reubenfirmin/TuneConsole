"""A normal listen must not discard unchanged actual-library musical evidence."""
from contextlib import closing
import json
import logging
import time

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.controllers.recommendation_jobs import GroupCommands
from yt_playlist.core.read_role import background_reads
from yt_playlist.core.store import Store
from yt_playlist.rec import group_graph, live_group_worker
from yt_playlist.repos import live_group_queries


@pytest.mark.parametrize('change', ['none', 'listen'])
def test_normal_grooming_publishes_with_unchanged_music_after_a_listen(monkeypatch, caplog, change):
    report = {'change': change, 'controlled_inputs': [], 'entry_point': 'GroupCommands.prepare'}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    caplog.set_level(logging.DEBUG, logger='yt_playlist.core.db_snapshot')
    owner = Store(path)
    try:
        with closing(owner.conn):
            owner.init_schema()
            assert not group_graph.initial_due(owner)
            before_cursor = group_graph._cursor(owner)
            at = max(time.time(), before_cursor.get('window_at', 0) + group_graph.GROOM_INTERVAL)
            before_members = live_group_queries.member_states(owner.conn)
            original_evidence = group_graph._evidence
            original_revisions = live_group_worker._revisions
            captured = {}

            def evidence(reader):
                rows, library = original_evidence(reader)
                captured.update(library=library, fingerprints=group_graph._fingerprints(rows))
                return rows, library

            def revisions(*args, **kwargs):
                result = original_revisions(*args, **kwargs)
                report['calculated_updates'] = len(result[1])
                assert result[1], 'The real calculation must produce useful grooming work'
                if change == 'listen':
                    selected = [row[0] for row in result[1]]
                    marks = ','.join('?' for _ in selected)
                    played = owner.conn.execute(f'''
                        SELECT s.recording_id,r.identity_key,s.video_id FROM track_sources s
                        JOIN recordings r ON r.id=s.recording_id
                        WHERE s.recording_id IN ({marks}) AND NULLIF(s.video_id,'') IS NOT NULL
                        ORDER BY s.id LIMIT 1
                    ''', selected).fetchone()
                    assert played is not None
                    account = owner.conn.execute('SELECT id FROM accounts ORDER BY id LIMIT 1').fetchone()[0]
                    prior_events = owner.conn.execute('SELECT count(*) FROM play_events').fetchone()[0]
                    new_at = max(at, owner.conn.execute(
                        'SELECT coalesce(max(played_at),0)+86400 FROM play_events').fetchone()[0])
                    assert owner.history.record_play_event(account, played['identity_key'],
                        played['video_id'], new_at, source_timezone='America/Costa_Rica')
                    assert owner.conn.execute('SELECT count(*) FROM play_events').fetchone()[0] == prior_events + 1
                    report['ordinary_listen'] = dict(played)
                return result

            monkeypatch.setattr(group_graph, '_evidence', evidence)
            monkeypatch.setattr(live_group_worker, '_revisions', revisions)
            commands = GroupCommands(owner, lambda: at, lambda _name, fn, *args: fn(*args),
                                     lambda: False, logging.getLogger(__name__))
            started = time.perf_counter()
            with background_reads():
                outcome = commands.prepare()
            elapsed = time.perf_counter() - started
            report.update(outcome=outcome.state, seconds=elapsed,
                before_cursor=before_cursor, after_cursor=group_graph._cursor(owner),
                publication_logs=[record.getMessage() for record in caplog.records
                    if record.name == 'yt_playlist.core.db_snapshot'])
            # This is an evidence audit, outside the foreground HTTP deadline.
            with owner.read_view(seconds=None) as reader:
                current_rows, current_library = original_evidence(reader)
            current_fingerprints = group_graph._fingerprints(current_rows)
            same_library = current_library == captured['library']
            same_music = current_fingerprints == captured['fingerprints']
            saved_cursor = group_graph._cursor(owner)
            after_members = live_group_queries.member_states(owner.conn)
            changed_members = sum(state != before_members.get(key) for key, state in after_members.items())
            report.update(outcome=outcome.state, seconds=elapsed, library_recordings=len(current_library),
                same_library=same_library, same_musical_fingerprints=same_music,
                before_cursor=before_cursor, after_cursor=saved_cursor,
                changed_members=changed_members,
                publication_logs=[record.getMessage() for record in caplog.records
                    if record.name == 'yt_playlist.core.db_snapshot'])
            assert same_library and same_music, 'This check requires genuinely unchanged musical inputs'
            assert outcome.state == 'ready'
            assert saved_cursor['at'] == at, 'A normal listen discarded otherwise identical musical work'
            assert changed_members
    finally:
        report_file('group-playback-publication.json').write_text(json.dumps(report, indent=2) + '\n')
