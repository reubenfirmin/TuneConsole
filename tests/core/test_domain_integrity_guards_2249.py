"""Verify C370 removal of 38 single-owner domain integrity triggers (64 -> 26 persistent triggers)."""
from contextlib import closing
from dataclasses import replace
from yt_playlist.core import sqlite as sqlite3
from types import SimpleNamespace

import pytest

from tests.core.predecessor_catalog import seed_entry
from tests.core.test_repository_publication_guards_2249 import install_publication_predecessor
from yt_playlist.composition.store import Store
from yt_playlist.core.migrations import migrate, regular, remove_domain_integrity_guards as change
from yt_playlist.repos import (
    album_playback_context,
    catalog_keys,
    discovery_candidates,
    discovery_sources,
    genres,
    listening_writes,
    metadata_runtime,
    playlist_scopes,
    prepared_inputs,
    radio_storage,
    recording_relationships,
    sample_identity,
    track_sources,
)


def test_cutover_drops_38_triggers_preserves_rows_rolls_back_and_reopens(tmp_path, monkeypatch):
    path = tmp_path / 'domain-guards.db'
    store = Store(path)
    boundary = next(i for i, entry in enumerate(regular.CHANGES) if entry.name == change.NAME)
    monkeypatch.setattr(regular, 'CHANGES', regular.CHANGES[:boundary + 1])

    with closing(store.conn) as conn:
        install_publication_predecessor(store, boundary)
        account = store.accounts.upsert_account('Main', None, True)
        entry = seed_entry(conn, 'vid-1', 'Song', 'Artist', duration_s=180)
        playlist = store.playlists.upsert_playlist(account, 'PL1', 'Playlist', 1, 'h1', 10.0)
        store.playlists.set_playlist_tracks(playlist, [entry])

        triggers_before = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        assert triggers_before == 64
        history = list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version')))

        migration = regular.CHANGES[boundary]

        def interrupted(connection, context):
            migration.apply(connection, context)
            raise RuntimeError('interrupted domain guard cutover')

        with monkeypatch.context() as patch:
            patch.setattr(regular, 'CHANGES', (*regular.CHANGES[:boundary], replace(migration, apply=interrupted)))
            with pytest.raises(RuntimeError, match='interrupted domain guard cutover'):
                migrate(conn)

        assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == 64
        assert list(map(tuple, conn.execute('SELECT * FROM schema_changes ORDER BY version'))) == history

        store.init_schema()
        store._bind_repositories()

        triggers_after = conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0]
        assert triggers_after == 26
        present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='trigger'")}
        assert not (set(change.NAMES) & present)
        assert store.playlists.get_playlist_track_ids(playlist) == [entry]
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()

    with closing(Store.open_current(path).conn) as conn:
        assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='trigger'").fetchone()[0] == 26


def test_repository_guards_enforce_domain_invariants_without_triggers(store):
    conn = store.conn
    first = store.accounts.upsert_account('First', None, True)
    second = store.accounts.upsert_account('Second', 'brand', False)
    e1 = store.tracks.upsert_track('vid-a', 'Alpha', 'Artist', 'Album', 180)
    e2 = store.tracks.upsert_track('vid-b', 'Beta', 'Artist', 'Album', 190)
    r1 = store.tracks.catalog_subject(e1)['recording_id']
    r2 = store.tracks.catalog_subject(e2)['recording_id']

    # 1. Settings domain-owner & group-evidence guards
    with pytest.raises(sqlite3.IntegrityError, match='Collection state requires its domain owner'):
        store.settings.repository.set_setting('radio_current_session', '{}')
    with pytest.raises(sqlite3.IntegrityError, match='Musical group evidence references are immutable'):
        store.settings.repository.set_setting('musical_group_evidence:pending:1', '[]')

    # 2. Album playback scope & retention guards
    with conn.atomic():
        album_playback_context.put(
            conn,
            {'opportunity_id': 'opp', 'browse': 'MPRE1', 'playlist': 'LM', 'account_id': first, 'at': 1.0, 'videos': ['vid-a']},
        )
        other_lm = playlist_scopes.ensure(conn, 'LM', second)
        album_id = conn.execute('SELECT id FROM albums WHERE playback_revision IS NOT NULL').fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError, match='Album playback playlist belongs to another account'):
        album_playback_context.require_playback_scope(conn, first, other_lm)
    with pytest.raises(sqlite3.IntegrityError, match='Album still owns pending playback'):
        album_playback_context.require_no_pending_playback(conn, album_id)

    # 3. Discovery representative & reassociation guards
    with pytest.raises(sqlite3.IntegrityError, match='Discovery representative belongs to another recording'), conn.atomic():
        discovery_candidates.admit_track(conn, r2, e1, 10.0)
    with conn.atomic():
        discovery_candidates.admit_track(conn, r1, e1, 10.0)
    with pytest.raises(sqlite3.IntegrityError, match='Discovery representative belongs to another recording'), conn.atomic():
        discovery_sources.replace_representative(conn, r1, e2)
    with pytest.raises(sqlite3.IntegrityError, match='Replace discovery representative before reassociation'), conn.atomic():
        track_sources.reassign(conn, 'vid-a', r2)

    # 4. Genre redirect & lineage retention guards
    store.genres.configure_catalog()
    with conn.atomic():
        conn.execute("UPDATE genre_catalog SET redirect_key='rock' WHERE key='jazz'")
    with pytest.raises(sqlite3.IntegrityError, match='Genre redirects must point directly to a current identity'):
        genres.require_valid_redirect(conn, 'house', 'jazz')
    with pytest.raises(sqlite3.IntegrityError, match='Genre merge lineage is retained'):
        genres.require_no_retained_redirect(conn, 'jazz')

    # 5. Metadata conflict subject immutability
    with conn.atomic():
        metadata_runtime.store_conflict(conn, e1, r1, 'album', 'item', 777, 0, 'rev1', 10.0)
    with pytest.raises(sqlite3.IntegrityError, match='Metadata conflict subject is immutable'), conn.atomic():
        metadata_runtime.store_conflict(conn, e2, r2, 'album', 'item', 777, 0, 'rev2', 11.0)

    # 6. Playlist scope, membership, active item owner, retire empty, and Radio scope retention
    p_first = store.playlists.upsert_playlist(first, 'LM', 'Likes', 1, 'h', 1.0)
    store.playlists.set_playlist_tracks(p_first, [e1])
    with pytest.raises(sqlite3.IntegrityError, match='Playlist scope does not match its account and provider'):
        playlist_scopes.require_scope_owner(conn, other_lm, first)
    with pytest.raises(sqlite3.IntegrityError, match='Remove playlist tracks before retiring the membership'):
        playlist_scopes.require_retire_empty(conn, p_first)
    with pytest.raises(sqlite3.IntegrityError, match='Durable playlist scope identity is immutable'), conn.atomic():
        playlist_scopes.update_app_scope_provider(conn, other_lm, 'PL_OTHER')
    store.playlists.remove_playlist(p_first)
    with pytest.raises(sqlite3.IntegrityError, match='Playlist entry does not have an active owner'):
        playlist_scopes.require_active_item_owner(conn, p_first, has_recording=False)
    with pytest.raises(sqlite3.IntegrityError, match='Playlist membership identity is immutable'):
        playlist_scopes.require_membership_update(conn, p_first, new_is_current=1)
    store.radio_checkpoints.remember_playlists(['PL_RADIO'], account=first)
    with pytest.raises(sqlite3.IntegrityError, match='Radio retains this playlist scope'):
        playlist_scopes.require_not_radio_retained(conn, 'PL_RADIO')

    # 7. Listening membership, Radio session/queue, relationship revision, Vibe score, prepared inputs, samples
    p_active = store.playlists.upsert_playlist(first, 'PL_ACTIVE', 'Active', 0, 'h', 2.0)
    with pytest.raises(sqlite3.IntegrityError, match='Listening membership disagrees with captured account or playlist'):
        listening_writes.require_event_membership(conn, first, 'PL_WRONG', p_active)
    with pytest.raises(sqlite3.IntegrityError, match='Radio playlist belongs to another account'):
        radio_storage.require_session_scope(conn, first, other_lm)
    with conn.atomic():
        conn.execute("INSERT INTO radio_sessions(id,status) VALUES ('sess-1','reserved')")
    with pytest.raises(sqlite3.IntegrityError, match='Radio source belongs to another recording'), conn.atomic():
        store.radio_checkpoints.repository._publish_queue('sess-1', [(0, r2, e1, 'vid-a', 'queued')], new_session=True)

    with conn.atomic():
        rel_id = conn.execute(
            "INSERT INTO recording_relationships(recording_id,kind,version_group_id,status,source,"
            "observed_at,change_id) VALUES (?,'version_group','vg-1','accepted','user',1.0,'chg-1')",
            (r1,),
        ).lastrowid
    with pytest.raises(sqlite3.IntegrityError, match='Relationship revision changed its subject'):
        recording_relationships.require_revision_subject(conn, rel_id, r2, 'version_group', version_group_id='vg-1')

    with conn.atomic():
        mid = conn.execute(
            "INSERT INTO measurements(recording_id,vibe,score,support,source,input_digest) "
            "VALUES (?,'relax',0.5,1.0,'audio_measurement',?)",
            (r1, 'a' * 64),
        ).lastrowid
        conn.execute(
            "INSERT INTO sample_attributes(id,recording_id,video_id,run_id,point,filename,captured_at) "
            "VALUES ('samp-1',?,'vid-a','run-1','thirty','f1',1.0)",
            (r1,),
        )
        conn.execute('INSERT INTO measurement_samples(measurement_id,sample_id) VALUES (?,?)', (mid, 'samp-1'))
    bad_plan = SimpleNamespace(
        deleted=[],
        publications=[(r1, 'relax', 0.9, 1.0, 'audio_measurement', mid, None, None, None, None)],
        file_records=[],
        measurements=[],
        samples=[],
        roots=[],
        markers=[],
        predictions=[],
        classifier_updates=[],
        estimate_updates=[],
    )
    with pytest.raises(sqlite3.IntegrityError, match='Current vibe does not match its original score'):
        store.vibe_predictions.repository.publish_prepared(bad_plan)
    with pytest.raises(sqlite3.IntegrityError, match='Retire measurement sample links before reassociation'), conn.atomic():
        sample_identity.reassign_recording(conn, r2, sample_id='samp-1')

    e3 = store.tracks.upsert_track('vid-c', 'Gamma', 'Artist', 'Album', 180)
    r3 = store.tracks.catalog_subject(e3)['recording_id']
    with conn.atomic():
        catalog_keys.redirect(conn, r3, r2, 'test', '{}')
    with pytest.raises(sqlite3.IntegrityError, match='Prepared input owner is retired'), conn.atomic():
        prepared_inputs.upsert_values(
            conn, 'gamma|artist', prepared_inputs.flatten({'library': None, 'discovered': None}),
            'b' * 64, 1.0, 1, empty=True, owner_id=r3,
        )
