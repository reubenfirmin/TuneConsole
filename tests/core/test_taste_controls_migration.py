"""Retained user settings and comparison evidence use durable domain owners."""
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from yt_playlist.repos import experiment_decision_state
from yt_playlist.core.collection_owners import TASTE_CONTROLS
from yt_playlist.repos import collection_recovery_epoch
from yt_playlist.repos import taste_control_state
from yt_playlist.repos import catalog_keys
from yt_playlist.repos.state_document_files import TASTE
from yt_playlist.core.migrations import current
from yt_playlist.core.taste_settings import BASELINE, STATE_KEYS
from yt_playlist.repos.collection_retention import OwnershipScan


def decision(at):
    return {'decision':'retire','cohort':'cohort','reason':'Insufficient live evidence','at':at,
            'powered':False,'basis':'operator retirement; insufficient live evidence',
            'live_evidence':{'ppr':None,'cosine':None}}


def test_checkpoint_restore_uses_captured_axis_after_new_alias_and_merge(store):
    store.rec_model.set_weight('genre:Previously unresolved',.4,lo=0,now=1)
    unresolved = store.conn.execute("SELECT id FROM taste_axes WHERE kind='unresolved_genre' AND value='Previously unresolved'").fetchone()[0]
    store.rec_model.set_weight('genre:synth pop',.7,lo=0,now=2)
    store.rec_model.save_taste_settings([], 3)
    with store.conn:
        store.conn.execute("INSERT INTO genre_alias VALUES ('previously unresolved','Previously unresolved','drum bass','custom')")
        store.conn.execute("UPDATE genre_catalog SET redirect_key='drum bass' WHERE key='synth pop'")
    store.rec_model.reset_weights()
    assert store.rec_model.restore_taste_settings([])
    assert store.conn.execute('SELECT weight FROM taste_axes WHERE id=?',(unresolved,)).fetchone()[0]==.4
    assert store.rec_model.get_weights(now=2)['genre:drum bass']==.7
    assert store.conn.execute('SELECT count(*) FROM taste_axes WHERE weight IS NOT NULL').fetchone()[0]==2


def test_comparison_order_and_evidence_are_owned_and_retained(store):
    for index in range(2):
        store.tracks.upsert_track(f'video{index}',f'Title {index}','Artist',None,100)
    keys = [store.tracks.identity_key_for_video(f'video{index}') for index in range(2)]
    baseline = [{'key':key,'rank':index+1,'score':.2+index,'lane':'rotation','lane_weight':.5,
                 'trace':{'term':index}} for index,key in enumerate(reversed(keys))]
    store.settings.set_setting(taste_control_state.BASELINE,json.dumps(baseline))
    store.rec_model.save_taste_settings([], 3)
    store.settings.set_setting('ppr_experiment_decisions',json.dumps([decision(4)]))
    assert json.loads(store.settings.get_setting(taste_control_state.BASELINE))==baseline
    captured_ids = [row['recording_id'] for row in TASTE.read(store.conn, STATE_KEYS[BASELINE])['entries']]
    assert captured_ids == [
        store.conn.execute('SELECT id FROM recordings WHERE identity_key=?', (key,)).fetchone()[0] for key in reversed(keys)]
    with pytest.raises(sqlite3.IntegrityError, match='saved taste comparison'), store.conn.atomic():
        catalog_keys.delete_recording(store.conn, captured_ids[0])
    refs = {owner: TASTE.read(store.conn, key)['recovery_filename'] for owner, key in TASTE_CONTROLS.items()}
    assert not store.conn.execute('SELECT 1 FROM settings WHERE key IN (?,?)', tuple(TASTE_CONTROLS.values())).fetchone()
    assert set(refs) == {'taste_settings_checkpoints', 'taste_comparison_baselines'}
    assert all(refs.values())
    assert experiment_decision_state.records(store.conn) == [decision(4)]
    assert json.loads(store.settings.get_setting(taste_control_state.BASELINE))==baseline
    names = {refs['taste_settings_checkpoints'], refs['taste_comparison_baselines']}
    scan = OwnershipScan()
    assert scan.required(store.conn, names, 2) == names
    revision = collection_recovery_epoch.revision(store.conn)
    store.settings.set_setting(BASELINE, None)
    assert collection_recovery_epoch.revision(store.conn) > revision
    assert scan.required(store.conn, names, 2) == {refs['taste_settings_checkpoints']}


def test_experiment_decisions_append_without_rewriting_published_history(store):
    key = 'ppr_experiment_decisions'
    store.settings.set_setting(key,json.dumps([decision(1)]))
    store.settings.set_setting(key,json.dumps([decision(1),decision(2)]))
    assert experiment_decision_state.records(store.conn)==[decision(1),decision(2)]
    with pytest.raises(ValueError,match='rewritten'):
        store.settings.set_setting(key,json.dumps([{**decision(1),'reason':'Replaced'},decision(2),decision(3)]))
    assert experiment_decision_state.records(store.conn)==[decision(1),decision(2)]
    current.validate(store.conn)
