"""Capture and restore immutable listening context without depending on its consumers."""
import base64
import numpy as np

from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core.choice_checkpoints import CORRECTION_CONTRACT, MAX_CORRECTION_BYTES, checkpoint


def correction_context(context):
    """Correction timing; offered descriptors and decision receipts live in menus."""
    result = {key: context[key] for key in ('at', 'precision') if key in context}
    if len(canonical(result)) > MAX_CORRECTION_BYTES:
        raise ValueError('Choice timing exceeds the correction context budget')
    return result


def component_ids(context):
    identities = set()
    def collect(value):
        if isinstance(value, dict):
            if set(value) == {'$artifact'}:
                identities.add(value['$artifact'])
            else:
                for item in value.values():
                    collect(item)
    collect(context)
    return identities


def _decode_value(value):
    if isinstance(value, dict) and set(value) == {'$f32', 'shape'}:
        raw = base64.b64decode(value['$f32'])
        return np.frombuffer(raw, dtype='<f4').reshape(value['shape']).tolist()
    # XXX: legacy JSON float-matrix artifact reader (#2629)
    return value


def resolve_context(context, components):
    """Restore only references in the original manifest, from verified captured bytes."""

    def restore(value):
        if isinstance(value, dict):
            if set(value) == {'$artifact'}:
                captured = components.get(value['$artifact'])
                if captured is None:
                    raise ValueError('Listening model component is no longer retained')
                return _decode_value(captured)
            if set(value) == {'$f32', 'shape'}:
                return _decode_value(value)
            return {key: restore(item) for key, item in value.items()}
        # XXX: legacy JSON float-matrix artifact reader (#2629)
        return value
    return restore(context)
