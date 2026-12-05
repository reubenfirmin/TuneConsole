"""Prepared fixture clones keep real files and mutations independently owned."""
from copy import deepcopy
from contextlib import ExitStack, closing

import os
from pathlib import Path
import sqlite3

import pytest

from tests.prepared_fixture_support import capture_template, coordinates, historical_template, prepared_template, roots
from tests.rec.test_home_prepared import service
from tests.store_fixture_support import bounded_consumer_schema, without_query_timing
from yt_playlist.core import evidence_ledger, file_collection, profile_files
from yt_playlist.repos import profile_file_references
from yt_playlist.core.profile_paths import record_path
from yt_playlist.core.store import Store
from yt_playlist.rec import home_prepared, musical_profiles


@pytest.fixture(scope='session')
def _pristine_current_schema():
    # These checks own cloning, file relocation and private writes. Keep every
    # genre used by their complete fixture datasets without importing catalog
    # curation/admission into every copied reader. Genre owners use the full seed.
    labels = ('Electronic', 'Synthwave', 'Jazz', 'Rock', 'Ambient', 'Techno', 'House',
              'Classical', 'Trance', 'Indie Rock')
    with bounded_consumer_schema(tuple((label.casefold().replace(' ', '_'), label)
                                      for label in labels)) as schema:
        yield schema


@pytest.fixture(autouse=True)
def disable_periodic_library_sync():
    """Fixture SQL/file checks do not construct the web application."""


@pytest.fixture(autouse=True)
def private_clone_sql(native_sql_calls, without_query_timing):
    """Keep actual SQL, guards and files below single-threaded copy checks.

    Handle coordination and diagnostics have independent owners in
    test_db_thread_serialization and test_db_diagnostics.
    """


def test_file_coordinates_keep_physical_owners_quoted_names_and_logical_paths():
    with closing(sqlite3.connect(':memory:')) as conn:
        conn.execute('CREATE TABLE "owner""one" (filename TEXT, cache_filename TEXT, notfilename TEXT)')
        conn.executemany('INSERT INTO "owner""one" VALUES (?,?,?)', [
            ('/source/first', 'relative/one', '/ignored'),
            ('/source/first', 'relative/two', '/ignored'),
            (None, None, '/ignored'),
        ])
        conn.execute('CREATE VIEW projected AS SELECT filename FROM "owner""one"')
        # A connection-local consumer view must not hide physical file custody.
        conn.execute('CREATE TEMP TABLE "owner""one" (filename TEXT)')
        conn.execute("INSERT INTO temp.\"owner\"\"one\" VALUES ('/temporary')")
        assert set(coordinates(conn)) == {
            ('"owner""one"', '"filename"', '/source/first'),
            ('"owner""one"', '"cache_filename"', 'relative/one'),
            ('"owner""one"', '"cache_filename"', 'relative/two'),
        }
        logical = (('owner"one', 'cache_filename'),)
        assert coordinates(conn, logical=logical) == [
            ('"owner""one"', '"filename"', '/source/first')]
        conn.execute('UPDATE main."owner""one" SET cache_filename=?', ('/unexpected/absolute',))
        with pytest.raises(AssertionError, match='unexpected/absolute'):
            coordinates(conn, logical=logical)


def test_prepared_clone_schema_keeps_complete_fixture_genres(_pristine_current_schema):
    schema = _pristine_current_schema
    assert schema.execute('SELECT count(*) FROM recordings').fetchone()[0] == 0
    assert {row[0] for row in schema.execute('SELECT name FROM genre_family')} == {
        'Electronic', 'Synthwave', 'Jazz', 'Rock', 'Ambient', 'Techno', 'House',
        'Classical', 'Trance', 'Indie Rock'}
    assert schema._revision_script


def test_declared_external_backup_coordinates_are_private_after_source_removal(tmp_path):
    original = tmp_path / 'legacy-backup.json'
    original.write_bytes(b'{"captured":"original"}')
    with ExitStack() as resources:
        source = Store(tmp_path / 'source.db')
        resources.callback(source.conn.close)
        source.conn.execute('CREATE TABLE captured_backup(filename TEXT NOT NULL)')
        with source.conn:
            source.conn.execute('INSERT INTO captured_backup VALUES (?)', (str(original),))
        template = capture_template(source, None, external_files=(
            (str(original), 'collection_recovery', Path('installed-backups') / original.name),))
        clones = []
        for name in ('first', 'second'):
            directory = tmp_path / name
            directory.mkdir()
            target = Store(directory / 'consumer.db')
            resources.callback(target.conn.close)
            template.restore(target)
            path = Path(target.conn.execute('SELECT filename FROM captured_backup').fetchone()[0])
            assert path.is_relative_to(roots(target.conn)['collection_recovery'])
            clones.append(path)
        original.unlink()
        assert clones[0] != clones[1]
        assert all(path.read_bytes() == b'{"captured":"original"}' for path in clones)
        clones[0].write_bytes(b'private mutation')
        assert clones[1].read_bytes() == b'{"captured":"original"}'
        assert source.conn.execute('SELECT filename FROM captured_backup').fetchone()[0] == str(original)


@pytest.mark.parametrize('disk', [False, True])
@pytest.mark.parametrize('source_disk', [False, True])
def test_open_prepared_consumer_keeps_private_writes_and_real_snapshot_guards(
        tmp_path, _pristine_current_schema, disk, source_disk, monkeypatch):
    def seed(source):
        source.settings.set_setting('private_input', 'prepared')
        source.rec_ledger.evidence().put('checkpoint', 'fixture', {'input': 'prepared'})

    source_directory = tmp_path / 'source'
    source_directory.mkdir()
    with prepared_template(_pristine_current_schema, seed,
                           database=source_directory / 'source.db' if source_disk else None) as template:
        with template.open(tmp_path / 'consumer.db' if disk else ':memory:') as target:
            evidence = target.rec_ledger.evidence()
            assert evidence.get('checkpoint', 'fixture') == {'input': 'prepared'}
            assert evidence.directory != template.source.rec_ledger.evidence().directory
            # Later function isolation must not change a higher-scope owner's
            # file coordinates or leases. Copies remain independent as well.
            with monkeypatch.context() as patch:
                patch.setenv('YT_PLAYLIST_HOME', str(tmp_path / 'later-function-home'))
                assert evidence_ledger.directory(target.conn) == evidence.directory
                with template.open(':memory:') as other:
                    other_root = other.rec_ledger.evidence().directory
                    assert other_root != evidence.directory
                    evidence.put('checkpoint', 'private', {'only': 'first consumer'})
                    assert other.rec_ledger.evidence().get('checkpoint', 'private') is None
                    assert other.rec_ledger.evidence().get('checkpoint', 'fixture') == {'input': 'prepared'}
                assert not other_root.exists()
            assert target.vibe_predictions.inputs([]) == {}
            if disk:
                assert target.conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
                prepared_root = roots(target.conn)["metadata_runtime_files"]
                assert prepared_root == tmp_path / 'consumer.db.metadata-runtime'
                with target.vibe_predictions.metadata.retained():
                    with file_collection.collector(prepared_root) as allowed:
                        assert not allowed
                with file_collection.collector(prepared_root) as allowed:
                    assert allowed
            with target.read_snapshot() as snapshot:
                assert snapshot.store.settings.get_setting('private_input') == 'prepared'
                target.settings.set_setting('private_input', 'private write')
                assert not snapshot.publish(lambda: pytest.fail('Published stale cloned input'))
            with target.read_snapshot() as snapshot:
                assert snapshot.store.settings.get_setting('private_input') == 'private write'
                assert snapshot.publish(lambda: None)
            assert template.source.settings.get_setting('private_input') == 'prepared'
            assert template.source.rec_ledger.evidence().get('checkpoint', 'private') is None
        assert evidence.directory.exists() == disk
        with pytest.raises(sqlite3.ProgrammingError, match='closed'):
            target.conn.execute('SELECT 1')


def test_cloning_replaced_schema_does_not_copy_guards_for_retired_owners(
        tmp_path, _pristine_current_schema):
    def seed(source):
        source.conn.execute('CREATE TABLE fixture_retired_owner (value TEXT)')
        from yt_playlist.core.db_revisions import Revisions
        Revisions.unbind(source.conn)
        source._snapshot_revisions = Revisions(source.conn)
        # A genuine schema replacement can leave unreachable TEMP trigger
        # catalog rows for the vanished owner. Do not forge migration history.
        _pristine_current_schema.backup(source.conn)
        source.settings.set_setting('replacement_input', 'prepared')

    with prepared_template(_pristine_current_schema, seed) as template:
        with template.open(tmp_path / 'replaced.db') as target:
            assert not target.conn.execute(
                "SELECT 1 FROM main.sqlite_schema WHERE name='fixture_retired_owner'").fetchone()
            assert not target.conn.execute(
                "SELECT 1 FROM sqlite_temp_schema WHERE tbl_name='fixture_retired_owner'").fetchone()
            with target.read_snapshot() as snapshot:
                assert snapshot.store.settings.get_setting('replacement_input') == 'prepared'
                target.settings.set_setting('replacement_input', 'changed')
                assert not snapshot.publish(lambda: pytest.fail('Missed replacement-schema write'))
            assert template.source.settings.get_setting('replacement_input') == 'prepared'


def test_historical_input_clone_keeps_completed_files_private_and_snapshot_writes_visible(
        tmp_path, _pristine_current_schema):
    profile = {'version': musical_profiles.VERSION, 'dimensions': {
        'intensity': {'value': .4, 'support': .8, 'provenance': ['completed input']}}}

    def seed(source):
        source.tracks.upsert_track('one|artist', 'One', 'Artist', None, None)
        source.musical_profiles.publish_recordings([
            ('one|artist', musical_profiles.canonical(profile), profile['version'], musical_profiles.digest(profile))], 1000)
        return source.musical_profiles.by_keys(['one|artist'])

    def continue_input(source):
        assert source.musical_profiles.by_keys(['one|artist']) == original.result
        source.settings.set_setting('continued_input', 'private')
        return source.musical_profiles.by_keys(['one|artist'])

    directory = tmp_path / 'continued'
    directory.mkdir()
    with prepared_template(_pristine_current_schema, seed) as original:
        with historical_template(original.source.conn, continue_input, database=directory / 'source.db',
                                 completed=original) as continued:
            assert original.source.settings.get_setting('continued_input') is None
            assert profile_files.directory(original.source.conn) != profile_files.directory(continued.source.conn)
            for path in profile_files.directory(original.source.conn).rglob('*'):
                if path.is_file():
                    path.unlink()
            assert continued.source.musical_profiles.by_keys(['one|artist']) == original.result
            with continued.open(tmp_path / 'consumer.db') as target:
                assert target.musical_profiles.by_keys(['one|artist']) == original.result
                with target.read_snapshot() as snapshot:
                    assert snapshot.store.settings.get_setting('continued_input') == 'private'
                    target.settings.set_setting('continued_input', 'changed')
                    assert not snapshot.publish(lambda: pytest.fail('Lost cloned input write guard'))
                assert continued.source.settings.get_setting('continued_input') == 'private'


@pytest.mark.parametrize('fixture_name', ['store', 'file_backed_store'])
@pytest.mark.parametrize('validate_inputs', [False, True])
def test_restoring_identical_schema_fences_old_readers_and_preserves_write_guards(
        request, fixture_name, validate_inputs, _pristine_current_schema):
    target = request.getfixturevalue(fixture_name)
    target.settings.set_setting('fixture_input', 'before restore')
    calculations, statements = [], []

    def value(reader):
        def calculate():
            calculations.append(True)
            return reader.settings.get_setting('fixture_input')
        return reader.memoized_read('fixture-restore-input', calculate)

    def seed(source):
        source.settings.set_setting('fixture_input', 'template value')

    with prepared_template(_pristine_current_schema, seed) as template:
        target.conn.set_trace_callback(statements.append)
        try:
            with target.read_snapshot() as old:
                assert value(old.store) == 'before restore'
                old.release_reader()
                template.restore(target)
                assert not old.publish(lambda: pytest.fail('Published before database replacement'),
                                       validate_inputs=validate_inputs)
            with target.read_snapshot() as current:
                assert value(current.store) == 'template value'
                target.settings.set_setting('fixture_input', 'after restore')
                assert not current.publish(lambda: pytest.fail('Missed a real post-restore write'))
            with target.read_snapshot() as current:
                assert value(current.store) == 'after restore'
                assert current.publish(lambda: None)
        finally:
            target.conn.set_trace_callback(None)
        assert template.source.settings.get_setting('fixture_input') == 'template value'
    assert len(calculations) == 3
    assert not any(sql.startswith('CREATE TEMP TRIGGER') or (
        sql.startswith('DROP TRIGGER') and 'snapshot_revision_' in sql) for sql in statements)
    assert not target.conn.in_transaction


@pytest.mark.parametrize('fixture_name', ['store', 'file_backed_store'])
def test_restored_schema_with_added_owner_gets_real_revision_guards(
        request, fixture_name, _pristine_current_schema):
    store = request.getfixturevalue(fixture_name)
    def seed(source):
        source.conn.execute('CREATE TABLE fixture_added_owner (id INTEGER PRIMARY KEY,value TEXT)')
        with source.conn:
            source.conn.execute("INSERT INTO fixture_added_owner VALUES (1,'template value')")

    with prepared_template(_pristine_current_schema, seed) as template:
        template.restore(store)
        # Guards must already match the cloned schema, rather than being
        # reconstructed by the first snapshot. Existing pinned readers are
        # fenced separately by the replacement's database generation.
        assert store._snapshot_revisions.schema_version == store.conn.execute(
            'PRAGMA main.schema_version').fetchone()[0]
        assert 'fixture_added_owner' in store._snapshot_revisions.tables
        with store.read_snapshot() as snapshot:
            assert snapshot.store.conn.execute('SELECT value FROM fixture_added_owner').fetchone()[0] == 'template value'
            with store.conn:
                store.conn.execute("UPDATE fixture_added_owner SET value='new value'")
            assert not snapshot.publish(lambda: pytest.fail('New owner was not guarded'))
        with store.read_snapshot() as snapshot:
            assert snapshot.store.conn.execute('SELECT value FROM fixture_added_owner').fetchone()[0] == 'new value'
            assert snapshot.publish(lambda: None)
        assert template.source.conn.execute('SELECT value FROM fixture_added_owner').fetchone()[0] == 'template value'


@pytest.mark.parametrize('failure', ['none', 'build', 'restore', 'use'])
@pytest.mark.parametrize('historical', [False, True])
def test_prepared_template_isolates_construction_and_restores_caller_settings(
        _pristine_current_schema, tmp_path, monkeypatch, failure, historical):
    from tests import prepared_fixture_support as fixtures
    from yt_playlist.rec import audio_vibe_specialists, vibe_preparation

    caller = {'YT_PLAYLIST_HOME': str(tmp_path / 'caller-home'),
              'YT_PLAYLIST_AUDIO_VIBES': '1',
              'YT_PLAYLIST_AUDIO_VIBE_CRUISE_MODEL': 'caller-model',
              'DEEPSEEK_API_KEY': 'fixture-test-key'}
    for key, value in caller.items():
        monkeypatch.setenv(key, value)
    sources, homes = [], []
    builder = historical_template if historical else prepared_template
    options = {'database': tmp_path / 'historical.db'} if historical else {}

    def observe(source):
        sources.append(source)
        homes.append(Path(os.environ['YT_PLAYLIST_HOME']))
        assert homes[-1] != Path(caller['YT_PLAYLIST_HOME'])
        assert homes[-1].is_dir()
        assert os.environ['YT_PLAYLIST_AUDIO_VIBES'] == '0'
        assert all(module.configured_path() is None for _, module in audio_vibe_specialists.SPECIALISTS)
        assert vibe_preparation.version().endswith('/unavailable')
        assert 'DEEPSEEK_API_KEY' not in os.environ

    def build(source):
        observe(source)
        if historical:
            # This lifecycle check opens admitted current-schema consumers;
            # historical_template itself intentionally does not admit inputs.
            source.init_schema()
        source.settings.set_setting('constructed', 'private template')
        source.rec_ledger.evidence().put('checkpoint', 'fixture', {'input': 'prepared'})
        if failure == 'build':
            raise ValueError('Interrupted template construction')
        return 'prepared'

    if failure == 'build':
        with pytest.raises(ValueError, match='Interrupted template construction'):
            with builder(_pristine_current_schema, build, **options):
                pytest.fail('A failed builder must not yield a template')
    else:
        with builder(_pristine_current_schema, build, **options) as template:
            assert template.result == 'prepared'
            assert template.source.settings.get_setting('constructed') == 'private template'
            assert template.source.conn.execute('PRAGMA query_only').fetchone()[0] == 1
            assert {key: os.environ.get(key) for key in caller} == caller
            assert homes[0].is_dir()
            def construct(database):
                target = Store(database)
                observe(target)
                return target

            restore = fixtures.PreparedTemplate.restore
            def restore_consumer(self, target):
                result = restore(self, target)
                if failure == 'restore':
                    raise ValueError('Interrupted consumer restore')
                return result

            with monkeypatch.context() as patch:
                patch.setattr(fixtures, 'Store', construct)
                patch.setattr(fixtures.PreparedTemplate, 'restore', restore_consumer)
                if failure in {'restore', 'use'}:
                    with pytest.raises(ValueError, match='Interrupted consumer'):
                        with template.open(':memory:') as target:
                            assert {key: os.environ.get(key) for key in caller} == caller
                            assert homes[-1].is_dir()
                            raise ValueError('Interrupted consumer use')
                else:
                    with template.open(':memory:') as target:
                        assert {key: os.environ.get(key) for key in caller} == caller
                        assert homes[-1].is_dir()
                        assert target.rec_ledger.evidence().get('checkpoint', 'fixture') == {'input': 'prepared'}
            assert len(set(homes)) == 2
            assert not homes[-1].exists()
            assert not evidence_ledger.root_for_database(None, sources[-1]._evidence_key).exists()
            with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                sources[-1].conn.execute('SELECT 1')
            assert homes[0].is_dir()
    assert {key: os.environ.get(key) for key in caller} == caller
    assert not homes[0].exists()
    assert not Path(caller['YT_PLAYLIST_HOME']).exists()
    with pytest.raises(sqlite3.ProgrammingError, match='closed'):
        sources[0].conn.execute('SELECT 1')


def test_shared_home_templates_use_the_test_model(home_seed_template, home_prepared_template):
    # These are published candidate inputs, without a fitted prediction model.
    # Model selection during construction belongs to the isolation check above;
    # artifact selection/provenance belongs to test_audio_vibe_model.
    from yt_playlist.rec import home_vibe

    for template in (home_seed_template, home_prepared_template):
        assert template.source.recommendations.head('home') is not None
        heads = template.source.recommendations.heads()
        assert {head['surface'] for head in heads} >= {'vibe:' + preset for preset in home_vibe.PRESETS}
    assert home_seed_template.source.rec_proposals.get_proposals('home_prepared') is None
    result = home_prepared_template.result
    assert result['menus'][0]['protos']
    assert home_prepared_template.source.rec_proposals.get_proposals('home_prepared') is None


def profile_inputs(reader, keys):
    """Compare all profile heads and fit rows alongside the exact file bytes."""

    heads = sorted(profile_file_references.reference_rows(reader.conn, 'recording', keys))
    fits = reader.vibe_predictions.repository.overlay_rows(list(keys))
    return heads, sorted(fits, key=lambda fit: (fit[0], fit[1]['vibe']))


@pytest.mark.parametrize('tracks_per_lane,published', [(4, True), (8, False), (8, True)])
def test_home_seed_templates_keep_matching_unprepared_inputs(
        home_seed_templates, store, file_backed_store, tracks_per_lane, published):
    import numpy as np

    template = home_seed_templates(tracks_per_lane, publish=published)
    assert home_seed_templates(tracks_per_lane, publish=published) is template
    first, second = template.restore(store), template.restore(file_backed_store)
    assert first == second == template.result
    bundle = template.bundles
    genres = ('Jazz', 'Techno', 'Classical', 'Ambient', 'Trance', 'Indie Rock')
    lanes = {'wheelhouse', 'explore', 'comfort', 'fresh'}
    assert first['_meta']['comfort_pool'] == 100
    assert first['_meta']['full_pools'] is True
    if published:
        assert first['_meta']['musical_generation']
        assert first['_vibes']['pools']
    else:
        assert first['_meta'] == {'comfort_pool': 100, 'full_pools': True}
        assert '_vibes' not in first
    for mid in map(str, range(6)):
        assert set(first[mid]) == lanes
        assert all(len(rows) == tracks_per_lane for rows in first[mid].values())
    assert set(first['all']) == lanes
    assert all(len(rows) == 6 * tracks_per_lane for rows in first['all'].values())
    keys = {row['key'] for rows in first['all'].values() for row in rows}
    assert len(keys) == 24 * tracks_per_lane
    expected_inputs = None
    centroids = np.eye(6, dtype=np.float32)
    for reader in (template.source, store, file_backed_store):
        # The Stores have no concurrent writers. Compare their committed
        # connections directly to check what backup and relocation left behind.
        with reader._lock:
            inputs = (reader.rec_query.tracks_by_keys(keys), reader.discovery.discovered_tracks_by_keys(keys),
                      profile_inputs(reader, keys), reader.recommendations.heads())
            if reader is template.source:
                library, discovery, (profile_heads, _), _ = inputs
                assert set(library) | set(discovery) == keys
                assert {row[0] for row in profile_heads} == keys
                assert set(reader.musical_profiles.by_keys(keys)) == keys
                expected_inputs = inputs
            else:
                assert inputs == expected_inputs
            assert (reader.recommendations.head('home') is not None) == published
            assert reader.rec_proposals.get_proposals('home_prepared') is None
            assert reader.conn.execute('SELECT count(*) FROM track_sources WHERE library_origin IS NOT NULL').fetchone()[0] == 18 * tracks_per_lane
            assert reader.conn.execute(
                'SELECT count(*) FROM recordings WHERE discovery_entry_id IS NOT NULL').fetchone()[0] == 6 * tracks_per_lane
            modes = reader.modes.list_modes()
            assert len(modes) == 6
            for mid, (mode, genre) in enumerate(zip(modes, genres)):
                assert (mode['mode_id'], mode['label'], mode['size']) == (mid, genre, 50)
                assert mode['families'] == mode['rep_keys'] == []
                np.testing.assert_array_equal(mode['centroid'], centroids[mid])
            assert reader.conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert getattr(reader, '_fixture_bundle_payload', {}) == bundle
    assert template.source.conn.execute('PRAGMA query_only').fetchone()[0] == 1
    with pytest.raises(sqlite3.OperationalError, match='readonly'):
        template.source.settings.set_setting('private_home_seed', 'forbidden')

    destinations = [roots(target.conn) for target in (store, file_backed_store)]
    retained = []
    for name, directory in template.files.items():
        assert len({directory, *(owned[name] for owned in destinations)}) == 3
        for source in directory.rglob('*'):
            if not source.is_file():
                continue
            paths = [source, *(owned[name] / source.relative_to(directory) for owned in destinations)]
            exact = source.read_bytes()
            assert all(path.read_bytes() == exact for path in paths)
            assert len({(path.stat().st_dev, path.stat().st_ino) for path in paths}) == 3
            if exact:
                retained.append((paths, exact))
    assert retained
    paths, exact = retained[0]
    paths[1].write_bytes(b'Private Home seed file mutation')
    assert paths[0].read_bytes() == paths[2].read_bytes() == exact
    store.settings.set_setting('private_home_seed', 'first clone')
    first['0']['wheelhouse'][0]['title'] = 'Private result row'
    store._fixture_bundle_payload.clear()
    store._fixture_bundle_payload['private'] = True
    assert second == template.result
    for target in (template.source, file_backed_store):
        assert target.settings.get_setting('private_home_seed') is None
        assert getattr(target, '_fixture_bundle_payload', {}) == bundle




@pytest.mark.parametrize('template_name', [
    'genre_candidates_template', 'fresh_genre_candidates_template',
    'adaptive_library_template', 'fresh_home_template',
])
def test_home_candidate_templates_keep_private_complete_inputs(
        request, template_name, store, file_backed_store):
    template = request.getfixturevalue(template_name)
    first, second = template.restore(store), template.restore(file_backed_store)
    assert first == second == template.result
    assert len({template.source._evidence_key, store._evidence_key, file_backed_store._evidence_key}) == 3
    bundle = template.bundles
    keys = {item['key'] for items in bundle['all'].values() for item in items}
    with template.source.read_view() as reader:
        library = reader.rec_query.tracks_by_keys(keys)
        discovery = reader.discovery.discovered_tracks_by_keys(keys)
        home = reader.rec_proposals.get_proposals('home_prepared')
        heads = reader.recommendations.heads()
        accounts = reader.accounts.get_accounts()
    assert set(library) | set(discovery) == keys
    if template_name == 'adaptive_library_template':
        assert len(template.result[0]) == 64
        assert template.source.taste_groups.head()['groups']
        assert home is None
    else:
        count, modes = (20, 6) if template_name == 'genre_candidates_template' else (8, 2)
        assert len(template.source.modes.list_modes(active_only=True)) == modes
        for mid in map(str, range(modes)):
            lanes = {'wheelhouse', 'explore', 'comfort', 'fresh'} if modes == 6 else {
                'wheelhouse', 'explore', 'comfort'}
            assert set(bundle[mid]) == lanes
            assert all(len(items) == count for items in bundle[mid].values())
        assert home is None

    for target in (store, file_backed_store):
        assert target._fixture_bundle_payload == bundle
        with target.read_view() as reader:
            assert reader.recommendations.heads() == heads
            assert reader.rec_query.tracks_by_keys(keys) == library
            assert reader.discovery.discovered_tracks_by_keys(keys) == discovery
            assert reader.rec_proposals.get_proposals('home_prepared') == home
            assert reader.accounts.get_accounts() == accounts
            assert reader.conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert template.source.conn.execute('PRAGMA query_only').fetchone()[0] == 1
    with pytest.raises(sqlite3.OperationalError, match='readonly'):
        template.source.settings.set_setting('private_home_candidate', 'forbidden')

    destinations = [roots(target.conn) for target in (store, file_backed_store)]
    retained = []
    for name, directory in template.files.items():
        assert len({directory, *(owned[name] for owned in destinations)}) == 3
        for source in directory.rglob('*'):
            if not source.is_file():
                continue
            paths = [source, *(owned[name] / source.relative_to(directory) for owned in destinations)]
            exact = source.read_bytes()
            assert all(path.read_bytes() == exact for path in paths)
            assert len({(path.stat().st_dev, path.stat().st_ino) for path in paths}) == 3
            if exact:
                retained.append((paths, exact))
    if retained:
        paths, exact = retained[0]
        paths[1].write_bytes(b'Private consumer file mutation')
        assert paths[0].read_bytes() == paths[2].read_bytes() == exact
    store.settings.set_setting('private_home_candidate', 'first clone')
    store._fixture_bundle_payload['all']['wheelhouse'].clear()
    if isinstance(first, dict):
        first.clear()
        assert second == template.result and second
    elif first is not None:
        first[0].clear()
        first[1]['groups'].clear()
        assert len(second[0]) == 64 and second[1]['groups'] == template.result[1]['groups']
    for target in (template.source, file_backed_store):
        assert target.settings.get_setting('private_home_candidate') is None
        assert target._fixture_bundle_payload == bundle


def test_radio_genre_template_keeps_complete_private_inputs(
        radio_genre_template, store, file_backed_store, request):
    template = radio_genre_template
    first, second = template.restore(store), template.restore(file_backed_store)
    assert first == second == template.result
    assert len(first) == 9
    assert all(len(rows) == 12 for rows in first.values())
    membership = {row['key']: version for version, rows in first.items() for row in rows}
    keys = set(membership)
    assert len(keys) == 108
    library = template.source.rec_query.tracks_by_keys(keys)
    assert set(library) == keys
    metadata = [tuple(row) for row in template.source.conn.execute(
        'SELECT video_id,genre,mb_year FROM catalog_tracks ORDER BY video_id')]
    assert metadata == sorted((row['video_id'], row['genre'], row['year'])
                              for rows in first.values() for row in rows)
    heads = template.source.recommendations.heads()
    group_head = template.source.taste_groups.head(members=True)
    assert {group['group_id'] for group in group_head['groups']} == set(first)
    for target in (template.source, store, file_backed_store):
        assert target._fixture_bundle_payload == template.bundles
        # Compare each complete immutable copy through one real private reader.
        with target.read_view() as reader:
            assert reader.rec_query.tracks_by_keys(keys) == library
            assert reader.recommendations.heads() == heads
            assert [tuple(row) for row in reader.conn.execute(
                'SELECT video_id,genre,mb_year FROM catalog_tracks ORDER BY video_id')] == metadata
            assert reader.conn.execute('SELECT count(*) FROM track_sources WHERE library_origin IS NOT NULL').fetchone()[0] == 108
            assert reader.taste_groups.head(members=True) == group_head
            from yt_playlist.repos import live_group_queries
            assert live_group_queries.member_keys(reader.conn) == membership
            # All groups project their current membership over the shared source.
            assert {row['mode_key']: row['eligible_count']
                    for row in reader.recommendations.selections('radio', 'membership')} == {'all': len(keys)}
            assert reader.conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert template.source.conn.execute('PRAGMA query_only').fetchone()[0] == 1
    with pytest.raises(sqlite3.OperationalError, match='readonly'):
        template.source.settings.set_setting('private_radio_genre', 'forbidden')

    destinations = [roots(target.conn) for target in (store, file_backed_store)]
    retained = []
    copied = 0
    for name, directory in template.files.items():
        assert len({directory, *(owned[name] for owned in destinations)}) == 3
        for source in directory.rglob('*'):
            if not source.is_file():
                continue
            paths = [source, *(owned[name] / source.relative_to(directory) for owned in destinations)]
            exact = source.read_bytes()
            assert all(path.read_bytes() == exact for path in paths)
            assert len({(path.stat().st_dev, path.stat().st_ino) for path in paths}) == 3
            copied += 1
            if exact and not source.name.startswith('.') and not source.name.endswith('.lock'):
                retained.append((paths, exact))
    assert retained
    request.node.user_properties.append(('radio_genre_retained_files', str(copied)))
    paths, exact = retained[0]
    paths[1].write_bytes(b'Private radio genre file mutation')
    assert paths[0].read_bytes() == paths[2].read_bytes() == exact
    store.settings.set_setting('private_radio_genre', 'first clone')
    group = next(iter(first))
    first[group][0]['genre'] = 'Private genre row'
    store._fixture_bundle_payload['all']['wheelhouse'][0]['title'] = 'Private bundle row'
    assert second == template.result
    for target in (template.source, file_backed_store):
        assert target.settings.get_setting('private_radio_genre') is None
        assert target._fixture_bundle_payload == template.bundles


def measured_bundle_keys(bundle):
    from yt_playlist.rec import home_vibe, mode_surfaces, musical_character

    assert set(bundle['_vibes']['pools']) == set(home_vibe.PRESETS)
    for mid in range(6):
        for lane in mode_surfaces.CARD_SURFACES:
            items = bundle[str(mid)][lane]
            assert len(items) == 20
            assert sum(musical_character.intensity_evidence(item)[0] < .5 for item in items) == 8
    keys = {item['key'] for items in bundle['all'].values() for item in items}
    assert len(keys) == 480
    return keys


def test_measured_sounds_catalog_keeps_complete_unpublished_inputs(measured_sounds_catalog_template):
    source = measured_sounds_catalog_template.source
    bundle = measured_sounds_catalog_template.result
    keys = {item['key'] for items in bundle['all'].values() for item in items}
    assert len(keys) == 480
    assert source.conn.execute('SELECT count(*) FROM recordings').fetchone()[0] == 480
    assert len(source.rec_query.library_keys()) == 360
    assert len(source.discovery.discovered_tracks_by_keys(keys)) == 120
    assert not source.recommendations.heads()
    assert not source.musical_profiles.by_keys(keys)
    assert not source.conn.execute('PRAGMA foreign_key_check').fetchall()


def test_measured_sounds_source_publishes_the_complete_catalog(measured_sounds_template):
    from yt_playlist.rec import home_vibe, mix_tuning

    source = measured_sounds_template.source
    keys = measured_bundle_keys(measured_sounds_template.bundles)
    assert set(source.musical_profiles.by_keys(keys)) == keys
    heads = source.recommendations.heads()
    assert {head['surface'] for head in heads} >= {'vibe:' + preset for preset in home_vibe.PRESETS}
    assert not source.accounts.get_accounts()
    assert not source.rec_proposals.get_proposals('home_prepared')
    assert source.settings.get_setting(home_vibe.SETTING) is None
    assert source.settings.get_setting(mix_tuning.UPDATED_AT_SETTING) is None


@pytest.mark.parametrize('variant', ['inputs', 'backend', 'browser'])
def test_measured_sounds_template_keeps_complete_private_inputs(
        variant, measured_sounds_template, measured_home_templates, store, file_backed_store):
    from yt_playlist.rec import home_vibe, mix_tuning

    template = (measured_sounds_template if variant == 'inputs'
                else measured_home_templates(variant))
    first, second = store, file_backed_store
    template.restore(first)
    template.restore(second)
    bundle = template.bundles
    keys = measured_bundle_keys(bundle)
    expected_inputs = None
    for reader in (template.source, first, second):
        with reader._lock:
            inputs = (profile_inputs(reader, keys), reader.recommendations.heads(),
                      reader.rec_proposals.get_proposals('home_prepared'))
            (profile_heads, _), heads, home = inputs
            if reader is template.source:
                assert {row[0] for row in profile_heads} == keys
                if variant != 'inputs':
                    assert reader.conn.execute('SELECT count(*) FROM recordings').fetchone()[0] == (
                        486 if variant == 'browser' else 480)
                    assert len(reader.rec_query.library_keys()) == (366 if variant == 'browser' else 360)
                    assert len(reader.discovery.discovered_tracks_by_keys(keys)) == 120
                    assert set(reader.musical_profiles.by_keys(keys)) == keys
                    assert {head['surface'] for head in heads} >= {'vibe:' + preset for preset in home_vibe.PRESETS}
                expected_inputs = inputs
            else:
                assert inputs == expected_inputs
            assert len(reader.accounts.get_accounts()) == (0 if variant == 'inputs' else 1)
            # Home choices are assembled on request from the retained inputs.
            assert home is None
            if variant == 'browser':
                playlists = reader.playlists.get_playlists()
                assert {playlist.provider_playlist_id for playlist in playlists} == {'LM', 'PLZ'}
                mix = next(playlist for playlist in playlists if playlist.provider_playlist_id == 'PLZ')
                assert (mix.title, mix.track_count) == ('Old Mix', 3)
                favorites = next(playlist for playlist in playlists if playlist.provider_playlist_id == 'LM')
                assert favorites.track_count == 120
            assert reader.settings.get_setting(home_vibe.SETTING) is None
            assert reader.settings.get_setting(mix_tuning.UPDATED_AT_SETTING) is None
            assert reader.rec_model.get_leans() == {}
            assert reader.conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert first._fixture_bundle_payload == second._fixture_bundle_payload == bundle
    assert template.source.conn.execute('PRAGMA query_only').fetchone()[0] == 1
    with pytest.raises(sqlite3.OperationalError, match='readonly'):
        template.source.settings.set_setting('private_sound_fixture', 'forbidden')

    # Check every retained file, including source evidence and typed outputs,
    # rather than proving only that SQL and one profile file were copied.
    destinations = [roots(target.conn) for target in (first, second)]
    copied = 0
    for name, directory in template.files.items():
        clone_dirs = [destination[name] for destination in destinations]
        for source in directory.rglob('*'):
            if not source.is_file():
                continue
            relative = source.relative_to(directory)
            paths = [source, *(clone_dir / relative for clone_dir in clone_dirs)]
            expected = source.read_bytes()
            assert all(path.read_bytes() == expected for path in paths[1:])
            assert len({(info.st_dev, info.st_ino) for info in (path.stat() for path in paths)}) == 3
            copied += 1
    assert copied

    owned = [profile_files.directory(target.conn) / record_path('recording',
                target.conn.execute('SELECT musical_profile_file_id FROM recordings '
                    'WHERE musical_profile_file_id IS NOT NULL ORDER BY id LIMIT 1').fetchone()[0])
             for target in (first, second, template.source)]
    original = owned[1].read_bytes()
    owned[0].write_bytes(b'Private corrupted profile')
    assert owned[1].read_bytes() == original
    assert owned[2].read_bytes() == original
    first.settings.set_setting('private_sound_fixture', 'first consumer')
    first._fixture_bundle_payload['_vibes']['pools']['relax']['fresh'][0]['musical']['dimensions']['intensity']['value'] = -1
    for target in (template.source, second):
        assert target.settings.get_setting('private_sound_fixture') is None
        assert target._fixture_bundle_payload == bundle


def test_prepared_clones_survive_source_removal_and_keep_private_mutations(
        _pristine_current_schema, store, file_backed_store, home_prepared_template, tmp_path):
    def build(source):
        home = home_prepared_template.restore(source)
        bundles = source._fixture_bundle_payload
        assert home and len(home['menus'][0]['protos']) == 4
        return {'keys': [row['key'] for row in bundles['all']['wheelhouse']], 'nested': [1], 'home': home}
    with prepared_template(_pristine_current_schema, build) as template:
        expected = template.source.musical_profiles.by_keys(template.result['keys'])
        assert len(expected) == 24
        source_files = profile_files.directory(template.source.conn)
        assert source_files.exists()
        first = template.restore(store)
        second = template.restore(file_backed_store)
        assert len({template.source._evidence_key, store._evidence_key, file_backed_store._evidence_key}) == 3
        assert len({source_files, profile_files.directory(store.conn),
                    profile_files.directory(file_backed_store.conn)}) == 3
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            template.source.conn.execute("INSERT INTO settings VALUES ('private','forbidden')")
        first['nested'].append(2)
        first['home']['menus'][0]['protos'][0]['tracks'][0]['title'] = 'Private payload edit'
        store._fixture_bundle_payload['all']['wheelhouse'].clear()
        assert second['nested'] == template.result['nested'] == [1]
        assert second['home'] == template.result['home']
        assert len(file_backed_store._fixture_bundle_payload['all']['wheelhouse']) == 24
        assert len(template.bundles['all']['wheelhouse']) == 24
    # Closing the memory source removes its profile files. Neither restored
    # consumer can borrow bytes from that source.
    assert not source_files.exists()
    for target in (store, file_backed_store):
        assert target.musical_profiles.by_keys(second['keys']) == expected
        assert target.rec_proposals.get_proposals('home_prepared') is None
        from yt_playlist.rec.home_cards import CardsRequest
        assert len(service(target).cards(CardsRequest(1000, record=False)).protos) == 4
        assert target.conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert target.conn.execute('PRAGMA foreign_key_check').fetchall() == []
    assert file_backed_store.conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
    store.settings.set_setting('private', 'first clone')
    assert file_backed_store.settings.get_setting('private') is None
