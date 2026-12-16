"""Coordinate discovery selection, scheduling, provenance and pool maintenance."""
import json
import logging
from uuid import uuid4

from yt_playlist.core import discovery_policy as policy
from yt_playlist.core import artist_reconciliation
from yt_playlist.core import discovery_origin_policy
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.core.db_diagnostics import database_operation
from yt_playlist.core.worker_coordinator import finalize, finalizer
from yt_playlist.util.music_catalog import source_fields

logger = logging.getLogger(__name__)


class Discovery:
    def prepare_track_reassociation(self, video, previous, target, association, now, *, merge_recordings):
        inputs = self.repository.track_reassociation_inputs(video, previous, target, merge_recordings=merge_recordings)
        member, sources = inputs['member'], inputs['sources']
        retain_member = bool(member and (merge_recordings or sources))
        found = member['found_at'] if merge_recordings and member else None
        if retain_member and not merge_recordings:
            found = min((row['first_found_at'] for row in sources if row['first_found_at'] is not None), default=now)
        return inputs, retain_member, found

    @finalizer
    def finish_track_reassociation(self, prepared, *, association=None):
        inputs, retain_member, found = prepared
        self.repository.finish_track_reassociation(inputs, retain_member=retain_member,
            membership_found=found, association=association)

    def __init__(self, repository, artists, eligibility, files, *, tracks, albums, genres,
                 metadata, keys, proposals=None, progress=None):
        self.repository, self.artists = repository, artists
        self.eligibility, self.files = eligibility, files
        self.proposals = proposals
        self.tracks, self.albums, self.genres = tracks, albums, genres
        self.metadata, self.keys = metadata, keys
        self.progress = progress

    def _origin(self, token, *, account_id=None, import_key=None):
        if not isinstance(token, str) or not token:
            raise ValueError('Discovery needs its source input')
        kind, _, value = token.partition(':')
        captured_account = None
        if kind == 'spotify_export':
            try:
                captured_account = int(value)
            except ValueError:
                pass
        facts = self.repository.origin_inputs(value if ':' in token else token, captured_account)
        genre = self.genres.resolve(value)[0] if kind == 'genre' else None
        return discovery_origin_policy.fields(token, facts, genre=genre, account_id=account_id, import_key=import_key)

    def reconcile_artist(self, previous, target, *, source):
        inputs = self.repository.artist_reconciliation_inputs(previous, target)
        origins = self.repository.origin_merge_inputs('artist_id', previous, target)
        origins = artist_reconciliation.origins_after_artist_move(origins, previous, target)
        candidate = artist_reconciliation.candidate(inputs['discovered_artists'], target)
        finalize(self.repository.apply_artist_reconciliation, previous, target, inputs, origins, candidate)

    def select_starter_artist(self, name, browse_id, thumbnail, selected, now):
        identity = self.artists.ensure_artist(name, provider='youtube', provider_id=browse_id)
        if selected and self.repository.starter_count(identity) >= policy.STARTER_LIMIT:
            raise ValueError('Choose up to 12 artists to start.')
        source = 'artist_start:' + browse_id
        origin = self._origin(source) if selected else None
        self.repository.set_starter_artist(identity, thumbnail, selected, now,
            score=policy.STARTER_SCORE, maximum=policy.STARTER_LIMIT, origin=origin)
        artists = self.starter_artists()
        if self.progress is not None:
            self.progress.record(now, facts={'has_artist_picks': len(artists) >= 3})
        return artists

    def starter_artists(self):
        return self.repository.starter_artists()

    def starter_tracks(self):
        rows = self.repository.starter_track_rows(self.eligibility.maximum_duration())
        return policy.starter_tracks(rows)

    def select_starter_song(self, video_id, now):
        result = self.repository.select_starter_song(video_id, now)
        if self.progress is not None and self.starter_tracks():
            self.progress.record(now, usable=('first',))
        return result

    def starter_songs(self):
        return self.repository.starter_songs()

    def starter_song_videos(self):
        return self.repository.starter_song_videos()

    def interested_artists(self, limit=None):
        return self.repository.interested_artists(weights=policy.INTEREST_WEIGHTS, limit=limit)

    def artists_due_for_scan(self, now, ttl_days=policy.SCAN_DAYS, budget=policy.SCAN_BUDGET,
                             artist_limit=None, *, with_ids=False, require_channel=False):
        artists = self.interested_artists(limit=artist_limit)
        if require_channel:
            artists = [artist for artist in artists if artist.get('browse_id')]
        scanned = self.repository.artist_scan_times([artist['artist_id'] for artist in artists])
        due = policy.scans_due(artists, scanned, now, ttl_days, budget)
        return due if with_ids else [artist['artist'] for artist in due]

    def mark_scanned(self, artist, now):
        finalize(self.repository.mark_scanned, self.artists.state_id(artist), now)

    def artist_images_due(self, artist_ids, now):
        return self.repository.artist_images_due(list(dict.fromkeys(artist_ids))[:policy.ARTWORK_COHORT], now)

    @finalizer
    def record_artist_image(self, artist_id, thumbnail, now, *, retry_after=policy.ARTWORK_RETRY_SECONDS):
        self.repository.record_artist_image(artist_id, thumbnail, retry_at=now + retry_after)

    def get_discovered_artists(self):
        with self.files.retained():
            rows = self.repository.discovered_artist_rows()
            result = []
            for row in rows:
                explanation = (self.files.read(
                    (row['recovery_filename'], row['recovery_digest'], row['recovery_bytes']),
                    kind='discovery-candidate', owner=row['artist_id'])
                    if row['recovery_filename'] is not None else {'because': [], 'fits': []})
                result.append({'artist': row['display_artist'], 'artist_id': row['artist_id'],
                    **{field: row[field] for field in ('score', 'thumbnail', 'found_at', 'last_shown', 'genre',
                                                     'first_shown', 'offered_count')}, **explanation})
            return result

    def discovery_counts(self):
        return self.repository.discovery_counts()

    def discovery_track_view(self, now, gc_days):
        return [{**row, 'gc_at': policy.expiry(row['first_shown'], gc_days)}
                for row in self.repository.discovery_track_rows()]

    def discovery_album_view(self, now, gc_days):
        return [{**row, 'gc_at': policy.expiry(row['first_shown'], gc_days)}
                for row in self.repository.discovery_album_rows()]

    def discovery_artist_view(self, now, gc_days):
        return [{**row, 'gc_at': policy.expiry(row['first_shown'], gc_days)}
                for row in self.repository.discovery_artist_rows()]

    def mark_offered(self, kind, ids, now):
        return self.record_discovery_impressions(kind, ids, 'offer:' + uuid4().hex, now)

    def mark_shown(self, kind, ids, now):
        return self.mark_offered(kind, ids, now)

    def record_discovery_impressions(self, kind, ids, view_id, now, *, recording_ids=(), surface=None, offer_id=None):
        """Record actual visible recommendations or confirmed plays, never queue assembly.

        Every feature uses these retained presentation facts. Playback supplies
        the exact recording and listen ID. Visible recommendations retain the
        existing publication, starter menu, stream or playlist ID, so returning
        to the same offer cannot count again. The page ID is only diagnostic.
        Playback establishes exposure for expiry but does
        not count as a recommendation shown. Already-played history is not a
        recommendation. Later exposure never restarts the expiry clock.
        """
        presentation_id = 'offer:' + offer_id if offer_id is not None else view_id
        added = finalize(self.repository.record_discovery_impressions, kind, ids, presentation_id, now,
                         recording_ids=recording_ids)
        if added or not str(view_id).startswith('play:'):
            logger.info('Discovery presentation: kind=%s view=%s offer=%s surface=%s ids=%s recordings=%s added=%s',
                        kind, view_id, offer_id, surface or ('playback' if str(view_id).startswith('play:') else None),
                        ids, recording_ids, added)
        return added

    def record_track_played(self, recording_id, listen_id, now):
        if recording_id is not None:
            return self.record_discovery_impressions('track', (), 'play:' + str(listen_id), now,
                                                     recording_ids=(recording_id,))

    def merge_albums(self, previous, target):
        memberships = self.repository.album_merge_inputs(previous, target)
        origins = self.repository.origin_merge_inputs('album_id', previous, target)
        member = min((row['found_at'] for row in memberships), default=None)
        finalize(self.repository.apply_album_merge, previous, target, origins, member)

    def fetched_albums(self, browse_ids):
        return self.repository.fetched_albums(browse_ids)

    @finalizer
    def remember_album_fetch(self, browse):
        return self.repository.remember_album_fetch(browse)

    def discovered_albums_for_artist(self, artist):
        return self.repository.discovered_albums_for_artist(self.artists.resolve(artist))

    @finalizer
    def delete_discovered_albums(self, browse_ids):
        return self.repository.delete_discovered_albums(browse_ids)

    def prune_orphan_discovered_tracks(self, held_keys=()):
        gone = self.repository.orphan_track_keys() - set(held_keys)
        finalize(self.repository.delete_pool_entries, (), (), gone)
        return len(gone)

    def upsert_discovered_album(self, browse_id, artist, title, year, thumbnail, now, genre=None, *, artist_id=None):
        subject = self.artists.state_id(artist_id if artist_id is not None else artist)
        identity = self.albums.observe(browse_id, title=title, artist=artist, year=year, thumbnail=thumbnail,
            genre=genre, artist_id=subject, rank=1)
        finalize(self.repository.add_album_membership, identity, now)

    def upsert_discovered_artist(self, artist, score, because, fits, thumbnail, now, genre=None, *, artist_id=None,
                                 source='discovery', sources=None, takeout_import_id=None):
        explanation = {'because': because or [], 'fits': fits or []}
        if sources:
            explanation['sources'] = sources
        json.dumps(explanation, allow_nan=False)
        genre_key = self.genres.resolve(genre)[0] if genre is not None else None
        identity = self.artists.state_id(artist_id if artist_id is not None else artist)
        with self.files.retained():
            origin = (self._takeout_origin(takeout_import_id) if takeout_import_id is not None
                      else self._origin(source))
            integrity = self.files.describe('discovery-candidate', identity, explanation)
            file_id = finalize(self.repository.reserve_explanation_file, identity, integrity)
            reference = self.files.publish_reserved(file_id, 'discovery-candidate', identity, explanation,
                                                    expected=integrity)
            finalize(self.repository.store_discovered_artist, identity, score, thumbnail, now, genre,
                     reference=reference, file_id=file_id, origin=origin, genre_key=genre_key)

    def retain_discovered_artist(self, artist, score):
        identity = self.artists.resolve_exact(artist)
        if identity is not None:
            origin = self._origin('discovery')
            finalize(self.repository.retain_discovered_artist, identity, score, origin=origin,
                     excluded_kinds=('spotify_export', 'spotify_model'))

    def seed_spotify_artists(self, account_id, counts, now, *, min_plays=policy.SPOTIFY_MIN_PLAYS, import_key=None):
        rows = [(self.artists.state_id(name), float(plays)) for name, plays in counts.items() if plays >= min_plays]
        source = f'spotify_export:{account_id}'
        origin = self._origin(source, account_id=account_id, import_key=import_key)
        return finalize(self.repository.seed_spotify_artists, rows, now, origin=origin,
                        excluded_kinds=('spotify_export',))

    @staticmethod
    def _takeout_origin(import_id):
        return dict(kind='takeout_export', takeout_import_id=import_id, resolution_status='resolved')

    def seed_takeout_artists(self, import_id, counts, now, *, min_plays):
        """Keep import attribution without changing candidate ranking or explanations."""
        origin = self._takeout_origin(import_id)
        # Also retain an origin for imports that contribute no artists: a known
        # zero differs from an older import whose artists were never attributed.
        finalize(self.repository.retain_artist_import_origin, origin)
        existing = {a.get('artist', '') for a in (self.get_discovered_artists() or [])}
        seeded = 0
        for artist, plays in counts.items():
            if plays < min_plays:
                continue
            if artist in existing:
                identity = self.artists.resolve_exact(artist)
                if identity is not None:
                    finalize(self.repository.retain_discovered_artist, identity, plays, origin=origin,
                             excluded_kinds=('spotify_export', 'spotify_model'))
            else:
                self.upsert_discovered_artist(artist, plays, None, None, None, now,
                                             takeout_import_id=import_id)
                seeded += 1
        return seeded

    def get_discovered_albums(self):
        return self.repository.get_discovered_albums()

    def present_home_tiles(self, album_ids, artist_ids, *, recheck_artist_ownership=False):
        return self.repository.present_home_tiles(album_ids, artist_ids,
                                                  recheck_artist_ownership=recheck_artist_ownership)

    def upsert_discovered_track(self, identity_key, video_id, title, artist, album, thumbnail,
                                genre, year, source_browse_id, now, audio=None, *, credits=None, duration_s=None,
                                source_row=None):
        fields = source_fields({**(source_row or {}), 'credits': credits or (source_row or {}).get('credits')})
        fields['album'] = fields['album'] or album
        fields['duration_s'] = fields['duration_s'] or duration_s
        entry = self.tracks.upsert_track(video_id, title, artist, thumbnail=thumbnail, created_at=now,
            library=False, preferred_key=identity_key, **fields)
        subject = self.tracks.catalog_subject(entry)['recording_id']
        self.keys.add_alias(identity_key, subject, 'discovery')
        finalize(self.repository.add_track_membership, subject, entry, now)
        if source_browse_id:
            origin = self._origin(source_browse_id)
            finalize(self.repository.retain_track_source, subject, video_id or None, now, origin)
            if self.repository.pooled_album(source_browse_id):
                self.albums.link(entry, source_browse_id, source='discovery')
        # Discovery album and artist genres describe other subjects. This track's
        # genre is selected only from its own enrichment or an explicit user edit.
        fields = {'mb_year': year, **{field: value for field, value in (audio or {}).items() if field in policy.TRACK_AUDIO_FIELDS}}
        self.metadata.fill_import(entry, fields, 'discovery_import', hint_source=source_browse_id or 'discovery', now=now)
        return self.tracks.catalog_subject(entry)['identity_key']

    def discovery_sources_for_track(self, key):
        return self.repository.discovery_sources_for_track(key)

    def discovered_source_tokens(self, source_type=None):
        return self.repository.discovered_source_tokens(source_type)

    def get_discovered_tracks(self):
        return self.repository.get_discovered_tracks()

    def discovered_track_keys(self):
        return self.repository.discovered_track_keys()

    def identity_keys_for_video(self, video_id):
        return self.repository.identity_keys_for_video(video_id)

    def discovered_tracks_by_keys(self, keys, **options):
        return self.repository.discovered_tracks_by_keys(keys, **options)

    def playable_discoveries_by_keys(self, keys):
        return self.repository.playable_discoveries_by_keys(keys)

    def candidate_tracks_by_keys(self, keys):
        return self.repository.candidate_tracks_by_keys(keys)

    def prune_discovered_tracks(self, library_keys, held_keys=()):
        gone = self.repository.discovered_track_keys() & set(library_keys) - set(held_keys or ())
        finalize(self.repository.delete_pool_entries, (), (), gone)

    def gc_discovery_pool(self, now, gc_days, held_track_keys):
        with (database_operation('Discovery.gc_discovery_pool'),
              self.repository.cleanup_snapshot() as snapshot):
            reader = snapshot.store
            repository = reader.discovery.repository
            if len(repository.cleanup_head_rows(limit=129)) > 128:
                raise WorkBudgetExceeded('Recommendation head inventory exceeds its read budget')
            expired = repository.expired_pool_rows(now - gc_days * policy.DAY)
            held = set(held_track_keys or ()) | reader.rec_eligibility.generated_track_keys()
            gone = set(expired['tracks']) - held
            sources = repository.cleanup_source_tokens(gone)
            snapshot.release_reader()

            def publish():
                # Remember sources before removing memberships so a later refill
                # cannot immediately rediscover a recording just removed here.
                if gone:
                    self.repository.remember_source_tokens(sources)
                self.repository.delete_pool_entries(expired['albums'], expired['artists'], gone)

            if not snapshot.publish_ordered(publish, validate_inputs=True):
                raise WorkBudgetExceeded('Discovery pool cleanup inputs changed; retry cleanup')
            return {kind: len(expired[kind]) for kind in ('albums', 'artists')} | {'tracks': len(gone)}

    def prune_discovered(self, owned_albums, saved_browse_ids, owned_artists):
        rows = self.repository.prunable_album_rows()
        albums = [row['browse_id'] for row in rows
                  if row['browse_id'] in saved_browse_ids or row['album_id'] in owned_albums]
        artists = []
        if owned_artists:
            candidates = self.repository.prunable_artist_ids()
            public = self.artists.public_keys(candidates)
            artists = [identity for identity in candidates
                       if f'@artist:{identity}' in owned_artists or public[identity] in owned_artists]
        finalize(self.repository.delete_pool_entries, albums, artists, ())
