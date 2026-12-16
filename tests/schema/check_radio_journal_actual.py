"""Replay the December 3 On Air episode on a private managed library snapshot."""
from contextlib import closing

from tests.library_image.fixtures import managed_database
from yt_playlist.composition.store import Store


def test_december_session_journal():
    database = managed_database(report={})
    assert database, 'Use ./scripts/test-library.py run -- pytest with this file'
    store = Store(database)
    with closing(store.conn):
        store.init_schema()
        episode = '78b2a04415004e21a3d25f492957f724'
        journey = store.radio_checkpoints.journal(episode)
        assert journey['partial']
        events = journey['journal']
        choices = [e for e in events if e['kind'] == 'choice']
        plays = [e for e in events if e['kind'] == 'play']
        assert [int(e['at']) for e in choices] == [1796330716, 1796333088]
        assert round(choices[0]['at'] - plays[0]['at']) == 1777
        assert round(sum(plays[i]['audible_s'] for i in (0, 2, 3, 4, 5))) == 1578
        assert plays[6]['at'] < choices[0]['at'] < plays[7]['at']
        assert choices[0]['recording'] == plays[7]['recording']
        assert plays[16]['at'] < choices[1]['at'] < plays[17]['at']
        assert choices[1]['recording'] == plays[18]['recording']
        assert any(e['kind'] == 'rating' and e['status'] == 'DISLIKE'
                   and e['recording'] == plays[14]['recording'] for e in events)
        assert all(plays[i]['exit'] != 'skip' for i in (8, 13, 14, 15))
