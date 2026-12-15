"""Focused cutover, rollback, precedence and FK checks for #2087 (C372 + C373)."""
from contextlib import closing
import json
import shutil
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.core.metadata_values import RUNTIME_CODES, corrected_field_bit, has_corrected_field
from yt_playlist.core.migrations import (
    catalog_credits_and_relationships_cutover,
    catalog_metadata_storage_cutover,
    migrate,
    regular,
    schema_bootstrap,
)
from yt_playlist.core.schema_contract import MigrationError
from tests import catalog_write_support as catalog_writes
from yt_playlist.repos import (
    artist_credit_storage,
    association_work,
    metadata_history,
    metadata_runtime,
    recording_relationships,
    recording_versions,
    track_sources,
)
from yt_playlist.repos.state_document_files import REDIRECTS, WORKERS
from yt_playlist.core.artist_credits import Credit, Member


RETIRED_COLUMNS = {
    'artist_credits': {'members_json'},
    'recording_relationships': {'evidence'},
    'recordings': {
        'enrichment_run_history',
        'metadata_selections',
        'metadata_provider_history',
        'metadata_corrections',
    },
    'track_sources': {
        'association_history',
        'association_work',
        'metadata_selections',
        'runtime_metadata_choices',
        'metadata_corrected_fields',
    },
}


@pytest.fixture(scope='module')
def pre_2087_db(tmp_path_factory):
    path = tmp_path_factory.mktemp('pre-2087') / 'state.db'
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            conn.execute('BEGIN')
            schema_bootstrap.install_release(conn, 1.0)
        boundary = next(
            i for i, change in enumerate(regular.CHANGES)
            if change.name == catalog_credits_and_relationships_cutover.NAME
        )
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary])
            migrate(conn, clock=lambda: 1.0)
    return path


def test_populated_2087_cutover_preserves_credits_relationships_runs_and_metadata(tmp_path, pre_2087_db):
    path = tmp_path / 'state.db'
    shutil.copyfile(pre_2087_db, path)

    # Presence edge case: explicit None raw_id/raw_browse_id/role vs omitted keys.
    expected_credit = Credit(
        'Alpha, Beta',
        (
            Member(None, 'Alpha', 'youtube', 'UC1', None, 'featured', 7),
            Member(None, 'Beta', None, None, None, None, 0),
        ),
    )
    credit_json = json.dumps(expected_credit.document()[2], separators=(',', ':'))
    confirmed_proof = {'recording_id': 'mb-rec-1', 'matched': 'Alpha & Beta'}
    confirmed_source = 'confirmed_recording_credit:' + json.dumps(confirmed_proof, separators=(',', ':'))

    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        triggers_before = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        history_before = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))

        with conn:
            conn.execute(
                "INSERT INTO genre_catalog(key,name,source,enabled,preference_origin) "
                "VALUES ('house','House','default',1,'default') ON CONFLICT(key) DO NOTHING"
            )
            mb_pid = metadata_runtime.provider_id(conn, 'musicbrainz')
            user_pid = metadata_runtime.provider_id(conn, 'user')
            artist_a = conn.execute(
                "INSERT INTO artists(name,provisional) VALUES ('Alpha',0)"
            ).lastrowid
            credit_id = conn.execute(
                'INSERT INTO artist_credits(display_credit,content_digest,members_json) VALUES (?,?,?)',
                ('Alpha, Beta', expected_credit.digest(), credit_json),
            ).lastrowid

            conn.execute(
                "INSERT INTO recordings(id,identity_key,title,artist,genre_key,bpm,"
                "effective_title,effective_artist,effective_genre_key,effective_bpm,"
                "enrichment_run_history,metadata_provider_history,metadata_corrections) "
                "VALUES (1,'alpha|song','Song','Alpha','house',124,'Listener Title','Alpha','house',124,?,?,?)",
                (
                    json.dumps([['run-1', 100.0, False], ['run-2', 250.5, True]]),
                    json.dumps([
                        [1, 1, 'genre', 'musicbrainz', 'select', 'House', 'house', 100.0],
                        [2, 1, 'video_type', 'youtube_watch', 'select', 'MUSIC_VIDEO_TYPE_ATV', None, 105.0,
                         {'endpoint': 'get_watch_playlist', 'video_id': 'vid-1'}],
                        [3, 1, 'title', 'raw', 'select', {'hex': 'cafebabe'}, None, 106.0],
                    ]),
                    json.dumps([
                        [4, 1, 'title', 'user', 'edit', 'Listener Title', None, 110.0],
                    ]),
                ),
            )
            rec1 = 1
            conn.execute(
                'UPDATE recordings SET metadata_selections=? WHERE id=?',
                (json.dumps({'genre': [None, None, None, None, mb_pid], 'bpm': [None, None, None, None, mb_pid]}), rec1),
            )
            rec2 = conn.execute(
                "INSERT INTO recordings(identity_key,title,artist) VALUES ('alpha|other','Song (Live)','Alpha')"
            ).lastrowid

            conn.execute(
                "INSERT INTO track_sources(id,recording_id,video_id,source_type,title,artist,orig_title,orig_artist,"
                "album,duration_s,available,association_history,association_work,"
                "runtime_metadata_choices,metadata_corrected_fields) "
                "VALUES (1,?,'vid-1','youtube','Song','Alpha','Song','Alpha','First EP',210,1,?,?,?,?)",
                (
                    rec1,
                    json.dumps([
                        [1, rec1, None, 'import', json.dumps({'origin': 'sync'}), 90.0],
                        [2, rec1, rec2, 'review', json.dumps({'decision': 'same'}), 95.0],
                    ]),
                    json.dumps({'id': 2, 'plan': {'video': 'vid-1', 'association': 2}, 'assigned': 1}),
                    json.dumps({str(RUNTIME_CODES['album']): [9, user_pid, 1, 3, 'Chosen EP', None, None]}),
                    json.dumps({'orig_title': True, 'mix_context': True}),
                ),
            )
            entry1 = 1
            conn.execute(
                'UPDATE track_sources SET metadata_selections=? WHERE id=?',
                (json.dumps({'album': [None, None, None, None, mb_pid]}), entry1),
            )
            conn.execute(
                "INSERT INTO settings(key,value) VALUES ('recording_association_serial','9') "
                "ON CONFLICT(key) DO UPDATE SET value='9'"
            )

            obs_id = conn.execute(
                "INSERT INTO artist_credit_observations("
                "entry_id,credit_id,source,first_seen,last_seen,processing_count,capture_kind,is_capture_head,is_selected"
                ") VALUES (?,?,?,102.0,102.0,1,'capture',1,1)",
                (entry1, credit_id, confirmed_source),
            ).lastrowid
            conn.execute(
                'INSERT INTO entry_artists(entry_id,position,artist_id,credit,source) VALUES (?,0,?,?,?)',
                (entry1, artist_a, 'Alpha', confirmed_source),
            )

            # Three relationship rows testing work_reference, absent inference_group, and explicit None inference_group.
            work_id = conn.execute(
                "INSERT INTO musical_works(title) VALUES ('Song')"
            ).lastrowid
            rel_work = conn.execute(
                "INSERT INTO recording_relationships(recording_id,kind,work_id,status,source,evidence,observed_at,change_id) "
                "VALUES (?,'performance_of',?,'accepted','musicbrainz',?,120.0,'chg-w')",
                (rec1, work_id, json.dumps({'work_reference': 'mb-rec-1', 'title': 'Song'})),
            ).lastrowid
            rel_group_default = conn.execute(
                "INSERT INTO recording_relationships(recording_id,kind,version_group_id,status,source,evidence,observed_at,change_id) "
                "VALUES (?,'version_group','vg-1','accepted','youtube_album_track',?,121.0,'chg-g1')",
                (rec1, json.dumps({'family': 'song'})),
            ).lastrowid
            rel_group_explicit_null = conn.execute(
                "INSERT INTO recording_relationships(recording_id,kind,version_group_id,status,source,evidence,observed_at,change_id) "
                "VALUES (?,'version_group','vg-2','accepted','user',?,122.0,'chg-g2')",
                (rec2, json.dumps({'inference_group': None, 'decision': 'manual'})),
            ).lastrowid

    end_2087 = next(
        i + 1 for i, change in enumerate(regular.CHANGES)
        if change.name == catalog_metadata_storage_cutover.NAME
    )
    store = Store(path)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(regular, 'CHANGES', regular.CHANGES[:end_2087])
            store.init_schema()
        conn = store.conn

        # 1. Trigger reduction and column retirement.
        triggers_after = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        assert triggers_before - triggers_after == 20
        history_after = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))
        assert history_after[:len(history_before)] == history_before
        for table, retired in RETIRED_COLUMNS.items():
            present = {row[1] for row in conn.execute(f'PRAGMA table_xinfo("{table}")')}
            assert not (present & retired), f'{table} still has {present & retired}'
        assert conn.execute("SELECT 1 FROM settings WHERE key='recording_association_serial'").fetchone() is None
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()

        # 2. Artist credits & confirmed observation proof.
        loaded_credit = artist_credit_storage.read(conn, credit_id)
        assert loaded_credit == expected_credit
        assert loaded_credit.digest() == expected_credit.digest()
        obs_row = conn.execute('SELECT source FROM artist_credit_observations WHERE id=?', (obs_id,)).fetchone()
        assert obs_row['source'] == 'confirmed_recording_credit'
        ea_row = conn.execute('SELECT source FROM entry_artists WHERE entry_id=?', (entry1,)).fetchone()
        assert ea_row['source'] == 'confirmed_recording_credit'
        assert REDIRECTS.read(conn, f'credit-observation:{obs_id}') == confirmed_proof

        # 3. Recording relationships & inference_group semantics.
        rel1 = conn.execute(
            'SELECT work_reference,inference_group,inference_group_recorded FROM recording_relationships WHERE id=?',
            (rel_work,),
        ).fetchone()
        assert tuple(rel1) == ('mb-rec-1', None, 0)
        rel2 = conn.execute(
            'SELECT work_reference,inference_group,inference_group_recorded FROM recording_relationships WHERE id=?',
            (rel_group_default,),
        ).fetchone()
        assert tuple(rel2) == (None, None, 0)
        rel3 = conn.execute(
            'SELECT work_reference,inference_group,inference_group_recorded FROM recording_relationships WHERE id=?',
            (rel_group_explicit_null,),
        ).fetchone()
        assert tuple(rel3) == (None, None, 1)
        memberships, _ = recording_versions.group_memberships(conn)
        assert memberships['alpha|song'] == ['vg-1']
        assert memberships['alpha|other'] == ['vg-2']
        assert recording_relationships.relationship_evidence(conn, rec1, rel_work) == {
            'work_reference': 'mb-rec-1', 'title': 'Song',
        }
        assert recording_relationships.relationship_evidence(conn, rec1, rel_group_default) == {'family': 'song'}

        # 4. Association history & pending work migration.
        assoc_events = association_work.history(conn, 'vid-1')
        assert [(e['id'], e['source'], e['evidence']) for e in assoc_events] == [
            (1, 'import', {'origin': 'sync'}),
            (2, 'review', {'decision': 'same'}),
        ]
        pending = association_work.pending(conn, 'vid-1')
        assert pending is not None
        assert json.loads(pending['plan_json']) == {'association': 2, 'video': 'vid-1'}
        assert pending['assigned'] == 1 and pending['discovery'] == 0
        assert WORKERS.read(conn, 'association-plan:2') == {'association': 2, 'video': 'vid-1'}

        # 5. Enrichment run history & timestamps.
        runs = conn.execute(
            'SELECT position,run_id,completed_at,is_refresh FROM recording_enrichment_runs WHERE recording_id=? ORDER BY position',
            (rec1,),
        ).fetchall()
        assert [tuple(r) for r in runs] == [(0, 'run-1', 100.0, 0), (1, 'run-2', 250.5, 1)]
        assert tuple(conn.execute(
            'SELECT first_enriched_at,last_enriched_at FROM catalog_tracks WHERE id=?', (entry1,)
        ).fetchone()) == (100.0, 250.5)

        # 6. Metadata selections, runtime choices, corrected_fields_mask, and history events (including BLOB & 9th-element proof).
        mask = conn.execute('SELECT corrected_fields_mask FROM track_sources WHERE id=?', (entry1,)).fetchone()[0]
        assert has_corrected_field(mask, 'orig_title')
        assert has_corrected_field(mask, 'mix_context')
        assert not has_corrected_field(mask, 'album')

        select_events = metadata_history.event_tuples(conn, rec1, operation='select')
        by_id = {ev[0]: ev for ev in select_events}
        assert by_id[2][8] == {'endpoint': 'get_watch_playlist', 'video_id': 'vid-1'}
        assert by_id[3][5] == bytes.fromhex('cafebabe')

        track_row = conn.execute('SELECT title,album,genre,bpm FROM catalog_tracks WHERE id=?', (entry1,)).fetchone()
        assert tuple(track_row) == ('Listener Title', 'Chosen EP', 'House', 124)
    finally:
        store.conn.close()


@pytest.mark.parametrize('table,column,bad_sql', [
    (
        'artist_credits',
        'members_json',
        f"INSERT INTO artist_credits(display_credit,content_digest,members_json) VALUES ('Bad','{'0' * 64}','[[123]]')",
    ),
    (
        'recordings',
        'metadata_provider_history',
        "INSERT INTO recordings(identity_key,title,artist,metadata_provider_history) VALUES ('bad|k','T','A','[[\"not-an-int\"]]')",
    ),
])
def test_malformed_json_fails_closed_and_rolls_back(tmp_path, pre_2087_db, table, column, bad_sql):
    path = tmp_path / f'bad-{table}.db'
    shutil.copyfile(pre_2087_db, path)
    with closing(sqlite3.connect(path)) as conn:
        with conn:
            conn.execute(bad_sql)
        versions_before = [r[0] for r in conn.execute('SELECT version FROM schema_changes ORDER BY version')]

    store = Store(path)
    try:
        with pytest.raises(MigrationError):
            store.init_schema()
    finally:
        store.conn.close()

    with closing(sqlite3.connect(path)) as conn:
        assert column in {r[1] for r in conn.execute(f'PRAGMA table_xinfo("{table}")')}
        if table == 'artist_credits':
            assert [r[0] for r in conn.execute('SELECT version FROM schema_changes ORDER BY version')] == versions_before


def test_explicit_refresh_precedence_source_reassignment_and_fk_constraints(store):
    conn = store.conn
    first = store.tracks.upsert_track('p1', 'Raw First', 'First Artist', 'Raw Album', 200)
    second = store.tracks.upsert_track('p2', 'Raw Second', 'Second Artist', 'Second Album', 200)
    rec1 = store.tracks.catalog_subject(first)['recording_id']
    store.tracks.associate_youtube_item('p2', rec1, source='review', evidence={'same': True}, now=10)

    # Provider selection -> source choice -> recording correction -> withdrawal/reset.
    with conn:
        metadata_runtime.select(conn, first, 'bpm', 128, 'musicbrainz', now=11)
        metadata_runtime.select(conn, first, 'genre', 'House', 'musicbrainz', now=11)
    assert tuple(conn.execute(
        'SELECT effective_bpm,effective_genre_key FROM recordings WHERE id=?', (rec1,)
    ).fetchone()) == (128, 'house')

    store.metadata_choices.choose(first, 'title', 'Corrected Title', now=12)
    store.metadata_choices.choose(first, 'album', 'Corrected Album', now=12)
    assert tuple(conn.execute(
        'SELECT title,album,bpm,genre FROM catalog_tracks WHERE id=?', (first,)
    ).fetchone()) == ('Corrected Title', 'Corrected Album', 128, 'House')
    assert conn.execute('SELECT title FROM catalog_tracks WHERE id=?', (second,)).fetchone()[0] == 'Corrected Title'

    with conn:
        catalog_writes.withdraw_choice(conn, first, 'title', now=13)
        catalog_writes.withdraw_choice(conn, first, 'album', now=13)
    assert tuple(conn.execute(
        'SELECT title,album FROM catalog_tracks WHERE id=?', (first,)
    ).fetchone()) == ('Raw First', 'Raw Album')

    # Reassigning the first source refreshes canonical fallback title/artist to the remaining source without triggers,
    # and deleting an unreferenced source cleanly refreshes its recording.
    other_rec = conn.execute(
        "INSERT INTO recordings(identity_key,title,artist) VALUES ('dest|rec','Dest','Dest Artist')"
    ).lastrowid
    with conn:
        track_sources.reassign(conn, 'p1', other_rec)
        disposable = track_sources.create(conn, other_rec, 'p3', None, 'Disposable', 'Artist')
    assert conn.execute('SELECT effective_title FROM recordings WHERE id=?', (rec1,)).fetchone()[0] == 'Raw Second'
    with conn:
        track_sources.delete(conn, disposable)
    assert conn.execute('SELECT effective_title FROM recordings WHERE id=?', (other_rec,)).fetchone()[0] == 'Raw First'
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()

    # Relational FK enforcement replaces the retired JSON validation triggers.
    store.metadata_choices.choose(second, 'genre', 'House', now=14)
    provider_id = conn.execute(
        "SELECT metadata_provider_id FROM enrichment_provider_config WHERE provider='musicbrainz'"
    ).fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError):
        with conn:
            conn.execute("DELETE FROM genre_catalog WHERE key='house'")
    with pytest.raises(sqlite3.IntegrityError):
        with conn:
            conn.execute('DELETE FROM enrichment_provider_config WHERE metadata_provider_id=?', (provider_id,))
