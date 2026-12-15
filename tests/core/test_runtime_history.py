"""Retirement must preserve current inputs and reject stale delivery selection."""
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.repos import artist_credit_storage as artist_credits
from yt_playlist.repos import credit_retention
from yt_playlist.repos import artist_catalog as artists
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.core.migrations import retire_credit_checkpoint


def retention_step(store, now):
    with atomic_write(store):
        return credit_retention.step(store.conn, now=now)


def selected_observation(store, entry):
    return store.conn.execute('SELECT id FROM artist_credit_observations WHERE entry_id=? AND is_selected=1',
                              (entry,)).fetchone()[0]


DAY = 86400


def deliver(store, entry, key, name, now):
    with atomic_write(store):
        artists.observe(store.conn, entry, name, [{'name': name, 'id': name}],
                        delivery_key=key, now=now)
        row = store.conn.execute('SELECT id FROM artist_credit_observations '
                                 'WHERE entry_id=? AND source=? AND delivery_key=?', (entry, 'youtube', key)).fetchone()
        return row[0]


def finish(store, now):
    for _ in range(100):
        if not retention_step(store, now):
            return
    pytest.fail('Bounded history scan did not finish')


def test_expired_delivery_retains_receipt_without_reapplying_old_credit(store):
    entry = store.tracks.upsert_track('v', 'Song', 'Initial', None, 200)
    first = deliver(store, entry, 'first', 'Before', 1)
    second = deliver(store, entry, 'second', 'After', 2)
    selected = list(map(tuple, store.conn.execute('SELECT * FROM entry_artists WHERE entry_id=?', (entry,))))
    finish(store, 31 * DAY)
    assert tuple(store.conn.execute('SELECT retired,is_selected,is_capture_head FROM artist_credit_observations '
                                   'WHERE id=?', (first,)).fetchone()) == (1, 0, 0)
    assert selected_observation(store, entry) == second
    assert deliver(store, entry, 'first', 'Before', 60 * DAY) == first
    assert list(map(tuple, store.conn.execute('SELECT * FROM entry_artists WHERE entry_id=?', (entry,)))) == selected
    assert store.conn.execute('SELECT id FROM artist_credit_observations '
                              "WHERE entry_id=? AND source='youtube' AND is_capture_head=1", (entry,)).fetchone()[0] == second
    with pytest.raises(sqlite3.IntegrityError, match='cannot change'):
        deliver(store, entry, 'first', 'Different', 61 * DAY)
    with pytest.raises(ValueError, match='capture expired'):
        with atomic_write(store):
            artist_credits.select(store.conn, entry, first)
    assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()


def test_current_heads_recent_and_unknown_time_evidence_survive(store):
    entry = store.tracks.upsert_track('v', 'Song', 'Initial', None, 200)
    first = deliver(store, entry, 'first', 'Before', 1)
    deliver(store, entry, 'second', 'After', 2)
    # A source head is protected even when another source supplies the selection.
    with atomic_write(store):
        artists.observe(store.conn, entry, 'Other', [{'name': 'Other', 'id': 'other'}], source='other', now=3)
    finish(store, 29 * DAY)
    assert store.conn.execute('SELECT retired FROM artist_credit_observations WHERE id=?', (first,)).fetchone()[0] == 0
    finish(store, 31 * DAY)
    assert store.conn.execute('SELECT count(*) FROM artist_credit_observations WHERE entry_id=? AND is_capture_head=1',
                              (entry,)).fetchone()[0] == 2
    assert store.conn.execute('SELECT count(*) FROM artist_credit_observations WHERE delivery_key=?', ('second',)).fetchone()[0] == 1


def test_preparation_rolls_back_and_resumes_without_deleting_current_evidence(store, monkeypatch):
    entry = store.tracks.upsert_track('v', 'Song', 'Initial', None, 200)
    first = deliver(store, entry, 'first', 'Before', 1)
    second = deliver(store, entry, 'second', 'After', 2)
    monkeypatch.setattr(credit_retention, 'BATCH', 1)
    with pytest.raises(RuntimeError, match='interrupted'):
        with atomic_write(store):
            assert credit_retention.step(store.conn, 31 * DAY)
            raise RuntimeError('interrupted')
    assert store.conn.execute('SELECT retired FROM artist_credit_observations WHERE id=?', (first,)).fetchone()[0] == 0
    finish(store, 31 * DAY)
    assert selected_observation(store, entry) == second
    assert store.conn.execute('SELECT is_capture_head FROM artist_credit_observations WHERE id=?', (second,)).fetchone()[0] == 1
    assert store.conn.execute('SELECT retired FROM artist_credit_observations WHERE id=?', (first,)).fetchone()[0] == 1
    assert not retention_step(store, 31 * DAY)


def test_installed_legacy_captures_retire_but_current_unknown_selection_survives(store):
    entry = store.tracks.upsert_track('v', 'Song', 'Initial', None, 200)
    credit = store.conn.execute('SELECT credit_id FROM artist_credit_observations LIMIT 1').fetchone()[0]
    with atomic_write(store):
        old = store.conn.execute('INSERT INTO artist_credit_observations(entry_id,credit_id,source,processing_count,capture_kind) '
                                 "VALUES (?,?,?,1,'legacy_capture')", (entry, credit, 'legacy_literal')).lastrowid
    assert not retention_step(store, 1)
    assert store.conn.execute('SELECT 1 FROM artist_credit_observations WHERE id=?', (old,)).fetchone()
    with atomic_write(store):
        store.conn.execute('DROP INDEX ix_artist_credit_expiry')
        store.conn.execute(retire_credit_checkpoint.OLD)
        store.conn.execute("INSERT INTO settings VALUES('artist_credit_retention','{}')")
        retire_credit_checkpoint.install(store.conn, None)
        retire_credit_checkpoint.validate(store.conn)
    assert not store.conn.execute('SELECT 1 FROM artist_credit_observations WHERE id=?', (old,)).fetchone()
    assert store.conn.execute('SELECT count(*) FROM artist_credit_observations WHERE is_selected=1').fetchone()[0] == 1


def test_replay_protects_immutable_credit_members_after_observation_expiry(store):
    entry = store.tracks.upsert_track('v', 'Song', 'Initial', None, 200)
    first = deliver(store, entry, 'first', 'Before', 1)
    deliver(store, entry, 'second', 'After', 2)
    finish(store, 31 * DAY)
    credit = store.conn.execute('SELECT credit_id FROM artist_credit_observations WHERE id=?', (first,)).fetchone()[0]
    original = artist_credits.read(store.conn, credit)
    with pytest.raises(sqlite3.IntegrityError, match='cannot change'):
        with atomic_write(store):
            artists.observe(store.conn, entry, 'Changed', [{'name': 'Changed', 'id': 'Changed'}],
                            delivery_key='first', now=32 * DAY)
    assert artist_credits.read(store.conn, credit) == original


def test_expired_replay_keeps_artist_redirect_semantics(store):
    entry = store.tracks.upsert_track('v', 'Song', 'First', None, 200)
    with atomic_write(store):
        artists.observe(store.conn, entry, 'First', [{'name': 'First'}], delivery_key='unresolved', now=1)
    earlier = store.conn.execute('SELECT id FROM artist_credit_observations WHERE delivery_key=?', ('unresolved',)).fetchone()[0]
    store.tracks.upsert_track('known', 'Other song', 'First', None, 200, credits=[{'name': 'First', 'id': 'first'}])
    with atomic_write(store):
        artists.observe(store.conn, entry, 'First', [{'name': 'First', 'id': 'first'}], delivery_key='resolved', now=2)
    finish(store, 31 * DAY)
    selected = selected_observation(store, entry)
    with atomic_write(store):
        artists.observe(store.conn, entry, 'First', [{'name': 'First'}], delivery_key='unresolved', now=32 * DAY)
    assert store.conn.execute('SELECT retired FROM artist_credit_observations WHERE id=?', (earlier,)).fetchone()[0] == 1
    assert selected_observation(store, entry) == selected
