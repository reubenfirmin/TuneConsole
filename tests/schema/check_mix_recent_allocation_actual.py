"""Check ordinary Mix Tape allocation after local midnight on a private library copy."""

from contextlib import closing
from datetime import datetime, timedelta
from math import isclose
from zoneinfo import ZoneInfo

import pytest

from tests.library_image.fixtures import managed_database
from yt_playlist.core.store import Store
from yt_playlist.library import mix_listening
from yt_playlist.rec import group_home, group_learning, group_viz, home_vibe


def test_recent_tilt_reaches_current_mix_tape_allocation():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        last_play = store.conn.execute('SELECT max(played_at) FROM play_events').fetchone()[0]
        assert last_play is not None
        local = ZoneInfo('America/Costa_Rica')
        same_day = datetime.fromtimestamp(last_play + 60, local)
        tomorrow = (same_day + timedelta(days=1)).replace(
            hour=0, minute=5, second=0, microsecond=0).timestamp()

        mix_listening.prepare(store, same_day.timestamp())
        with store.read_view() as reader, home_vibe.natural():
            head = group_viz.prepared(reader, shared=True)
            assert head and head['groups']
            recent = mix_listening.recent_group_leans(reader, tomorrow)
            assert recent
            assert mix_listening.group_prior(reader, head, tomorrow)[0] == {}
            before = group_home.inputs(reader, tomorrow)
            assert before is not None
            neutral = group_learning.mix_allocation(reader, head, tomorrow, recent={})
            changed = {key for key, value in before['allocation'].items()
                       if not isclose(value, neutral[key])}
            assert changed

        mix_listening.prepare(store, tomorrow)
        with store.read_view() as reader, home_vibe.natural():
            after = group_home.inputs(reader, tomorrow)
            assert after is not None
            assert after['recommendation_generation'] == before['recommendation_generation']
            assert after['uses_preview'] is False
            assert after['context']['group_allocation'] == after['allocation']
            assert any(not isclose(after['allocation'][key], neutral[key]) for key in changed)
            print('Recent changes ordinary group allocation for', len(changed), 'groups')
