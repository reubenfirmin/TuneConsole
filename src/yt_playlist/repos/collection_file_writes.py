"""SQL identities for immutable collection bodies, shared by their SQL owners.

Callers own a single repository transaction. This module performs no file access
and does not open, join or coordinate transactions.
"""
import sqlite3

from yt_playlist.core.document_paths import record_id

_RUNTIME_METADATA_KINDS = frozenset({'alternatives', 'native', 'choices', 'conflicts', 'history'})
_EVIDENCE_KINDS = frozenset({'opportunity', 'response', 'forecast', 'artifact', 'report', 'checkpoint'})
_EIGHT_MIB_KINDS = frozenset({
    'metadata-delivery',
    'runtime-metadata',
    'listening-evidence',
    'profile',
    'prediction-provenance',
})


def validate_receipt(
    kind,
    owner_id,
    byte_size,
    *,
    subkind=None,
    provider=None,
    scope=None,
    revision=None,
    subject_id=None,
):
    owner_text = None if owner_id is None else (owner_id if isinstance(owner_id, str) else str(owner_id))
    bad_owner = False
    if kind == 'metadata-delivery':
        bad_owner = (
            owner_text is None
            or len(owner_text) != 64
            or any(ch not in '0123456789abcdef' for ch in owner_text)
            or any(v is not None for v in (subkind, provider, scope, revision, subject_id))
        )
    elif kind == 'runtime-metadata':
        bad_owner = (
            subkind not in _RUNTIME_METADATA_KINDS
            or not isinstance(owner_id, str)
            or not owner_id
            or not isinstance(revision, str)
            or not revision
            or (
                (
                    subject_id is not None
                    or ((provider is None) != (scope is None))
                    or (provider is not None and (not isinstance(provider, str) or not provider))
                    or (scope is not None and (not isinstance(scope, str) or not scope))
                )
                if subkind == 'native'
                else (provider is not None or scope is not None or type(subject_id) is not int or subject_id <= 0)
            )
        )
    elif kind == 'listening-evidence':
        bad_owner = (
            subkind not in _EVIDENCE_KINDS
            or not isinstance(owner_id, str)
            or not owner_id
            or any(v is not None for v in (provider, scope, revision, subject_id))
        )
    elif kind == 'profile':
        bad_owner = owner_text not in ('recording', 'source') or any(
            v is not None for v in (subkind, provider, scope, revision, subject_id)
        )

    if bad_owner or (kind in _EIGHT_MIB_KINDS and byte_size is not None and byte_size > 8388608):
        raise sqlite3.IntegrityError('Invalid file receipt owner or size')

    if kind == 'recommendation-output':
        if (
            type(subject_id) is not int
            or subject_id <= 0
            or not isinstance(subkind, str)
            or not subkind
            or not isinstance(owner_id, str)
            or not owner_id
            or not isinstance(revision, str)
            or provider is not None
            or scope is not None
            or (byte_size is not None and byte_size > 1048576)
        ):
            raise sqlite3.IntegrityError('Invalid recommendation file receipt')

    if kind == 'vibe-model':
        try:
            parsed_int = int(owner_text) if owner_text is not None else 0
        except ValueError:
            parsed_int = 0
        if parsed_int <= 0 or owner_text != str(parsed_int) or any(
            v is not None for v in (subkind, provider, scope, revision, subject_id)
        ):
            raise sqlite3.IntegrityError('Invalid shared Vibe model file identity')


def reserve(conn, kind, owner, integrity, *, identity=None):
    owner_text = str(owner)
    validate_receipt(kind, owner_text, integrity[1])
    return conn.execute('INSERT INTO collection_file_writes(id,kind,owner_id,content_digest,byte_size,file_status) '
                        "VALUES (?,?,?,?,?,'pending')", (identity, kind, owner_text, *integrity)).lastrowid


def complete(conn, identity, kind, owner, reference):
    if record_id(reference[0]) != identity:
        raise ValueError('Collection document reservation changed before completion')
    changed = conn.execute("UPDATE collection_file_writes SET file_status='ready' "
        "WHERE id=? AND kind=? AND owner_id=? AND content_digest=? AND byte_size=? AND file_status='pending'",
        (identity, kind, str(owner), *reference[1:])).rowcount
    if changed != 1:
        raise ValueError('Collection document reservation changed before completion')
