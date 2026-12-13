"""Create or recover a destination from its durable copy marker."""
from collections import deque

from yt_playlist.controllers.youtube.playlist_snapshot import http_status, read_playlist
from yt_playlist.controllers.youtube.playlist_writes import account_additions, add_items, AdditionOutcome


def transfer_destination(youtube, db_pid, target_client, title, video_ids, attempt, create_remote):
    description = 'Copied by TuneConsole\n' + attempt['marker']
    if create_remote:
        # The marker and all local occurrences are durable before this call.
        try:
            new_pid = target_client.create_playlist(title, description)
        except Exception as exc:
            if http_status(exc) in (400, 401, 403):
                youtube.playlists.reject_transfer_create(db_pid, attempt['marker'])
            raise
        addition = account_additions(add_items, target_client, new_pid, video_ids, prior_tracks=[])
    else:
        new_pid = youtube.find_transfer_create(
            db_pid, target_client, title, attempt['marker'])
        if not new_pid:
            raise ValueError('The pending YouTube playlist is not yet visible')
        detail = read_playlist(target_client, new_pid)
        if attempt['marker'] not in (detail.get('description') or ''):
            raise ValueError('The pending YouTube playlist no longer has its creation marker')
        remote_videos = [track.get('playlistVideoId') or track['videoId']
                         for track in detail['tracks']]
        # Only a proven ordered prefix may be extended. An intervening remote
        # edit or a rejected middle occurrence must never be overwritten.
        if remote_videos == video_ids[:len(remote_videos)]:
            remainder = account_additions(add_items, target_client, new_pid,
                video_ids[len(remote_videos):], prior_tracks=detail['tracks'])
            addition = AdditionOutcome(tuple(remote_videos) + remainder.confirmed,
                                      remainder.skipped, remainder.failure)
        else:
            remaining = deque(video_ids)
            skipped = []
            for video in remote_videos:
                while remaining and remaining[0] != video:
                    skipped.append(remaining.popleft())
                if not remaining:
                    raise ValueError('The pending YouTube playlist has changed')
                remaining.popleft()
            skipped.extend(remaining)
            addition = AdditionOutcome(tuple(remote_videos), tuple(skipped))
    return new_pid, description, addition
