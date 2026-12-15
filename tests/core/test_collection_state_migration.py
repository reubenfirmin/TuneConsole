"""Collection cutover, independent edits and restart through actual owner APIs."""
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.file_custody_support import collect_collections, expire_file
from yt_playlist.core import collection_recovery
from yt_playlist.repos import sync_state
from yt_playlist.repos import album_feedback_storage, album_catalog as albums, genre_identity
from yt_playlist.repos import radio_storage
from yt_playlist.repos.model_state import RecordingModelUpdate
from yt_playlist.core.migrations import current, migrate, registry
from yt_playlist.composition.store import Store
from yt_playlist.library import sync_outcomes
from yt_playlist.rec import album_feedback
from yt_playlist.rec import album_tuning


def test_independent_feedback_and_withdrawal_keep_lineage(tmp_path):
    path = tmp_path/'feedback.db'
    store = Store(path)
    store.init_schema()
    store.accounts.upsert_account('Main',None,True)
    def respond(browse):
        other = Store(path)
        other._bind_repositories()
        try:
            album_feedback.set_feedback(other,browse,'more',100)
        finally:
            other.conn.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(respond,['one','two']))
    assert store.conn.execute('SELECT count(*) FROM album_feedback WHERE withdrawn_at IS NULL').fetchone()[0]==2
    album_feedback.set_feedback(store,'one','clear',101)
    assert store.conn.execute('SELECT count(*) FROM album_feedback WHERE withdrawn_at IS NULL').fetchone()[0]==1
    assert store.conn.execute('SELECT count(*) FROM album_feedback WHERE withdrawn_at=101').fetchone()[0]==1
    assert store.conn.execute('SELECT count(*) FROM album_feedback').fetchone()[0]==2


def test_scoped_feedback_does_not_withdraw_another_accounts_legacy_fallback(store):
    first = store.accounts.upsert_account('First',None,True)
    second = store.accounts.upsert_account('Second',None,False)
    with store.conn:
        album = albums.observe(store.conn, 'release')
        store.conn.execute('INSERT INTO album_feedback(album_id,source_browse_id,response,created_at) '
            'VALUES (?,\'release\',\'more\',1)', (album,))
    album_feedback.set_feedback(store,'release','reject',2,account_id=first)
    assert [row['response'] for row in album_feedback_storage.rows(store.conn,account_id=first)]==['reject']
    assert [row['response'] for row in album_feedback_storage.rows(store.conn,account_id=second)]==['more']
    album_feedback.set_feedback(store,'release','clear',3,account_id=first)
    assert album_feedback_storage.rows(store.conn,account_id=first)==[]
    assert [row['response'] for row in album_feedback_storage.rows(store.conn,account_id=second)]==['more']
    assert tuple(store.conn.execute('SELECT account_id,withdrawn_at FROM album_feedback WHERE account_id IS NULL').fetchone())==(None,None)


def test_draft_revision_fences_other_connection_and_allows_local_only_draft(tmp_path):
    path = tmp_path/'draft.db'
    store = Store(path)
    store.init_schema()
    recipe = store.road_trip.save_road_trip_recipe(None,'Trip',50,[],[],60,1)
    store.road_trip.save_road_trip_draft(recipe,{'revision':'local'},2)
    assert store.road_trip.get_road_trip_draft(recipe)['revision'] == 'local'
    store.accounts.upsert_account('Main',None,True)
    recipe = store.road_trip.save_road_trip_recipe(None,'Account trip',50,[],[],60,2)
    store.road_trip.save_road_trip_draft(recipe,{'revision':'first','picks':['one'],'banned':[]},3)
    other = Store(path)
    other._bind_repositories()
    try:
        store.road_trip.save_road_trip_draft(recipe,{'revision':'edited','picks':['two'],'banned':[]},4)
        assert not other.road_trip.replace_road_trip_draft(recipe,{'revision':'stale','picks':['one']},5,expected_revision='first')
        assert other.road_trip.get_road_trip_draft(recipe)['picks']==['two']
    finally:
        other.conn.close()


def test_radio_stale_worker_cannot_overwrite_stop_or_replay_pending_write(store):
    account = store.accounts.upsert_account('Main', None, True)
    one_id = store.tracks.upsert_track('one', 'One', 'Artist')
    one_rec = store.tracks.recording_for_source('one')
    playlist_id = store.playlists.create_device_playlist(
        'On Air', [(one_id, one_rec, None)], account_id=account, generated=True, now=10)
    state = {'version': 2, 'episode_id': 'episode', 'identity': None, 'app_owned': True,
             'local_id': playlist_id, 'phase': 'playing', 'playlist': None,
             'tracks': [{'video_id': 'one', 'title': 'One', 'artist': 'Artist', 'recording_id': one_rec}],
             'position': 0}
    revision = store.radio_checkpoints.save(json.dumps(state), expected=None)
    loaded, token = store.radio_checkpoints.load()
    assert token == revision
    assert loaded['episode_id'] == state['episode_id'] and loaded['phase'] == state['phase']
    assert [track['video_id'] for track in loaded['tracks']] == ['one']
    assert loaded['tracks'][0]['recording_id'] == one_rec
    newer = store.radio_checkpoints.save(json.dumps({**state, 'phase': 'stopped', 'stopped': True}), expected=token)
    with pytest.raises(ValueError, match='changed'):
        store.radio_checkpoints.save(json.dumps(state), expected=token)
    assert store.radio_checkpoints.load()[1] == newer
    assert store.radio_checkpoints.load()[0]['phase'] == 'stopped'


def test_sync_interruption_and_superseded_completion(store):
    account = store.accounts.upsert_account('Main',None,True)
    first = sync_outcomes.begin_attempt(store,100)
    result = {'status':'failed','accounts':{str(account):{'status':'failed','resources':{
              'history':{'status':'failed','message':'offline'}}}},'resources':{}}
    sync_outcomes.finish_attempt(store,result,100,expected_revision=first)
    assert sync_outcomes.Schedule(store.sync.state(),101,automatic=True).previous(account,'history')['retry_at']==400
    second = sync_outcomes.begin_attempt(store,200)
    assert sync_state.read(store.conn)['accounts'][str(account)]['resources']['history']['status']=='failed'
    third = sync_outcomes.begin_attempt(store,201)
    with pytest.raises(ValueError,match='superseded'):
        sync_outcomes.finish_attempt(store,result,202,expected_revision=second)
    attempt = sync_state.head(store.conn)
    assert (attempt['revision'], attempt['phase']) == (third, 'running')


def test_collection_reader_fences_cleanup_of_owned_files(store):
    store.accounts.upsert_account('Main',None,True)
    recipe = store.road_trip.save_road_trip_recipe(None,'Trip',50,[],[],60,1)
    state = {'revision':'held','picks':['one'],'banned':[],'seed':7}
    store.road_trip.save_road_trip_draft(recipe,state,2)
    store.rec_model.publish_model_state(recording=RecordingModelUpdate(encoder='{"ncat":0,"cont":[]}'))
    assert store.road_trip.get_road_trip_draft(recipe)==state
    filenames = [Path(row[0]) for row in store.conn.execute(
        'SELECT recovery_filename FROM road_trip_recipes WHERE id=?', (recipe,))]
    for filename in filenames:
        expire_file(filename)
    with store.conn:
        store.road_trip.delete_road_trip_draft(recipe)
    from yt_playlist.core.file_collection import retained_reader
    with retained_reader(collection_recovery.directory(store.conn)):
        assert collect_collections(store.conn)==0
        assert all(path.is_file() for path in filenames)
    assert collect_collections(store.conn)>=1
    assert store.rec_model.recording_encoder() == '{"ncat":0,"cont":[]}'


def test_album_genres_reopen_with_one_catalog_lookup_without_json(tmp_path):
    path = tmp_path / 'album-controls.db'
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        store.genres.configure_catalog()
        album_tuning.apply(store, 100, {'novelty': .85}, ['rock', 'jazz', 'offline genre'])

    reopened = Store(path)
    with closing(reopened.conn):
        reopened.init_schema()
        statements = []
        with reopened.read_view() as reader:
            reader.conn.set_trace_callback(statements.append)
            try:
                state = album_tuning.state(reader, 112)
            finally:
                reader.conn.set_trace_callback(None)
        assert state == {'genres': ['jazz', 'offline genre', 'rock'], 'values': {'novelty': .85},
                         'remaining': album_tuning.DURATION_S - 12}
        lookup, = [sql.lower() for sql in statements if 'genre_catalog' in sql.lower()]
        assert "'jazz'" in lookup and "'rock'" in lookup
        assert 'json_' not in lookup and 'offline genre' not in lookup
        album_tuning.reset(reopened)
        assert album_tuning.state(reopened, 113)['genres'] == []


def test_temporary_genre_choices_keep_identity_after_alias_edit_and_merge(store):
    store.genres.configure_catalog()
    with store.conn:
        store.conn.execute("INSERT INTO genre_alias VALUES ('saved menu choice','Saved menu choice','synth pop','custom')")
    album_tuning.apply(store,100,{'novelty':.6},['Saved menu choice','An unknown historical style'])
    with store.conn:
        store.conn.execute("UPDATE genre_alias SET genre_key='drum bass' WHERE label_key='saved menu choice'")
    assert album_tuning.state(store,101)['genres']==['An unknown historical style','synth pop']
    with store.conn:
        store.conn.execute("UPDATE genre_catalog SET name='A new display name' WHERE key='synth pop'")
    assert album_tuning.state(store,102)['genres']==['An unknown historical style','synth pop']
    with store.conn:
        store.conn.execute("UPDATE genre_catalog SET redirect_key='drum bass' WHERE key='synth pop'")
    assert album_tuning.state(store,103)['genres']==['An unknown historical style','drum bass']
    assert album_tuning.state(store,100+album_tuning.DURATION_S)['remaining']==0
    album_tuning.reset(store)
    assert store.settings.get_setting('album_menu_tuning') is None


def test_account_auth_updates_and_clears_do_not_replace_other_context(store):
    from yt_playlist.web.context import Ctx
    first = store.accounts.upsert_account('First',None,True)
    second = store.accounts.upsert_account('Second',None,False)
    def context():
        return Ctx(store=store,client_provider=lambda:{},now_fn=lambda:1,templates=None,jobs=None)
    earlier,later = context(),context()
    earlier.flag_auth_expired(first,'First')
    later.flag_auth_expired(second,'Second')
    assert context().auth_expired=={first:'First',second:'Second'}
    earlier.clear_auth_expired(first)
    assert context().auth_expired=={second:'Second'}
    with pytest.raises(ValueError, match='recorded account'):
        store.accounts.repository.flag_auth_expiration(999, 'Unknown')
    assert not store.conn.execute("SELECT 1 FROM settings WHERE key='auth_expired_identities'").fetchone()


def test_collection_sql_rejects_cross_account_scope_and_incomplete_draft(store):
    from yt_playlist.repos import album_playback_context
    from yt_playlist.repos import playlist_scopes
    first = store.accounts.upsert_account('First',None,True)
    second = store.accounts.upsert_account('Second',None,False)
    recipe = store.road_trip.save_road_trip_recipe(None,'Trip',50,[],[],60,1)
    store.road_trip.save_road_trip_draft(recipe,{'revision':'held','picks':['first-video']},2)
    with pytest.raises(sqlite3.IntegrityError,match='CHECK constraint'),store.conn:
        store.conn.execute('UPDATE road_trip_recipes SET draft_revision=NULL WHERE id=?',(recipe,))
    assert store.road_trip.get_road_trip_draft(recipe)['picks']==['first-video']
    with store.conn:
        album_playback_context.put(store.conn,{'opportunity_id':'choice','browse':'release','playlist':'LM',
                                              'account_id':first,'at':3,'videos':['first-video','first-video']})
        wrong_scope = playlist_scopes.ensure(store.conn,'LM',second)
    with pytest.raises(sqlite3.IntegrityError,match='another account'):
        album_playback_context.require_playback_scope(store.conn, first, wrong_scope)
    assert album_playback_context.load(store.conn)['videos']==['first-video','first-video']
    with pytest.raises(sqlite3.IntegrityError,match='domain owner'):
        store.settings.repository.set_setting('radio_current_session','{}')
