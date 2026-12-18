"""Compare playlist occurrences by recording while keeping provider write targets."""
from collections import defaultdict, deque
import time

from yt_playlist.core import recording_matching


def _same_recording(original, candidate):
    return (recording_matching.agrees(original, candidate, require_duration=True)
            or recording_matching.import_spelling_agrees(original, candidate))


def _expected_videos(state, prior, projected, remote):
    # Before a move, newly accepted songs follow the old sequence even when
    # their intended positions are in the middle of the playlist.
    attempt = state['mirror_attempt'] or {}
    observed = attempt.get('observed') or []
    if (attempt.get('kind') == 'update' and len(remote) > len(observed)
            and [item['video_id'] for item in remote[:len(observed)]] == observed):
        present = set(observed)
        return observed + [video for video in dict.fromkeys(attempt['videos']) if video not in present]
    rows = prior if len(prior) == len(remote) else projected
    return [row['video_id'] for row in rows]


def learn_playlist_sources(playlists, state, projected, remote, tracks):
    """A row can suggest a replacement. Verify it before linking catalog sources."""
    catalog = playlists.tracks
    known = {video: entry for entry in state['entries'] for video in entry['youtube_ids']}
    prior = (state['mirror_baseline'] or {}).get('items', [])
    handles = {row['handle']: row for row in prior if row.get('handle')}
    expected = _expected_videos(state, prior, projected, remote)
    learned = False
    for index, (item, track) in enumerate(zip(remote, tracks)):
        video = track['videoId']
        if video in known or recording_matching.unavailable_source(track):
            continue
        # Music may expose a separate saved video and playable upload, or
        # replace the saved ID itself. A changed handle is never a video ID.
        original = item['video_id']
        if original == video:
            row = handles.get(item['handle'])
            if row is None and index >= len(expected):
                continue
            original = row['video_id'] if row else expected[index]
        entry = known.get(original)
        if entry is None:
            continue
        existing = catalog.track_detail(video)
        duration = recording_matching.duration(track) or (existing or {}).get('duration_s')
        if not duration:
            continue
        candidate = {**track, 'duration_s': duration}
        requested = catalog.track_detail(original)
        if not requested or not _same_recording(requested, candidate):
            continue
        if existing:
            stored = {**existing, 'duration_s': existing.get('duration_s') or duration}
            if not _same_recording(requested, stored):
                continue
        else:
            playlists.observe_video(track)
        catalog.associate_youtube_item(video, entry['recording_id'], source='youtube_playlist_substitution',
            evidence={'requested_video_id': original, 'playlist': state['provider_playlist_id'],
                      'title': track.get('title'), 'duration': candidate['duration_s']},
            now=time.time(), same_recording=True)
        known[video] = entry
        learned = True
    return learned


class PlaylistRecordings:
    def __init__(self, state):
        self.identities = {video: entry['recording_id']
                           for entry in state['entries'] for video in entry['youtube_ids']}

    def identity(self, video):
        return self.identities.get(video, video)

    def order(self, items):
        return [self.identity(item['video_id']) for item in items]

    def occurrences(self, items):
        return [(item['local_id'], self.identity(item['video_id'])) for item in items]

    def provider_order(self, projected, remote):
        """Consume each provider occurrence once, including intentional repeats."""
        available = defaultdict(deque)
        for item in remote:
            video = item['video_id']
            available[self.identity(video)].append(video)
        result = []
        for item in projected:
            videos = available.get(self.identity(item['video_id']))
            # For a missing repeated occurrence, request another copy of the
            # upload already accepted by Music, preserving the local choice.
            if videos:
                video = videos.popleft() if len(videos) > 1 else videos[0]
                item = {**item, 'video_id': video}
            result.append(item)
        return result
