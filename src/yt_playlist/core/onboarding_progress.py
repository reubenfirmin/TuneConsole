"""The listener's accumulated onboarding evidence, in one managed local file."""
from copy import deepcopy
import json
import os

from . import fao, file_paths

MAIN_PATH = ('first', 'foundation', 'albums', 'discover', 'listening', 'radio', 'tv', 'vibes', 'recent')
MAX_BYTES = 64 * 1024


def directory(conn):
    return file_paths.directory(conn, 'onboarding')


def available(conn):
    return True


def references(conn):
    yield directory(conn) / 'progress'


class OnboardingProgress:
    def __init__(self, root, lock):
        self.path, self.lock = root / 'progress', lock
        self._cached = None

    def read(self):
        try:
            st = os.stat(self.path)
            stamp = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        except FileNotFoundError:
            self._cached = None
            return {'facts': {}, 'usable': [], 'used': [], 'unlocked': [],
                    'setup_complete': False, 'complete_at': None}
        cached = self._cached
        if cached is not None and cached[0] == stamp:
            return deepcopy(cached[1])
        try:
            value = json.loads(fao.read(self.path, max_bytes=MAX_BYTES).bytes)
        except FileNotFoundError:
            self._cached = None
            return {'facts': {}, 'usable': [], 'used': [], 'unlocked': [],
                    'setup_complete': False, 'complete_at': None}
        if (not isinstance(value, dict) or not isinstance(value.get('facts'), dict)
                or any(not isinstance(value.get(key), list) for key in ('usable', 'used', 'unlocked'))
                or not isinstance(value.get('setup_complete'), bool)
                or value.get('complete_at') is not None and not isinstance(value['complete_at'], (int, float))):
            raise fao.CorruptFile('Invalid onboarding progress')
        self._cached = (stamp, deepcopy(value))
        return value

    def record(self, now, *, facts=None, usable=(), used=(), unlocked=(), setup_complete=False,
               complete_at=None):
        """Merge confirmed evidence under the application's existing writer lock.

        A later refresh can add evidence but cannot revoke an earned stop.
        Read requests never call this method or acquire the writer lock.
        """
        with self.lock:
            prior = self.read()
            value = {**prior, 'facts': {**prior['facts'], **(facts or {})}}
            value['usable'] = sorted(set(prior['usable']) | set(usable))
            accumulated = value['facts']
            ready = set(value['usable'])
            for stop, field in (('first', 'first_ready'), ('foundation', 'foundation_ready'),
                    ('albums', 'albums'), ('discover', 'discover_ready'), ('listening', 'mixes'),
                    ('radio', 'radio_ready'), ('tv', 'tv_ready'), ('vibes', 'vibes_ready'),
                    ('recent', 'recent_ready'), ('rediscover', 'revisit_ready')):
                if accumulated.get(field):
                    ready.add(stop)
            if (accumulated.get('taste_prepared') or accumulated.get('modes_prepared')) and accumulated.get('fresh_count', 0) >= 48:
                ready.add('foundation')
            if (accumulated.get('radio_candidates', 0) >= 4 and accumulated.get('total', 0)
                    and accumulated.get('processed', 0) * 10 >= accumulated['total'] * 9):
                ready.add('radio')
            value['usable'] = sorted(ready)
            value['used'] = sorted(set(prior['used']) | set(used))
            earned = set(prior['unlocked']) | set(unlocked)
            historical = max((MAIN_PATH.index(stop) for stop in value['used'] if stop in MAIN_PATH[1:]), default=-1)
            earned.update(MAIN_PATH[:historical + 1])
            for index, stop in enumerate(MAIN_PATH):
                if stop in value['usable'] and (index == 0 or MAIN_PATH[index - 1] in earned):
                    earned.add(stop)
            if 'listening' in earned and 'rediscover' in value['usable']:
                earned.add('rediscover')
            value['unlocked'] = sorted(earned)
            value['setup_complete'] = bool(prior['setup_complete'] or setup_complete
                or not accumulated.get('artists_required', True) and {'albums', 'listening'} & earned
                or all(stop in earned for stop in MAIN_PATH))
            if all(stop in earned for stop in MAIN_PATH) and value['complete_at'] is None:
                value['complete_at'] = complete_at if complete_at is not None else now
            if value != prior or not self.path.is_file():
                encoded = json.dumps(value, separators=(',', ':'), allow_nan=False).encode()
                fao.write(self.path, fao.Content(encoded, max_bytes=MAX_BYTES))
                try:
                    st = os.stat(self.path)
                    self._cached = ((st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns), deepcopy(value))
                except FileNotFoundError:
                    self._cached = None
            return value
