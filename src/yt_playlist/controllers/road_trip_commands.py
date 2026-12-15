"""Complete Road Trip page, recipe, acquisition and generated-save commands."""
from collections import Counter
from copy import deepcopy

from yt_playlist.rec.road_trip_artists import selected_artist
from yt_playlist.rec.road_trip_rules import draft_tracks
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.artist_policy import token
from yt_playlist.core.road_trip_contract import youtube_artist_choice
from yt_playlist.util.navigation import playlist_url
from yt_playlist.util.thumbnails import best_thumb


BLANK_RECIPE = {'id': None, 'name': '', 'own_pct': 50, 'familiarity_pct': 50,
                'target_minutes': 60, 'artists': [], 'genres': [], 'broad_genres': [], 'blacklist_genres': []}


class RoadTripCommands:
    def __init__(self, recipes, drafts, *, account, generated, artist_genre, logger, artist_identity=None,
                 save_playlist=None):
        self.recipes, self.drafts = recipes, drafts
        self.account, self.generated, self.artist_genre, self.logger = account, generated, artist_genre, logger
        self.artist_identity = artist_identity
        self.save_playlist = save_playlist

    def client(self):
        try:
            return self.account()[1]
        except ValueError:
            return None

    def page(self, recipe_id=None, *, error=None, blank=False):
        entry = None if blank else self.drafts.view_with_measurement(recipe_id)
        draft = None
        if entry:
            draft = {**entry, 'state': {**entry['state'], 'build_error': bool(entry['state'].get('build_error'))}}
        loaded = recipe_id if recipe_id is not None else (draft or {}).get('recipe_id')
        recipe = None if blank or loaded is None else self.recipes.get_road_trip_recipe(loaded)
        form_recipe = recipe or dict(BLANK_RECIPE)
        artist_thumbnails = {}
        if draft:
            inputs = draft['state'].get('inputs') or {}
            artist_refs = form_recipe.get('artist_refs') or inputs.get('artist_refs') or {}
            artists = list(artist_refs) if artist_refs else list(form_recipe.get('artists') or inputs.get('artists') or ())
            if artists:
                for row in draft['state'].get('pool') or ():
                    thumb = row.get('thumbnail')
                    if not thumb:
                        continue
                    key = selected_artist(row, artists, artist_refs, include_origin=True)
                    if key and key not in artist_thumbnails:
                        artist_thumbnails[key] = thumb
        return {'recipes': self.recipes.list_road_trip_recipes(), 'draft': draft,
                'error': error, 'form_recipe': form_recipe, 'artist_thumbnails': artist_thumbnails}

    def save_recipe(self, *args, **kwargs):
        return self.drafts.save_recipe(*args, **kwargs, client=self.client())

    def build(self, recipe_id, *, initial_targets=None):
        recipe = self.recipes.get_road_trip_recipe(recipe_id)
        if recipe is None:
            return {'missing': True}
        client = self.client()
        state = self.drafts.build(recipe_id, client, initial_targets=initial_targets)
        if state is None:
            return {'missing': True}
        if not state['building'] and not state['picks']:
            return {'error': f'Couldn\'t build "{recipe["name"]}" - no tracks found.'}
        return {}

    def tilt(self, recipe_id, party, axis, share):
        return self.drafts.tilt(recipe_id, party, axis, share, self.client())

    def unpin(self, recipe_id, party, axis):
        return self.drafts.unpin(recipe_id, party, axis, self.client())

    def reroll(self, recipe_id, index):
        return self.drafts.reroll(recipe_id, index, self.client())

    def shuffle(self, recipe_id):
        return self.drafts.shuffle(recipe_id, self.client())

    def delete(self, recipe_id, *, recipe=False):
        self.drafts.delete(recipe_id, recipe=recipe)

    def admit_save(self):
        return self.generated().admit()

    def save(self, recipe_id, intent, launch_id='', *, membership_revision=None, draft_revision=None):
        recipe, state = self.drafts.for_save(recipe_id)
        result = {'name': f'Road Trip: {recipe["name"]}' if recipe else 'Road Trip', 'launch_id': launch_id}
        if recipe is None or state is None:
            return {**result, 'error': 'That playlist is gone - build it again.'}
        versions = state.get('version_policy') or {}
        if (membership_revision is not None
                and membership_revision != versions.get('membership_revision', '0')):
            return {**result, 'error': str(ActionInputError('version_preview_changed'))}
        tracks = draft_tracks(state)
        if not tracks:
            return {**result, 'error': str(ActionInputError('playlist_tracks_required'))}
        stats = state['stats']
        evidence = {'model': 'road_trip', 'road_trip_recipe_id': recipe_id, 'journey': 'road_trip',
                    **{key: state[key] for key in ('own_pct', 'familiarity_pct', 'target_minutes')},
                    'achieved_minutes': stats.get('minutes'), 'own_count': stats.get('own_count'),
                    'their_count': stats.get('their_count')}
        if 'version_policy' in state:
            evidence['version_policy'] = deepcopy(state['version_policy'])
        saved_revision = state.get('saved_revision', state.get('device_saved_revision'))
        if draft_revision is not None and draft_revision not in (state.get('revision'), saved_revision):
            return {**result, 'error': str(ActionInputError('device_playlist_changed'))}
        try:
            if draft_revision and draft_revision == saved_revision:
                state = {**state, 'revision': draft_revision}
            pid = self.drafts.save_playlist(recipe_id, state, lambda: self.save_playlist(
                result['name'], tracks,
                recipe=evidence, now=self.drafts.now()))
            if pid is None:
                return {**result, 'error': str(ActionInputError('device_playlist_changed'))}
            self.generated().saved_selection(pid, tracks, evidence)
            result.update(ytm=None, pid=pid, added=len(tracks), destination_url=playlist_url(pid))
        except ActionInputError as exc:
            result['error'] = str(exc)
        except Exception:
            self.logger.exception('save road trip %s failed', recipe_id)
            result['error'] = 'This playlist has not been saved.'
        return result

    def autocomplete(self, query):
        if not query or (client := self.client()) is None:
            return []
        try:
            rows = client.search(query, filter='artists') or []
        except Exception:
            return []
        options = {}
        for row in rows[:8]:
            name = row.get('artist') or row.get('title')
            if not name:
                continue
            channel = row.get('browseId')
            selection = youtube_artist_choice(channel, name)
            if selection is None:
                options.setdefault((None, name), (name, None, None))
                continue
            identity = self.artist_identity(channel) if self.artist_identity else None
            key = selection if identity is None else token(identity)
            options.setdefault((channel, None), ({'key': key, 'name': name}, channel, row.get('thumbnails')))
        names = Counter((option['name'] if channel else option).casefold()
                        for option, channel, _ in options.values())
        for option, channel, thumbnails in options.values():
            if not channel:
                continue
            if thumb := best_thumb(thumbnails):
                option['thumbnail'] = thumb
            if names[option['name'].casefold()] > 1:
                option['channel'] = channel
        return [option for option, _, _ in options.values()]
