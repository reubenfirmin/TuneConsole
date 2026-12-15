"""Runtime metadata files selected by SQL receipts."""
import hashlib
import json
from contextlib import contextmanager, ExitStack
from pathlib import Path

from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.core import fao, file_pack, file_paths
from yt_playlist.core.file_collection import collector, retained_reader
from yt_playlist.core.native_metadata_policy import source_key as native_source_key
from yt_playlist.repos import metadata_file_writes, runtime_metadata_choices as choices
from yt_playlist.core import metadata_file_contract as contract

MAX_BYTES = contract.MAX_BYTES


def root_for_database(path, memory_key):
    return file_paths.root_for_database(path, memory_key, 'metadata-runtime')


def directory(conn):
    return file_paths.directory(conn, 'metadata-runtime')


def publish(conn, kind, owner, revision, data):
    """Use the same reservation and publication as detached controller writes."""
    if not conn.in_transaction:
        raise RuntimeError('Runtime metadata publication requires a writer transaction')
    port = RuntimeMetadataFiles(directory(conn))
    record = contract.describe(kind, owner, revision, data)
    previous = metadata_file_writes.reference(conn, kind, owner, revision)
    if previous:
        if previous[1:3] != (record['digest'], record['size']):
            raise ValueError('Runtime metadata revision cannot change its content')
        port.read(kind, owner, revision, reference=previous)
        return contract.record_path(port.root, previous[0])
    record['file_id'] = metadata_file_writes.reserve(conn, record)
    with port.write_reserved([record]):
        metadata_file_writes.complete(conn, record, kind=kind, owner=owner, revision=revision)
    return contract.record_path(port.root, record['file_id'])


class RuntimeMetadataFiles:
    """Read and publish metadata selected by explicit SQL identities and revisions."""

    def __init__(self, root):
        self.root = Path(root)

    def retained(self):
        return retained_reader(self.root)

    describe = staticmethod(contract.describe)

    @contextmanager
    def write_reserved(self, records):
        with ExitStack() as retained:
            for record in records:
                encoded = contract.encode(record['kind'], record['owner'], record['revision'], record['data'])
                if len(encoded) != record['size'] or hashlib.sha256(encoded).hexdigest() != record['digest']:
                    raise ValueError('Runtime metadata document changed after reservation')
                pending = retained.enter_context(fao.prepare(contract.record_path(self.root, record['file_id']),
                    fao.Content(encoded, max_bytes=MAX_BYTES)))
                pending.publish()
            yield

    def read(self, kind, owner, revision, *, missing=False, reference=None):
        return read_at(self.root, kind, owner, revision, missing=missing, reference=reference)

    def collecting(self):
        return collector(self.root)

    def delete_reserved(self, identities):
        return sum(fao.delete(contract.record_path(self.root, identity), missing_ok=True) for identity in identities)

    def delete_expired_or_missing_reserved(self, identities, cutoff):
        deleted = 0
        removable = []
        for identity in identities:
            path = contract.record_path(self.root, identity)
            try:
                st = path.stat()
            except FileNotFoundError:
                removable.append(identity)
                continue
            if st.st_mtime > cutoff:
                continue
            try:
                info = fao.read(path).info
            except FileNotFoundError:
                removable.append(identity)
                continue
            if info.mtime_ns / 1e9 > cutoff:
                continue
            try:
                if fao.delete(path, expected=info.identity, missing_ok=True):
                    deleted += 1
                    removable.append(identity)
                elif not path.exists():
                    removable.append(identity)
            except fao.FileChanged:
                continue
        return deleted, removable


def read(conn, kind, owner, revision, *, missing=False, max_bytes=MAX_BYTES):
    return read_at(directory(conn), kind, owner, revision, missing=missing, max_bytes=max_bytes,
                   reference=metadata_file_writes.reference(conn, kind, owner, revision))


def reference_path(conn, kind, owner, revision):
    reference = metadata_file_writes.reference(conn, kind, owner, revision)
    if not reference:
        raise ValueError('Missing runtime metadata file receipt')
    return contract.record_path(directory(conn), reference[0])


def read_at(root, kind, owner, revision, *, missing=False, max_bytes=MAX_BYTES, reference=None):
    """Read a SQL-selected document using an injected directory and primary keys."""
    if reference is None:
        if missing:
            return None
        raise ValueError('Missing runtime metadata file receipt')
    limit = min(max_bytes, MAX_BYTES)
    identity, digest, size = reference[:3]
    pack_file_id = reference[3] if len(reference) >= 6 else None
    if type(size) is not int or not 0 < size <= limit:
        raise WorkBudgetExceeded('Runtime metadata document exceeds its byte budget')
    if pack_file_id is not None:
        pack_offset, pack_length = reference[4], reference[5]
        path = contract.record_path(root, pack_file_id)
        try:
            encoded = file_pack.read_slice(path, pack_offset, pack_length, digest=digest, max_bytes=limit)
        except FileNotFoundError:
            if missing:
                return None
            raise ValueError('Missing runtime metadata document: ' + str(path)) from None
        except fao.FileBudgetExceeded as exc:
            raise WorkBudgetExceeded('Runtime metadata document exceeds its byte budget') from exc
        except fao.CorruptFile as exc:
            raise ValueError('Runtime metadata file differs from its SQL receipt') from exc
        if len(encoded) != size:
            raise ValueError('Runtime metadata file differs from its SQL receipt')
        return verified_data(encoded, kind, owner, revision)
    path = contract.record_path(root, identity)
    try:
        encoded = fao.read(path, max_bytes=limit, digest=digest).bytes
    except FileNotFoundError:
        if missing:
            return None
        raise ValueError('Missing runtime metadata document: ' + str(path)) from None
    except fao.FileBudgetExceeded as exc:
        raise WorkBudgetExceeded('Runtime metadata document exceeds its byte budget') from exc
    except fao.CorruptFile as exc:
        raise ValueError('Runtime metadata file differs from its SQL receipt') from exc
    if len(encoded) != size:
        raise ValueError('Runtime metadata file differs from its SQL receipt')
    return verified_data(encoded, kind, owner, revision)


def verified_data(encoded, kind, owner, revision):
    document = json.loads(encoded)
    if not isinstance(document, dict):
        raise ValueError('Runtime metadata document differs from its owner or checksum')
    if document.get('format') == 2:
        if (document.get('kind') == kind and document.get('owner') == list(owner)
                and document.get('revision') == revision and 'data' in document):
            return document['data']
        raise ValueError('Runtime metadata document differs from its owner or checksum')
    # XXX: legacy metadata-runtime v1 {body, sha256} envelope reader (#2628)
    body = document.get('body')
    if (not isinstance(body, dict) or set(document) != {'body', 'sha256'}
            or body.get('format') != 1 or body.get('kind') != kind
            or body.get('owner') != list(owner) or body.get('revision') != revision
            or hashlib.sha256(canonical(body)).hexdigest() != document['sha256']):
        raise ValueError('Runtime metadata document differs from its owner or checksum')
    return body['data']


def references(conn):
    """Current serving/model facts and retained manual decisions, under a snapshot."""
    yield from active_references(conn)


def active_references(conn, *, choice_relation=None):
    """List references for a snapshot whose metadata serving state is active."""
    choice_relation = choices.VIEW if choice_relation is None else choice_relation
    if choice_relation not in (choices.VIEW, 'metadata_runtime_choices'):
        raise ValueError('Unknown runtime metadata choice relation')
    for recording, code, at in conn.execute(
        'SELECT s.recording_id,p.metadata_provider_id,s.at FROM enrichment_provider_state s '
        'JOIN enrichment_provider_config p ON p.provider=s.provider AND p.metadata_provider_id IS NOT NULL '
        "WHERE s.status<>'queued'"
    ):
        yield 'alternatives', (recording, code), float(at), False
    for provider, scope, entity, revision in conn.execute(
        'SELECT provider,scope,entity_id,revision FROM rec_musical_sources'
    ):
        yield 'native', (native_source_key(provider, scope, entity),), revision, True
    for identity, revision in conn.execute(f'SELECT id,revision FROM {choice_relation}'):
        for number in range(1, revision + 1):
            yield 'choices', (identity,), number, True
    for identity, revision in conn.execute(
        'SELECT runtime_id,runtime_revision FROM metadata_conflicts WHERE runtime_id IS NOT NULL'
    ):
        yield 'conflicts', (identity,), revision, True


def owns_file(conn, filename):
    identity = contract.record_id(filename)
    return identity is None or metadata_file_writes.retains(conn, identity)
