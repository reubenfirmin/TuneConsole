"""Retained application owners are admitted before use and unwound on failure."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from tests.repository_mock_support import no_database
from yt_playlist.composition import file_owners
from yt_playlist.composition.application_lifecycle import ApplicationLifecycle
from yt_playlist.core.file_collection import collector

pytestmark = pytest.mark.usefixtures('no_database')


@pytest.mark.parametrize('failure', ['admission', 'consumer'])
def test_retained_owner_failure_releases_already_admitted_lifetimes(monkeypatch, failure):
    events = []

    @contextmanager
    def retained(name):
        events.append(('enter', name))
        if failure == 'admission' and name == 'evidence':
            raise ValueError('owner unavailable')
        try:
            yield
        finally:
            events.append(('exit', name))

    def roots(path, key, domain):
        assert (path, key) == ('library.db', 'reader-key')
        return domain

    monkeypatch.setattr(file_owners, 'owners', lambda: {'registered': None})
    monkeypatch.setattr(file_owners.file_paths, 'root_for_database', roots)
    monkeypatch.setattr(file_owners, 'retained_reader', retained)
    session = SimpleNamespace(_db_path='library.db', _evidence_key='reader-key')
    with pytest.raises(ValueError, match='owner unavailable' if failure == 'admission' else 'consumer failed'):
        with ApplicationLifecycle.readers(session):
            raise ValueError('consumer failed')
    if failure == 'admission':
        assert events == [('enter', 'registered'), ('enter', 'evidence'),
                          ('exit', 'registered')]
    else:
        names = ('registered', 'evidence', 'served', 'collections', 'groups', 'recommendations', 'metadata-runtime')
        assert events == ([('enter', name) for name in names] +
                          [('exit', name) for name in reversed(names)])


def test_last_reader_releases_every_managed_root(tmp_path):
    session = SimpleNamespace(_db_path=tmp_path / 'library.db', _evidence_key='reader-key')
    roots = file_owners.retained_roots(session)
    with ApplicationLifecycle.readers(session):
        with ApplicationLifecycle.readers(session):
            for root in roots:
                with collector(root) as acquired:
                    assert not acquired
        for root in roots:
            with collector(root) as acquired:
                assert not acquired
    for root in roots:
        with collector(root) as acquired:
            assert acquired


def test_private_database_cleans_reader_roots_and_writer_inbox(tmp_path, monkeypatch):
    monkeypatch.setattr(file_owners.tempfile, 'tempdir', str(tmp_path))
    session = SimpleNamespace(_db_path=None, conn=SimpleNamespace(_close_callbacks=[]))
    ApplicationLifecycle.attach(session)
    with ApplicationLifecycle.readers(session):
        roots = file_owners.retained_roots(session)
        assert all(root.is_dir() for root in roots)
    private = [tmp_path / ('tuneconsole-' + name) / session._evidence_key
               for name in ('playback-feedback', 'descriptions', 'samples')]
    for root in private:
        assert root not in roots
        root.mkdir(parents=True, exist_ok=True)
    for close in session.conn._close_callbacks:
        close()
    assert not any(root.exists() for root in (*roots, *private))


def test_file_database_never_registers_private_cleanup(tmp_path):
    session = SimpleNamespace(_db_path=tmp_path / 'library.db', conn=SimpleNamespace(_close_callbacks=[]))
    ApplicationLifecycle.attach(session)
    assert session.conn._close_callbacks == []
