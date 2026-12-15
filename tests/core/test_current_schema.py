"""The current schema is complete without replaying the historical baseline."""
from contextlib import closing
from yt_playlist.core import sqlite as sqlite3
import threading

import pytest

from yt_playlist.core import destination_schema
from yt_playlist.repos import rating_actions
from yt_playlist.repos import taste_axes
from yt_playlist.core.migrations import MigrationError, current, migrate, regular, schema_definition


def connect(path=':memory:'):
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    return conn


def test_metadata_predecessor_reference_does_not_depend_on_an_upgrade_tests_change_prefix(monkeypatch):
    # Upgrade fixtures truncate the active runner. That cannot truncate the
    # canonical predecessor contract or poison its cached DDL for later cases.
    schema_definition._metadata_predecessor_statements.cache_clear()
    try:
        with monkeypatch.context() as older_upgrade:
            older_upgrade.setattr(regular, 'CHANGES', regular.CHANGES[:266])
            statements = schema_definition._metadata_predecessor_statements()
        assert any(sql.startswith('CREATE UNIQUE INDEX ix_discovery_origin_takeout_import ') for sql in statements)
        assert schema_definition._metadata_predecessor_statements() == statements
    finally:
        schema_definition._metadata_predecessor_statements.cache_clear()


@pytest.fixture(scope='module')
def current_template(tmp_path_factory):
    """Restart rejection cases share an immutable current database."""
    with closing(connect()) as template:
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv('YT_PLAYLIST_HOME', str(tmp_path_factory.mktemp('current-restart-template')))
            migrate(template)
        template.execute('PRAGMA query_only=ON')
        before = list(template.iterdump())
        yield template
        assert list(template.iterdump()) == before


@pytest.fixture
def current_database(current_template):
    with closing(connect()) as conn:
        current_template.backup(conn)
        yield conn


@pytest.fixture
def pre_steering_database(monkeypatch):
    with closing(connect()) as conn:
        conn.execute('BEGIN IMMEDIATE')
        from yt_playlist.core.migrations import schema_bootstrap
        schema_bootstrap.install_release(conn, 1.)
        conn.commit()
        with monkeypatch.context() as predecessor:
            predecessor.setattr(regular, 'CHANGES', regular.CHANGES[:231])
            migrate(conn)
        assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == 231
        yield conn


def test_steering_upgrade_preserves_player_events_and_observations(pre_steering_database, monkeypatch):
    conn = pre_steering_database
    root_page = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name='player_events'").fetchone()[0]
    assert 'taste_axis_id' not in {row[1] for row in conn.execute('PRAGMA table_info(player_events)')}
    conn.execute("INSERT INTO accounts(id,label,is_master) VALUES (1,'Main',1)")
    conn.execute("INSERT INTO player_events(id,account_id,kind,video_id,at) VALUES (99,1,'tick','video',3)")
    conn.execute("""INSERT INTO player_events(account_id,kind,video_id,payload,at,rating_action_id)
        VALUES (1,'confirmed_rating','video',
            '{"previous_status":"INDIFFERENT","status":"LIKE","source":"api"}',4,1)""")
    axis_id = taste_axes.identity(conn, 'genre:jazz', create=True)
    conn.execute('''CREATE TABLE taste_steering_observations (
        id INTEGER PRIMARY KEY, axis_id INTEGER NOT NULL REFERENCES taste_axes(id),
        source TEXT NOT NULL CHECK(source IN ('mix_tapes','taste_genres')),
        direction INTEGER NOT NULL CHECK(direction IN (-1,0,1)), observed_at REAL NOT NULL,
        account_id INTEGER REFERENCES accounts(id), session_started_at REAL,
        CHECK((account_id IS NULL)=(session_started_at IS NULL)))''')
    conn.execute('CREATE INDEX ix_taste_steering_at ON taste_steering_observations(observed_at)')
    conn.executemany('INSERT INTO taste_steering_observations VALUES (?,?,?,?,?,?,?)', [
        (1, axis_id, 'mix_tapes', 1, 12., None, None),
        (2, axis_id, 'taste_genres', -1, 22., 1, 20.),
        (3, axis_id, 'mix_tapes', 0, 22., 1, 20.),
    ])
    conn.commit()

    with monkeypatch.context() as upgrade:
        upgrade.setattr(regular, 'CHANGES', regular.CHANGES[:232])
        migrate(conn)
        migrate(conn)
    assert conn.execute("SELECT rootpage FROM sqlite_schema WHERE name='player_events'").fetchone()[0] == root_page
    assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='taste_steering_observations'").fetchone()
    assert tuple(conn.execute('SELECT id,kind,video_id FROM player_events WHERE id=99').fetchone()) == (99, 'tick', 'video')
    assert tuple(conn.execute('SELECT account_id,video_id,status,at FROM confirmed_rating_actions').fetchone()) == (
        1, 'video', 'LIKE', 4.)
    migrated = conn.execute(
        'SELECT taste_axis_id,feedback_source,feedback_direction,at,account_id,session_started_at '
        "FROM player_events WHERE kind='taste_steering' ORDER BY at,id").fetchall()
    assert list(map(tuple, migrated)) == [
        (axis_id, 'mix_tapes', 1, 12., None, None),
        (axis_id, 'taste_genres', -1, 22., 1, 20.),
        (axis_id, 'mix_tapes', 0, 22., 1, 20.),
    ]
    with pytest.raises(sqlite3.IntegrityError, match='CHECK constraint failed'):
        conn.execute("INSERT INTO player_events(kind,at) VALUES ('tick',30)")


@pytest.mark.parametrize('name', ['rec_mood', 'audio_vibe_feedback', 'audio_vibe_labels', 'audio_session_labels',
                                 'rec_vectors', 'rec_content_vectors', 'rec_discovered_content_vectors',
                                 'rec_artist_vectors', 'rec_artist_content_vectors', 'rec_prepared_content',
                                 'rec_serving_policies', 'rec_policy_bases', 'rec_policy_variants',
                                 'rec_group_generations', 'rec_group_identities', 'rec_group_definitions',
                                 'rec_group_members', 'rec_group_unknown', 'rec_group_lineage',
                                 'rec_group_head', 'rec_group_publications', 'rec_group_builds',
                                 'rec_group_graph', 'rec_group_assignments',
                                 'rec_proposal_cache_heads', 'rec_proposal_cache_chunks', 'rec_proposal_cache_builds'])
def test_current_restart_rejects_competing_retired_owners(name, current_database):
    conn = current_database
    with conn:
        conn.execute(f'CREATE TABLE {name}(original_evidence TEXT)')
        conn.execute(f'INSERT INTO {name} VALUES (?)', ('retained original',))
        conn.commit()
        before = conn.total_changes
        with pytest.raises(MigrationError, match='Superseded current owner remains: ' + name):
            migrate(conn)
        assert conn.total_changes == before
        assert conn.execute(f'SELECT original_evidence FROM {name}').fetchone()[0] == 'retained original'


def test_admission_binds_current_owners_and_both_memory_readers_use_them():
    from tests.store_fixture_support import bounded_consumer_schema
    from yt_playlist.composition.store import Store
    from yt_playlist.controllers.live_taste_groups import LiveTasteGroups
    from yt_playlist.repos.group_preparation import GroupPreparationRepo
    store = Store(':memory:')
    try:
        assert not hasattr(store, 'taste_groups')
        with bounded_consumer_schema((('jazz', 'Jazz'),), snapshot_guards=False) as completed:
            completed.backup(store.conn)
        store.init_schema()
        assert isinstance(store.taste_groups, LiveTasteGroups)
        assert isinstance(store.taste_groups.repository, GroupPreparationRepo)
        assert store.taste_groups.head() is None
        assert store.album_descriptions.summary() == (0, False)
        assert not store.recommendations.available('home')
        with store.read_view() as reader:
            assert isinstance(reader.taste_groups, LiveTasteGroups)
            assert isinstance(reader.taste_groups.repository, GroupPreparationRepo)
            assert reader.album_descriptions.summary() == (0, False)
            assert not reader.recommendations.available('home')
            assert reader.taste_groups.head() is None
        with store.read_snapshot() as snapshot:
            assert isinstance(snapshot.store.taste_groups, LiveTasteGroups)
            assert isinstance(snapshot.store.taste_groups.repository, GroupPreparationRepo)
            assert snapshot.store.album_descriptions.summary() == (0, False)
            assert not snapshot.store.recommendations.available('home')
            assert snapshot.store.taste_groups.head() is None
        repo = store.taste_groups
        store.init_schema()
        assert store.taste_groups is repo
    finally:
        store.conn.close()


@pytest.mark.parametrize('sql', [
    'DROP INDEX ix_play_event_account_time',
    'DROP VIEW listening_days',
    'DROP VIEW content_refreshes',
    'DROP INDEX ix_album_feedback_queued_response',
    "INSERT INTO settings(key,value) VALUES ('catalog_identity_version','2')",
    "INSERT INTO settings(key,value) VALUES ('group_input_serial','0')",
    "UPDATE schema_changes SET name='wrong' WHERE version=31",
    "DELETE FROM schema_changes WHERE version=15",
    'CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,name TEXT NOT NULL,applied_at REAL NOT NULL)',
    f"INSERT INTO schema_changes VALUES ({len(regular.CHANGES) + 1},'future',1)",
    'DROP VIEW active_playlists',
])
def test_malformed_current_database_is_rejected_without_repair(sql, current_database):
    conn = current_database
    with conn:
        conn.execute(sql)
        conn.commit()
        before = list(conn.iterdump())
        with pytest.raises(MigrationError):
            migrate(conn)
        assert list(conn.iterdump()) == before


@pytest.mark.parametrize('old,new,owner', [
    ('CHECK(playback_preferred IN (0,1))', 'CHECK(playback_preferred IN (0,1,2))', 'track_sources'),
    ('FOREIGN KEY(video_id,recording_id) REFERENCES track_sources(video_id,recording_id) DEFERRABLE INITIALLY DEFERRED',
     'FOREIGN KEY(video_id,recording_id) REFERENCES track_sources(video_id,recording_id)', 'sample_attributes'),
    ('CREATE INDEX ix_genre_catalog_name ON genre_catalog(name COLLATE NOCASE)',
     'CREATE INDEX ix_genre_catalog_name ON genre_catalog(name)', 'ix_genre_catalog_name'),
    ('id INTEGER PRIMARY KEY AUTOINCREMENT,title TEXT,artist TEXT,year TEXT',
     'id INTEGER PRIMARY KEY,title TEXT,artist TEXT,year TEXT', 'albums'),
])
def test_current_constraints_are_validated(old, new, owner):
    with closing(connect()) as conn, conn:
        source = ';\n'.join(destination_schema.statements())+';'
        assert old in source
        conn.executescript(source.replace(old, new))
        _add_current_history(conn)
        with pytest.raises(MigrationError, match=owner):
            current.validate(conn)


def _add_current_history(conn):
    conn.executemany('INSERT INTO schema_changes VALUES (?,?,0)',
                     [(change.version, change.name) for change in regular.CHANGES])
    conn.executemany('INSERT INTO settings VALUES (?,?)', current.SEED_SETTINGS.items())


def test_deferral_on_another_foreign_key_is_rejected_before_catalog_use():
    source = ';\n'.join(destination_schema.statements())+';'
    samples = next(sql for sql in destination_schema.statements() if sql.startswith('CREATE TABLE sample_attributes '))
    composite = 'REFERENCES track_sources(video_id,recording_id) DEFERRABLE INITIALLY DEFERRED'
    inline = ('recording_id INTEGER NOT NULL REFERENCES recordings(id),'
              'video_id TEXT NOT NULL REFERENCES track_sources(video_id)')
    assert samples.count(composite) == samples.count(inline) == 1
    malformed_table = samples.replace(composite, 'REFERENCES track_sources(video_id,recording_id)').replace(
        inline, inline.replace('REFERENCES recordings(id)',
                               'REFERENCES recordings(id) DEFERRABLE INITIALLY DEFERRED'))
    malformed = source.replace(samples, malformed_table)
    with closing(connect()) as conn, conn:
        conn.executescript(malformed)
        _add_current_history(conn)
        with pytest.raises(MigrationError, match='sample_attributes'):
            current.validate(conn)


def test_validated_current_catalog_allows_verified_reassociation(store):
    first = store.tracks.upsert_track('first', 'First', 'Artist')
    second = store.tracks.upsert_track('second', 'Second', 'Artist')
    target = store.tracks.catalog_subject(second)['recording_id']
    current.validate(store.conn)
    store.tracks.associate_youtube_item(
        'first', target, source='verified', evidence={'review': 'same recording'}, now=1)
    assert store.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (first,)).fetchone()[0] == target
    assert store.conn.execute("SELECT recording_id FROM track_sources WHERE video_id='first'").fetchone()[0] == target
    current.validate(store.conn)
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


def test_composite_foreign_key_order_and_grouping_are_validated():
    with closing(connect()) as conn, conn:
        source = ';\n'.join(destination_schema.statements())+';'
        samples = next(sql for sql in destination_schema.statements() if sql.startswith('CREATE TABLE sample_attributes '))
        original = 'FOREIGN KEY(video_id,recording_id) REFERENCES track_sources(video_id,recording_id)'
        # Swapping whole pairs preserves the flattened pragma rows but changes
        # the declared composite constraint's order.
        changed = 'FOREIGN KEY(recording_id,video_id) REFERENCES track_sources(recording_id,video_id)'
        assert samples.count(original) == 1
        conn.executescript(source.replace(samples, samples.replace(original, changed)))
        _add_current_history(conn)
        with pytest.raises(MigrationError, match='sample_attributes'):
            current.validate(conn)


def test_bootstrap_failure_rolls_back_all_objects_and_history(monkeypatch):
    validate = current.validate
    monkeypatch.setattr(current, 'validate', lambda conn: (_ for _ in ()).throw(ValueError('injected bootstrap failure')))
    with connect() as conn:
        with pytest.raises(ValueError, match='injected bootstrap failure'):
            migrate(conn)
        assert list(conn.execute('SELECT * FROM sqlite_master')) == []
        monkeypatch.setattr(current, 'validate', validate)
        migrate(conn)
        current.validate(conn)


def test_concurrent_current_bootstraps_create_one_history(tmp_path):
    path = tmp_path / 'state.db'
    barrier = threading.Barrier(2)
    errors = []
    def startup():
        try:
            with connect(path) as conn:
                barrier.wait()
                migrate(conn)
        except Exception as exc:
            errors.append(exc)
    threads = [threading.Thread(target=startup) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    with connect(path) as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='schema_migrations'").fetchone()
