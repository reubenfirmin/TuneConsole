"""Preserve AcousticBrainz classifier probabilities across numerical column cutover."""
from contextlib import closing
from dataclasses import replace
import json
from yt_playlist.core import sqlite as sqlite3
from types import SimpleNamespace

import pytest

from tests.core.test_repository_publication_guards_2249 import install_publication_predecessor
from yt_playlist.composition.store import Store
from yt_playlist.core.audio_vibe_contract import ACOUSTICBRAINZ_CLASSIFIER_COLUMNS
from yt_playlist.core.migrations import acousticbrainz_classifier_columns as change, migrate, regular
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import acousticbrainz_projection as scores, acousticbrainz_vibes


def test_populated_upgrade_rolls_back_then_preserves_classifiers_and_serving(tmp_path, monkeypatch):
    path = tmp_path / 'classifiers.db'
    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])
    saved = [0.0, 1.0, 0.12345678901234568, 0.0828687554581145, 0.25, 0.5, 0.75, 0.3333333333333333]
    mbid = '11111111-2222-3333-4444-555555555555'
    with closing(store.conn) as conn:
        install_publication_predecessor(store, boundary)
        with conn.atomic():
            populated = conn.execute(
                "INSERT INTO recordings(identity_key,mb_recording_id,effective_mb_recording_id,acousticbrainz_relax) "
                "VALUES ('populated',?,?,0.64)", (mbid, mbid)
            ).lastrowid
            empty = conn.execute("INSERT INTO recordings(identity_key) VALUES ('empty')").lastrowid
            conn.execute(
                "INSERT INTO track_sources(recording_id,video_id,source_type) VALUES (?,'vid-pop','youtube')",
                (populated,),
            )
            conn.execute(
                "INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,status) "
                "VALUES (?,'musicbrainz','recording',?,'musicbrainz','accepted')",
                (populated, mbid),
            )
            conn.execute(
                "INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id) "
                "VALUES ('ab-pop','acousticbrainz','recording',?)", (mbid,)
            )
            conn.execute(
                "INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id) "
                "VALUES ('ab-empty','acousticbrainz','recording','99999999-2222-3333-4444-555555555555')"
            )
            conn.execute(
                "INSERT INTO rec_musical_links(source_key,recording_id,delivery_id,acousticbrainz_classifiers) "
                "VALUES ('ab-pop',?,'run-1',?)",
                (populated, json.dumps(saved)),
            )
            conn.execute(
                "INSERT INTO rec_musical_links(source_key,recording_id,delivery_id,acousticbrainz_classifiers) "
                "VALUES ('ab-empty',?,'run-2',NULL)",
                (empty,),
            )
        expected = tuple(
            conn.execute(
                'SELECT ' + ','.join(f"json_extract(acousticbrainz_classifiers,'$[{i}]')" for i in range(8))
                + ' FROM rec_musical_links WHERE recording_id=?',
                (populated,),
            ).fetchone()
        )
        served_before = list(
            map(tuple, conn.execute('SELECT recording_id,vibe,score,source FROM served_vibe_fits ORDER BY recording_id,vibe'))
        )
        assert served_before == [(populated, 'relax', 0.64, 'acousticbrainz_estimate')]
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        trigger_count = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]

        migration = regular.CHANGES[boundary]

        def interrupted(connection, context):
            migration.apply(connection, context)
            raise RuntimeError('interrupted classifier conversion')

        with monkeypatch.context() as patch:
            patch.setattr(regular, 'CHANGES', (*regular.CHANGES[:boundary], replace(migration, apply=interrupted)))
            with pytest.raises(RuntimeError, match='interrupted classifier conversion'):
                migrate(conn)

        assert json.loads(
            conn.execute('SELECT acousticbrainz_classifiers FROM rec_musical_links WHERE recording_id=?',
                         (populated,)).fetchone()[0]
        ) == saved
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == history

        store.init_schema()
        cols = ','.join(ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
        assert tuple(conn.execute(f'SELECT {cols} FROM rec_musical_links WHERE recording_id=?', (populated,)).fetchone()) == expected
        assert tuple(conn.execute(f'SELECT {cols} FROM rec_musical_links WHERE recording_id=?', (empty,)).fetchone()) == (None,) * 8
        assert list(
            map(tuple, conn.execute('SELECT recording_id,vibe,score,source FROM served_vibe_fits ORDER BY recording_id,vibe'))
        ) == served_before
        assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == trigger_count
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()
        assert 'acousticbrainz_classifiers' not in {row[1] for row in conn.execute('PRAGMA table_info(rec_musical_links)')}

    with closing(Store.open_current(path).conn) as conn:
        assert tuple(conn.execute(f'SELECT {cols} FROM rec_musical_links WHERE recording_id=?', (populated,)).fetchone()) == expected
        assert not conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE sql LIKE '%acousticbrainz_classifiers TEXT%' "
            "OR sql LIKE '%l.acousticbrainz_classifiers%'"
        ).fetchone()


def test_invalid_stored_classifiers_fail_closed_and_preserve_old_table(tmp_path):
    store = Store(tmp_path / 'invalid.db')
    with closing(store.conn) as conn:
        boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
        install_publication_predecessor(store, boundary)
        with conn.atomic():
            recording = conn.execute("INSERT INTO recordings(identity_key) VALUES ('invalid')").lastrowid
            conn.execute(
                "INSERT INTO rec_musical_sources(source_key,provider,scope,entity_id) "
                "VALUES ('ab-bad','acousticbrainz','recording','11111111-1111-1111-1111-111111111111')"
            )
            conn.execute(
                "INSERT INTO rec_musical_links(source_key,recording_id,delivery_id) VALUES ('ab-bad',?,'run-1')",
                (recording,),
            )
        invalid_payloads = (
            'not-json',
            json.dumps({'danceability': 0.5}),
            json.dumps([0.5] * 7),
            json.dumps([0.5] * 9),
            json.dumps([True] + [0.5] * 7),
            json.dumps([-0.01] + [0.5] * 7),
            json.dumps([1.01] + [0.5] * 7),
            json.dumps([None] + [0.5] * 7),
        )
        for payload in invalid_payloads:
            with conn.atomic():
                conn.execute('UPDATE rec_musical_links SET acousticbrainz_classifiers=?', (payload,))
            with pytest.raises(MigrationError, match='Invalid stored AcousticBrainz classifiers'):
                migrate(conn)
            assert 'acousticbrainz_classifiers' in {row[1] for row in conn.execute('PRAGMA table_info(rec_musical_links)')}
            assert conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0] == boundary


def test_classifier_columns_enforce_all_or_none_range_and_publication_lifecycle(store):
    conn = store.conn
    mbid = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'
    with conn.atomic():
        recording = conn.execute("INSERT INTO recordings(identity_key) VALUES ('lifecycle')").lastrowid
        source_id = conn.execute(
            "INSERT INTO rec_musical_sources(provider,scope,entity_id) "
            "VALUES ('acousticbrainz','recording',?)", (mbid,)
        ).lastrowid
        conn.execute(
            "INSERT INTO rec_musical_links(source_id,recording_id,delivery_id) VALUES (?,?,'run-1')",
            (source_id, recording),
        )
    # Partial nullability is rejected by the table CHECK constraint
    with pytest.raises(sqlite3.IntegrityError), conn.atomic():
        conn.execute(
            'UPDATE rec_musical_links SET classifier_danceability=0.4 WHERE recording_id=?',
            (recording,),
        )
    # Out-of-range probability is rejected
    cols_assign = ','.join(f'{col}=?' for col in ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
    with pytest.raises(sqlite3.IntegrityError), conn.atomic():
        conn.execute(
            f'UPDATE rec_musical_links SET {cols_assign} WHERE recording_id=?',
            (1.2, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, recording),
        )

    values = (0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8)
    with conn.atomic():
        changed = acousticbrainz_vibes.publish(
            conn,
            SimpleNamespace(
                deleted_inputs=(),
                classifier_inputs=((recording, source_id, mbid, values),),
                deleted_estimates=(),
                estimates=((recording, 'relax', 0.72),),
            ),
        )
    assert changed is True
    page = store.vibe_predictions.acousticbrainz_estimate_page(0, 10)
    assert page == [{
        'recording_id': recording,
        'vibe': 'relax',
        'score': 0.72,
        'source_id': source_id,
        'mbid': mbid,
        'classifiers': values,
    }]

    # Deleting classifier inputs clears all 8 columns and retires estimates
    with conn.atomic():
        changed = acousticbrainz_vibes.publish(
            conn,
            SimpleNamespace(
                deleted_inputs=((recording,),),
                classifier_inputs=(),
                deleted_estimates=(),
                estimates=(),
            ),
        )
    assert changed is True
    assert scores.values(conn.execute('SELECT * FROM recordings WHERE id=?', (recording,)).fetchone()) == {}
    cols = ','.join(ACOUSTICBRAINZ_CLASSIFIER_COLUMNS)
    assert tuple(conn.execute(f'SELECT {cols} FROM rec_musical_links WHERE recording_id=?', (recording,)).fetchone()) == (None,) * 8
