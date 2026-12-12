"""File bodies for the listener, prepared Home, commands and retained history.

The existing collection receipt owns each immutable file. Replacing its receipt
in the caller's transaction preserves rollback and pinned SQL readers; no JSON
or file contents are stored in SQLite.
"""
from dataclasses import dataclass
import hashlib
import json

from yt_playlist.core import fao, file_paths
from yt_playlist.core.db_revisions import keyed_reads
from yt_playlist.core.document_paths import record_id, record_path

MAX_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True)
class Owner:
    domain: str
    names: tuple[str, ...] = ()

    def directory(self, conn):
        return file_paths.directory(conn, self.domain)

    def available(self, conn):
        return conn.execute("SELECT 1 FROM sqlite_schema WHERE name='collection_file_writes'").fetchone() is not None

    def references(self, conn):
        for identity, in conn.execute("SELECT file_address FROM collection_file_writes "
                                      "WHERE kind=? AND file_status='ready'", (self.domain,)):
            yield record_path(self.directory(conn), identity)

    def _name(self, name):
        if name not in self.names and not (self.domain == 'choice-contexts'
                and isinstance(name, str) and name.startswith('choice_context:')):
            raise ValueError('Unknown document owner')

    def reference(self, conn, name):
        self._name(name)
        # file_address is already indexed with kind. Each owner has one current
        # receipt; obsolete files remain available to older WAL readers.
        with keyed_reads(conn, 'collection_file_writes', (name,),
                         column='owner_id'):
            return conn.execute('SELECT file_address,content_digest,byte_size FROM collection_file_writes '
                                "WHERE kind=? AND owner_id=? AND file_status='ready' ORDER BY id DESC LIMIT 1",
                                (self.domain, name)).fetchone()

    def read(self, conn, name):
        reference = self.reference(conn, name)
        if reference is None:
            return None
        identity, digest, size = reference
        encoded = fao.read(record_path(self.directory(conn), identity), max_bytes=MAX_BYTES, digest=digest).bytes
        if len(encoded) != size:
            raise fao.CorruptFile('Document differs from its receipt')
        value = json.loads(encoded)
        if not isinstance(value, dict) or set(value) != {'owner', 'document'} or value['owner'] != name:
            raise fao.CorruptFile('Document has a different owner')
        return value['document']

    def write(self, conn, name, value):
        self._name(name)
        if not conn.in_transaction:
            raise RuntimeError('Document publication requires the outer transaction')
        encoded = json.dumps({'owner': name, 'document': value}, ensure_ascii=False,
                             separators=(',', ':'), allow_nan=False).encode()
        if len(encoded) > MAX_BYTES:
            raise fao.FileBudgetExceeded('Document exceeds its file byte budget')
        digest = hashlib.sha256(encoded).hexdigest()
        previous = self.reference(conn, name)
        if previous is not None and previous[1] == digest and previous[2] == len(encoded):
            return previous[0]
        identity = conn.execute('INSERT INTO collection_file_writes '
            '(kind,owner_id,content_digest,byte_size,file_status) VALUES (?,?,?,?,\'ready\')',
            (self.domain, name, digest, len(encoded))).lastrowid
        path = record_path(self.directory(conn), identity)
        # Keep the staged inode leased until SQL has its reference. A failed
        # file write must not retire the previous receipt, even if caught.
        try:
            with fao.prepare(path, fao.Content(encoded, max_bytes=MAX_BYTES)) as prepared:
                prepared.publish()
                if fao.read(path, max_bytes=MAX_BYTES, digest=digest).bytes != encoded:
                    raise fao.CorruptFile('Document publication was incomplete')
                conn.execute('DELETE FROM collection_file_writes WHERE kind=? AND owner_id=? AND id<>?',
                             (self.domain, name, identity))
        except BaseException:
            conn.execute('DELETE FROM collection_file_writes WHERE id=?', (identity,))
            raise
        return identity

    def clear(self, conn, name):
        self._name(name)
        conn.execute('DELETE FROM collection_file_writes WHERE kind=? AND owner_id=?', (self.domain, name))


LISTENER = Owner('listener-model', ('permanent', 'replay', 'choice-support'))
PATTERNS = Owner('listening-patterns', ('current',))
HOME = Owner('home-prepared', ('taste-summary', 'offer-window', 'vibe-session'))
HISTORY = Owner('migration-history', ('previous', 'shared-policy-repair'))
CONTEXTS = Owner('choice-contexts')
COMMANDS = Owner('commands', ('definitions',))
PREPARATION = Owner('recommendation-preparation', ('content_preparation_full', 'home_genre_request', 'home_genre_reset'))
OWNERS = {owner.domain: owner for owner in (LISTENER, PATTERNS, HOME, HISTORY, CONTEXTS, COMMANDS, PREPARATION)}


def required(conn, domain, path):
    identity = record_id(path)
    return identity is None or conn.execute('SELECT 1 FROM collection_file_writes '
        "WHERE kind=? AND file_address=? AND file_status='ready'", (domain, identity)).fetchone() is not None
