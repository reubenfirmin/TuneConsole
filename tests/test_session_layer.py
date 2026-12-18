"""Session listening follows the playback clock and each occurrence has one owner."""
from yt_playlist.composition.listening_composition import layer_plays
from yt_playlist.library.listening_evidence import staged_plays
from yt_playlist.rec import rec_params


def test_change_of_intent_inside_one_continuous_session(store):
    account = store.accounts.upsert_account('main', None, True)
    start = 20 * 86400 + 3600
    for i, artist in enumerate(('Dylan', 'Dylan', 'Jazz', 'Jazz', 'Jazz', 'Jazz')):
        key = f'{i}|{artist}'
        store.history.record_play_event(account, key, str(i), start + 900 * i, source_timezone='UTC')
    now = start + 4500
    rec_params.set_param(store, 'now_window_h', 1)
    plays = layer_plays(store, now)
    assert set(plays.current) == {f'{i}|Jazz' for i in range(2, 6)}
    assert set(plays.today) == {'0|Dylan', '1|Dylan'}
    rec_params.set_param(store, 'now_window_h', 2)
    assert len(layer_plays(store, now).current) == 6
    stages = staged_plays(store, now + 1800)
    assert not stages['now']
    assert len({row['id'] for row in stages['today']}) == 6


def test_late_import_after_local_midnight_keeps_original_date(store):
    account = store.accounts.upsert_account('main', None, True)
    midnight = 20 * 86400 + 6 * 3600
    tz = 'America/Costa_Rica'
    store.history.record_play_event(account, 'current', 'a', midnight + 10, source_timezone=tz)
    assert layer_plays(store, midnight + 15).today == {}
    store.history.import_listening_events(account, [('older', 'b', midnight - 60)], source_timezone=tz)
    stages = staged_plays(store, midnight + 15)
    assert [row['identity_key'] for row in stages['recent']] == ['older']
    assert [row['identity_key'] for row in stages['now']] == ['current']
    assert stages['today'] == []
