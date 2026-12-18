"""One application's Road Trip draft mutations and generation-scoped build jobs."""
from copy import deepcopy
import hashlib
import json
import logging
import random
import threading
from dataclasses import dataclass
from uuid import uuid4

from yt_playlist.rec import road_trip_state as road_trip
from yt_playlist.rec.road_trip_artists import recipe_inputs
from yt_playlist.rec.road_trip_axes import canonical_genre
from yt_playlist.rec.road_trip_rules import sync_build_progress
from yt_playlist.util.matching import identity_key


@dataclass(frozen=True)
class _Build:
    recipe_id: int
    generation: str
    client: object


class RoadTripDrafts:
    def __init__(self, repository, transitions, acquisition, *, now, work, spawn,
                 artist_genre, served, identity, record, draft_recordings, identity_keys=None):
        self.repository, self.transitions, self.acquisition = repository, transitions, acquisition
        self.now, self.work, self.spawn = now, work, spawn
        self.artist_genre, self.served, self.identity, self.record = artist_genre, served, identity, record
        self.identity_keys = identity_keys
        self.draft_recordings = draft_recordings
        self._lock = threading.RLock()
        self._jobs = {}

    def _read(self, recipe_id):
        state = self.repository.get_road_trip_draft(recipe_id)
        return self._normalize(recipe_id, state) if state is not None else None

    def _normalize(self, recipe_id, state):
        state = dict(state)
        inputs = state.get('inputs') or {}
        if inputs.get('artists') and 'artist_refs' not in inputs:
            recipe = self.repository.get_road_trip_recipe(recipe_id)
            if recipe and recipe.get('artist_refs'):
                saved = recipe_inputs(recipe)
                state['inputs'] = {**inputs, 'artists': saved['artists'], 'artist_refs': saved['artist_refs']}
        return self.transitions.normalize(state, self.now())

    def _replace(self, recipe_id, state, client):
        """A user change invalidates every acquisition based on the preceding state."""
        state['generation'] = uuid4().hex
        state['revision'] = uuid4().hex
        state['build_error'] = None
        if client is None and state.get('building'):
            state.update(self.transitions.finish(state, self.now()))
        self.repository.save_road_trip_draft(recipe_id, state, self.now())
        self._jobs.pop(recipe_id, None)
        job = None
        if state.get('building') and client is not None:
            job = _Build(recipe_id, state['generation'], client)
            self._jobs[recipe_id] = job
        return job

    def save_recipe(self, recipe_id, name, own_pct, artists, genres, target_minutes, *,
                    familiarity_pct, blacklist_genres, client, broad_genres=None, song_source='all'):
        """Resolve a genre for any newly added artist, save the recipe, then refresh its draft."""
        artists, genres, broad = list(artists), list(genres), list(broad_genres or ())
        previous = self.repository.get_road_trip_recipe(recipe_id) if recipe_id is not None else None
        previous_artists = {a.casefold() for a in recipe_inputs(previous or {})['artists']}
        known_genres = {canonical_genre(g) for g in genres}
        for artist in artists:
            if artist.casefold() in previous_artists:
                continue
            genre = canonical_genre(self.artist_genre(artist))
            if genre and genre not in known_genres:
                genres.append(genre)
                known_genres.add(genre)
        with self._lock:
            recipe_id = self.repository.save_road_trip_recipe(
                recipe_id, name, own_pct, artists, genres, target_minutes, self.now(),
                familiarity_pct=familiarity_pct, blacklist_genres=blacklist_genres,
                broad_genres=broad, song_source='all')
            state = self.repository.get_road_trip_draft(recipe_id)
            job = None
            if state is not None:
                # The edit compares the inputs used by the draft with the recipe just saved.
                state = self.transitions.normalize(state, self.now())
                recipe = self.repository.get_road_trip_recipe(recipe_id)
                state = self.transitions.apply_recipe(state, recipe, self.now())
                job = self._replace(recipe_id, state, client)
        self._launch(job)
        return recipe_id

    def build(self, recipe_id, client, *, initial_targets=None):
        with self._lock:
            recipe = self.repository.get_road_trip_recipe(recipe_id)
            if recipe is None:
                return None
            previous = self.repository.get_road_trip_draft(recipe_id) or {}
            state = self.transitions.start(recipe, self.now(), random.randrange(1 << 30),
                                         previous.get('picks'), initial_targets=initial_targets)
            if client is None:
                state = self.transitions.finish(state, self.now())
                if not state['picks']:
                    return state
            job = self._replace(recipe_id, state, client)
        self._launch(job)
        return state

    def tilt(self, recipe_id, party, axis, share, client):
        """Set the requested percentage and proportionally rebalance the rest of its slider group."""
        return self._mutate(recipe_id, client,
            lambda state: self.transitions.tilt(state, party, axis, share, self.now()))

    def unpin(self, recipe_id, party, axis, client):
        """Reset this genre or year group to follow the available tracks again."""
        return self._mutate(recipe_id, client,
            lambda state: self.transitions.unpin(state, party, axis, self.now()))

    def reroll(self, recipe_id, index, client):
        """Cross out one slot; the recipe fills it back in with something else of the same side."""
        return self._mutate(recipe_id, client,
            lambda state: self.transitions.reroll(state, index, self.now()))

    def shuffle(self, recipe_id, client):
        """A different draw from the same pool: no network, new seed."""
        def change(state):
            state["seed"] = random.randrange(1 << 30)
            return self.transitions.repick(state, self.now())
        return self._mutate(recipe_id, client, change)

    def _mutate(self, recipe_id, client, change):
        with self._lock:
            state = self._read(recipe_id)
            if state is None:
                return None
            state = change(state)
            job = self._replace(recipe_id, state, client)
        self._launch(job)
        return state

    def progress_revision(self, recipe_id):
        with self._lock:
            state = self.repository.get_road_trip_draft(recipe_id)
            if state is None:
                return None
            job = self._jobs.get(recipe_id)
            if state.get('building') and (job is None or job.generation != state.get('generation')):
                return None
            stats = state.get('stats') or {}
            return (
                f"{int(bool(state.get('building')))}:{state.get('phase') or ''}:"
                f"{len(state.get('done_inputs') or ())}:{len(state.get('pending') or ())}:"
                f"{stats.get('own_count', 0)}:{stats.get('their_count', 0)}"
            )

    def view(self, recipe_id=None):
        with self._lock:
            entry = (None if recipe_id is None else
                     {'recipe_id': recipe_id, 'state': self.repository.get_road_trip_draft(recipe_id)})
            if recipe_id is None:
                entry = self.repository.latest_road_trip_draft()
            if not entry or entry['state'] is None:
                return None
            rid = entry['recipe_id']
            before_revision = entry['state'].get('revision')
            job = self._jobs.get(rid)
            orphaned = bool(entry['state'].get('building') and (job is None or job.generation != entry['state'].get('generation')))
            check_norm_diff = (not orphaned and not entry['state'].get('building') and before_revision is not None)
            original = ({k: (v if k == 'pool' else deepcopy(v)) for k, v in entry['state'].items()}
                        if check_norm_diff else None)
            state = self._normalize(rid, entry['state'])
            if orphaned:
                # A process restart can leave a persisted build without a job.
                state = self.transitions.finish(state, self.now())
            changed = orphaned or (check_norm_diff and state != original)
            if changed and before_revision is not None:
                state['revision'] = uuid4().hex
        if changed and before_revision is not None:
            def _persist_updated():
                with self._lock:
                    current_job = self._jobs.get(rid)
                    if current_job is None or current_job.generation != state.get('generation'):
                        self.repository.replace_road_trip_draft(rid, state, self.now(),
                                                                   expected_revision=before_revision)

            if callable(getattr(self.work, 'command', None)):
                self.work.command(_persist_updated)
            else:
                _persist_updated()
        return {'recipe_id': rid, 'state': state}

    def view_with_measurement(self, recipe_id=None):
        """The draft to show, recording one impression per distinct shown content.

        Progress polls of an unchanged draft are one offer, rather than new opportunities.
        """
        entry = self.view(recipe_id)
        if entry is None:
            return None
        state, rid = entry['state'], entry['recipe_id']
        tracks = road_trip.draft_tracks(state)
        digest_input = {
            'rid': rid,
            'revision': state.get('revision'),
            'tracks': [(t.get('key'), t.get('video_id'), t.get('source')) for t in tracks],
            'seed': state.get('seed'),
            'own_pct': state.get('own_pct'),
            'familiarity_pct': state.get('familiarity_pct'),
            'targets': state.get('targets'),
            'blacklist_genres': state.get('blacklist_genres'),
        }
        fingerprint = hashlib.sha256(json.dumps(digest_input, sort_keys=True).encode()).hexdigest()[:16]
        request_id = f"road-trip:{rid}:{fingerprint}"
        if not self.served(request_id):
            missing_videos = [t['video_id'] for t in tracks if not t.get('key') and t.get('video_id')]
            resolved_keys = (
                self.identity_keys(missing_videos)
                if missing_videos and callable(self.identity_keys) else {}
            )
            self.record("road_trip", [
                {**track, "key": track.get('key') or (resolved_keys.get(track['video_id']) if callable(self.identity_keys)
                                                      else (self.identity(track['video_id']) if track['video_id'] else None))
                                or identity_key(track["title"], track["artist"]),
                 "out_of_corpus": track.get("source") == "theirs"} for track in tracks],
                self.now(), lane="draft", ranker="road-trip-mix", request_id=request_id,
                provenance={"recipe_id": rid, "seed": state.get("seed"),
                            "own_pct": state.get("own_pct"),
                            "familiarity_pct": state.get("familiarity_pct"),
                            "targets": state.get("targets"), "blacklist_genres": state.get("blacklist_genres")})
        # Drafts retain recording keys. Resolve them together when rendering
        # so reopening a draft also follows current catalog redirects.
        keys = {track['key'] for track in tracks if track.get('key')}
        if keys:
            ids = self.draft_recordings(keys)
            tracks = [{**track, 'recording_id': ids.get(track.get('key'))} for track in tracks]
        return {"tracks": tracks, "recipe_id": rid, "state": state}

    def delete(self, recipe_id, *, recipe=False):
        with self._lock:
            self._jobs.pop(recipe_id, None)
            delete = (self.repository.delete_road_trip_recipe if recipe else
                      self.repository.delete_road_trip_draft)
            delete(recipe_id)

    def for_save(self, recipe_id):
        with self._lock:
            return self.repository.get_road_trip_recipe(recipe_id), self._read(recipe_id)

    def save_playlist(self, recipe_id, source, create):
        with self._lock:
            current = self._read(recipe_id)
            if current is None:
                return None
            if current.get('saved_revision', current.get('device_saved_revision')) == source.get('revision'):
                return int(current['saved_playlist_id'].split(':', 1)[-1])
            if current.get('revision') != source.get('revision'):
                return None
            playlist_id = create()
            reference = f'playlist:{playlist_id}'
            self.repository.set_road_trip_last_playlist(recipe_id, reference)
            self._replace(recipe_id, {**source, 'saved_playlist_id': reference,
                                     'saved_revision': source['revision']}, None)
            return playlist_id

    def _current(self, job):
        if self._jobs.get(job.recipe_id) is not job:
            return None
        state = self.repository.get_road_trip_draft(job.recipe_id)
        return state if state is not None and state.get('generation') == job.generation else None

    def _publish(self, job, state):
        with self._lock:
            if self._current(job) is None:
                return False
            revision = state['revision']
            replacement = {**state, 'revision': uuid4().hex}
            published = self.repository.replace_road_trip_draft(
                job.recipe_id, replacement, self.now(), expected_revision=revision)
            if published:
                state['revision'] = replacement['revision']
            return published

    def _launch(self, job):
        if job is None:
            return
        run = None
        try:
            run = self.work.worker('road_trip', self._run, job, outcome=lambda: job)
            self.spawn(run)
        except BaseException:
            if run is not None:
                run.release()
            self._finish(job, 'Could not start the build.')
            raise

    def _run(self, job):
        error = None
        revision = None
        try:
            while True:
                with self._lock:
                    state = self._current(job)
                if state is None:
                    return
                revision = state['revision']
                if not state.get('pending'):
                    break
                # Only the detached state is changed during slow acquisition.
                # User edits can proceed and invalidate this exact revision.
                self.acquisition.add(state, job.client, state['pending'].pop(0), self.now())
                if not self._publish(job, state):
                    return
                revision = state['revision']
            if state.get('own_facts_left'):
                state['phase'] = 'mine'
                sync_build_progress(state, reset=True)
                if not self._publish(job, state):
                    return
                revision = state['revision']
                self.acquisition.fill(state, self.now())
                if self._publish(job, state):
                    revision = state['revision']
        except Exception as exc:
            logging.getLogger(__name__).exception('Road Trip acquisition failed for recipe %s generation %s',
                                                  job.recipe_id, job.generation)
            error = str(exc) or type(exc).__name__
            raise
        finally:
            self._finish(job, error, revision)

    def _finish(self, job, error, revision=None):
        with self._lock:
            try:
                state = self._current(job)
                if state is not None and (revision is None or state.get('revision') == revision):
                    if error:
                        state['build_error'] = error
                    state = self.transitions.finish(state, self.now())
                    self._publish(job, state)
            finally:
                # An old worker never clears the replacement job's ownership.
                if self._jobs.get(job.recipe_id) is job:
                    self._jobs.pop(job.recipe_id)
