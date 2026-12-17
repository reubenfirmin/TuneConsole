"""Keep explicit experiment decisions and their captured evidence together."""
import json
import math

from yt_playlist.repos.state_document_files import TASTE


KEY = 'ppr_experiment_decisions'
HISTORY = 'experiment_decision_history'
KEYS = frozenset({KEY})
LIMIT = 200


def read_document(conn, key, default=None):
    value = TASTE.read(conn, HISTORY)
    return value if value is not None else default


def get(conn, key, default=None):
    value = TASTE.read(conn, HISTORY)
    return json.dumps(value, separators=(',', ':'), allow_nan=False) if value is not None else default


def records(conn):
    return list(TASTE.read(conn, HISTORY) or ())


def save(conn, values):
    if values:
        TASTE.write(conn, HISTORY, values)
    else:
        TASTE.clear(conn, HISTORY)


def put(conn, values):
    current = records(conn)
    raw = values[KEY]
    if isinstance(raw, list):
        value = raw
    elif raw:
        value = json.loads(raw)
    else:
        value = []
    if not isinstance(value, list) or len(value) > LIMIT:
        raise ValueError('Experiment decisions require at most 200 ordered records')
    if value == current:
        return
    if len(value) != min(LIMIT, len(current) + 1) or value[:-1] != current[-(LIMIT - 1):]:
        raise ValueError('Published experiment decisions cannot be rewritten')
    item = value[-1]
    if (not isinstance(item, dict) or set(item) != {'decision', 'cohort', 'reason', 'at', 'share', 'basis', 'live_evidence'}
            or item['decision'] not in ('promote', 'retire', 'diversity')
            or not isinstance(item['cohort'], str) or len(item['cohort']) > 100
            or not isinstance(item['reason'], str) or not 1 <= len(item['reason'].strip()) <= 2000
            or type(item['at']) not in (int, float) or not math.isfinite(item['at'])
            or type(item['share']) not in (int, float) or not 0 <= item['share'] <= 1
            or item['decision'] != {0: 'retire', 1: 'promote'}.get(item['share'], 'diversity')
            or not isinstance(item['basis'], str)
            or not isinstance(item['live_evidence'], dict) or set(item['live_evidence']) != {'ppr', 'cosine'}):
        raise ValueError('Unsupported experiment decision')
    save(conn, value)
