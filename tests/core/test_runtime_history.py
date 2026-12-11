"""Retirement must preserve current inputs and reject stale delivery selection."""
import sqlite3

import pytest

from yt_playlist.repos import artist_credit_storage as artist_credits
from yt_playlist.repos import credit_retention
from yt_playlist.repos import artist_catalog as artists
from yt_playlist.core.db_writes import atomic_write
from types import SimpleNamespace


def retention_step(store, domain, now, *, activate=False):
    assert domain == 'credits'
    with atomic_write(store):
        return credit_retention.step(store.conn, now=now, activate=activate)


def retention_status(conn, domain):
    assert domain == 'credits'
    return credit_retention.state(conn)


def selected_observation(store, entry):
    return store.conn.execute('SELECT id FROM artist_credit_observations WHERE entry_id=? AND is_selected=1',
                              (entry,)).fetchone()[0]


runtime_history = SimpleNamespace(step=retention_step, status=retention_status)

DAY = 86400


def deliver(store, entry, key, name, now):
    with atomic_write(store):
        artists.observe(store.conn, entry, name, [{'name': name, 'id': name}],
                        delivery_key=key, now=now)
        row = store.conn.execute('SELECT id FROM artist_credit_observations '
                                 'WHERE entry_id=? AND source=? AND delivery_key=?', (entry, 'youtube', key)).fetchone()
        return row[0]


def finish(store, domain, now):
    for _ in range(100):
        if not runtime_history.step(store, domain, now, activate=True):
            return
    pytest.fail('Bounded history scan did not finish')


def test_expired_delivery_retains_receipt_without_reapplying_old_credit(store):
    entry = store.tracks.upsert_track('v', 'Song', 'Initial', None, 200)
    first = deliver(store, entry, 'first', 'Before', 1)
    second = deliver(store, entry, 'second', 'After', 2)
    selected = list(map(tuple, store.conn.execute('SELECT * FROM entry_artists WHERE entry_id=?', (entry,))))
    finish(store, 'credits', 31 * DAY)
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
    finish(store, 'credits', 29 * DAY)
    assert store.conn.execute('SELECT retired FROM artist_credit_observations WHERE id=?', (first,)).fetchone()[0] == 0
    finish(store, 'credits', 31 * DAY)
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
            credit_retention.step(store.conn, 31 * DAY, activate=True)
            raise RuntimeError('interrupted')
    assert runtime_history.status(store.conn, 'credits')['enabled'] == 0
    assert store.conn.execute('SELECT retired FROM artist_credit_observations WHERE id=?', (first,)).fetchone()[0] == 0
    with pytest.raises(sqlite3.IntegrityError, match='Current artist evidence'):
        with atomic_write(store):
            store.conn.execute('DELETE FROM artist_credit_observations WHERE id=?', (second,))
    finish(store, 'credits', 31 * DAY)
    assert store.conn.execute('SELECT retired FROM artist_credit_observations WHERE id=?', (first,)).fetchone()[0] == 1
    assert runtime_history.status(store.conn, 'credits')['completed'] == 1


def test_installed_legacy_captures_retire_but_current_unknown_selection_survives(store):
    entry = store.tracks.upsert_track('v', 'Song', 'Initial', None, 200)
    credit = store.conn.execute('SELECT credit_id FROM artist_credit_observations LIMIT 1').fetchone()[0]
    with atomic_write(store):
        old = store.conn.execute('INSERT INTO artist_credit_observations(entry_id,credit_id,source,processing_count,capture_kind) '
                                 "VALUES (?,?,?,1,'legacy_capture')", (entry, credit, 'legacy_literal')).lastrowid
    assert not runtime_history.step(store, 'credits', 1)
    assert store.conn.execute('SELECT 1 FROM artist_credit_observations WHERE id=?', (old,)).fetchone()
    finish(store, 'credits', 1)
    assert not store.conn.execute('SELECT 1 FROM artist_credit_observations WHERE id=?', (old,)).fetchone()
    assert store.conn.execute('SELECT count(*) FROM artist_credit_observations WHERE is_selected=1').fetchone()[0] == 1


def test_replay_protects_immutable_credit_members_after_observation_expiry(store):
    entry = store.tracks.upsert_track('v', 'Song', 'Initial', None, 200)
    first = deliver(store, entry, 'first', 'Before', 1)
    deliver(store, entry, 'second', 'After', 2)
    finish(store, 'credits', 31 * DAY)
    credit = store.conn.execute('SELECT credit_id FROM artist_credit_observations WHERE id=?', (first,)).fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError, match='immutable'):
        with atomic_write(store):
            store.conn.execute("UPDATE artist_credits SET members_json='[]' WHERE id=?", (credit,))


def test_expired_replay_keeps_artist_redirect_semantics(store):
    entry = store.tracks.upsert_track('v', 'Song', 'First', None, 200)
    with atomic_write(store):
        artists.observe(store.conn, entry, 'First', [{'name': 'First'}], delivery_key='unresolved', now=1)
    earlier = store.conn.execute('SELECT id FROM artist_credit_observations WHERE delivery_key=?', ('unresolved',)).fetchone()[0]
    store.tracks.upsert_track('known', 'Other song', 'First', None, 200, credits=[{'name': 'First', 'id': 'first'}])
    with atomic_write(store):
        artists.observe(store.conn, entry, 'First', [{'name': 'First', 'id': 'first'}], delivery_key='resolved', now=2)
    finish(store, 'credits', 31 * DAY)
    selected = selected_observation(store, entry)
    with atomic_write(store):
        artists.observe(store.conn, entry, 'First', [{'name': 'First'}], delivery_key='unresolved', now=32 * DAY)
    assert store.conn.execute('SELECT retired FROM artist_credit_observations WHERE id=?', (earlier,)).fetchone()[0] == 1
    assert selected_observation(store, entry) == selected
