"""A selected Vibe, its genre hold and its deadline become durable together."""
from contextlib import closing

import pytest

from yt_playlist.composition.store import Store
from yt_playlist.rec import mix_tuning, rec_params
from yt_playlist.repos.state_document_files import HOME


@pytest.mark.parametrize('playing', [False, True])
def test_home_session_markers_survive_restart_and_expire_with_playback(tmp_path, playing):
    path = tmp_path / 'state.db'
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        account = store.accounts.upsert_account('main', None, True)
        if playing:
            store.history.record_play_event(account, 'first', 'first', 1000., source_timezone='UTC')
        with mix_tuning.adjusting(store, 1010.):
            rec_params.set_param(store, 'breadth_bias', .5)
        with mix_tuning.adjusting_vibe(store, 1020.):
            store.settings.set_setting('home_mix_vibe', 'relax')
        for name in ('vibe-session', 'tuning-session'):
            if playing:
                assert HOME.read(store.conn, name) == [account, 1000.]
            else:
                assert HOME.reference(store.conn, name) is None
        for key in ('home_mix_vibe_updated_at_session', 'home_mix_tuning_updated_at_session'):
            assert store.settings.get_setting(key) is None

    reopened = Store(path)
    with closing(reopened.conn):
        reopened.init_schema()
        assert reopened.settings.get_setting('home_mix_vibe') == 'relax'
        assert rec_params.get_param(reopened, 'breadth_bias') == .5
        if not playing:
            reopened.history.record_play_event(account, 'first', 'first', 1030., source_timezone='UTC')
        assert mix_tuning.remaining(reopened, 1040.) == mix_tuning.TTL_S - (40 if playing else 10)
        reopened.player_events.record_player_event(account, 'bye', 'first', 60, 200, None, '{}', 1060.)
        reopened.history.record_play_event(account, 'second', 'second', 1070., source_timezone='UTC')
        assert mix_tuning.expire(reopened, 1080.)
        assert reopened.settings.get_setting('home_mix_vibe') is None
        assert rec_params.get_param(reopened, 'breadth_bias') == 0
        for name in ('vibe-session', 'tuning-session'):
            assert HOME.reference(reopened.conn, name) is None


def tuning_state(store):
    return (store.settings.get_setting('home_mix_vibe'),
            store.settings.get_setting(mix_tuning.VIBE_UPDATED_AT_SETTING),
            store.rec_proposals.get_proposals('home_genre_request'),
            store.settings.get_setting(mix_tuning.UPDATED_AT_SETTING))


def seed(store, clearing):
    request = {'epoch': mix_tuning.card_epoch(store), 'include_genres': ['jazz']}
    if clearing:
        request['held_by_vibe'] = True
        store.settings.set_setting('home_mix_vibe', 'cruise')
        store.settings.set_setting(mix_tuning.VIBE_UPDATED_AT_SETTING, '1000')
    store.settings.set_setting(mix_tuning.UPDATED_AT_SETTING, '1000')
    store.rec_proposals.put_proposals('home_genre_request', request, 1000)
    return tuning_state(store)


def choose(store, clearing):
    if clearing:
        store.settings.delete_setting('home_mix_vibe')
    else:
        store.settings.set_setting('home_mix_vibe', 'relax')


@pytest.mark.parametrize('clearing', [False, True], ids=['choose', 'clear'])
def test_another_reader_never_sees_a_preset_with_the_previous_deadline(
        file_backed_store, clearing):
    store = file_backed_store
    before = seed(store, clearing)
    statements = []
    store.conn.set_trace_callback(statements.append)
    try:
        with mix_tuning.adjusting_vibe(store, 1100):
            choose(store, clearing)
            with store.read_view() as reader:
                assert tuning_state(reader) == before, 'A partially saved selection escaped'
    finally:
        store.conn.set_trace_callback(None)
    with store.read_view() as reader:
        preset, deadline, genres, ordinary_deadline = tuning_state(reader)
    assert preset == (None if clearing else 'relax')
    assert deadline == (None if clearing else '1100')
    assert bool(genres.get('held_by_vibe')) is not clearing
    assert genres['include_genres'] == ['jazz']
    assert genres['epoch'] == mix_tuning.card_epoch(store)
    assert ordinary_deadline == before[3]
    assert sum(sql == 'COMMIT' for sql in statements) == 1
    assert not store.conn.in_transaction


@pytest.mark.parametrize('clearing', [False, True], ids=['choose', 'clear'])
def test_a_failed_deadline_write_rolls_back_the_preset_and_genre_transition(
        file_backed_store, monkeypatch, clearing):
    store = file_backed_store
    before = seed(store, clearing)
    operation = 'delete_setting' if clearing else 'set_setting'
    original = getattr(store.settings, operation)

    def fail_deadline(key, *args):
        if key == mix_tuning.VIBE_UPDATED_AT_SETTING:
            raise RuntimeError('deadline write failed')
        return original(key, *args)

    monkeypatch.setattr(store.settings, operation, fail_deadline)
    with pytest.raises(RuntimeError, match='deadline write failed'):
        with mix_tuning.adjusting_vibe(store, 1100):
            choose(store, clearing)
    assert not store.conn.in_transaction
    with store.read_view() as reader:
        assert tuning_state(reader) == before
    # A failed adjustment must release the writer for a later deliberate retry.
    monkeypatch.setattr(store.settings, operation, original)
    with mix_tuning.adjusting_vibe(store, 1200):
        choose(store, clearing)
    with store.read_view() as reader:
        assert reader.settings.get_setting('home_mix_vibe') == (None if clearing else 'relax')
