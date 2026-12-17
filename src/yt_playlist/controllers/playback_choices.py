"""Attribute verified player events through explicit binding and response ports."""
import logging

from yt_playlist.core.activity import WorkClosing
from yt_playlist.core.history_policy import EXACT_TOLERANCE_S

logger = logging.getLogger(__name__)


class PlaybackChoices:
    def __init__(self, ledger, *, paused, opportunity, respond, horizon,
                 album_capture=None, source=None, recipe=None, browse_onset=None, propagate_errors=False,
                 matches=None, playlist_scope=None, radio_state=None, track_key=None):
        self.ledger, self.paused = ledger, paused
        self.opportunity, self.respond, self.horizon = opportunity, respond, horizon
        self.album_capture, self.source, self.recipe = album_capture, source, recipe
        self.browse_onset = browse_onset
        self.propagate_errors = propagate_errors
        self.matches = matches
        self.playlist_scope = playlist_scope
        self.radio_state = radio_state
        self.track_key = track_key

    def album_context(self, message, now, *, account_id=None):
        from yt_playlist.core.playback_attribution import album_context
        try:
            if '_album_choice' in message:
                pending, horizon = message['_album_choice'], self.horizon()
            else:
                pending, horizon = self.album_capture()
            return album_context(pending, message, now, account_id=account_id, horizon=horizon,
                                 matches=self.matches)
        except (ValueError, TypeError, KeyError):
            logger.warning('Invalid pending album playback context', exc_info=True)
        return None

    def mix_context(self, playlist):
        source = self.source(playlist) if playlist and self.source is not None else None
        if source and source['kind'] == 'playlist':
            scope = self.playlist_scope(source['id']) if self.playlist_scope is not None else None
            recipe = (self.recipe(scope) if scope else None) or self.recipe(playlist) or {}
            if recipe.get('opportunity_id') and recipe.get('option_id'):
                return source['id'], recipe, scope
        return None

    def radio_context(self, playlist, video):
        if not playlist or not video or self.source is None or self.radio_state is None:
            return None
        source = self.source(playlist)
        if not source or source['kind'] != 'playlist':
            return None
        state = self.radio_state()
        if not state or state.get('local_id') != source['id']:
            return None
        episode_id = state.get('episode_id')
        if not episode_id:
            return None
        choices = state.get('choices') or {}
        key = self.track_key(video) if self.track_key is not None else None
        choice = choices.get(key) if key is not None else None
        if choice is None:
            choice = next((row for row in choices.values() if row.get('option_id') == video), None)
        if choice is not None and choice.get('menu_id') in (None, 'direct'):
            choice = None
        return episode_id, choice

    def attributed(self, message, now, account_id, album):
        playlist, video = message.get('playlist'), message.get('videoId')
        if album:
            return True
        if not playlist or not video:
            return False
        try:
            mix = self.mix_context(playlist)
            if mix:
                offer = self.opportunity(mix[1]['opportunity_id'])
                if offer and 0 <= now - offer['at'] <= self.horizon():
                    return True
            radio = self.radio_context(playlist, video)
            if radio:
                choice = radio[1]
                if choice is not None:
                    offer = self.opportunity(choice['menu_id'])
                    if offer and 0 <= now - offer['at'] <= self.horizon():
                        return True
                elif self.ledger.choice_playback(account_id, playlist, None, now, self.horizon()) is not None:
                    return True
            return self.ledger.choice_playback(account_id, playlist, video, now, self.horizon()) is not None
        except WorkClosing:
            raise
        except Exception:
            logger.warning('Listening playback provenance lookup failed', exc_info=True)
            return False

    def started(self, account_id, playlist, video, opportunity, option, now, *, ids, details=None,
                binding_playlist=None):
        """Keep one verified playback onset with the provenance shared by its observations."""
        playlist = playlist or binding_playlist
        details = {**(details or {}), 'video_id': video, 'account_id': account_id, 'playlist': playlist}
        for kind, identity in zip(('start', 'experience'), ids, strict=True):
            self.respond(opportunity, kind, now, option_id=option, action_id=identity, details=details)
        self.bind(account_id, playlist, video, opportunity, option, now, response_id=ids[1])

    def record(self, message, now, *, account_id=None):
        """Record a verified new play; preserve original receipt identities."""
        playlist, video = message.get('playlist'), message.get('videoId')
        try:
            pending = self.album_context(message, now, account_id=account_id)
            if pending:
                if account_id is not None and pending.get('account_id') is None:
                    self.ledger.bind_album_playback_context(pending, account_id)
                opportunity, browse = pending['opportunity_id'], pending['browse']
                action = pending.get('action_id')
                prefix = action or opportunity
                self.started(account_id, playlist, video, opportunity, browse, now,
                    ids=(f'album:{prefix}:start:{video}', f'album:{prefix}:experience:{video}'),
                    details={'album_browse_id': browse, 'choice_action_id': action or f'{opportunity}:choice:{browse}'},
                    binding_playlist=pending['playlist'])
            elif (mix := self.mix_context(playlist)) is not None:
                pid, recipe, scope = mix
                choice_action_id = (
                    f'generate:playlist:{pid}:choice'
                    if (scope or '').startswith('@playlist:')
                    else f'generate:{playlist}:choice'
                )
                self.started(account_id, playlist, video, recipe['opportunity_id'], recipe['option_id'], now,
                    ids=(f'mix:{pid}:start', f'mix:{pid}:track:{video}'),
                    details={'playlist_id': pid, 'choice_action_id': choice_action_id})
            elif (radio := self.radio_context(playlist, video)) is not None:
                episode_id, choice = radio
                if choice is not None:
                    opportunity = choice['menu_id']
                    option = choice.get('option_id') or choice['id']
                    receipt = f"radio:{episode_id}:{opportunity}:{choice['id']}"
                    self.started(account_id, playlist, video, opportunity, option, now,
                        ids=(f'{receipt}:start', f'{receipt}:experience'),
                        details={'episode_id': episode_id, 'receipt_id': receipt,
                                 'choice_action_id': f'{opportunity}:choice:{option}'})
                else:
                    self.continue_playback(account_id, playlist, video, now)
        except WorkClosing:
            raise
        except Exception:
            if self.propagate_errors:
                raise
            logger.warning('Listening playback attribution failed', exc_info=True)

    def bind(self, account_id, playlist, video, opportunity, option, now, *, response_id=None):
        if self.paused() or account_id is None or not playlist or not video:
            return
        try:
            offer = self.opportunity(opportunity)
            if not offer or str(option) not in {str(row['id']) for row in offer['options']}:
                return
            options = {'response_id': response_id} if response_id is not None else {}
            self.ledger.bind_choice_playback(account_id, playlist, video, opportunity, option, now, self.horizon(), **options)
        except WorkClosing:
            raise
        except Exception:
            if self.propagate_errors:
                raise
            logger.warning('Listening playback binding failed', exc_info=True)

    def observe(self, account_id, playlist, video, kind, position, duration, event_id, now):
        if self.paused() or kind not in {'track_exit', 'ended', 'bye'} or not video:
            return False
        try:
            horizon = self.horizon()
            if playlist:
                binding = self.ledger.choice_playback(account_id, playlist, video, now, horizon)
            else:
                binding = self._browse_binding(account_id, video, now, horizon)
            if not binding:
                return False
            return self.respond(binding['opportunity_id'], 'experience', now,
                option_id=binding['option_id'], action_id=f'player:{event_id}', details={
                    'player_event_id': event_id, 'video_id': video, 'playlist': playlist,
                    'account_id': account_id, 'kind': kind, 'position': position, 'duration': duration,
                    'start_at': binding['at']})
        except WorkClosing:
            raise
        except Exception:
            if self.propagate_errors:
                raise
            logger.warning('Listening outcome attribution failed', exc_info=True)
            return False

    def _browse_binding(self, account, video, now, horizon):
        if self.browse_onset is None:
            return None
        onset = self.browse_onset(account, video, now - horizon, now)
        if onset is None:
            return None
        through = min(now, onset + EXACT_TOLERANCE_S)
        since = max(now - horizon, onset - EXACT_TOLERANCE_S)
        binding = self.ledger.choice_playback(account, None, video, through, through - since)
        if binding:
            offer = self.opportunity(binding['opportunity_id'])
            if offer and offer['format'] == 'albums':
                return binding
        return None

    def observe_rating(self, account, playlist, video, event_id, requested_ms, now, status):
        requested_at = min(requested_ms / 1000, now) if requested_ms is not None else now
        return self.save_rating(account, playlist, video, f'player:{event_id}', requested_at, now, status=status)

    def save_rating(self, account, playlist, video, capture_id, requested_at, confirmed_at, *, status='LIKE'):
        """Retain confirmed playback ratings. Only a Like earns save credit."""
        if self.paused():
            return False
        if playlist:
            binding = self.ledger.choice_playback(account, playlist, video, requested_at, self.horizon())
        else:
            binding = self._browse_binding(account, video, requested_at, self.horizon())
        if binding is None:
            return False
        details = {'video_id': video, 'account_id': account, 'playlist': playlist, 'start_at': binding['at']}
        if origin := binding.get('choice_action_id'):
            details['choice_action_id'] = origin
        details.update(rating_status=status, requested_at=requested_at)
        if status != 'LIKE':
            details['kind'] = 'rating'
        kind = 'save' if status == 'LIKE' else 'experience'
        return self.respond(binding['opportunity_id'], kind, confirmed_at, option_id=binding['option_id'],
                            action_id=f'rating:{capture_id}', details=details)

    def continue_playback(self, account_id, playlist, video, now):
        if self.paused() or not playlist:
            return
        try:
            previous = self.ledger.choice_playback(account_id, playlist, None, now, self.horizon())
            if not previous:
                return
            response_id = f"continuation:{previous['opportunity_id']}:{video}:{now}"
            self.bind(account_id, playlist, video, previous['opportunity_id'], previous['option_id'], now,
                      response_id=response_id)
            details = {'video_id': video, 'playlist': playlist, 'account_id': account_id,
                       'continuation': True, 'start_at': previous['at']}
            if origin := previous.get('choice_action_id'):
                details['choice_action_id'] = origin
            self.respond(previous['opportunity_id'], 'experience', now, option_id=previous['option_id'],
                         action_id=response_id, details=details)
        except WorkClosing:
            raise
        except Exception:
            logger.warning('Listening continuation attribution failed', exc_info=True)
