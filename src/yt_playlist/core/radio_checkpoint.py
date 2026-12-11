"""Decode the versioned Radio wire format without controller dependencies."""
import hashlib


def encoder_digest(model):
    """Compact content digest so checkpoints don't embed the full ~140 KiB encoder JSON."""
    if not isinstance(model, str) or not model:
        return model
    if model.startswith('sha256:') and len(model) == 71:
        return model
    return 'sha256:' + hashlib.sha256(model.encode('utf-8')).hexdigest()


def choice_key(choice):
    """Project the branch ID; menu attribution stays in the recovery document."""
    key = choice.get('id') if isinstance(choice, dict) else choice
    if key is not None and not isinstance(key, str):
        raise ValueError('Radio choice requires a text branch ID')
    return key


def project_choice(choice, key):
    """Apply the typed branch ID without discarding captured menu attribution."""
    return {**choice, 'id': key} if isinstance(choice, dict) else key


def normalize(state):
    state = dict(state)
    if state.get('version') != 2:
        raise ValueError('Unsupported radio checkpoint version')
    state['stopped'] = state['phase'] in {'stopping', 'stopped'}
    state['halted'] = state['phase'] == 'conflict'
    return state
