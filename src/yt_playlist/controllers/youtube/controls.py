"""One-way player controls shared by all YouTube playback entry points."""
import asyncio
import time


class YouTubeControls:
    def __init__(self, player, accounts=None, monotonic=time.monotonic):
        self.player, self.accounts, self.monotonic = player, accounts, monotonic

    def refresh(self, playlist):
        self.player.send_control({"type": "refresh-view", "playlist": playlist})

    def navigate(self, url, intent, *, launch_id=None, continuation=False, generated=False,
                 playback_id=None, album_id=None, playlist_scope=None):
        frame = {"type": "navigate", "url": url}
        if isinstance(launch_id, str) and 1 <= len(launch_id) <= 64:
            frame['radioLaunchId'] = launch_id
        if continuation:
            frame['continuation'] = True
        if generated:
            frame['generatedSelection'] = True
        if playback_id:
            frame['playbackId'] = playback_id
            if type(album_id) is int and album_id > 0:
                frame['albumContext'] = album_id
            if playlist_scope is not None:
                frame['playlistContext'] = playlist_scope
        return self.player.send_control(frame, intent=intent)

    async def skip(self, video_id, *, brand_id=None, account_id=None, rating_advance=False,
                   playlist=None, queue_index=None, desired_state=None):
        playing = dict(self.player.now_playing or {})
        if not self.player.connected or not video_id:
            return {'ok': False}
        if playing.get('video_id') != video_id:
            playing = {}
        if brand_id is None and account_id is not None:
            identities = await asyncio.to_thread(self.accounts.get_accounts)
            identity = next((i for i in identities if i.id == account_id), None)
            if identity is None:
                return {'ok': False}
            brand_id = identity.brand_account_id or ''
        if brand_id is None and playing.get('brand_known') is True:
            brand_id = playing.get('brand_id') or ''
        # Dispatch intent only. The extension validates the actual player,
        # captures its Next event and executes the command. Independent
        # observations update presentation and normal listening history only.
        # Never submit Radio work or wait for a browser reply here: a rating
        # callback can reach this method while the sole writer is occupied.
        frame = {"type": "next", "videoId": video_id}
        if brand_id is not None:
            frame['brandId'] = brand_id
        if rating_advance:
            frame['ratingAdvance'] = True
        resolved_playlist = playlist if playlist is not None else playing.get('playlist_ytm_id')
        if resolved_playlist:
            frame['playlist'] = resolved_playlist
        resolved_index = queue_index if type(queue_index) is int else (playing.get('queue_item') or {}).get('index')
        if resolved_index is not None:
            frame['queueIndex'] = resolved_index
        if desired_state and desired_state.get('targetVideoId') and desired_state.get('playlist'):
            frame['targetVideoId'] = desired_state['targetVideoId']
            frame['targetPlaylist'] = desired_state['playlist']
            if type(desired_state.get('targetIndex')) is int:
                frame['targetIndex'] = desired_state['targetIndex']
            if desired_state.get('videoIds'):
                frame['videoIds'] = list(desired_state['videoIds'])
            if desired_state.get('videoIdGroups'):
                frame['videoIdGroups'] = [list(group) for group in desired_state['videoIdGroups']]
        return {'ok': self.player.send_control(frame) is not False}

    async def seek(self, video_id, position):
        from math import isfinite

        if not isfinite(position) or position < 0:
            return {'ok': False}
        if not self.player.connected or not video_id:
            return {'ok': False}
        playing = self.player.now_playing or self.player.resumable_player or {}
        frame = {'type': 'playpause', 'action': 'seek', 'videoId': video_id, 'position': position}
        if playing.get('video_id') == video_id:
            self._guard_control(frame, playing)
        # Return dispatch acceptance only. Independent sensor frames own the
        # actual seek position; a command reply must not gate the frontend FIFO.
        return {'ok': self.player.send_control(frame) is not False}

    @staticmethod
    def _guard_control(frame, playing):
        if playing.get('brand_known') is True:
            frame['brandId'] = playing.get('brand_id') or ''
        if playlist := playing.get('playlist_ytm_id'):
            frame['playlist'] = playlist
        if (index := (playing.get('queue_item') or {}).get('index')) is not None:
            frame['queueIndex'] = index

    async def toggle(self, action: str = "toggle", resume: bool = False, videoId: str = "",
                     *, playlist: str | None = None, queue_index: int | None = None):
        if action not in ("toggle", "play", "pause"):
            return {"ok": False, "error": "invalid playback action"}
        if not self.player.connected:
            return {'ok': False}
        if action == 'toggle' and not resume:
            playing = self.player.now_playing
            seen = getattr(self.player, 'now_playing_seen_at', None)
            if playing is not None and seen is not None and self.monotonic() - seen > 8:
                playing = None
            if playing and playing.get('video_id'):
                player = playing
            else:
                resumable = self.player.resumable_player
                if (resumable and resumable.get('video_id') and resumable.get('paused')
                        and resumable.get('ended') is not True):
                    player = resumable
                    resume = True
                else:
                    player = {}
        else:
            player = (self.player.resumable_player if resume else self.player.now_playing) or {}
        video = videoId or player.get('video_id')
        if not video:
            return {'ok': False}
        # Convert a click to an idempotent desired state before dispatch. The
        # extension may retry; replaying a toggle would invert a successful try.
        if action == 'toggle':
            if player.get('video_id') != video:
                return {'ok': False}
            action = 'play' if (player.get('paused') or resume) else 'pause'
        frame = {'type': 'playpause', 'action': action, 'videoId': video}
        if resume:
            frame['resumeOnly'] = True
        # Trust extension execution. A delayed/absent sensor frame cannot gate
        # an explicit action; target guards are enforced by the extension.
        if player.get('video_id') == video:
            self._guard_control(frame, player)
        if playlist is not None:
            frame['playlist'] = playlist
        if queue_index is not None:
            frame['queueIndex'] = queue_index
        # pause-for-tv remains the separate, confirmed all-tab handoff used
        # before local audio, including automatic local continuation.
        return {'ok': self.player.send_control(frame) is not False}
