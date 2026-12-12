"""Persistence for the dated listener replay, its last publication and choice input."""
import json

from yt_playlist.core.rec_model_policy import CHOICE_SUPPORT_SURFACE, PERMANENT_SURFACE, PERMANENT_WORK
from yt_playlist.repos.state_document_files import LISTENER


SURFACES = (PERMANENT_SURFACE, PERMANENT_WORK, CHOICE_SUPPORT_SURFACE)
FILES = dict(zip(SURFACES, LISTENER.names, strict=True))


def encoded(conn, surface):
    value = LISTENER.read(conn, FILES[surface])
    return json.dumps(value['payload'], allow_nan=False) if value is not None else None


def present(conn, surface):
    return LISTENER.reference(conn, FILES[surface]) is not None


def write(conn, surface, raw, now):
    value = json.loads(raw)
    if surface not in SURFACES or not isinstance(value, dict):
        raise ValueError('Invalid listener model document')
    LISTENER.write(conn, FILES[surface], {'payload': value, 'updated_at': now})
