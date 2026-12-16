"""Assemble Home's navigation and the selected tab."""
from yt_playlist.rec import growth_access, home_preferences, onboarding


PANELS = ('unlocks', 'directions', 'radio', 'album-choices', 'tv', 'discover', 'rediscover', 'recent', 'notices')


class PanelLocked(Exception):
    pass


class HomeQuery:
    def __init__(self, settings, accounts, model, board, *, artists_required, setup_completed,
                 update, recap, spotify, radio, radio_tracks, revisit, access, earned, visit,
                 growth, reminders, albums, stories, preferred, tv_minutes, actions, sync, writable, vibes_access,
                 spotify_history=None, radio_active=None):
        self.settings, self.accounts, self.model, self.board = settings, accounts, model, board
        self.artists_required, self.setup_completed = artists_required, setup_completed
        self.update, self.recap, self.spotify, self.radio, self.radio_tracks = update, recap, spotify, radio, radio_tracks
        self.spotify_history = spotify_history or (lambda *, status_only=False: None)
        self.radio_active = radio_active or (lambda: False)
        self.revisit, self.access, self.earned, self.visit = revisit, access, earned, visit
        self.growth, self.albums, self.stories, self.preferred = growth, albums, stories, preferred
        self.reminders = reminders
        self.vibes_access = vibes_access
        self.tv_minutes, self.actions, self.sync, self.writable = tv_minutes, actions, sync, writable

    def page(self, now, *, requested=None, fragment=False, launch=None, flash=None, toast=None, attempt=0):
        admitted = set(self.earned()) | {'unlocks', 'notices'}

        def open_panel(panel):
            if panel not in admitted and self.access(panel):
                admitted.add(panel)
                admitted.update(growth_access.main_path_through(panel).intersection(PANELS))
            return panel in admitted

        preferred = self.preferred()
        panel = requested or ('radio' if launch else preferred)
        if not open_panel(panel):
            if fragment:
                raise PanelLocked
            override = self.settings.get_setting('home_format')
            automatic = override not in {*home_preferences.PANELS, 'both'}
            panel = ('album-choices' if requested is None and automatic and panel == 'directions'
                     and open_panel('album-choices') else 'unlocks')
        artists_required = False
        getting_started = False
        if panel in ('unlocks', 'notices') and not admitted.intersection(home_preferences.PANELS.values()):
            artists_required = self.artists_required()
            getting_started = ((artists_required or not self.setup_completed())
                               and not any(open_panel(area) for area in home_preferences.PANELS.values()))
        shell = not fragment or panel in ('unlocks', 'notices')
        update = self.update() if shell else None
        spotify = self.spotify(status_only=True) if shell else None
        spotify_history = self.spotify_history(status_only=True) if shell else None
        if spotify and spotify.get('dismissed'):
            spotify = None
        if spotify_history and spotify_history.get('dismissed'):
            spotify_history = None
        if spotify and (panel == 'notices' or getting_started):
            spotify = self.spotify()
        if spotify_history and (panel == 'notices' or getting_started):
            spotify_history = self.spotify_history()
        if fragment and panel not in ('unlocks', 'notices'):
            growth = {'vibes_access': self.vibes_access(), 'open_areas': sorted(admitted)}
        else:
            growth = self.growth(now)
            # Access is accumulated progress, needed by controls mounted by the
            # later fragment. It must be in the shell without selecting any music.
            growth['vibes_access'] = self.vibes_access()
        radio = None
        content = {}
        # Initial Home only resolves navigation and saved progress, unless an
        # active On Air session is already in memory and can render inline.
        active_radio = panel == 'radio' and not launch and not getting_started and self.radio_active()
        deferred = not fragment and not getting_started and panel not in ('unlocks', 'notices') and not active_radio
        if not getting_started and not deferred:
            self.visit(panel)
            if panel == 'directions':
                content = self.board.feed(self.board.load(now), now, lazy_tuning=True,
                                          record=self.writable(), path='/', attempt=attempt, complete_only=True)
                content['muted_count'] = len(self.model.muted_artists())
            if panel == 'radio':
                radio = self.radio(launch)
                content['radio_tracks'] = self.radio_tracks(radio['state']) if radio['state'].get('active') else []
            if panel == 'album-choices':
                content['album_board'] = self.albums(now)
            if panel == 'recent':
                content['story_board'] = self.stories(now)
            if panel == 'discover':
                content = self.board.discovery_query(None, now)
            if panel == 'rediscover':
                content = self.revisit(now)
        if shell:
            synced = self.settings.get_setting('last_sync_at') is not None
            reminders = {}
            dates = self.reminders(now) if panel == 'notices' else {
                node['id']: node.get('recommendation_at') for node in growth['nodes']}
            for identity, name in (('lastfm', 'lastfm_nudge'), ('takeout', 'takeout_nag')):
                reminders['show_' + name] = not getting_started and onboarding.integration_reminder_due(
                    recommendation_at=dates.get(identity),
                    dismissed_at=self.settings.get_setting(name + '_dismissed_at'), now=now)
            sync_status = self.sync(now)
            show_intro = synced and self.settings.get_setting('intro_dismissed') != '1'
            show_extension_setup = not admitted.intersection(home_preferences.PANELS.values())
            show_welcome = getting_started and self.settings.get_setting('onboard_welcome_dismissed') != '1'
            show_identities_nudge = (synced and len(self.accounts.get_accounts()) <= 1
                                     and self.settings.get_setting('identities_nudge_dismissed') != '1')
        else:
            reminders = {'show_lastfm_nudge': False, 'show_takeout_nag': False}
            sync_status = {}
            show_intro = False
            show_extension_setup = False
            show_welcome = False
            show_identities_nudge = False
        return {'growth': {**growth, 'open_areas': sorted(admitted)}, 'album_board': None, 'story_board': None,
            'home_default_panel': panel, 'home_panel_deferred': deferred, 'home_prepare_attempt': attempt,
            'home_radio_launch': launch, 'radio_bootstrap': radio,
            'tv_max_minutes': self.tv_minutes() if panel == 'tv' and not deferred else None,
            'actions': self.actions(now) if panel == 'notices' else [],
            'sync': sync_status,
            'flash': flash, 'toast': toast,
            'show_intro': show_intro,
            'show_extension_setup': show_extension_setup,
            'show_welcome': show_welcome,
            **reminders,
            'backend_update': update, 'show_backend_update': update is not None,
            'show_identities_nudge': show_identities_nudge,
            'onboarding': getting_started, 'onboard_artists_required': artists_required,
            'recap': self.recap(now) if panel == 'notices' else None,
            'spotify_library_job': spotify, 'spotify_history_job': spotify_history, **content}
