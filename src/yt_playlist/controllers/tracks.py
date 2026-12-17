"""Resolve recording matches, rating transitions and catalog operations."""
import re
import json
from dataclasses import dataclass
from uuid import uuid4

from yt_playlist.core import artist_credits, track_policy
from yt_playlist.core import recording_matching
from yt_playlist.controllers.recording_matching import RecordingMatcher
from yt_playlist.core.catalog_identity import unresolved_ref
from yt_playlist.core.metadata_contract import clock
from yt_playlist.core.native_metadata_policy import result_hash
from yt_playlist.core.worker_coordinator import finalize, finalizer
from yt_playlist.repos.metadata_observations import MetadataObservation
from yt_playlist.util.music_catalog import release_year, source_fields
from yt_playlist.util.thumbnails import best_thumb
from yt_playlist.util.matching import identity_key, normalize, search_squash
from yt_playlist.core.local_source_policy import local_changes, metadata_conflicts, verified_identification
from yt_playlist.library import local_catalog_matching, local_filename_formats


@dataclass
class _SourceScan:
    cursor: int = 0
    next_at: float = 0


def _unchanged_import(item, row):
    """Only reuse a complete source observation. Ratings and list membership are separate."""
    if not row or item.get('library', True) or item.get('preferred_key'):
        return False
    if (row['pending'] or not row['admitted'] or not row['linked']
            or identity_key(item['title'], item['artist']) not in row['aliases']):
        return False
    for field in ('title', 'artist', 'album', 'duration_s', 'available', 'video_type',
                  'album_browse_id', 'artist_browse_id', 'thumbnail'):
        if item.get(field) is not None and item[field] != row[field]:
            return False
    people = [p for p in item.get('credits') or () if isinstance(p, dict) and p.get('name')]
    if not people:
        if not item['artist'] or (row['performers'] and (not item.get('artist_browse_id') or row['performers'] != 1)):
            return True
        people = [{'name': item['artist'], 'id': item.get('artist_browse_id')}]
    credit = artist_credits.normalize_credit(item['artist'], people, 'youtube')
    return (row['display_credit'] == credit.display_credit and row['credit_members'] is not None
            and row['credit_members'] == [m[1:] for m in credit.document()[2]])


def _release_observation(video, year, album, path):
    scope, entity = ('release', album) if album else ('item', video)
    evidence = {'album_browse_id': album} if album else {'video_id': video}
    return MetadataObservation('year', release_year(year), scope, entity, 'reported', source_path=path,
                               match_evidence=evidence)


class Tracks:
    def __init__(self, repository, metadata_choices, artists, albums, keys, associate_item, *,
                 local_sources, grooming, record_metadata, settings=None,
                 library_changed=None, first_sounds=None):
        self.repository, self.metadata_choices = repository, metadata_choices
        self.local_sources, self.grooming = local_sources, grooming
        self.artists = artists
        self.albums, self.keys = albums, keys
        self.associate_item = associate_item
        self.record_metadata = record_metadata
        self.settings = settings
        self.library_changed = library_changed
        self.first_sounds = first_sounds
        # Worker scan positions last for this runtime only. Completed source
        # repairs and exact-release year facts persist independently.
        self._catalog_source_scans = {}

    def upsert_tracks_batch(self, items):
        """Each changed track gets its own writer turn. Match committed sources together."""
        items = list(items)
        videos = {item['video_id'] for item in items if item.get('video_id') and not item.get('library', True)}
        existing = self.repository.youtube_imports(videos) if videos else {}
        entries, changed = [], {}
        first_sounds = None
        try:
            for item in items:
                video = item.get('video_id')
                now = clock(item.get('created_at'))
                prior = existing.get(video)
                if _unchanged_import(item, prior):
                    entry = prior['id']
                else:
                    source = {k: value for k, value in item.items() if k not in ('year', 'year_source')}
                    source['created_at'] = now
                    entry = self._publish_track(**source)
                    if video:
                        # A later occurrence must not compare against the pre-write value.
                        existing.pop(video, None)
                        changed[video] = now
                    if item.get('library', True):
                        first_sounds = now
                entries.append(entry)
                if video and release_year(item.get('year')) is not None:
                    album, path = item.get('album_browse_id'), item.get('year_source', 'year')
                    observation = _release_observation(video, item['year'], album, path)
                    key = observation.scope, observation.entity_id
                    digest = result_hash([observation.payload()])
                    if not prior or prior['years'].get(key) != digest:
                        self.retain_youtube_year(entry, video, item['year'], album_browse_id=album,
                                                 source_path=path, now=now)
                        if prior:
                            prior['years'][key] = digest
        finally:
            if first_sounds is not None and self.first_sounds is not None:
                finalize(self.first_sounds, first_sounds)
            if changed:
                self.associate_local_metadata(max(changed.values()), video=tuple(changed))
        return entries

    def observe_tracks_batch(self, items):
        prepared = [dict(item, library=False) for item in items]
        for item in prepared:
            item['created_at'] = item.pop('now', None)
        return [self.repository.entry_key(entry) for entry in self.upsert_tracks_batch(prepared)]

    def remember_playback_source(self, requested, accepted, *, evidence, now):
        original, actual = requested['video_id'], accepted['video_id']
        if original == actual or not track_policy.equivalent_youtube_source(requested, accepted):
            return None
        entry = self.repository.entry_for_source(original, None)
        if entry is None:
            return None
        self.associate_youtube_item(actual, entry['recording_id'], source='youtube_playback_substitution',
            evidence={**evidence, 'requested_video_id': original}, now=now, same_recording=True)
        return finalize(self.repository.prefer_playback_source, original, actual)

    def match_recording(self, title, artist):
        match = self.recording_matcher().catalog({'title': title, 'artist': artist})['match']
        return match['identity_key'] if match else None

    @staticmethod
    def _artist_alias_map(names):
        candidates = {}
        for row in names:
            canonical = recording_matching.artist_key(row['name'])
            for name in (row['name'], row['alias']):
                if name:
                    candidates.setdefault(recording_matching.artist_key(name), set()).add(canonical)
        return {name: next(iter(values)) for name, values in candidates.items() if len(values) == 1}

    def artist_aliases(self):
        return self._artist_alias_map(self.repository.recording_matching_aliases())

    def recording_matcher(self):
        rows, names = self.repository.recording_matching_inputs()
        aliases = self._artist_alias_map(names)
        descriptions = []
        for row in rows:
            descriptions.append(row)
            if row.get('orig_title') and row.get('orig_artist'):
                descriptions.append({**row, 'title': row['orig_title'], 'artist': row['orig_artist'],
                                     'credits': []})
        return RecordingMatcher(descriptions, aliases)

    def known_duration(self, title, artist):
        return track_policy.known_duration(self.repository.duration_match_rows(identity_key(title, artist)), title, artist)

    def record_item_rating(self, account_id, video_id, status, *, source, now):
        self.record_item_ratings(account_id, {video_id: status}, source=source, now=now)

    @finalizer
    def record_item_ratings(self, account_id, statuses, *, source, now, **playback):
        with self.repository.rating_transaction():
            previous, unbanned = self.repository.item_rating_inputs(account_id, statuses)
            observations, actions = track_policy.item_rating_changes(
                account_id, statuses, previous, unbanned, source=source, now=now)
            self.repository.write_item_ratings(observations, actions, **playback)
            return bool(actions)

    def recording_ratings(self, keys):
        return track_policy.combined_ratings(self.repository.rating_rows(keys))

    def recording_rating_statuses(self, recording_id, account_id):
        return self.repository.recording_rating_statuses(recording_id, account_id)

    def recording_rating_status(self, recording_id):
        return self.repository.recording_rating_status(recording_id)

    def pending_action_ratings(self, account_id):
        rows = self.repository.action_rating_rows(account_id)
        keys = {row['identity_key'] for row in rows if row['identity_key']}
        return track_policy.pending_rating_projections(
            rows, self.recording_ratings(keys), self.repository.rating_feedback_rows(keys))

    def preferred_playback_sources(self, video_ids):
        return self.repository.preferred_playback_sources(video_ids)

    def track_detail(self, video_id):
        return self.repository.track_detail(video_id)

    def recording_for_source(self, identity):
        return self.repository.recording_for_source(identity)

    def playback_context_recordings(self, recording_id):
        return self.repository.playback_context_recordings(recording_id)

    def resolve_recording(self, recording_id):
        return self.repository.resolve_recording(recording_id)

    def choice_recordings(self, ids):
        return self.repository.choice_recordings(ids)

    def recording_for_entry(self, source_id):
        return self.repository.recording_for_entry(source_id)

    def metadata_for_local(self, local_id):
        return self.local_sources.metadata_for_local(local_id)

    def recording_detail(self, recording_id):
        return self.repository.recording_detail(recording_id)

    def recording_variant_inputs(self, recording_ids):
        return self.repository.recording_variant_inputs(recording_ids)

    def recording_albums(self, recording_ids):
        return self.repository.recording_albums(recording_ids)

    def local_display_metadata(self):
        return self.local_sources.local_display_metadata()

    def recording_presentation(self, rows):
        """Fill missing display fields from verified sources of the same recording."""
        from yt_playlist.util.thumbnails import is_placeholder_art

        result = [dict(row) for row in rows]
        missing_ids = [
            row['recording_id'] for row in result
            if row.get('recording_id') is not None and (
                not row.get('album') or not row.get('year')
                or not row.get('thumbnail') or is_placeholder_art(row['thumbnail'])
            )
        ]
        if not missing_ids:
            return result
        shared = self.local_sources.local_display_metadata_by_recording(missing_ids)
        if not shared:
            return result
        for row in result:
            display = shared.get(row.get('recording_id'))
            if not display:
                continue
            for field in ('album', 'year', 'thumbnail'):
                if not row.get(field) or field == 'thumbnail' and is_placeholder_art(row[field]):
                    if value := display.get(field):
                        row[field] = value
        return result

    def version_revision(self):
        return self.repository.version_revision()

    def version_policy(self, **options):
        return self.repository.version_policy(**options)

    def catalog_groom_due(self, now):
        return self.grooming.catalog_groom_due(now)

    def groom_catalog_batch(self, now):
        return self.grooming.groom_catalog_batch(now)

    def next_catalog_work_subject(self, now):
        return self.grooming.next_catalog_work_subject(now)

    def next_catalog_credit_subject(self, now):
        return self.grooming.next_catalog_credit_subject(now)

    def catalog_credit_retry_pending(self, recording, now):
        return self.grooming.catalog_credit_retry_pending(recording, now)

    def catalog_credit_sweep_current(self, recording, now):
        return self.grooming.catalog_credit_sweep_current(recording, now)

    def catalog_work_recordings(self, recording):
        return self.grooming.catalog_work_recordings(recording)

    def catalog_song_performers(self, video):
        return self.grooming.catalog_song_performers(video)

    @finalizer
    def revisit_catalog_song(self, recording, title):
        return self.grooming.revisit_catalog_song(recording, title)

    def next_catalog_source_subject(self, now, *, retained_only=False, year_only=False):
        from yt_playlist.repos.catalog_grooming import REVISIT_SECONDS
        scan = self._catalog_source_scan(retained_only, year_only)
        if now < scan.next_at:
            return None
        subject = self.grooming.next_catalog_source_subject(scan.cursor, retained_only=retained_only,
                                                              year_only=year_only)
        if subject is None:
            scan.cursor, scan.next_at = 0, now + REVISIT_SECONDS
        return subject

    def _catalog_source_scan(self, retained_only, year_only):
        # Disconnected repairs cannot consume or postpone a connected lookup.
        mode = 'year' if year_only else 'retained' if retained_only else 'connected'
        return self._catalog_source_scans.setdefault(mode, _SourceScan())

    def catalog_source_subject(self, entry):
        return self.grooming.catalog_source_subject(entry)

    def finish_catalog_source_subject(self, subject, fields, evidence, now, *, advance=True, retained_only=False,
                                      year_only=False, checked=False):
        accepted = self._finish_catalog_source_subject(subject, fields, evidence, now, checked)
        if accepted:
            if advance:
                scan = self._catalog_source_scan(retained_only, year_only)
                scan.cursor, scan.next_at = subject['id'], 0
            self.associate_local_metadata(now, video=subject.get('video_id'))
        return accepted

    @finalizer
    def _finish_catalog_source_subject(self, subject, fields, evidence, now, checked):
        with self.repository.catalog_transaction():
            if self.grooming.catalog_source_subject(subject['id']) != subject:
                return False
            repaired_credit = subject.get('recording_credit')
            if repaired_credit:
                repaired_credit = self.artists.recover_recording_credit(subject['id'], repaired_credit, now=now)
            self.metadata_choices.select_fields(subject['id'], fields, 'youtube', now=now, evidence=evidence)
            self.grooming.finish_catalog_source_subject(subject, changed=bool(fields or repaired_credit),
                                                          checked_at=now if checked else None)
        return True

    @finalizer
    def finish_catalog_work_subject(self, subject, candidate, now):
        return self.grooming.finish_catalog_work_subject(subject, candidate, now)

    @finalizer
    def defer_catalog_work_subject(self, subject, now):
        self.grooming.defer_catalog_work_subject(subject, now)

    @finalizer
    def finish_catalog_credit_subject(self, subject, now):
        return self.grooming.finish_catalog_credit_subject(subject, now)

    @finalizer
    def defer_catalog_credit_subject(self, subject, now):
        self.grooming.defer_catalog_credit_subject(subject, now)

    def version_exclusion_videos(self, selected, versions):
        return self.repository.version_exclusion_videos(selected, versions)

    def import_catalog_version_links(self, links, *, now):
        return self.repository.import_catalog_version_links(links, now=now)

    def recording_relationships(self, video, **options):
        return self.repository.recording_relationships(video, **options)

    def musicbrainz_sources(self, recording_reference, work_reference):
        return self.repository.musicbrainz_sources(recording_reference, work_reference)

    def recording_review_metadata(self, references):
        return self.repository.recording_review_metadata(references)

    def musicbrainz_recordings_for_videos(self, videos):
        return self.repository.musicbrainz_recordings_for_videos(videos)

    def local_catalog_review_candidates(self, descriptions, duration, *, identified=False):
        """Find versions worth comparing, without deciding a recording association."""
        descriptions = list(descriptions)
        def base_title(title):
            return search_squash(re.split(r'\s*(?:\(|\[|\s+-\s+)', title or '', maxsplit=1)[0])

        file_base = base_title(descriptions[0][0]) if descriptions else ''
        seeds = []
        for index, (title, artist) in enumerate(descriptions):
            # A named mix stays in the displayed title; the base name only widens
            # discovery for differently punctuated catalog versions. AcoustID
            # can suggest a different song, so its name cannot widen a named file.
            base = base_title(title)
            if index and len(file_base) >= 6 and not (base.startswith(file_base) or file_base.startswith(base)):
                continue
            seed = (base, search_squash(artist or ''))
            if seed[0] and (identified or len(seed[0]) >= 6) and seed[1] and seed not in seeds:
                seeds.append(seed)
        if not seeds:
            return []
        candidates = self.local_sources.local_catalog_review_candidates(seeds[:4], duration)
        reviewed = self.musicbrainz_recordings_for_videos([row['video_id'] for row in candidates])
        return [{**row, 'reviewed_reference': reviewed.get(row['video_id'])} for row in candidates]

    def publish_local_music(self, snapshot, now, *, finish_scan=False, previous=None):
        self.publish_local_sources(snapshot, now, finish_scan=finish_scan, previous=previous)
        if self.library_changed is not None:
            self.library_changed(now)
        # Folder availability and retry scheduling do not change recording
        # evidence. Startup reconciles existing copies in its background job.
        if previous is not None and snapshot.get('files') == previous.get('files'):
            return snapshot
        return self.associate_local_metadata(now) or snapshot

    def publish_local_sources(self, snapshot, now, *, finish_scan=False, previous=None):
        changes = local_changes(snapshot, previous)
        self._save_local_changes(snapshot, now, changes, finish_scan, previous)

    @finalizer
    def _save_local_changes(self, snapshot, now, changes, finish_scan, previous):
        with self.repository.catalog_transaction():
            credits = self.local_sources.publish_local_music(snapshot, now, changes=changes,
                                                         finish_scan=finish_scan, previous=previous)
            for entry, artist, members, source in credits:
                self.artists.observe(entry, artist, members, source=source, now=now)
            metadata = self.local_sources.local_identification_metadata(changes.metadata)
        # As with catalog imports, evidence files reserve their own transaction
        # after the playable source exists, before installing metadata selections.
        for entry, fields in metadata:
            self.metadata_choices.select_fields(entry, fields, 'musicbrainz', now=now)

    def associate_local_metadata(self, now, *, video=None):
        # Ordinary YouTube imports need no comparison reader when there are no
        # present files to associate. Keep the full comparison off the writer.
        if not self.local_sources.has_local_sources():
            return None
        rows = self.local_sources.local_youtube_metadata_sources(video)
        local_sources = {}
        patterns = local_filename_formats.enabled(local_filename_formats.load(self.settings))
        for row in rows:
            if row['source_type'] == 'local':
                saved = row['local_file']['details']
                if saved.get('probe_pending') or saved.get('source_association'):
                    continue
                for named in local_catalog_matching.names(saved, row, patterns):
                    for key in recording_matching.index_keys(named):
                        local_sources.setdefault(key, []).append((row, saved, named))
        matcher = RecordingMatcher()
        matches = {}
        for row in rows:
            if row['source_type'] != 'youtube' or row['disposition'] == 'unlinked':
                continue
            candidates = {}
            for key in recording_matching.index_keys(row):
                for local, saved, named in local_sources.get(key, ()):
                    candidates[id(named)] = local, saved, named
            eligible = []
            for local, saved, named in candidates.values():
                unlinked = saved.get('identity_review', {}).get('source_association', {})
                if (unlinked.get('video_id') == row['video_id']
                        or unlinked.get('recording_id') == row['recording_id']
                        or row['reviewed_reference'] and row['reviewed_reference'] != local['mb_recording_id']
                        or verified_identification(saved) and metadata_conflicts(saved, row, named=named)):
                    continue
                eligible.append({**named, 'recording_id': local['recording_id'],
                                 'local_input': (local, saved, named)})
            result = matcher.select(row, eligible, require_duration=True)
            if result['match']:
                local, saved, named = result['match']['local_input']
                matches[row['video_id']] = row, local, saved, named
        unresolved = {}
        for video_id, (row, local, saved, named) in matches.items():
            if not verified_identification(saved):
                unresolved.setdefault(local['local_id'], {}).setdefault(row['recording_id'], (row, local, saved, named))
                continue
            if row['recording_id'] == local['recording_id']:
                continue
            self._link_verified_file(row, local, now, evidence={'local_id': local['local_id'],
                          'local': {field: named[field] for field in (
                              'title', 'version', 'artist', 'album', 'duration') if named.get(field) is not None},
                          'youtube': {field: row[field] for field in (
                              'title', 'artist', 'album', 'duration') if row.get(field) is not None}})
        if not unresolved:
            return None
        # A MusicBrainz tie concerns the external identifier, not this file's
        # independently matching catalog source. Keep that evidence untouched;
        # publish the source association through the existing unlink/undo path.
        snapshot = self.local_sources.load_local_music(now)
        files = snapshot.get('files', {}).copy()
        for identity, targets in unresolved.items():
            if len(targets) != 1 or identity not in files:
                continue
            youtube, local, saved, named = next(iter(targets.values()))
            file = files[identity]
            if (file['revision'] != local['local_file']['revision']
                    or {key: value for key, value in file.items() if key not in ('root', 'file', 'revision')} != saved):
                # A rescan or listener correction supersedes the observations
                # this background comparison read. Never overwrite that decision.
                continue
            files[identity] = {**file, 'source_association': {
                'basis': 'recording_metadata', 'confirmed': True, 'revision': file['revision'],
                'video_id': youtube['video_id'], 'recording_id': youtube['recording_id'],
                'title': youtube['title'], 'artist': youtube['artist'], 'album': youtube['album'],
                'local': named, 'provider': {key: youtube[key]
                    for key in ('title', 'artist', 'album', 'duration', 'performer_ids', 'credits') if key in youtube},
            }}
        if files != snapshot.get('files', {}):
            updated = {**snapshot, 'files': files}
            self.publish_local_sources(updated, now, previous=snapshot)
            return updated
        return None

    @finalizer
    def _link_verified_file(self, row, local, now, *, evidence):
        if self.local_sources.match_still_current(row, local):
            self.associate_youtube_item(row['video_id'], local['recording_id'], source='recording_metadata',
                                        evidence=evidence, now=now, same_recording=True)

    def restore_local_albums(self, snapshot, now):
        self.local_sources.restore_local_albums(snapshot, now)

    def load_local_music(self, now):
        return self.local_sources.load_local_music(now)

    def local_media_source(self, identity, now):
        return self.local_sources.local_media_source(identity, now)

    def edit_recording_relationships(self, video, action, **options):
        return self.repository.edit_recording_relationships(
            video, action, associate=self.associate_item, **options)

    def track_play_ledger(self, recording_id, **options):
        return self.repository.track_play_ledger(recording_id, **options)

    def track_play_ledger_version(self, recording_id, **options):
        return self.repository.track_play_ledger_version(recording_id, **options)

    @finalizer
    def associate_youtube_item(self, video_id, recording_id, *, source, evidence, now, same_recording=False):
        return self.associate_item(video_id, recording_id, source=source, evidence=evidence, now=now, same_recording=same_recording)

    @finalizer
    def save_duplicate_dedupe_state(self, state: dict) -> None:
        self.repository.save_duplicate_dedupe_state(state)

    def resolve_identity_key(self, key, video_id=None):
        return self.repository.resolve_identity_key(key, video_id)

    def catalog_subject(self, track_id):
        return self.repository.catalog_subject(track_id)

    def observe_track(self, video_id, title, artist, **options):
        return self.repository.entry_key(self.observe_track_entry(video_id, title, artist, **options))

    def observe_track_entry(self, video_id, title, artist, *, now=None, **options):
        return self.upsert_track(video_id, title, artist, created_at=now, library=False, **options)

    def retained_rating_statuses(self, account_id, video_ids, **options):
        return self.repository.retained_rating_statuses(account_id, video_ids, **options)

    def item_rating(self, account_id, video_id):
        return self.repository.item_rating(account_id, video_id)

    def upsert_track(self, video_id, title, artist, album=None, duration_s=None, available=None,
                     video_type=None, artist_browse_id=None, album_browse_id=None, thumbnail=None,
                     created_at=None, *, library=True, source_ref=None, preferred_key=None, credits=None,
                     year=None, year_source='year'):
        now = clock(created_at)
        entry = self._publish_track(video_id, title, artist, album=album, duration_s=duration_s,
            available=available, video_type=video_type, artist_browse_id=artist_browse_id,
            album_browse_id=album_browse_id, thumbnail=thumbnail, created_at=now, library=library,
            source_ref=source_ref, preferred_key=preferred_key, credits=credits)
        if video_id and release_year(year) is not None:
            self.retain_youtube_year(entry, video_id, year, album_browse_id=album_browse_id,
                                     source_path=year_source, now=now)
        if library and self.first_sounds is not None:
            finalize(self.first_sounds, now)
        if video_id:
            self.associate_local_metadata(now, video=video_id)
        return entry

    @finalizer
    def _publish_track(self, video_id, title, artist, album=None, duration_s=None, available=None,
                     video_type=None, artist_browse_id=None, album_browse_id=None, thumbnail=None,
                     created_at=None, *, library=True, source_ref=None, preferred_key=None, credits=None):
        if available is not None and (type(available) not in (bool, int) or available not in (0, 1)):
            raise ValueError('Availability must be a boolean or integer 0/1')
        video_id = video_id if video_id and video_id.strip() else None
        source_ref = None if video_id else source_ref or unresolved_ref(album_browse_id or album, title, artist)
        now = clock(created_at)
        alias = identity_key(title, artist)
        preferred = preferred_key or alias
        with self.repository.catalog_transaction():
            current = self.repository.entry_for_source(video_id, source_ref)
            if current is None:
                recording = self.repository.create_recording('@new:' + uuid4().hex, title, artist, now)
                key = f'@recording:{recording}|' + normalize(artist or '') if self.repository.alias_exists(preferred) else preferred
                entry = self.repository.create_entry(recording, key, video_id, source_ref, title, artist)
            else:
                entry, recording = current['id'], current['recording_id']
        source = 'youtube' if video_id else (
            'spotify_export' if source_ref and source_ref.startswith('spotify:track:') else 'source_entry'
        )
        if preferred != alias and (current is None or self.repository.alias_binding_exists(preferred, recording)):
            self.keys.add_alias(preferred, recording, source)
        self.keys.add_alias(alias, recording, source)
        self.repository.reconcile_admission(recording, video_id, now)
        values = dict(album=album, duration_s=duration_s, available=None if available is None else int(available),
            video_type=video_type, artist_browse_id=artist_browse_id, album_browse_id=album_browse_id)
        originals = dict(title=title, artist=artist, orig_title=title, orig_artist=artist)
        inputs = self.repository.catalog_metadata_inputs(entry, [*values, *originals])
        weak_sources = (None, 'youtube', 'legacy_unknown', 'source_entry', 'spotify_export')
        selected = {field: value for field, value in values.items()
                    if value is not None and inputs['sources'][field] in weak_sources}
        selected.update((field, value) for field, value in originals.items()
                        if (current is None or value not in (None, ''))
                        and (inputs['sources'][field] is None
                             or (video_id and inputs['sources'][field] in ('source_entry', 'spotify_export'))))
        self.metadata_choices.select_fields(entry, selected, source, now=now)
        if source == 'spotify_export':
            self.artists.observe_spotify(entry, artist, credits, source=source, now=now)
        else:
            self.artists.observe(entry, artist, credits, browse_id=artist_browse_id, now=now)
        self.set_track_art(entry, thumbnail, source=source, now=now)
        if library:
            self.repository.add_library_membership(entry, now)
        if album_browse_id or album:
            self.albums.link(entry, album_browse_id, title=album, artist=artist)
        self.keys.resolve_listening(recording)
        return entry

    def ensure_spotify_history_recording(self, uri, title, artist, album=None, duration_s=None,
                                         credits=None, *, now=None, target_recording_id=None):
        """Return an existing catalog identity for this Spotify track, or create an ordinary unresolved one."""
        existing = self.repository.entry_for_source(None, uri)
        if target_recording_id is not None:
            if (existing is not None and existing.get('source_type') == 'unresolved'
                    and existing['recording_id'] != target_recording_id):
                self.merge_unresolved_recording(
                    existing['recording_id'], target_recording_id,
                    source='spotify_catalog_import',
                    evidence={'spotify_uri': uri, 'target_recording_id': target_recording_id},
                    now=now,
                )
            return None
        if existing is not None:
            return self.repository.catalog_subject(existing['id'])['identity_key']
        entry = self._publish_track(
            None, title, artist, album=album or None, duration_s=duration_s,
            created_at=clock(now), library=False, source_ref=uri, credits=credits,
        )
        return self.repository.catalog_subject(entry)['identity_key']

    @finalizer
    def promote_unresolved_to_youtube(self, entry_id, recording_id, match, *, now=None):
        """Attach a verified YouTube source directly to an unresolved Spotify recording."""
        now = clock(now)
        video_id = match['videoId']
        existing = self.repository.entry_for_source(video_id, None)
        if existing is not None and existing['recording_id'] != recording_id:
            return self.merge_unresolved_recording(
                recording_id, existing['recording_id'],
                source='spotify_youtube_resolution',
                evidence={'video_id': video_id},
                now=now,
            )
        fields = source_fields(match)
        title = match.get('title') or ''
        credits = fields.get('credits') or []
        artist = match.get('artist') or ', '.join(
            person.get('name') or '' for person in credits if isinstance(person, dict) and person.get('name')
        )
        thumbnail = match.get('thumbnail') or best_thumb(match.get('thumbnails'))
        with self.repository.catalog_transaction():
            if not self.repository.promote_unresolved_entry(entry_id, video_id, title, artist, now=now):
                return False
            alias = identity_key(title, artist)
            self.keys.add_alias(alias, recording_id, 'youtube')
            self.repository.reconcile_admission(recording_id, video_id, now)
        values = dict(
            album=fields.get('album'), duration_s=fields.get('duration_s'),
            available=None if fields.get('available') is None else int(fields['available']),
            video_type=fields.get('video_type'), artist_browse_id=fields.get('artist_browse_id'),
            album_browse_id=fields.get('album_browse_id'),
        )
        originals = dict(title=title, artist=artist, orig_title=title, orig_artist=artist)
        inputs = self.repository.catalog_metadata_inputs(entry_id, [*values, *originals])
        weak_sources = (None, 'youtube', 'legacy_unknown', 'source_entry', 'spotify_export')
        selected = {field: value for field, value in values.items()
                    if value is not None and inputs['sources'][field] in weak_sources}
        selected.update((field, value) for field, value in originals.items()
                        if inputs['sources'][field] in weak_sources)
        self.metadata_choices.select_fields(entry_id, selected, 'youtube', now=now)
        self.artists.observe(entry_id, artist, credits, browse_id=fields.get('artist_browse_id'), now=now)
        self.set_track_art(entry_id, thumbnail, source='youtube', now=now)
        if fields.get('album_browse_id') or fields.get('album'):
            self.albums.link(entry_id, fields.get('album_browse_id'), title=fields.get('album'), artist=artist)
        if release_year(fields.get('year')) is not None:
            self.retain_youtube_year(entry_id, video_id, fields['year'],
                                     album_browse_id=fields.get('album_browse_id'),
                                     source_path=fields.get('year_source') or 'year', now=now)
        self.keys.resolve_listening(recording_id)
        self.associate_local_metadata(now, video=video_id)
        return True

    @finalizer
    def merge_unresolved_recording(self, previous_recording_id, target_recording_id, *, source, evidence, now=None):
        return self.repository.merge_unresolved_recording(
            previous_recording_id, target_recording_id,
            source=source, evidence_json=json.dumps(evidence, sort_keys=True),
        )

    @finalizer
    def retain_youtube_year(self, entry, video, year, *, album_browse_id=None, source_path='year', now):
        """Retain release evidence independently of the selected catalog year.

        YouTube's release date and MusicBrainz's earliest recording release can
        differ. Capturing a provider response must not silently decide between
        those meanings or overwrite a listener's correction.
        """
        self.record_metadata(entry, 'youtube', [_release_observation(video, year, album_browse_id, source_path)],
                             run_id=uuid4().hex, now=now)

    def identity_key_for_video(self, video_id):
        return self.repository.identity_key_for_video(video_id)

    def identity_keys_for_videos(self, video_ids):
        return self.repository.identity_keys_for_videos(video_ids)

    def library_identity_key_for_video(self, video_id):
        return self.repository.library_identity_key_for_video(video_id)

    @finalizer
    def add_library_membership(self, entry, now):
        self.repository.add_library_membership(entry, now)
        if self.library_changed is not None:
            self.library_changed(now)

    @finalizer
    def remove_song_library_membership(self, video_id):
        return self.repository.remove_song_library_membership(video_id)

    def song_library_membership(self, video_id):
        return self.repository.song_library_membership(video_id)

    def song_library_memberships(self, video_ids):
        return self.repository.song_library_memberships(video_ids)

    def identity_keys_for_videos(self, video_ids):
        return self.repository.identity_keys_for_videos(video_ids)

    def identity_keys_for_sources(self, source_ids):
        return self.repository.identity_keys_for_sources(source_ids)

    def video_identity_and_availability(self, video_ids):
        return self.repository.video_identity_and_availability(video_ids)

    def thumbnail_for_video(self, video_id):
        return self.repository.thumbnail_for_video(video_id)

    def duration_for_video(self, video_id, *, observed=None):
        if observed is None:
            return self.repository.duration_for_video(video_id)
        # A verified current player can correct stale provider metadata before
        # its background save. An explicit user selection still takes priority.
        current = self.repository.duration_observation_inputs(video_id)
        return current['duration_s'] if current is not None and current['chosen'] else observed

    @finalizer
    def learn_youtube_duration(self, video_id, duration, *, now):
        """Save verified player metadata on its source, leaving user choices intact."""
        current = self.repository.duration_observation_inputs(video_id)
        if current is None:
            return None
        seconds = max(1, round(duration))
        if not current['chosen'] and current['duration_s'] != seconds:
            self.metadata_choices.select(current['id'], 'duration_s', seconds, 'youtube', now=now)
        return self.duration_for_video(video_id)

    def durations_for_videos(self, videos):
        return self.repository.durations_for_videos(videos)

    def tracks_for_waterfall(self, playlist_id):
        return self.repository.tracks_for_waterfall(playlist_id)

    def track_for_waterfall(self, track_id):
        return self.repository.track_for_waterfall(track_id)

    def entries_for_waterfall(self, entries):
        return self.repository.entries_for_waterfall(entries)

    def set_track_art(self, track_id, url, *, source='provider', now=None, observation_id=None):
        current = self.repository.artwork_inputs(track_id)
        if current is not None:
            selected = track_policy.artwork_update(current['thumbnail'], url,
                                                   source=source, chosen=current['chosen'])
            if selected is not None:
                options = {} if now is None and observation_id is None else dict(now=now, observation_id=observation_id)
                self.metadata_choices.select(current['id'], 'thumbnail', selected, source, **options)

    def artwork_source(self, track_id):
        return self.repository.artwork_source(track_id)

    def set_track_genre(self, track_id, genre):
        self._choose(track_id, 'genre', genre or '')

    def metadata_for_video(self, video_id):
        return self.repository.metadata_for_video(video_id)

    def effective_genre_key(self, track_id):
        return self.repository.effective_genre_key(track_id)

    def update_metadata(self, video_id, values, *, observation):
        current = self.repository.metadata_for_video(video_id)
        if current is None:
            self.upsert_track(video_id, **observation, library=False)
            current = self.repository.metadata_for_video(video_id)
        self._edit_metadata(current, values)

    def update_recording_metadata(self, recording_id, values):
        track = self.repository.recording_detail(recording_id)
        if track is None:
            raise ValueError('Track not found')
        current = {**track, 'track_id': track['id']}
        self._edit_metadata(current, values)

    def _edit_metadata(self, current, values):
        edits = list(track_policy.metadata_edits(current, values))
        self.metadata_choices.edit(current['track_id'], edits)
        artist = values.get('artist')
        if artist and artist != current['orig_artist']:
            self.artists.record_credit_choice(current['track_id'], artist)

    def set_track_year(self, track_id, year):
        self._choose(track_id, 'mb_year', str(year) if year is not None else '')

    def set_track_title(self, track_id, title):
        title = (title or '').strip()
        if title:
            self._choose(track_id, 'title', title)

    def set_track_artist(self, track_id, artist):
        artist = (artist or '').strip()
        if artist:
            self._choose(track_id, 'artist', artist)

    def _choose(self, track_id, field, value):
        self.metadata_choices.choose(track_id, field, value)
        if field == 'artist' and value:
            self.artists.record_credit_choice(track_id, value)

    def reset_track_title(self, track_id):
        self._reset(track_id, 'title')

    def reset_track_artist(self, track_id):
        self._reset(track_id, 'artist')

    def _reset(self, track_id, field):
        current = self.repository.original_metadata(track_id)
        if current is not None and current['orig_' + field] is not None:
            self.metadata_choices.restore(current['id'], field, current['orig_' + field])
        else:
            self.metadata_choices.choose(track_id, field, withdraw=True)

    def get_track_enrichment(self, track_id):
        return self.repository.get_track_enrichment(track_id)

    def get_track_audio(self, track_id):
        return self.repository.get_track_audio(track_id)

    def track_ids_for_videos(self, video_ids):
        return self.repository.track_ids_for_videos(video_ids)

    def materialized_album_ids(self):
        return self.repository.materialized_album_ids()
