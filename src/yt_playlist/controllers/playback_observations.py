"""Admit and project playback observations without transport or provider access."""
from copy import deepcopy
from dataclasses import dataclass
import json
import math

from yt_playlist.core.player_frames import PLAYBACK_KINDS, CURATION_KINDS, _curation_fields, _PAYLOAD_EXTRAS, _RATE_STATUS, _BODY_CAP
from yt_playlist.library.playback_context import normalize_playlist_id
from yt_playlist.util.matching import identity_key


def confirmed_rate(msg):
    """Confirmation contract for rating observations from the player bridge."""
    status = msg.get("httpStatus")
    return (msg.get("phase") == "settled" and msg.get("success") is True
            and type(status) is int and 200 <= status < 300)


def browser_listen_id(body):
    value = body.get('listeningId')
    return value if isinstance(value, str) and 0 < len(value) <= 128 else None


def verified_duration(msg):
    """Only the player response bound to this YouTube source supplies its full length.

    Legacy sensors used a buffered endpoint for `duration`; their messages have
    no durationVideoId and must not become catalog metadata or a progress limit.
    """
    value = msg.get('duration')
    if (msg.get('videoVerified') is True and msg.get('videoId')
            and msg.get('durationVideoId') == msg['videoId'] and not msg.get('bindingConflict')
            and type(value) in (int, float) and math.isfinite(value) and value > 0):
        return value


def player_snapshot(msg, previous=None):
    """Project current sensor presence without borrowing a stale queue item."""
    snapshot = {"title": msg.get("title"), "artist": msg.get("artist"),
                "thumbnail": msg.get("thumbnail"), "likeStatus": msg.get("likeStatus"),
                "video_id": msg.get("videoId"), "paused": bool(msg.get("paused")),
                "metadata_verified": msg.get("metadataVerified")
                if type(msg.get("metadataVerified")) is bool else None}
    for field, key in (("muted", "muted"), ("tabMuted", "tab_muted")):
        if field in msg:
            snapshot[key] = bool(msg[field])
    if 'outputReady' in msg:
        snapshot['output_ready'] = msg['outputReady'] is True and msg.get('videoVerified') is True
    if msg.get('correctingQueue') is True:
        snapshot['correcting_queue'] = True
    if (msg.get('videoVerified') is True and not msg.get('bindingConflict')
            and msg.get('playbackFailure') in ('media_decode', 'media_unsupported', 'youtube_unplayable')):
        snapshot['playback_failure'] = msg['playbackFailure']
    if 'ended' in msg:
        snapshot['ended'] = msg['ended'] is True
    playback_id = msg.get('playbackId')
    if isinstance(playback_id, str) and len(playback_id) == 32:
        snapshot['playback_id'] = playback_id
    position = msg.get('position')
    snapshot['position'] = position if (type(position) in (int, float) and math.isfinite(position)
                                        and position >= 0) else None
    snapshot['duration'] = verified_duration(msg)
    snapshot['duration_verified'] = snapshot['duration'] is not None
    for field, key in (('brandId', 'brand_id'), ('brandKnown', 'brand_known'),
                       ('playlist', 'playlist_ytm_id'), ('albumBrowseId', 'album_browse_id'),
                       ('playlistContext', 'playlist_context'), ('albumContext', 'album_context')):
        if field in msg:
            snapshot[key] = (msg.get(field) or '') if field in ('playlist', 'albumBrowseId') else msg[field]
        elif previous and previous.get('video_id') == snapshot['video_id'] and key in previous:
            snapshot[key] = previous[key]
    item = msg.get('queueItem')
    item_playlist = normalize_playlist_id(item.get('playlist') if isinstance(item, dict) else '')
    snapshot_playlist = normalize_playlist_id(snapshot.get('playlist_ytm_id') or '')
    if (snapshot['video_id'] and isinstance(item, dict) and isinstance(item.get('videoId'), str)
            and 0 < len(item['videoId']) <= 128 and item_playlist
            and item_playlist == snapshot_playlist):
        queue_item = {'video_id': item['videoId'], 'playlist': item['playlist']}
        if isinstance(item.get('videoIds'), list):
            video_ids = list(dict.fromkeys(
                vid for vid in (item['videoId'], *item['videoIds'])
                if isinstance(vid, str) and 0 < len(vid) <= 128
            ))[:8]
            if len(video_ids) > 1:
                queue_item['video_ids'] = video_ids
        if type(item.get('index')) is int and 0 <= item['index'] < 100000:
            queue_item['index'] = item['index']
        snapshot['queue_item'] = queue_item
    return snapshot


def account_for_brand(accounts, brand):
    matches = [a.id for a in accounts if (a.brand_account_id or '') == (brand or '')]
    return matches[0] if len(matches) == 1 else None


@dataclass(frozen=True)
class Observation:
    kind: str
    account_id: int
    body: dict
    at: float


def admit(kind, accounts, body, now):
    if kind == 'live':
        if (body.get('brandKnown') is False or body.get('paused') or body.get('muted')
                or body.get('tabMuted') or body.get('volume') == 0):
            return None
    else:
        event = (body.get('kind') or '').strip()
        if event not in PLAYBACK_KINDS | CURATION_KINDS:
            return None
        if (event in CURATION_KINDS or event in {'next', 'listening'}) and body.get('brandKnown') is not True:
            return None
    account = account_for_brand(accounts, (body.get('brandId') or '').strip())
    return Observation(kind, account, deepcopy(body), now) if account is not None else None


def _text_body(raw):
    if not isinstance(raw, str) or raw.startswith(('\x1f\x8b', '\x1f\ufffd')) or '\x00' in raw:
        return ''
    return raw[:_BODY_CAP]


def player_projection(body):
    """Interpret an admitted frame without repositories or worker callbacks."""
    kind = (body.get('kind') or '').strip()
    rating = None
    if kind in PLAYBACK_KINDS:
        video, playlist, action = body.get('videoId') or None, body.get('playlist') or None, None
        position, duration = body.get('position'), body.get('duration')
        payload = {key: body[key] for key in _PAYLOAD_EXTRAS if body.get(key) not in (None, '')}
        if kind == 'bye' and body.get('continuation') is True:
            payload['continuation'] = True
        if kind == 'next' and body.get('ratingAdvance') is True:
            payload['rating_advance'] = True
    else:
        video, playlist, action = _curation_fields(kind, body)
        position = duration = None
        payload = {'url': body.get('url'), 'body': _text_body(body.get('body')), 'href': body.get('href')}
        if action:
            payload['action'] = action
        payload.update({key: body[key] for key in ('phase', 'success', 'httpStatus', 'error') if key in body})
        requested_at = body.get('requestedAt')
        if kind == 'rate' and type(requested_at) is int and 0 < requested_at <= 2**53 - 1:
            payload['requestedAt'] = requested_at
        if kind == 'rate' and video:
            if confirmed_rate(body):
                rating = _RATE_STATUS.get(action)
            elif (body.get('phase') == 'thumb' and body.get('brandKnown') is True
                  and video == body.get('videoId') == body.get('ratingVideoId')
                  and body.get('likeStatus') in _RATE_STATUS.values()):
                # A change on the bound native controls is distinct from a
                # periodic bar readout or a successful HTTP response.
                rating = body['likeStatus']
                payload = dict(phase='thumb', status=rating, requestedAt=payload.get('requestedAt'))
    return dict(kind=kind, video=video, playlist=playlist, position=position, duration=duration,
        payload=payload, exit=kind in {'track_exit', 'ended', 'bye'},
        rating=rating)


class PlaybackObservations:
    def __init__(self, accounts, tracks, history, settings, events, *, capture,
                 album_context, record_playback, capture_start, observe_exit,
                 rating_observations, confirmed_rating, observe_rating, reconcile_ratings,
                 attributed=None, command_started=lambda **context: None, command_exit=lambda **context: None,
                 command_state=lambda **context: None, context_body=lambda body, account: body):
        self.accounts, self.tracks, self.history, self.settings, self.events = accounts, tracks, history, settings, events
        self.capture = capture
        self.album_context, self.record_playback, self.capture_start = album_context, record_playback, capture_start
        self.observe_exit, self.rating_observations = observe_exit, rating_observations
        self.confirmed_rating, self.reconcile_ratings = confirmed_rating, reconcile_ratings
        self.observe_rating = observe_rating
        self.attributed = attributed or (lambda body, now, account, album: bool(album))
        self.command_started, self.command_exit = command_started, command_exit
        self.command_state = command_state
        self.context_body = context_body

    def observe(self, kind, body, now, *, selection=None):
        observation = admit(kind, self.accounts.get_accounts(), body, now)
        if observation is None:
            return False
        # A later album selection must not replace the choice that was active
        # when this play was captured. Matching and attribution still run on
        # the worker, against the actual song in this observation.
        observation.body.pop('_album_choice', None)
        if kind == 'live':
            if selection is not None:
                observation.body['_album_choice'] = selection.album
            observation.body['_album_choice'] = self.album_context(
                observation.body, now, account_id=observation.account_id)
        self.capture(kind, observation.account_id, observation.body, now)
        return True

    def project(self, observation, *, inline_analytics=False, capture_id=None, attribute=True):
        if observation.kind == 'live':
            key = self.live_subject(observation.body, observation.at)
            context = self.live_context(observation)
            return self.project_live(observation, key, context, inline_analytics=inline_analytics, attribute=attribute)
        return self._player(observation, capture_id, attribute=attribute)

    def live_subject(self, body, now):
        """Resolve catalog metadata before a replay opens its projection transaction."""
        title, artist = (body.get('title') or '').strip(), (body.get('artist') or '').strip()
        video = body.get('videoId')
        if body.get('metadataVerified') is False:
            return self.tracks.identity_key_for_video(video) if body.get('videoVerified') is True and video else None
        if title:
            if video:
                existing = self.tracks.identity_key_for_video(video)
                if existing is not None:
                    return existing
                return self.tracks.observe_track(video, title, artist, now=now)
            return identity_key(title, artist)

    def live_context(self, observation):
        """Read choice files on the worker before acquiring the SQL writer."""
        account, now = observation.account_id, observation.at
        body = self.context_body(observation.body, account)
        context = self.album_context(body, now, account_id=account)
        return context, self.attributed(body, now, account, context), body

    def project_live(self, observation, key, prepared_context, *, inline_analytics=False, attribute=True):
        if not key:
            return False
        account, now = observation.account_id, observation.at
        context, attributed, body = prepared_context
        verified, video = body.get('metadataVerified') is not False, body.get('videoId')
        status = (body.get('likeStatus') or '').strip() if verified else ''
        rating = self.tracks.item_rating(account, video)
        if rating is not None and rating['observed_at'] > now:
            rating = None  # Later clicks cannot change the captured playback start.
        confirmed = rating is not None and rating['source'] in {'api', 'action'}
        if confirmed:
            status = rating['status']
        playlist = body.get('playlist') or None
        verified_album = context if (context and body.get('videoVerified') is True
                                     and not body.get('bindingConflict')
                                     and (not playlist or playlist == context['playlist'])) else None
        generated_selection = (body.get('generatedSelection') is True and body.get('videoVerified') is True
                               and body.get('outputReady') is True and body.get('brandKnown') is True
                               and not body.get('bindingConflict') and not body.get('playlist'))
        new, first_live = self.history.record_play_event(account, key, video or None, now,
            playlist_ytm_id=playlist, like_status=status or None, verified_album=verified_album,
            source_timezone=body.get('timeZone'),
            new_queue_start=body.get('newQueueStart') is True,
            browser_listen_id=browser_listen_id(body),
            context_choice=(generated_selection or body.get('nativeRadioStart') is True
                            or attributed),
            report_observation=True, publish_progress=attribute)
        if first_live and attribute:
            self.record_playback(body, now, account_id=account)
        if attribute:
            self.command_started(video_id=video, at=now, account_id=account, body=body)
        if new:
            self.settings.set_setting('last_plays_sync_at', str(now))
            # A neutral readout can describe the frozen start without clearing
            # the saved rating. Missing/unverified readouts remain unknown.
            initial = rating['status'] if rating else status if status in {'LIKE', 'DISLIKE', 'INDIFFERENT'} else None
            self.capture_start(account, video, playlist, initial, now,
                               album=bool(context), inline=inline_analytics)
        if status in {'LIKE', 'DISLIKE'} and video:
            if confirmed:
                self.reconcile_ratings({key})
            else:
                self.rating_observations(account, {video: status}, source='sync', now=now)
        return new if attribute else first_live

    def _player(self, observation, capture_id, *, attribute):
        account, now = observation.account_id, observation.at
        body = self.context_body(observation.body, account)
        if body.get('kind') == 'listening':
            listen_id, seconds = browser_listen_id(body), body.get('audibleSeconds')
            if (not listen_id or not body.get('videoId') or type(seconds) not in (int, float)
                    or not math.isfinite(seconds) or seconds < 0):
                return False
            return self.history.record_browser_duration(account, body['videoId'], listen_id, seconds,
                audible=body.get('audibleInterval') is True)
        projected = player_projection(body)
        kind, video, playlist = projected['kind'], projected['video'], projected['playlist']
        position, duration, payload = projected['position'], projected['duration'], projected['payload']
        if capture_id is not None:
            payload['capture_id'] = capture_id
        event_id = self.events.record_player_event(account, kind, video, position, duration, playlist,
            json.dumps(payload) if payload else None, now, capture_id=capture_id)
        if attribute and kind in {'state', 'tick'}:
            self.command_state(video_id=video, at=now, account_id=account, body=body)
        if attribute and projected['exit']:
            self.observe_exit(account, playlist, video, kind, position, duration, event_id, now)
            self.command_exit(video_id=video, at=now, account_id=account, body=body,
                              kind=kind, position=position, duration=duration)
        if projected['rating'] is not None:
            changed = self.confirmed_rating(account, video, projected['rating'], now,
                                            playlist=playlist, capture_id=f'player:{event_id}')
            if not attribute:
                return changed
            if changed:
                self.observe_rating(account, playlist, video, event_id, payload.get('requestedAt'), now,
                                    projected['rating'])
        return True
