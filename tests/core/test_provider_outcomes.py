"""Installed provider states remain readable while summaries are prepared."""
from contextlib import closing

from tests.genre_catalog_support import bound_catalog
from tests.core.predecessor_catalog import seed_entry
from yt_playlist.core.migrations import regular, schema_bootstrap
from yt_playlist.composition.store import Store


def test_installed_upgrade_preserves_provider_state_and_applied_history(tmp_path, monkeypatch):
    bound_catalog(monkeypatch)
    store = Store(tmp_path / 'installed.db')
    with closing(store.conn) as conn:
        with conn.atomic():
            schema_bootstrap.install_release(conn, 1.)
        with monkeypatch.context() as previous:
            previous.setattr(regular, 'CHANGES', regular.CHANGES[:271])
            store.init_schema()
        entry = seed_entry(conn, 'saved', 'Song', 'Artist')
        recording = store.tracks.catalog_subject(entry)['recording_id']
        with conn.atomic():
            conn.execute('INSERT INTO enrichment_provider_state '
                '(recording_id,provider,cycle,at,status,failures,retry_at,error) '
                "VALUES (?,'deezer',-1,20,'found',0,0,'')", (recording,))
        preserved = 'recording_id,provider,cycle,at,status,failures,retry_at'
        before = tuple(conn.execute(f'SELECT {preserved} FROM enrichment_provider_state').fetchone())
        history = [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')]
        store.init_schema()
        row = conn.execute('SELECT * FROM enrichment_provider_state').fetchone()
        assert tuple(row[key] for key in preserved.split(',')) == before
        outcomes = [tuple(item) for item in conn.execute(
            'SELECT completed_at, found, offered_genre FROM enrichment_provider_outcomes '
            'WHERE recording_id=? AND provider=? ORDER BY position',
            (recording, 'deezer'),
        )]
        assert outcomes == [(20., 1, None)]
        assert [tuple(row) for row in conn.execute('SELECT * FROM schema_changes ORDER BY version')][:271] == history
        # The saved generic match is a completed check, not evidence of a genre.
        report = store.enrichment_reports.provider_outcomes()
        row, = report['providers']
        assert (row['checked'], row['offered'], row['used']) == (1, 0, 0)
        store.init_schema()
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        assert not conn.execute('PRAGMA foreign_key_check').fetchone()
