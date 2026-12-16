"""Feedback SQL shared by rating and identity writers in their own transaction.

Each operation returns whether it changed a row. The complete repository writer
publishes one refresh after its other updates, including a batch of feedback.
"""
from . import recommendation_invalidation


def _writing(conn):
    if not conn.in_transaction:
        raise RuntimeError('Feedback changes require the caller transaction')


def write(conn, values, *, update=None, age=None):
    """Insert with a resolved subject, or change only the requested conflict fields."""
    _writing(conn)
    values = dict(values)
    fields = tuple(update) if update is not None else tuple(
        column for column in values if column not in ('surface', 'item_key', 'scope'))
    if 'recording_id' not in values:
        row = conn.execute('SELECT id FROM recordings WHERE identity_key=?', (values['item_key'],)).fetchone()
        values['recording_id'] = row[0] if row else None
    values.setdefault('target_type', 'artist' if values.get('artist_id') is not None
                      else 'recording' if values['recording_id'] is not None else 'legacy_unresolved')
    columns = ','.join(values)
    assignments = ','.join(f'{column}=excluded.{column}' for column in fields)
    changed = ' OR '.join(f'rec_feedback.{column} IS NOT excluded.{column}' for column in fields)
    if age == 'newer':
        changed = f'({changed}) AND excluded.created_at>=COALESCE(rec_feedback.created_at,0)'
    elif age == 'earlier':
        changed = f'({changed}) AND (rec_feedback.created_at IS NULL OR excluded.created_at<rec_feedback.created_at)'
    elif age is not None:
        raise ValueError('Unknown feedback age rule')
    return bool(conn.execute(f'INSERT INTO rec_feedback({columns}) VALUES ({",".join("?" for _ in values)}) '
        f'ON CONFLICT(surface,item_key,scope) DO UPDATE SET {assignments} WHERE {changed}', tuple(values.values())).rowcount)


def patch(conn, values, condition, params):
    """Change watched fields only when their values differ; condition is caller SQL."""
    _writing(conn)
    changed = ' OR '.join(f'{column} IS NOT ?' for column in values)
    return bool(conn.execute('UPDATE rec_feedback SET ' + ','.join(column + '=?' for column in values)
        + f' WHERE ({condition}) AND ({changed})', (*values.values(), *params, *values.values())).rowcount)


def delete(conn, condition, params):
    _writing(conn)
    return bool(conn.execute('DELETE FROM rec_feedback WHERE ' + condition, params).rowcount)


def publish(conn, changed):
    _writing(conn)
    if changed:
        recommendation_invalidation.queue_refresh(conn)
