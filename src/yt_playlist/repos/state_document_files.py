"""File bodies for the listener, prepared Home, commands and retained history.

The existing collection receipt owns each immutable file. Replacing its receipt
in the caller's transaction preserves rollback and pinned SQL readers; no JSON
or file contents are stored in SQLite.
"""
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import os
from yt_playlist.core import sqlite as sqlite3
import threading

from yt_playlist.core import fao, file_pack, file_paths
from yt_playlist.core.db_revisions import keyed_reads
from yt_playlist.core.file_paths import document_record_id as record_id, document_record_path as record_path
from yt_playlist.repos.collection_file_writes import validate_receipt

MAX_BYTES = 16 * 1024 * 1024
_ENCODED_CACHE_LOCK = threading.Lock()
_ENCODED_CACHE: OrderedDict[tuple, bytes] = OrderedDict()
_ENCODED_CACHE_MAX = 64


@dataclass(frozen=True)
class Owner:
    domain: str
    names: tuple[str, ...] = ()
    prefixes: tuple[str, ...] = ()
    extra_names: tuple[str, ...] = ()
    max_bytes: int = MAX_BYTES

    def directory(self, conn):
        return file_paths.directory(conn, self.domain)

    def available(self, conn):
        return conn.execute("SELECT 1 FROM sqlite_schema WHERE name='collection_file_writes'").fetchone() is not None

    def references(self, conn):
        try:
            rows = conn.execute(
                "SELECT DISTINCT COALESCE(pack_file_id, file_address) FROM collection_file_writes "
                "WHERE kind=? AND file_status='ready'", (self.domain,))
        except sqlite3.OperationalError as exc:
            if 'pack_file_id' not in str(exc):
                raise
            rows = conn.execute(
                "SELECT file_address FROM collection_file_writes "
                "WHERE kind=? AND file_status='ready'", (self.domain,))
        for identity, in rows:
            yield record_path(self.directory(conn), identity)

    def _name(self, name):
        if (name not in self.names and name not in self.extra_names
                and not (isinstance(name, str) and self.prefixes and name.startswith(self.prefixes))):
            raise ValueError('Unknown document owner')

    def reference(self, conn, name):
        self._name(name)
        # file_address is already indexed with kind. Each owner has one current
        # receipt; obsolete files remain available to older WAL readers.
        with keyed_reads(conn, 'collection_file_writes', (name,),
                         column='owner_id'):
            try:
                return conn.execute(
                    'SELECT file_address,content_digest,byte_size,pack_file_id,pack_offset,pack_length '
                    'FROM collection_file_writes '
                    "WHERE kind=? AND owner_id=? AND file_status='ready' ORDER BY id DESC LIMIT 1",
                    (self.domain, name)).fetchone()
            except sqlite3.OperationalError as exc:
                if 'pack_file_id' not in str(exc):
                    raise
                return conn.execute(
                    'SELECT file_address,content_digest,byte_size FROM collection_file_writes '
                    "WHERE kind=? AND owner_id=? AND file_status='ready' ORDER BY id DESC LIMIT 1",
                    (self.domain, name)).fetchone()

    def read(self, conn, name):
        return self.read_reference(conn, name, self.reference(conn, name))

    def read_reference(self, conn, name, reference):
        """Read the immutable receipt selected with a domain row's SQL facts."""
        self._name(name)
        if reference is None:
            return None
        identity, digest, size = reference[:3]
        pack_file_id = reference[3] if len(reference) >= 6 else None
        if pack_file_id is not None:
            pack_path = record_path(self.directory(conn), pack_file_id)
            encoded = file_pack.read_slice(
                pack_path, reference[4], reference[5], digest=digest, max_bytes=self.max_bytes,
            )
            return _decode_document(encoded, size, name)
        path = record_path(self.directory(conn), identity)
        cache_key = None
        encoded = None
        try:
            st = os.stat(path)
            cache_key = (self.domain, str(path), digest, size, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            with _ENCODED_CACHE_LOCK:
                encoded = _ENCODED_CACHE.get(cache_key)
                if encoded is not None:
                    _ENCODED_CACHE.move_to_end(cache_key)
        except OSError:
            cache_key = None
        if encoded is None:
            encoded = fao.read(path, max_bytes=self.max_bytes, digest=digest).bytes
            if len(encoded) != size:
                raise fao.CorruptFile('Document differs from its receipt')
            if cache_key is not None:
                with _ENCODED_CACHE_LOCK:
                    _ENCODED_CACHE[cache_key] = encoded
                    _ENCODED_CACHE.move_to_end(cache_key)
                    while len(_ENCODED_CACHE) > _ENCODED_CACHE_MAX:
                        _ENCODED_CACHE.popitem(last=False)
        return _decode_document(encoded, size, name)

    def encode(self, name, value):
        self._name(name)
        encoded = json.dumps({'owner': name, 'document': value}, ensure_ascii=False,
                             separators=(',', ':'), allow_nan=False).encode()
        if len(encoded) > self.max_bytes:
            raise fao.FileBudgetExceeded('Document exceeds its file byte budget')
        validate_receipt(self.domain, name, len(encoded))
        return encoded, hashlib.sha256(encoded).hexdigest(), len(encoded)

    def reserve(self, conn, name, digest, size):
        self._name(name)
        if not conn.in_transaction:
            raise RuntimeError('Document reservation requires an outer transaction')
        validate_receipt(self.domain, name, size)
        identity = conn.execute(
            'INSERT INTO collection_file_writes '
            "(kind,owner_id,content_digest,byte_size,file_status) VALUES (?,?,?,?,'pending')",
            (self.domain, name, digest, size),
        ).lastrowid
        return identity, record_path(self.directory(conn), identity)

    def write_reserved(self, path, encoded, digest):
        with fao.prepare(path, fao.Content(encoded, max_bytes=self.max_bytes, digest=digest)) as prepared:
            prepared.publish()

    def commit_reserved(self, conn, name, identity, digest, size):
        self._name(name)
        if not conn.in_transaction:
            raise RuntimeError('Document publication requires the outer transaction')
        changed = conn.execute(
            "UPDATE collection_file_writes SET file_status='ready' "
            "WHERE id=? AND kind=? AND owner_id=? AND content_digest=? AND byte_size=? AND file_status='pending'",
            (identity, self.domain, name, digest, size),
        ).rowcount
        if changed != 1:
            raise ValueError('Document reservation changed before completion')
        conn.execute('DELETE FROM collection_file_writes WHERE kind=? AND owner_id=? AND id<>?',
                     (self.domain, name, identity))
        return identity

    def discard_reserved(self, conn, identity):
        if identity is None:
            return
        conn.execute(
            "DELETE FROM collection_file_writes WHERE id=? AND kind=? AND file_status='pending'",
            (identity, self.domain),
        )

    def write(self, conn, name, value):
        if not conn.in_transaction:
            raise RuntimeError('Document publication requires the outer transaction')
        encoded, digest, size = self.encode(name, value)
        previous = self.reference(conn, name)
        if previous is not None and previous[1] == digest and previous[2] == size:
            return previous[0]
        identity = conn.execute('INSERT INTO collection_file_writes '
            '(kind,owner_id,content_digest,byte_size,file_status) VALUES (?,?,?,?,\'ready\')',
            (self.domain, name, digest, size)).lastrowid
        path = record_path(self.directory(conn), identity)
        # Keep the staged inode leased until SQL has its reference. A failed
        # file write must not retire the previous receipt, even if caught.
        try:
            self.write_reserved(path, encoded, digest)
            conn.execute('DELETE FROM collection_file_writes WHERE kind=? AND owner_id=? AND id<>?',
                         (self.domain, name, identity))
        except BaseException:
            conn.execute('DELETE FROM collection_file_writes WHERE id=?', (identity,))
            raise
        return identity

    def clear(self, conn, name):
        self._name(name)
        conn.execute('DELETE FROM collection_file_writes WHERE kind=? AND owner_id=?', (self.domain, name))

    def entries(self, conn, prefix):
        try:
            rows = conn.execute(
                'SELECT owner_id,file_address,content_digest,byte_size,pack_file_id,pack_offset,pack_length '
                'FROM collection_file_writes '
                "WHERE kind=? AND file_status='ready' AND substr(owner_id,1,?)=? "
                'ORDER BY owner_id, id DESC',
                (self.domain, len(prefix), prefix),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if 'pack_file_id' not in str(exc):
                raise
            rows = conn.execute(
                'SELECT owner_id,file_address,content_digest,byte_size '
                'FROM collection_file_writes '
                "WHERE kind=? AND file_status='ready' AND substr(owner_id,1,?)=? "
                'ORDER BY owner_id, id DESC',
                (self.domain, len(prefix), prefix),
            ).fetchall()
        result = []
        seen = set()
        for row in rows:
            name = row[0]
            if name in seen:
                continue
            seen.add(name)
            result.append((name, self.read_reference(conn, name, tuple(row[1:]))))
        return result


LISTENER = Owner('listener-model', ('permanent', 'replay', 'choice-support'))
PATTERNS = Owner('listening-patterns', ('current',))
HOME = Owner('home-prepared', ('taste-summary', 'offer-window', 'vibe-session', 'tuning-session'),
    extra_names=('home_mix_vibe', 'home_mix_tuning_updated_at', 'home_mix_vibe_updated_at',
                 'home_revisit_cursor', 'artist_start_music_draft'))
HISTORY = Owner('migration-history', ('previous', 'shared-policy-repair'))
CONTEXTS = Owner('choice-contexts', prefixes=('choice_context:',))
COMMANDS = Owner('commands', ('definitions',))
PREPARATION = Owner('recommendation-preparation', ('content_preparation_full', 'home_genre_request', 'home_genre_reset',
    'album_menu_tuning', 'album_menu_refresh', 'home_vibe_request', 'vibe-readiness:current', 'choice_window:albums',
    'choice_window:mixes', 'choice_window:radio', 'group_descriptions'),
    prefixes=('clicked:', 'unresolved:', 'prepared_home:', 'prepared_listening:', 'prepared_report:'),
    extra_names=('content_fit_version',))
CHOICES = Owner('choice-learning', ('choice_bandit', 'group_choice_bandit', 'choice_interests', 'sequence',
                                   'header:choice_bandit', 'header:choice_interests', 'header:group_choice_bandit'),
                max_bytes=32 * 1024 * 1024 + 4096)
TV = Owner('tv-state', ('pool', 'artwork', 'visuals', 'draw', 'continuations', 'tuning'), prefixes=('appends:',))
ANNOTATIONS = Owner('audio-annotations', prefixes=('annotation:',))
SPOTIFY = Owner('spotify-records', ('spotify_import_report', 'spotify_import_current'),
                prefixes=('spotify_import_record:', 'spotify_transfer_record:', 'spotify_history_source:'))
WORKERS = Owner('worker-documents', ('catalog_artist_identity_sweep', 'catalog_relationship_groom_v1',
    'catalog_provider_work_sweep', 'catalog_youtube_credits_sweep', 'catalog_duplicate_dedupe_sweep',
    'graph_groom_cursor', 'group_worker_progress',
    'metadata_expiry_checkpoint', 'daily_model_schedule', 'taste_mode_maintenance', 'tv_preparation',
    'content_preparation_basis', 'content_preparation_fit', 'recording_rank_progress'),
    prefixes=('cleanup:', 'association-plan:'),
    extra_names=('enrich_active_run_id', 'enrich_caught_up_at', 'graph_initial_sweep_complete'))
MODEL_STATE = Owner('content-model-state', ('recording_model_state', 'artist_model_state'))
SYNC = Owner('sync-progress', ('library_sync_attempt', 'library_sync_resources'), prefixes=('account:', 'scope:'),
    extra_names=('history_progress', 'bridge_paired'))
FIT = Owner('acousticbrainz-fit', ('current',))
REDIRECTS = Owner(
    'catalog-redirects',
    prefixes=(
        'artist:',
        'recording:',
        'credit-observation:',
        'relationships:',
        'association-events:',
        'metadata-events:',
    ),
    extra_names=('relationship_revision',),
)
TASTE = Owner('taste-controls', ('taste_saved_checkpoint', 'taste_saved_comparison'),
    extra_names=('experiment_decision_history', 'taste_session_weights_v1', 'rec_selection_paused'))
ACTION_BACKUPS = Owner('action-backup-inventories', prefixes=('action:',))
PLAYLIST_UNDO = Owner('playlist-undo', prefixes=('playlist:',))
MODEL_RUNS = Owner('model-run-artifacts', prefixes=('result:', 'forecast:', 'restore:'), max_bytes=256 * 1024 * 1024)
RECIPES = Owner('recipe-selections', prefixes=('facets:', 'road-trip:', 'draft:'))
LOCAL = Owner('local-library-state', ('local_music', 'local_music_scan_checkpoint'), prefixes=('file:',),
    extra_names=('local_filename_formats',))
PROVIDERS = Owner('provider-documents', prefixes=('similar:', 'note:', 'share:', 'description:'))
PLAYBACK = Owner(
    'playback-documents',
    ('radio-seed-reference', 'choice-playback-pending'),
    prefixes=('album:', 'first-sounds:', 'steering:', 'event:', 'mirror-baseline:', 'mirror-attempt:'),
    extra_names=('radio_used_seed_menu',),
)
OWNERS = {owner.domain: owner for owner in (
    LISTENER, PATTERNS, HOME, HISTORY, CONTEXTS, COMMANDS, PREPARATION, CHOICES, TV, ANNOTATIONS, SPOTIFY,
    WORKERS, MODEL_STATE, SYNC, FIT, REDIRECTS, TASTE, ACTION_BACKUPS, PLAYLIST_UNDO, MODEL_RUNS, RECIPES, LOCAL, PROVIDERS, PLAYBACK)}


def _decode_document(encoded, size, name):
    if len(encoded) != size:
        raise fao.CorruptFile('Document differs from its receipt')
    value = json.loads(encoded)
    if not isinstance(value, dict) or set(value) != {'owner', 'document'} or value['owner'] != name:
        raise fao.CorruptFile('Document has a different owner')
    return value['document']


def required(conn, domain, path):
    identity = record_id(path)
    if identity is None:
        return True
    try:
        return conn.execute(
            "SELECT 1 FROM collection_file_writes WHERE kind=? AND file_status='ready' "
            'AND ((file_address=? AND pack_file_id IS NULL) OR pack_file_id=?) LIMIT 1',
            (domain, identity, identity)).fetchone() is not None
    except sqlite3.OperationalError as exc:
        if 'pack_file_id' not in str(exc):
            raise
        return conn.execute(
            "SELECT 1 FROM collection_file_writes WHERE kind=? AND file_address=? AND file_status='ready'",
            (domain, identity)).fetchone() is not None
