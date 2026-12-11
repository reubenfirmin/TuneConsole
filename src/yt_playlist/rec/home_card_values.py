"""Identity of a displayed Home choice, independent of acquisition and assembly."""
import hashlib
import json


def experiment_id(proto):
    choice = {'lane': proto['lane'], 'label': proto.get('label'), 'note': proto.get('note'),
              'genres': sorted(set(proto.get('genres') or []))}
    if proto.get('group_id'):
        # Two likeness groups can share the same displayed genre mix. Their
        # visible choices still need distinct IDs on one Home board.
        choice['group_id'] = proto['group_id']
    return hashlib.sha256(json.dumps(choice, sort_keys=True).encode()).hexdigest()[:24]
