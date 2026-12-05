"""Read the committed database revisions that own runtime metadata files."""
from yt_playlist.repos import runtime_metadata_choices as choices


def current_revision(conn, kind, owner):
    if kind == 'choices':
        row = conn.execute(f'SELECT revision FROM {choices.VIEW} WHERE id=?', owner).fetchone()
    elif kind == 'conflicts':
        row = conn.execute('SELECT runtime_revision FROM metadata_conflicts WHERE runtime_id=?', owner).fetchone()
    elif kind == 'native':
        row = conn.execute('SELECT revision FROM rec_musical_sources WHERE source_key=?', owner).fetchone()
    elif kind == 'alternatives':
        row = conn.execute('SELECT s.at FROM enrichment_provider_state s JOIN enrichment_provider_config p '
            "ON p.provider=s.provider WHERE s.recording_id=? AND p.metadata_provider_id=? AND s.status<>'queued'",
            owner).fetchone()
    else:
        return None
    return row[0] if row else None


def active_references(conn, *, choice_relation=None):
    """List references for a snapshot whose metadata serving state is active."""
    choice_relation = choices.VIEW if choice_relation is None else choice_relation
    if choice_relation not in (choices.VIEW, 'metadata_runtime_choices'):
        raise ValueError('Unknown runtime metadata choice relation')
    for recording, code, at in conn.execute('SELECT s.recording_id,p.metadata_provider_id,s.at FROM enrichment_provider_state s '
        'JOIN enrichment_provider_config p ON p.provider=s.provider AND p.metadata_provider_id IS NOT NULL '
        "WHERE s.status<>'queued'"):
        yield 'alternatives', (recording, code), float(at), False
    for key, revision in conn.execute('SELECT source_key,revision FROM rec_musical_sources'):
        yield 'native', (key,), revision, True
    for identity, revision in conn.execute(f'SELECT id,revision FROM {choice_relation}'):
        for number in range(1, revision + 1):
            yield 'choices', (identity,), number, True
    for identity, revision in conn.execute('SELECT runtime_id,runtime_revision FROM metadata_conflicts WHERE runtime_id IS NOT NULL'):
        yield 'conflicts', (identity,), revision, True
