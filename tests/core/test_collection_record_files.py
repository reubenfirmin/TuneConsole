"""Deliberate real SQL/file checks beneath mocked collection controller cases."""
from contextlib import closing
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.store_fixture_support import file_consumer_store, native_sql_calls, without_query_timing
from tests.legacy_recommendation_fixture_support import recommendations
from yt_playlist.core import collection_recovery, fao
from yt_playlist.composition.store import Store

pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')


def controller(store, workflow):
    return {'radio': store.radio_checkpoints, 'playlist': store.playlist_recipes, 'sync': store.sync}[workflow]


def read(store, workflow):
    if workflow == 'radio':
        return store.radio_checkpoints.load()[0]
    if workflow == 'playlist':
        return store.playlist_recipes.get_recipe('PLAYLIST')
    return store.sync.state()


def save(store, workflow, value, now):
    if workflow == 'radio':
        return store.radio_checkpoints.save(json.dumps(value), expected=store.radio_checkpoints.load()[1])
    if workflow == 'playlist':
        return store.playlist_recipes.set_recipe('PLAYLIST', value, now)
    return store.sync.finish_attempt(now, value)


@pytest.mark.parametrize('workflow', ['radio', 'playlist', 'sync'])
@pytest.mark.parametrize('failure', ['file', 'status'])
def test_collection_interruption_retains_the_prior_checkpoint_and_pending_record_across_restart(
        file_consumer_store, monkeypatch, workflow, failure):
    store = file_consumer_store
    account = store.accounts.upsert_account('Owner', None, True)
    radio_playlist = (store.playlists.create_video_playlist(
        'Radio', [{'video_id': 'radio-song', 'title': 'Song', 'artist': 'Artist'}],
        account_id=account, generated=True, now=1) if workflow == 'radio' else None)
    values = {
        'radio': dict(version=2, phase='playing', episode_id='episode', identity=None,
                      app_owned=True, local_id=radio_playlist, tracks=[]),
        'playlist': dict(media='video'),
        'sync': dict(status='complete', accounts={}, resources={}),
    }
    first = {**values[workflow], 'marker': 'first'}
    save(store, workflow, first, 10)
    prior = read(store, workflow)
    owner = controller(store, workflow)
    files = owner.recovery if workflow == 'sync' else owner.files
    method = {'radio': 'publish', 'playlist': 'publish_recipe', 'sync': 'finish_attempt'}[workflow]
    target, operation = (files, 'publish_reserved') if failure == 'file' else (owner.repository, method)
    second = {**values[workflow], 'marker': 'second'}

    def interrupted(*args, **kwargs):
        raise OSError('collection interruption')

    with monkeypatch.context() as patch:
        patch.setattr(target, operation, interrupted)
        with pytest.raises(OSError, match='collection interruption'):
            save(store, workflow, second, 20)
    assert read(store, workflow) == prior
    assert not store.conn.in_transaction
    with closing(sqlite3.connect(store._db_path)) as observer:
        observer.row_factory = sqlite3.Row
        rows = [dict(row) for row in observer.execute(
            'SELECT * FROM collection_file_writes WHERE id>0 AND kind=? ORDER BY id',
            ({'radio': 'radio-session', 'playlist': 'playlist-recipe', 'sync': 'library-sync'}[workflow],))]
    assert [row['file_status'] for row in rows] == ['ready', 'pending']
    root = collection_recovery.directory(store.conn)
    pending = root / 'by-id' / f"{rows[-1]['id'] % 256:02x}" / f"{rows[-1]['id']}.json"
    assert pending.exists() is (failure == 'status')
    if pending.exists():
        assert fao.read(pending).bytes

    restarted = Store(store._db_path)
    try:
        restarted.init_schema()
        assert read(restarted, workflow) == prior
        save(restarted, workflow, second, 30)
        assert read(restarted, workflow)['marker'] == 'second'
        selected = restarted.conn.execute('SELECT * FROM collection_file_writes WHERE kind=? ORDER BY id DESC LIMIT 1',
                                         (rows[-1]['kind'],)).fetchone()
        assert selected['file_status'] == 'ready'
        path = root / 'by-id' / f"{selected['id'] % 256:02x}" / f"{selected['id']}.json"
        assert path.is_file()
        assert path.stem != selected['content_digest']
        assert not restarted.conn.execute('PRAGMA foreign_key_check').fetchone()
    finally:
        restarted.conn.close()


