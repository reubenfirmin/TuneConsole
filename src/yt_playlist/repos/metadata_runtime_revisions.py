"""Read the committed database revisions that own runtime metadata files."""
from yt_playlist.core.native_metadata_policy import source_key as native_source_key
from yt_playlist.repos import runtime_metadata_choices as choices


def active_references(conn, *, choice_relation=None):
    """List references for a snapshot whose metadata serving state is active."""
    choice_relation = choices.VIEW if choice_relation is None else choice_relation
    if choice_relation not in (choices.VIEW, 'metadata_runtime_choices'):
        raise ValueError('Unknown runtime metadata choice relation')
    for recording, code, at in conn.execute('SELECT s.recording_id,p.metadata_provider_id,s.at FROM enrichment_provider_state s '
        'JOIN enrichment_provider_config p ON p.provider=s.provider AND p.metadata_provider_id IS NOT NULL '
        "WHERE s.status<>'queued'"):
        yield 'alternatives', (recording, code), float(at), False
    for provider, scope, entity, revision in conn.execute('SELECT provider,scope,entity_id,revision FROM rec_musical_sources'):
        yield 'native', (native_source_key(provider, scope, entity),), revision, True
    for identity, revision in conn.execute(f'SELECT id,revision FROM {choice_relation}'):
        for number in range(1, revision + 1):
            yield 'choices', (identity,), number, True
    for identity, revision in conn.execute('SELECT runtime_id,runtime_revision FROM metadata_conflicts WHERE runtime_id IS NOT NULL'):
        yield 'conflicts', (identity,), revision, True
