"""SQL admission for a captured video's exact recording identity."""
from yt_playlist.repos import association_work, track_sources
from yt_playlist.repos import content_work


def reassign_recording(conn, recording_id, *, sample_id=None, video_id=None):
    return track_sources.reassign_sample_recording(conn, recording_id, sample_id=sample_id, video_id=video_id)


def changed(conn, recordings):
    for recording in set(recordings):
        if recording is not None:
            content_work.for_recording(conn, recording)


def remap_files(conn, samples):
    owners = set()
    for filename, identity in samples:
        owners.update(row[0] for row in conn.execute(
            'UPDATE sample_attributes SET filename=? WHERE id=? AND filename IS NOT ? RETURNING recording_id',
            (filename, identity, filename)))
    changed(conn, owners)


def recording(conn, sample, now):
    """Keep an unknown video provisional without matching or renaming text identities."""
    row = conn.execute('SELECT recording_id FROM track_sources WHERE video_id=?',
                       (sample['video_id'],)).fetchone()
    if row:
        return row[0]
    rid = conn.execute('INSERT INTO recordings(identity_key,title,artist,created_at) VALUES (?,?,?,?)',
        ('@sample-video:' + sample['video_id'], sample.get('title'), sample.get('artist'), now)).lastrowid
    track_sources.create(conn, rid, sample['video_id'], None, sample.get('title'), sample.get('artist'))
    association_work.append(conn, sample['video_id'], rid, None, 'sample', '{}', now)
    return rid
