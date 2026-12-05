"""Independent heartbeat preparation with actual Radio selection and publication."""
import json
from threading import get_ident

import pytest

from tests.radio_session_support import (
    completed_poc, completed_radio_schema, completed_radio_store,
)
from tests.store_fixture_support import native_sql_calls, without_query_timing
from yt_playlist.core.activity import Activity
from yt_playlist.rec import radio_startup


pytestmark = pytest.mark.usefixtures('native_sql_calls', 'without_query_timing')


def test_radio_heartbeat_prepares_and_serves_the_same_saved_offer(
        completed_poc, monkeypatch, record_property):
    controller, provider, frames, held_workers, pool = completed_poc
    store, work = controller.ctx.store, controller.work
    selections, publications = [], []
    original_select = radio_startup.starter_tracks
    original_write = store.settings.repository.set_values

    def select(reader, *args, **kwargs):
        result = original_select(reader, *args, **kwargs)
        selections.append((reader.conn.execute('PRAGMA query_only').fetchone()[0],
                           work.coordinator.current, get_ident(),
                           [row['key'] for row in result[0]]))
        return result

    def write(values, **kwargs):
        if 'radio_seed_offer' in values:
            publications.append((store.conn.execute('PRAGMA query_only').fetchone()[0],
                                 work.coordinator.current, get_ident()))
        return original_write(values, **kwargs)

    # Restore real admission beneath the fixture's controlled, idle native player.
    monkeypatch.setattr(work, 'start_worker', Activity.start_worker.__get__(work))
    monkeypatch.setattr(radio_startup, 'starter_tracks', select)
    monkeypatch.setattr(store.settings.repository, 'set_values', write)
    assert controller.session is None and controller.offer is None
    assert not controller.bootstrap()['seeds']
    controller.prepare()
    assert work.wait(10), 'Radio heartbeat preparation did not drain'
    assert not controller.preparing
    assert len(selections) == 1 and selections[0][:2] == (1, True)
    assert selections[0][3] and set(selections[0][3]) <= {row['key'] for row in pool}
    assert len(publications) == 1 and publications[0][:2] == (0, True)
    assert publications[0][2] == work.coordinator._thread.ident

    saved = json.loads(store.settings.get_setting('radio_seed_offer'))
    served = controller.bootstrap()
    assert served['seedMenu'] == controller.offer_id == saved['menu_id']
    assert [row['key'] for row in served['seeds']] == selections[0][3]
    assert [row['key'] for row in saved['tracks']] == selections[0][3]
    assert controller.session is None and not served['state']['active']
    assert not frames and not provider.creations and not provider.adds and not provider.removes
    assert not held_workers
    controller.prepare()
    assert work.wait(5)
    assert len(selections) == len(publications) == 1
    assert controller.bootstrap()['seedMenu'] == saved['menu_id']
    record_property('entry_point', 'PlaylistRadio.prepare -> Activity.start_worker -> seeds -> bootstrap')
    record_property('selection_query_only', selections[0][0])
    record_property('publication_query_only', publications[0][0])
    record_property('saved_and_served_recording_keys', selections[0][3])
    record_property('saved_and_served_menu', saved['menu_id'])
    record_property('playback_actions', len(frames))
