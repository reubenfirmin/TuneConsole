"""Publish home display manifests and retain their database references."""
import json

from yt_playlist.repos.home_outputs import PREFIX
from . import publication_files, recommendation_custody


def _root_key(identity, field):
    return f'home-output:{identity}:{field}'


def publish_files(conn, prepared, durable, *, input_revision=None, roots=None):
    """Publish existing file descriptors and their SQL owners in one transaction."""
    if not conn.in_transaction:
        raise ValueError('Home display requires an outer transaction')
    identity = publication_files.next_identity(conn, PREFIX)
    recommendations = []
    if roots is not None:
        kind, _, operations, generations = roots
        captured = {'recommendations': generations}
        captured.update((name.rsplit(':', 1)[1], references) for name, references in operations)
        for field, generation_ids in sorted(captured.items()):
            for generation in generation_ids:
                recommendation_custody.require_published(conn, generation)
                recommendations.append((field, kind, _root_key(identity, field), generation))
    if [(part[0], part[1]) for part in durable] != [(prepared.surface, str(i)) for i in range(len(prepared.parts))]:
        raise ValueError('Home display parts differ from the prepared manifest')
    publication_files.save(conn, PREFIX + prepared.surface, {
        'id': identity, 'surface': prepared.surface, 'built_at': prepared.built_at, 'schema_version': prepared.schema,
        'generation_key': prepared.generation, 'mix_regions': prepared.mix_regions, 'content_digest': prepared.digest,
        'total_bytes': prepared.byte_size, 'part_count': len(durable), 'input_revision': input_revision,
        'revision_reason': 'publisher_not_recorded' if input_revision is None else None,
        'has_content': int(prepared.raw not in ('null', '{}')),
        'files': json.loads(publication_files.manifest(conn, 'home_display_files', durable)),
        'recommendation_roots': recommendations,
    })
    return identity


def preview_recommendations(conn, generation, schema):
    return [row[0] for row in conn.execute(f'''
        SELECT r.value->>3 FROM {publication_files.MANIFESTS} p,json_each(p.value,'$.recommendation_roots') r
        WHERE p.key=? AND p.value->>'generation_key'=?
          AND p.value->>'schema_version'=? AND p.value->>'mix_regions'>0 AND r.value->>0='recommendations'
    ''', (PREFIX + 'adaptive_group_preview', generation, schema))]
