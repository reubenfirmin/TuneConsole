"""Shared generated-playlist command boundary."""
from contextlib import nullcontext
import logging
import time

from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.library.playlist_writes import PlaylistAddUncertain
from yt_playlist.util.navigation import playlist_url


logger = logging.getLogger(__name__)
MIRROR_LAUNCH_WAIT_S = 6


class GeneratedPlaylists:
    def __init__(self, access, modes, *, create, now, measure, respond, enrich,
                 navigate, recipes=None, begin_intent=lambda: None, mix_playback=None,
                 playlist_launch=None, save_playlist=None):
        self.access, self.modes = access, modes
        self.create_destination, self.now, self.measure = create, now, measure
        self.respond, self.enrich, self.navigate = respond, enrich, navigate
        self.recipes = recipes
        self.begin_intent = begin_intent
        self.mix_playback = mix_playback
        self.playlist_launch = playlist_launch
        self.save_playlist = save_playlist

    def admit(self):
        """Reserve navigation at request arrival, before scheduling provider work."""
        return self.begin_intent()

    def create(self, title, tracks, *, recipe=None, account_id=None, client=None,
               intent=None, navigate=False, canvas=None, **options):
        if client is None:
            try:
                account_id, client = self.access.resolve(account_id=account_id)
            except ActionInputError as exc:
                if exc.code not in ('main_account_required', 'account_disconnected'):
                    raise
                account_id, client = (account_id if exc.code == 'account_disconnected' else None), None
        launch = (self.playlist_launch(intent) if intent is not None and self.playlist_launch
                  else nullcontext())
        with launch as protect:
            if protect is not None:
                original = options.get('on_created')

                def on_created(remote, title):
                    protect(remote, title)
                    if original is not None:
                        original(remote, title)

                options['on_created'] = on_created
            try:
                result = self.create_destination(title, tracks, client, self.now(), account_id,
                                                 recipe=recipe, **options)
            except PlaylistAddUncertain as failure:
                failure.account_id = account_id
                self._confirmed_effects(dict(pid=getattr(failure, 'local_playlist_id', None),
                    new_ytm=failure.playlist_id, added=len(failure.confirmed)), recipe)
                raise
            pid = result['pid']
            url = playlist_url(pid)
            self._confirmed_effects(result, recipe)
            if navigate and result.get('added') and result.get('new_ytm'):
                self.navigate(client, result['new_ytm'], intent)
        if result.get('added') and canvas and self.recipes is not None:
            scope = self.access.playlists.get_playlist(result['pid']).playlist_scope_id
            self.recipes.set_cluster_canvas(scope, canvas, self.now())
        return {**result, 'playlist_url': url, 'status': 'confirmed' if result.get('added') else 'rejected'}

    def _confirmed_effects(self, result, recipe):
        pid = result.get('pid')
        if not pid or not result.get('added'):
            return
        now = self.now()
        remote = result.get('new_ytm')
        receipt = f'generate:{remote}' if remote else f'generate:playlist:{pid}'
        self.measure('save', now, playlist_id=pid, event_id=receipt, generated=True)
        if isinstance(recipe, dict) and recipe.get('opportunity_id') and recipe.get('option_id'):
            for kind in ('choice', 'save'):
                self.respond(recipe['opportunity_id'], kind, now, option_id=recipe['option_id'],
                             action_id=f'{receipt}:{kind}', details={'playlist_id': pid, 'receipt_id': receipt,
                                                                   'choice_action_id': f'{receipt}:choice'})
        if isinstance(recipe, dict):
            if recipe.get('model') == 'fresh' or recipe.get('lane') == 'fresh':
                self.enrich(pid)
            if recipe.get('mode_id') is not None:
                try:
                    self.modes.log_pick(pid, int(recipe['mode_id']), self.now(), ranker=recipe.get('ranker'))
                except Exception:
                    pass  # A mode-pick logging failure must preserve the creation receipt.

    def saved_selection(self, pid, tracks, recipe):
        """Record the same save evidence for every ordinary recording playlist."""
        playlist = self.access.playlists.get_playlist(pid)
        result = {'pid': pid, 'new_ytm': None, 'added': playlist.track_count,
                  'playlist_url': playlist_url(pid), 'status': 'confirmed'}
        self._confirmed_effects(result, recipe)
        return result

    def home(self, name, tracks, recipe, *, intent=None, navigate=True):
        if not tracks:
            raise ValueError('Keep at least one track to create a playlist.')
        recordings = [track['recording_id'] for track in tracks if isinstance(track, dict)
                      and type(track.get('recording_id')) is int and 0 < track['recording_id'] < 2**63]
        if self.mix_playback is not None and recordings:
            playable = self.mix_playback(recordings)
            selected = []
            for track in tracks:
                if not isinstance(track, dict):
                    continue
                recording = track.get('recording_id')
                if recording is None:
                    selected.append(track)
                elif type(recording) is int and (detail := playable.get(recording)):
                    selected.append({**track, **detail})
            tracks = selected
            if not tracks:
                raise ActionInputError('mix_tracks_unavailable')
        preview = recipe.get('version_policy') if isinstance(recipe, dict) else None
        preview = preview if isinstance(preview, dict) else {}
        try:
            account_id, client = self.access.resolve()
        except ActionInputError as exc:
            if exc.code not in ('main_account_required', 'account_disconnected'):
                raise
            account_id = (next((account.id for account in self.access.accounts.get_accounts()
                                if account.is_master), None)
                          if exc.code == 'account_disconnected' else None)
            client = None
        pid = self.save_playlist(name, tracks, membership_revision=preview.get('membership_revision'),
                                 recipe=recipe, account_id=account_id, now=self.now())
        result = self.saved_selection(pid, tracks, recipe)
        state = self.access.playlists.repository.mirror_state(pid)
        # An account-owned YouTube queue must retain the complete native mirror.
        # Without a cloud account, the ordinary saved recording queue is already
        # playable; waiting for a mirror would leave First sounds pending forever.
        native_selection = bool(account_id is not None and state and state['entries'] and all(
            item['source_type'] == 'youtube' and item['video_id']
            and item['source_pin_id'] is None and item['playback_source_policy'] != 'local'
            for item in state['entries']))
        if native_selection:
            result['mirror_pending'] = True
        if client is not None:
            outcome = None
            try:
                # The saved local order owns this launch. Native playback starts
                # only after the complete projection is confirmed by readback.
                outcome = self.access.playlists.reconcile_mirror(pid, {account_id: client})
                if native_selection and outcome in ('pending_create', 'pending_update'):
                    deadline = time.monotonic() + MIRROR_LAUNCH_WAIT_S
                    while outcome in ('pending_create', 'pending_update') and time.monotonic() < deadline:
                        time.sleep(0.2)
                        outcome = self.access.playlists.reconcile_mirror(pid, {account_id: client})
                plan = self.access.playlists.playback_plan(pid)
                if plan['kind'] == 'provider' and plan.get('first_video_id'):
                    remote = plan['provider_id']
                    result['new_ytm'] = remote
                    result['first_video_id'] = plan['first_video_id']
                    result.pop('mirror_pending', None)
                    if navigate:
                        self.navigate(client, remote, intent, plan['first_video_id'])
                elif native_selection:
                    result['mirror_pending'] = True
                    logger.info('Mix Tape native launch pending for playlist %s: mirror=%s, plan=%s',
                                pid, outcome, plan['kind'])
            except Exception:
                if native_selection:
                    result['mirror_pending'] = True
                logger.warning('Mix Tape mirror failed for playlist %s', pid, exc_info=True)
        return result
