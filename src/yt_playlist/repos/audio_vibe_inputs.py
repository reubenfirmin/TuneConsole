"""Read the catalog values and provider references used in audio Vibe models."""
from yt_playlist.repos import metadata_native
from yt_playlist.core.audio_vibe_contract import METADATA_NUMERIC


_SELECTED = METADATA_NUMERIC[:-3] + ('music_key', 'music_scale', 'genre', 'mb_year')


def read_facts(conn, video_id, *, store=None):
    """Bounded catalog values and source references, with no file reads or inference."""
    row = conn.execute('SELECT id,identity_key,recording_id,' + ','.join(_SELECTED)
                       + ' FROM catalog_tracks WHERE video_id=?', (video_id,)).fetchone()
    if row is None:
        return {'metadata': {}, 'choices': {}, 'sources': []}
    result = dict(zip(('entry_id', 'identity_key', 'recording_id', *_SELECTED), row, strict=True))
    # These native classifiers are supplied by provider observations.
    sources = conn.execute('SELECT s.id FROM rec_musical_links l '
        'JOIN rec_musical_sources s ON s.id=l.source_id '
        "WHERE l.recording_id=? AND s.scope='recording' "
        'ORDER BY s.provider,s.scope,s.entity_id LIMIT 64',
        (result['recording_id'],))
    references = [metadata_native.source_reference(conn, source_id, store=store) for source_id, in sources]
    return {'metadata': result, 'choices': {}, 'sources': references}
