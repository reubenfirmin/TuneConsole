"""Publish home display manifests and retain their database references."""
from yt_playlist.repos.home_outputs import PREFIX
from . import publication_files


def publish_files(conn, prepared, durable, *, input_revision=None):
    """Publish existing file descriptors and their SQL owners in one transaction."""
    if not conn.in_transaction:
        raise ValueError('Home display requires an outer transaction')
    identity = publication_files.next_identity(conn, PREFIX)
    if [(part[0], part[1]) for part in durable] != [(prepared.surface, str(i)) for i in range(len(prepared.parts))]:
        raise ValueError('Home display parts differ from the prepared manifest')
    publication_files.save(conn, PREFIX + prepared.surface, {
        'id': identity, 'surface': prepared.surface, 'built_at': prepared.built_at, 'schema_version': prepared.schema,
        'generation_key': prepared.generation, 'mix_regions': prepared.mix_regions, 'content_digest': prepared.digest,
        'total_bytes': prepared.byte_size, 'part_count': len(durable), 'input_revision': input_revision,
        'revision_reason': 'publisher_not_recorded' if input_revision is None else None,
        'has_content': int(prepared.raw not in ('null', '{}')),
        'files': publication_files.numbered_parts(identity, durable),
    })
    return identity
