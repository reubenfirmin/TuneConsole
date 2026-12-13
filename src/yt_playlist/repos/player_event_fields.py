"""Typed player observations and retained, unqueried event documents."""
import json

from yt_playlist.repos.state_document_files import PLAYBACK


FIELDS = {
    'capture_id': 'capture_id', 'state': 'playback_state', 'volume': 'volume',
    'paused': 'paused', 'muted': 'muted', 'tabMuted': 'tab_muted',
    'outputEnded': 'output_ended', 'rating_advance': 'rating_advance',
    'continuation': 'continuation', 'previous_status': 'previous_rating_status',
    'source': 'rating_source', 'album': 'is_album',
}
BOOLEANS = frozenset({'paused', 'muted', 'tab_muted', 'output_ended',
                      'rating_advance', 'continuation', 'is_album'})
COLUMNS = (*FIELDS.values(), 'rating_status')
SELECT = ','.join(COLUMNS)


def split(kind, document):
    """Separate fixed observations from request bodies and other retained details."""
    if not isinstance(document, dict):
        return {}, document
    details = dict(document)
    values = {column: details.pop(key) for key, column in FIELDS.items() if details.get(key) is not None}
    rating = 'rating' if kind == 'listen_start' else 'status'
    if details.get(rating) is not None:
        values['rating_status'] = details.pop(rating)
    for name in BOOLEANS & values.keys():
        if values[name] is not None and type(values[name]) not in (bool, int):
            raise ValueError(f'Player observation {name} must be a boolean')
        if values[name] not in (None, False, True):
            raise ValueError(f'Player observation {name} must be a boolean')
    return values, details


def publish_details(conn, identity, details):
    if details or not isinstance(details, dict):
        PLAYBACK.write(conn, f'event:{identity}', details)


def document(conn, row):
    """Materialize the raw-event document only for the event inspection API."""
    if row['kind'] == 'recommendation_sound':
        return [dict(seed) for seed in conn.execute(
            'SELECT position,recording_id,unresolved_key,reason FROM player_event_seeds '
            'WHERE event_id=? ORDER BY position', (row['id'],))]
    details = PLAYBACK.read(conn, f"event:{row['id']}")
    if details is None and PLAYBACK.reference(conn, f"event:{row['id']}") is not None:
        return None
    if details is not None and not isinstance(details, dict):
        return details
    result = dict(details or {})
    for key, column in FIELDS.items():
        if row[column] is not None:
            result[key] = bool(row[column]) if column in BOOLEANS else row[column]
    if row['rating_status'] is not None:
        result['rating' if row['kind'] == 'listen_start' else 'status'] = row['rating_status']
    return result


def encode_document(conn, row):
    value = document(conn, row)
    present = (value or row['kind'] == 'recommendation_sound'
               or PLAYBACK.reference(conn, f"event:{row['id']}") is not None)
    return json.dumps(value) if present else None
