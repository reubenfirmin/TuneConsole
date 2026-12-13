"""Ordered playlist backup references owned by an action."""
import json
from yt_playlist.repos import collection_recovery_epoch
from yt_playlist.repos.state_document_files import ACTION_BACKUPS


def records(conn, action):
    return [dict(item, action_id=action) for item in ACTION_BACKUPS.read(conn, f'action:{action}') or []]


def append(conn, action, position, reference, retained):
    filename, digest, size, availability = reference
    valid_file = (isinstance(retained, str) and bool(retained) and isinstance(digest, str)
                  and len(digest) == 64 and all(char in '0123456789abcdef' for char in digest)
                  and type(size) is int and size > 0)
    if (type(position) is not int or position < 0 or not isinstance(filename, str) or not filename
            or not (availability == 'verified' and valid_file
                    or availability == 'missing_historical' and retained is digest is None and size is None)):
        raise ValueError('Invalid action backup reference')
    items = records(conn, action)
    if any(item['position'] == position or item['filename'] == filename for item in items):
        raise ValueError('Action already owns this backup position or filename')
    items.append(dict(action_id=action, position=position, filename=filename,
                      retained_filename=retained, digest=digest, bytes=size, availability=availability))
    if not conn.execute('SELECT 1 FROM actions WHERE id=?', (action,)).fetchone():
        raise ValueError('Action backup requires an existing action')
    ACTION_BACKUPS.write(conn, f'action:{action}', json.loads(encode(items)))
    collection_recovery_epoch.changed(conn)


def encode(items):
    return json.dumps([{key: value for key, value in dict(item).items() if key != 'action_id'}
                       for item in sorted(items, key=lambda item: item['position'])])


def relocate(conn, action, position, filename):
    items = records(conn, action)
    item = next((item for item in items if item['position'] == position), None)
    if item is None:
        raise ValueError('Missing retained action backup')
    if item['retained_filename'] != filename:
        item['retained_filename'] = filename
        ACTION_BACKUPS.write(conn, f'action:{action}', json.loads(encode(items)))
        collection_recovery_epoch.changed(conn)


def clear(conn, action):
    ACTION_BACKUPS.clear(conn, f'action:{action}')
