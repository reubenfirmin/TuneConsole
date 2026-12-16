"""Guard cutover preservation, complete writers and costs on a private library."""
from contextlib import closing
from dataclasses import replace
import json

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.schema.check_publication_guard_removal_actual import fingerprint, cost
from tests.core import test_repository_publication_guards_2249 as workflows
from tests.core.test_repository_publication_guards_2249 import CUTOVERS, TABLES
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular
from yt_playlist.repos import artist_credit_storage, mix_choices
from yt_playlist.repos.album_descriptions import AlbumDescriptionsRepo


def test_actual_repository_cutovers_and_complete_workflows(monkeypatch):
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    store = Store(path)
    changes = regular.CHANGES
    with closing(store.conn) as conn:
        with monkeypatch.context() as old:
            old.setattr(regular, 'CHANGES', changes[:329])
            store.init_schema()
        before = {table: fingerprint(conn, table) for table in TABLES}
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        counts = [146]
        for index, expected in enumerate((131, 116, 110, 103, 98)):
            version = 330 + index
            change = changes[version-1]
            def interrupted(connection, context):
                change.apply(connection, context)
                raise RuntimeError('interrupted repository cutover')
            with monkeypatch.context() as trial:
                trial.setattr(regular, 'CHANGES', (*changes[:version-1], replace(change, apply=interrupted)))
                with pytest.raises(RuntimeError, match='interrupted repository cutover'):
                    migrate(conn)
            assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == version-1
            assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == counts[-1]
            with monkeypatch.context() as trial:
                trial.setattr(regular, 'CHANGES', changes[:version])
                migrate(conn)
            counts.append(conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0])
            assert counts[-1] == expected
            assert {table: fingerprint(conn, table) for table in TABLES} == before
            assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))[:329] == history
            assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        report.update(preserved=before, trigger_counts=counts, interruption_rollback_at_every_cutover=True)
        store.init_schema()
        report['restart'] = True
        # Exercise rejected writes, recovery markers, replay, cleanup and paid
        # usage without a provider request, on this installed library.
        for workflow in (workflows.test_album_admission_head_selection_and_retention,
                         workflows.test_recovery_progress_keeps_backup_creation_and_completion,
                         workflows.test_credit_owners_and_replay_preserve_historical_identity,
                         workflows.test_mix_menu_replay_and_retained_dictionary,
                         workflows.test_paid_request_ownership_attempts_success_and_stale_completion):
            workflow(store)
        report['repository_workflows'] = True

        entries = [row[0] for row in conn.execute("SELECT id FROM track_sources WHERE source_type='youtube' ORDER BY id LIMIT 256")]
        assert len(entries) == 256
        artist = conn.execute('SELECT id,name FROM artists ORDER BY id LIMIT 1').fetchone()
        from yt_playlist.core.artist_credits import Credit, Member
        credit = Credit(artist[1], (Member(artist[0], artist[1]),))
        # Warm both owner cohorts before timing. Neither trial should pay for
        # first Library qualification, descriptor admission or credit interning.
        for label in ('with_sql_guards', 'repository_only'):
            store.collection.cache_album_tracklist('2249-cost-' + label, 'Cost album', 'Artist', None, [],
                                                   entries=[{'entry_id': entry} for entry in entries])
        with conn.atomic():
            artist_credit_storage.intern(conn, credit)
            for i in range(32):
                mix_choices.insert_descriptor(conn, dict(label=f'Cost {i}', genres=['ambient']))
        current_trigger_overrides = {
            'album_description_success_retained': (
                "CREATE TRIGGER album_description_success_retained BEFORE UPDATE ON album_description_requests "
                "WHEN OLD.status='ready' AND (NEW.status IS NOT OLD.status OR NEW.outcome_status IS NOT OLD.outcome_status "
                "OR NEW.result_created_at IS NOT OLD.result_created_at OR NEW.result_order IS NOT OLD.result_order) "
                "BEGIN SELECT RAISE(ABORT,'Successful album description cannot be replaced'); END"
            ),
            'mix_choice_descriptors_genres': (
                "CREATE TRIGGER mix_choice_descriptors_genres BEFORE INSERT ON mix_choice_descriptor_genres "
                "WHEN typeof(NEW.genre)<>'text' OR NEW.genre='' "
                "BEGIN SELECT RAISE(ABORT,'Invalid displayed mix genre'); END"
            ),
            'mix_choice_menus_descriptor_insert': (
                "CREATE TRIGGER mix_choice_menus_descriptor_insert BEFORE INSERT ON mix_choice_options "
                "WHEN NOT EXISTS (SELECT 1 FROM mix_choice_descriptors d WHERE d.id=NEW.descriptor_id) "
                "BEGIN SELECT RAISE(ABORT,'Unknown captured mix descriptor'); END"
            ),
            'mix_descriptor_retained': (
                "CREATE TRIGGER mix_descriptor_retained BEFORE DELETE ON mix_choice_descriptors "
                "WHEN EXISTS(SELECT 1 FROM mix_choice_options o WHERE o.descriptor_id=OLD.id) "
                "BEGIN SELECT RAISE(ABORT,'A menu or learner retains this descriptor'); END"
            ),
        }
        measurements = {}
        for guarded in (True, False):
            label = 'with_sql_guards' if guarded else 'repository_only'
            if guarded:
                with conn.atomic():
                    for cutover in CUTOVERS:
                        for sql in cutover.predecessor(()):
                            conn.execute(current_trigger_overrides.get(sql.split()[2], sql))
            try:
                def album_write():
                    store.collection.cache_album_tracklist('2249-cost-' + label, 'Cost album', 'Artist', None, [],
                                                           entries=[{'entry_id': entry} for entry in entries])
                def recovery_write():
                    for _ in range(32):
                        identity = store.actions.record_action('merge', '{}', '[]', 'planned', '{}', 1.)
                        store.actions.update_action(identity, 'executed', 2.)
                def credits_write():
                    with conn.atomic():
                        identity = artist_credit_storage.intern(conn, credit)
                        for entry in entries:
                            artist_credit_storage.capture(conn, entry, identity, '2249-cost-' + label, 10., delivery_key='delivery')
                def menus_write():
                    with conn.atomic():
                        for i in range(32):
                            mix_choices.insert_menu(conn, dict(id=f'2249-cost-{label}-{i}', context='cost', source_context='cost',
                                source_digest=b'c'*32, context_at=10., options=[dict(id='mix', label=f'Cost {i}', genres=['ambient'])]))
                        mix_choices.collect_dictionary(conn)
                def paid_write():
                    repo = AlbumDescriptionsRepo(store)
                    album = store.collection.album_id('2249-cost-' + label)
                    with repo.transaction():
                        identity = repo.reserve(album, 'cost-prompt', '2249-cost-'+label, None, 1, 'token', 'credential',
                                                100., 1, 1., initial_status='pending', claimed_status='claimed')
                        repo.complete(identity, 1, 'token', dict(status='ready', token=None, retry_at=0, access=None),
                                      '{"status":"ready"}', {'prompt_tokens': 5}, 1, 2.)
                measurements[label] = {name: cost(conn, path, operation) for name, operation in (
                    ('album_256_occurrences', album_write), ('recovery_32_actions', recovery_write),
                    ('credit_256_captures', credits_write), ('mix_32_menus', menus_write), ('paid_request', paid_write))}
            finally:
                if guarded:
                    with conn.atomic():
                        for cutover in CUTOVERS:
                            for name in cutover.NAMES:
                                conn.execute(f'DROP TRIGGER "{name}"')
        report['writer_costs_same_repository_with_and_without_sql_guards'] = measurements
        store.init_schema()
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        report_file('repository-publication-guards-actual.json').write_text(json.dumps(report, indent=2)+'\n')
        print(json.dumps(report, sort_keys=True))
