"""Taste-panel status for the current likeness groups."""

from yt_playlist.rec import group_viz
from yt_playlist.repos import live_group_queries


def view(store):
    """Read the live partition; Home builds its mixes from current ranked pools."""
    head = group_viz.prepared(store)
    if head is None:
        return None
    return {**head, 'current': True,
            'counts': {'known': sum(group['size'] for group in head['groups']),
                       'unknown': live_group_queries.ungrouped_count(store.conn)}}


def progress(store):
    head = group_viz.prepared(store)
    return {'phase': 'ready' if head else 'waiting',
            'prepared': sum(group['size'] for group in head['groups']) if head else 0,
            'pending_recordings': live_group_queries.ungrouped_count(store.conn),
            'sources': {}}
