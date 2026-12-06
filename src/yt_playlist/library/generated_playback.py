"""Resolve the first chosen song without creating or mirroring its playlist."""
from yt_playlist.core.music_api_contract import TrackSelection
from yt_playlist.rec import rec_params


def first_entry(store, api, tracks):
    maximum = rec_params.max_track_duration_s(store)
    for track in tracks:
        if not isinstance(track, dict):
            continue
        recording = track.get('recording_id')
        video = track.get('video_id')
        if recording is None:
            _, videos = api.repository.recording_references((), [video] if video else [])
            recording = videos.get(video)
        if recording is not None:
            sources = api.repository.sources(int(recording))
            preferred = next((source['id'] for source in sources if video and source.get('video_id') == video), None)
            try:
                row, _, entry = api.select(TrackSelection(track_id=int(recording), source_id=preferred), sources=sources)
            except ValueError:
                continue
            if row.get('duration_s') and row['duration_s'] > maximum:
                continue
            return {**entry, 'generated': True}
        if isinstance(video, str) and video:
            if track.get('duration_s') and float(track['duration_s']) > maximum:
                continue
            return {'source': 'youtube', 'videoId': video, 'title': track.get('title') or '',
                    'artist': track.get('artist') or '', 'thumbnail': track.get('thumbnail'), 'generated': True}
    raise ValueError('No playable song in the chosen mix')
