"""Checkpoint readers cannot block the writer or roll back its save token."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from threading import Event

import pytest

from yt_playlist.web.radio_persistence import RadioPersistence


@pytest.mark.parametrize('transient', [False, True])
def test_checkpoint_read_yields_ownership_and_keeps_concurrent_stop(transient):
    entered, release = Event(), Event()
    initial = {'version': 2, 'episode_id': 'read-race', 'phase': 'playing',
               'identity': None, 'app_owned': True, 'local_id': 1,
               'playlist': None, 'tracks': [], 'position': -1}

    class Checkpoints:
        state, token, hold = initial, ('read-race', 1), False

        def load(self):
            snapshot = deepcopy(self.state), self.token
            if self.hold:
                entered.set()
                assert release.wait(5)
            return snapshot

        def save(self, encoded, *, expected):
            assert expected == self.token
            self.state = json.loads(encoded)
            self.token = ('read-race', 2)
            return self.token

    checkpoints = Checkpoints()
    persistence = RadioPersistence(checkpoints, paused=lambda: transient)
    stopped = {**initial, 'phase': 'stopped', 'stopped': True}
    checkpoints.hold = True

    def save_stop():
        with persistence.lock:
            persistence._write(json.dumps(stopped))

    with ThreadPoolExecutor(max_workers=2) as requests:
        reading = requests.submit(persistence.load)
        try:
            assert entered.wait(2)
            requests.submit(save_stop).result(timeout=.5)
        finally:
            release.set()
        assert reading.result(timeout=2)['stopped']
    assert persistence.revision == ('read-race', 1 if transient else 2)
