"""Encode recommendation documents with shared large profile values."""
import json

from yt_playlist.core import json_cache


def encode_proposals(surface, value):
    if surface not in {'mode_bundles', 'fresh_pool'}:
        return json.dumps(value)
    return json_cache.encode(value, group_pools=surface == 'mode_bundles')
