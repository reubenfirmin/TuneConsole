"""Content preparation checkpoints and input revisions."""
import json
from math import isfinite

from yt_playlist.repos.state_document_files import PREPARATION, WORKERS

KEYS = {'rec_preparation_basis': 'basis', 'rec_preparation_full': 'full', 'rec_preparation_fit': 'fit'}
FIELDS = {
    'rec_preparation_basis': ('serial', 'rows', 'at', 'reason', 'estimated_bytes', 'dimensions', 'input_fingerprint'),
    'rec_preparation_full': ('content', 'rows', 'at'),
    'rec_preparation_fit': ('state', 'reason', 'attempted_at', 'attempts', 'since', 'next_attempt_at',
                            'memory_bytes', 'estimated_bytes', 'rows', 'dimensions', 'max_rows'),
}
MODES = ('mode_count', 'mode_min_members', 'mode_match_threshold')
CONFIG = ('embed_method', 'dimensions_setting', 'cooc_weighting', 'restore_run')
PHASES = ('encoding', 'clustering', 'publication')


CHECKPOINTS = {key: f'content_preparation_{phase}' for key, phase in KEYS.items()}
FIT_VERSION = 'content_fit_version'


def _owner_for(key):
    return PREPARATION if key == 'rec_preparation_full' else WORKERS


def read_checkpoint(conn, key, default=None):
    document = _owner_for(key).read(conn, CHECKPOINTS[key])
    return default if document is None else document


def get(conn, key, default=None):
    document = read_checkpoint(conn, key)
    return json.dumps(document) if document is not None else default


def fitted_revision(conn):
    """A reassignment can remove the newest row from both fitted corpora."""
    basis = read_checkpoint(conn, 'rec_preparation_basis') or {}
    full = read_checkpoint(conn, 'rec_preparation_full') or {}
    return max(basis.get('serial', 0), full.get('content', 0))


def _nonnegative(value):
    return value is None or type(value) is int and 0 <= value < 2 ** 63


def put(conn, values):
    for key, raw in values.items():
        phase = KEYS[key]
        if isinstance(raw, str):
            value = json.loads(raw) if raw else {}
        else:
            value = raw if raw is not None else {}
        allowed = set(FIELDS[key]) | ({'config'} if phase == 'full' else {'phase_bytes'})
        if phase == 'basis':
            allowed.add('modes')
        if not isinstance(value, dict) or set(value) - allowed:
            raise ValueError('Unsupported content preparation checkpoint')
        owner = _owner_for(key)
        if not raw:
            owner.clear(conn, CHECKPOINTS[key])
            continue
        if phase == 'fit' and value.get('state') not in (None, 'ready', 'waiting', 'deferred'):
            raise ValueError('Unsupported content fit state')
        for field, field_value in value.items():
            if field_value is None:
                continue
            if field in ('at', 'attempted_at', 'since', 'next_attempt_at'):
                if type(field_value) not in (int, float) or not isfinite(field_value):
                    raise ValueError('Content checkpoint time must be finite')
            elif field in ('reason', 'input_fingerprint', 'state', 'config', 'modes', 'phase_bytes'):
                continue
            elif not _nonnegative(field_value):
                raise ValueError('Content checkpoint counter must be nonnegative')
        config, modes, phases = (value.get(field) for field in ('config', 'modes', 'phase_bytes'))
        if config is not None and (not isinstance(config, list) or len(config) != len(CONFIG)
                or any(item is not None and not isinstance(item, str) for item in config)):
            raise ValueError('Content configuration requires four scalar settings')
        if modes is not None and (not isinstance(modes, list) or len(modes) != len(MODES)
                or any(type(item) is not int or item <= 0 for item in modes[:2])
                or type(modes[2]) not in (int, float) or not 0 <= modes[2] <= 1):
            raise ValueError('Content checkpoint requires three valid mode parameters')
        if phases is not None:
            if (not isinstance(phases, dict) or set(phases) - set(PHASES)
                    or not all(map(_nonnegative, phases.values()))):
                raise ValueError('Unsupported content preparation memory phase')
            value['phase_bytes'] = {name: size for name, size in phases.items() if size is not None}
        value = {field: value for field, value in value.items() if value is not None}
        if phase == 'full':
            value.setdefault('at', None)
        owner.write(conn, CHECKPOINTS[key], value)
