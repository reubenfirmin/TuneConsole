"""Taste-panel status for the current likeness groups."""

from yt_playlist.rec import group_viz
from yt_playlist.repos import live_group_queries


def summary(store):
    """Compute both group view and progress payloads with one snapshot/ungrouped query."""
    if view is not _DEFAULT_VIEW:
        view_payload = view(store)
        pending = live_group_queries.ungrouped_count(store.conn)
        prepared_count = sum(group['size'] for group in view_payload['groups']) if view_payload else 0
    else:
        head = group_viz.prepared(store)
        pending = live_group_queries.ungrouped_count(store.conn)
        prepared_count = sum(group['size'] for group in head['groups']) if head else 0
        view_payload = (
            None if head is None else
            {**head, 'current': True, 'counts': {'known': prepared_count, 'unknown': pending}}
        )
    progress_payload = {
        'phase': 'ready' if view_payload else 'waiting',
        'prepared': prepared_count,
        'pending_recordings': pending,
        'sources': {},
    }
    return view_payload, progress_payload


def view(store):
    """Read the live partition; Home builds its mixes from current ranked pools."""
    head = group_viz.prepared(store)
    if head is None:
        return None
    pending = live_group_queries.ungrouped_count(store.conn)
    prepared_count = sum(group['size'] for group in head['groups'])
    return {**head, 'current': True, 'counts': {'known': prepared_count, 'unknown': pending}}


_DEFAULT_VIEW = view


def progress(store):
    return summary(store)[1]
