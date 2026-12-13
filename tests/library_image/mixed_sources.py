"""Choose sources in a private snapshot, explicitly filling absent test cases."""

from pathlib import Path
from uuid import uuid4

from yt_playlist.repos import track_sources, local_document_state


def controlled_dual_source(store, local_recording):
    """Add a test-only recording; never claim a real local/YouTube match.

    Queue and source-choice checks need both source types, but valid libraries
    may have no matched copies. Reuse an available file as controlled audio in
    this private snapshot. No provider request or actual playback is performed.
    """
    original = next(row for row in store.conn.execute('''
        SELECT * FROM track_sources WHERE recording_id=? AND source_type='local'
          AND local_present=1 ORDER BY id
    ''', (local_recording,)) if row['local_path'] and Path(row['local_path']).is_file())
    identity = 'controlled-mixed-source-' + uuid4().hex
    with store.conn:
        recording = store.conn.execute('''
            INSERT INTO recordings(identity_key,title,artist) VALUES (?,?,?)
        ''', (identity, original['title'], original['artist'])).lastrowid
        local = {name: original[name] for name in (
            'local_root', 'local_path', 'local_present')}
        local['local_file'] = local_document_state.file_facts(store.conn, original)['local_file']
        track_sources.create(store.conn, recording, None, None, original['title'], original['artist'],
                             local={**local, 'local_id': identity})
        track_sources.create(store.conn, recording, identity, None, original['title'], original['artist'])
    print({'controlled_dual_source_recording': recording, 'audio_fixture_source': local_recording,
           'reason': 'Actual library has no playable dual-source recording; no real match asserted'})
    return recording


def recording_cases(store):
    local_only = dual = None
    for row in store.conn.execute('''
        SELECT recording_id,local_path FROM track_sources
        WHERE source_type='local' AND local_present=1 ORDER BY recording_id
    '''):
        if not row['local_path'] or not Path(row['local_path']).is_file():
            continue
        remote = store.conn.execute('''
            SELECT 1 FROM track_sources WHERE recording_id=? AND source_type='youtube'
              AND COALESCE(effective_available,available,1)=1 LIMIT 1
        ''', (row['recording_id'],)).fetchone()
        if remote and dual is None:
            dual = row['recording_id']
        elif not remote and local_only is None:
            local_only = row['recording_id']
        if local_only is not None and dual is not None:
            break
    youtube = store.conn.execute('''
        SELECT recording_id FROM track_sources source
        WHERE source_type='youtube' AND COALESCE(effective_available,available,1)=1
          AND NOT EXISTS (SELECT 1 FROM track_sources local
                          WHERE local.recording_id=source.recording_id AND local.source_type='local')
        ORDER BY recording_id LIMIT 1
    ''').fetchone()
    assert local_only is not None and youtube is not None, \
        'Actual-library check requires playable local-only and YouTube-only recordings'
    if dual is None:
        dual = controlled_dual_source(store, local_only)
    ids = local_only, dual, youtube['recording_id']
    sources = {
        recording: {row['source_type']: dict(row) for row in store.conn.execute('''
            SELECT id,source_type,video_id,local_id,local_path FROM track_sources
            WHERE recording_id=? AND source_type IN ('local','youtube') ORDER BY id
        ''', (recording,))}
        for recording in ids
    }
    return ids, sources
