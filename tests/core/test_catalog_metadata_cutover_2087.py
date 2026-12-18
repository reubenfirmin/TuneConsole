"""Catalog metadata precedence and source reassignment constraints."""
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests import catalog_write_support as catalog_writes
from yt_playlist.repos import metadata_runtime, track_sources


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
