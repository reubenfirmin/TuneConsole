"""Convert retained inputs before the current readers first see them."""
import hashlib
import json
from uuid import uuid4

from yt_playlist.core import collection_recovery
from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos import collection_documents
from yt_playlist.repos.state_document_files import PREPARATION
from yt_playlist.util.matching import recording_title
from .collection_file_layout import read_old
from .retained_weights import correct_weights

NAME = 'runtime_cutover'


def upgrade_draft(state):
    """Preserve the drawn tracks, order, pins and any additional saved metadata."""
    state.pop('mix_version', None)
    state['pool'] = [c for c in state.get('pool') or [] if c.get('source') != 'mine']
    for candidate in state['pool']:
        candidate.setdefault('cluster_genre', '')
    for key, default in (('phase', None), ('pending', []), ('done_inputs', []),
                         ('prev', []), ('building', False), ('build_error', None), ('own_facts', {}),
                         ('saved_playlist_id', None), ('own_facts_left', 0), ('own_facts_done', 0),
                         ('familiarity_pct', 50), ('other_limit', 44), ('other_cap', 4), ('untagged', {})):
        state.setdefault(key, default)
    state.setdefault('stats', {}).setdefault('short', {})
    for party in ('mine', 'theirs'):
        targets = state.setdefault('targets', {}).setdefault(party, {})
        for axis in state.setdefault('axes', {}).setdefault(party, []):
            axis.setdefault('target', targets.get(axis.get('key')))
            axis.setdefault('share', 0.)


def _drafts(conn):
    for owner, filename, digest, size in conn.execute(
            'SELECT draft_id,recovery_filename,recovery_digest,recovery_bytes '
            'FROM road_trip_recipes WHERE draft_id IS NOT NULL').fetchall():
        state = read_old(filename, digest, size, kind='road-trip-draft', owner=owner)
        upgrade_draft(state)
        state['revision'] = uuid4().hex
        reference = collection_documents.publish(conn, 'road-trip-draft', owner, state)
        if collection_recovery.read(*reference, kind='road-trip-draft', owner=owner) != state:
            raise MigrationError('Road Trip draft conversion failed')
        conn.execute('UPDATE road_trip_recipes SET draft_revision=?,recovery_filename=?,recovery_digest=?,'
                     'recovery_bytes=? WHERE draft_id=?', (state['revision'], *reference, owner))


def _descriptions(conn):
    pending = dict(conn.execute("SELECT legacy_identity,id FROM album_description_requests "
                                "WHERE resolution_status='legacy_unresolved' AND status='ready'"))
    if not pending:
        return
    matches = {}
    for album, artist, title in conn.execute('SELECT coalesce(canonical_album_id,id),artist,title FROM albums'):
        fields = [recording_title(artist), recording_title(title)]
        if not all(fields):
            continue
        key = hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()
        if key in pending:
            matches.setdefault(key, set()).add(album)
    # A fingerprint shared by distinct editions cannot establish ownership.
    # Keep those original requests and their accounting intact.
    guard = conn.execute("SELECT sql FROM sqlite_schema WHERE name='album_description_owner_immutable'").fetchone()[0]
    conn.execute('DROP TRIGGER album_description_owner_immutable')
    for key, albums in matches.items():
        if len(albums) == 1:
            conn.execute("""UPDATE album_description_requests SET album_id=?,resolution_status='resolved',
                prompt_key='historical',attempt_count=0,legacy_identity=NULL WHERE id=?""",
                (next(iter(albums)), pending[key]))
    conn.execute(guard)


def _preparation(conn):
    for key in ('home_genre_request', 'content_preparation_full'):
        row = conn.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        if row is None:
            continue
        value = json.loads(row[0])
        name = key
        if key == 'home_genre_request':
            if value.pop('suspended_by_vibe', False):
                value['held_by_vibe'] = True
            value.setdefault('updated_at', None)
            if 'epoch' not in value:
                name = 'home_genre_reset'
        elif value.get('config') is not None:
            value['config'] = value['config'][:4]
        PREPARATION.write(conn, name, value)
        if PREPARATION.read(conn, name) != value:
            raise MigrationError('Incomplete preparation state conversion')
        conn.execute('DELETE FROM settings WHERE key=?', (key,))


def install(conn, context):
    _preparation(conn)
    _descriptions(conn)
    correct_weights(conn)
    _drafts(conn)


def validate(conn):
    if conn.execute("SELECT 1 FROM settings WHERE key IN ('content_preparation_full','home_genre_request')").fetchone():
        raise MigrationError('Superseded preparation state remains')
