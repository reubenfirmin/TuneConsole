"""Recipe decisions and ordered draft publication through SQLite and file access."""
from uuid import uuid4

from yt_playlist.core import road_trip_contract as policy
from yt_playlist.core.catalog_state import rekey_state
from yt_playlist.core.worker_coordinator import finalize, finalizer
from yt_playlist.util.genre_catalog import normalize


class RoadTrips:
    def __init__(self, repository, recovery, artists):
        self.repository, self.recovery = repository, recovery
        self.artists = artists

    def list_road_trip_recipes(self):
        return self.repository.list_road_trip_recipes()

    def get_road_trip_recipe(self, recipe_id):
        return self.repository.get_road_trip_recipe(recipe_id)

    def save_road_trip_recipe(self, recipe_id, name, own_pct, artists, genres,
                              target_minutes, now, familiarity_pct=policy.DEFAULT_FAMILIARITY_PCT,
                              blacklist_genres=None, broad_genres=None, song_source='all'):
        policy.validate_recipe_values(own_pct, familiarity_pct, target_minutes, now)
        excluded = blacklist_genres or []
        broad = broad_genres or []
        values = dict(name=name, own_pct=own_pct, target_minutes=target_minutes, familiarity_pct=familiarity_pct,
                      updated_at=now)
        policy.validate_selections(artists, genres, excluded, broad)
        with self.repository.transaction():
            resolved_artists = []
            for label in artists:
                if label.startswith(policy.YOUTUBE_ARTIST_PREFIX):
                    choice = policy.parse_youtube_artist_choice(label)
                    if choice is None:
                        raise ValueError('Invalid YouTube artist selection')
                    channel, name = choice
                    identity = self.artists.ensure_artist(name, provider='youtube', provider_id=channel)
                    resolved_artists.append((name, identity))
                    continue
                identity = None
                if label.startswith('@artist:'):
                    try:
                        identity = int(label.removeprefix('@artist:'))
                    except ValueError:
                        resolved_artists.append((label, None))
                        continue
                candidates = self.repository.artist_candidates(label, artist_id=identity)
                resolved_artists.append((label, policy.select_identity(candidates)))
            resolved_genres, custom = [], {}
            for role, labels in (('include', genres), ('broad', broad), ('exclude', excluded)):
                identities = []
                for label in labels:
                    candidates = self.repository.genre_candidates(label, normalize(label))
                    identity = policy.select_identity(candidates, ambiguous='Ambiguous genre label: '+label)
                    if identity is None:
                        identity = policy.custom_genre_key(label)
                        if identity not in custom:
                            if self.repository.genre_key_exists(identity):
                                raise ValueError('Custom genre key collides with an existing identity: '+label)
                            custom[identity] = label
                    identities.append((label, identity))
                resolved_genres.append((role, identities))
            selections = policy.recipe_selections(resolved_artists, resolved_genres, song_source=song_source)
            for key, label in custom.items():
                self.repository.insert_custom_genre(key, label)
            return self.repository.save_recipe(recipe_id, values, selections=selections)

    def delete_road_trip_recipe(self, recipe_id):
        self.repository.delete_road_trip_recipe(recipe_id)

    def _read(self, facts):
        if facts is None:
            return None
        row = facts['row']
        state = self.recovery.read((row['recovery_filename'], row['recovery_digest'], row['recovery_bytes']),
                                   kind='road-trip-draft', owner=row['id'])
        return policy.restore_draft(state, row['revision'], facts['selections'])

    def get_road_trip_draft(self, recipe_id):
        with self.recovery.retained():
            return self._read(self.repository.draft_facts(recipe_id))

    def latest_road_trip_draft(self):
        with self.recovery.retained():
            facts = self.repository.draft_facts(latest=True)
            return {'recipe_id':facts['recipe_id'], 'state':self._read(facts)} if facts else None

    def save_road_trip_draft(self, recipe_id, state, now):
        self._save(recipe_id, state, now)

    def replace_road_trip_draft(self, recipe_id, state, now, *, expected_revision):
        return self._save(recipe_id, state, now, expected_revision=expected_revision, conditional=True)

    def _save(self, recipe_id, state, now, *, expected_revision=None, conditional=False):
        if conditional:
            current = self.repository.draft_owner(recipe_id)
            if current is None or current['revision'] != expected_revision:
                return False
        revision, status, recovery, selected = policy.draft_document(state)

        @finalizer
        def capture_destination():
            with self.repository.transaction():
                current = self.repository.draft_owner(recipe_id)
                if conditional and (current is None or current['revision'] != expected_revision):
                    return None
                owner = current['id'] if current else uuid4().hex
                account = current['account_id'] if current else self.repository.master_account()
                selections = []
                captured = set()
                for kind, source, candidate in selected:
                    if (source not in captured and candidate.get('local_id') != source
                            and self.repository.source_type(source) != 'local'):
                        self.repository.captured_video(source, identity_key='@unresolved-video:'+source,
                            title=candidate.get('title') or '', artist=candidate.get('artist') or '', now=now)
                        captured.add(source)
                    selections.append((kind, source))
                return owner, account, selections

        with self.recovery.retained():
            for _ in range(3):
                destination = capture_destination()
                if destination is None:
                    return False
                owner, account, selections = destination
                # File serialization/publication stays outside write ownership;
                # save_draft rechecks the concrete owner and expected revision.
                integrity = self.recovery.describe('road-trip-draft', owner, recovery)
                file_id = finalize(self.repository.reserve_draft_file, owner, integrity)
                reference = self.recovery.publish_reserved(file_id, 'road-trip-draft', owner, recovery,
                                                            expected=integrity)
                if finalize(self.repository.save_draft, recipe_id, owner, account, revision, status,
                            reference, selections, now, file_id=file_id,
                            expected_revision=expected_revision, conditional=conditional):
                    return True
                if conditional:
                    return False
            raise RuntimeError('Draft identity changed repeatedly during publication')

    def delete_road_trip_draft(self, recipe_id):
        self.repository.delete_road_trip_draft(recipe_id)

    def rekey_recordings(self, keymap):
        with self.recovery.retained():
            for recipe in self.repository.draft_updated_ats():
                facts = self.repository.draft_facts(recipe)
                if facts is None:
                    continue
                value = self._read(facts)
                try:
                    revised = rekey_state(value, keymap)
                except ValueError:
                    continue
                if revised == value:
                    continue
                row = facts['row']
                revision = revised['revision'] = uuid4().hex
                revised.pop('picks')
                revised.pop('banned')
                integrity = self.recovery.describe('road-trip-draft', row['id'], revised)
                file_id = finalize(self.repository.reserve_draft_file, row['id'], integrity)
                reference = self.recovery.publish_reserved(file_id, 'road-trip-draft', row['id'], revised,
                                                           expected=integrity)
                saved = finalize(self.repository.rekey_draft_reference, row['id'], row['revision'],
                                 revision, reference, file_id=file_id)
                if not saved:
                    raise RuntimeError('Draft changed during catalog key update')

    def set_road_trip_last_playlist(self, recipe_id, playlist_ytm):
        self.repository.set_road_trip_last_playlist(recipe_id, playlist_ytm)
