"""Music selection and metadata presentation for local clients."""
from pathlib import Path
from typing import get_args

from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.music_api_contract import MusicValue, TrackMetadata, TrackSelection, Vibe
from yt_playlist.core.metadata_values import DEFAULT_UNIT, PROBABILITIES, RECORDING_FIELDS
from yt_playlist.library import playback_sources
from yt_playlist.controllers.youtube.playlist_writes import PlaylistAddUncertain
from yt_playlist.util.navigation import album_url, playlist_url, track_url
from yt_playlist.util.version_policy import VersionSelection

class MusicAPI:
    def __init__(self, repository, *, profiles, tracks, playlists, music, predictions, prepare_album=None):
        self.repository, self.profiles = repository, profiles
        self.tracks, self.playlists, self.music = tracks, playlists, music
        self.prepare_album = prepare_album
        self.predictions = predictions

    def album_identity(self, browse):
        return self.repository.album_identity(browse)

    def sources_for(self, recording_ids):
        return self.repository.sources_for(recording_ids)

    def source(self, row):
        local_id = row.get('local_id') if row.get('source_type') == 'local' else None
        registered = self.music.catalog['tracks'].get(local_id) if local_id else None
        available = row.get('source_available', row['available']) != 0
        if local_id:
            available = available and bool(registered and registered['available'])
        return {'source_id': row['id'], 'source': 'local' if local_id else 'youtube',
                'available': available, 'video_id': row['video_id'], 'local_id': local_id,
                'href': track_url(row),
                'preferred': bool(row.get('playback_preferred'))}

    def search(self, request):
        rows = self.repository.search(request)
        total = rows[0]['total'] if rows else 0
        if not rows and request.offset:
            first = self.repository.search(request.model_copy(update={'offset': 0, 'limit': 1}))
            total = first[0]['total'] if first else 0
        more = len(rows) > request.limit
        results = []
        for row in rows[:request.limit]:
            if request.kind == 'tracks':
                source = self.source(row)
                results.append({'track_id': row['recording_id'], 'title': row['title'], 'artist': row['artist'],
                    'album': row['album'], 'genre': row['genre'], 'year': row['mb_year'],
                    'duration_seconds': row['duration_s'], 'artwork': row['thumbnail'], 'href': source['href'],
                    'selected_source': source, 'local_available': bool(row['local_available']),
                    'youtube_available': bool(row['youtube_available']), 'metrics': row['metrics'],
                    **{key: row[key] for key in ('listening_days', 'last_listened_at') if key in row}})
            else:
                results.append({k: v for k, v in row.items() if k != 'total'} | {
                    'href': album_url(row['browse']) if request.kind == 'albums' else playlist_url(row['id'])})
        return {'results': results, 'total': total, 'offset': request.offset,
                'next_offset': request.offset + request.limit if more else None}

    def metadata(self, identity):
        data = self.repository.metadata(identity)
        if data is None:
            raise ValueError('Track not found')
        rows = data['sources']
        row = rows[0] if rows else {}
        histories = {}
        for event in data['history']:
            if event['value'] != row.get(event['field']):
                continue
            if event['entry_id'] == row.get('id') or event['field'] in RECORDING_FIELDS:
                histories[event['field']] = event

        def observed(field):
            event = histories.get(field, {})
            source = event.get('source')
            return MusicValue(value=row.get(field), source=source,
                kind='user' if source == 'user' else 'provider_observation' if source else 'unknown',
                unit=DEFAULT_UNIT.get(field), scale=[0, 1] if field in PROBABILITIES else None,
                provenance={k: event[k] for k in ('id', 'changed_at', 'operation') if k in event})

        current_artists = sorted({credit['artist_id'] for credit in data['artist_credits']})
        prediction_artists = self.predictions.target_artists(
            {fit['prediction_id'] for fit in data['fits'] if fit['prediction_id'] is not None})

        def fitted(fit):
            return MusicValue(value=fit['score'], kind='measurement' if fit['source'] == 'audio_measurement' else 'estimate',
                source=fit['source'], unit='fit', scale=[0, 1],
                support=fit['support'], variance=fit['variance'], provenance={
                    **{k: fit[k] for k in ('measurement_id', 'prediction_id', 'subgenre_key', 'recordings')},
                    'artists': prediction_artists.get(fit['prediction_id'], []) if fit['prediction_id'] is not None
                        else current_artists})

        vibes = {v: MusicValue(unit='fit', scale=[0, 1]) for v in get_args(Vibe)}
        predictions = {v: MusicValue(kind='estimate', unit='fit', scale=[0, 1]) for v in get_args(Vibe)}
        for fit in reversed(data['fits']):
            vibes[fit['vibe']] = fitted(fit)
            if fit['prediction_id'] is not None:
                predictions[fit['vibe']] = fitted(fit)
        profile = self.profiles.by_keys([data['identity_key']]).get(data['identity_key'])
        sources = [self.source(item) for item in rows]
        registered_files = getattr(self.music, 'snapshot', {}).get('files', {})
        source_metadata = []
        for item, source in zip(rows, sources):
            local = registered_files.get(source['local_id'], {})
            source_metadata.append({'source_id': source['source_id'], 'source': source['source'],
                'catalog': item, 'local': {key: local[key] for key in (
                    'root', 'file', 'original_tags', 'audio_layout', 'duration', 'recording_tag') if key in local}
                if source['local_id'] else None})
        return TrackMetadata(track_id=identity, identity_key=data['identity_key'], title=row.get('title'),
            artist=row.get('artist'), artist_credits=data['artist_credits'], releases=data['releases'],
            playlists=data['playlists'], groups=data['groups'],
            year=row.get('mb_year'), duration_seconds=row.get('duration_s'), artwork=row.get('thumbnail'),
            href=sources[0]['href'] if sources else None, playback_sources=sources, identifiers=data['identifiers'],
            source_metadata=source_metadata,
            genres=[observed('genre')], listening=data['listening'], feedback=data['feedback'], vibes=vibes,
            audio_attributes={field: observed(field) for field in (
                'bpm', 'danceability', 'loudness', 'dynamic_complexity', 'instrumental',
                'mood_happy', 'mood_sad', 'mood_relaxed', 'mood_acoustic', 'music_key', 'music_scale')},
            musical_character=profile, predictions=predictions,
            personalized_predictions=[{**prediction, 'kind': 'estimate', 'unit': 'ranking_score', 'scale': None}
                                      for prediction in data['personalized_predictions']])

    def select(self, selection, *, sources=None):
        sources = self.repository.sources(selection.track_id) if sources is None else sources
        # The caller has already chosen a recording. A source_id selects audio
        # for this request; only source_pin_id is a durable exact choice.
        for row in sources:
            source = self.source(row)
            if selection.source_id is not None and source['source_id'] != selection.source_id:
                continue
            if selection.source_pin_id is not None and source['source_id'] != selection.source_pin_id:
                continue
            if selection.source != 'all' and selection.source != source['source']:
                continue
            if source['available'] and (entry := playback_sources.entry(self.music, {**row, 'local_id': source['local_id']})):
                return row, source, {**entry, 'sourceId': source['source_id']}
        raise ValueError('Requested playback source is unavailable')

    @staticmethod
    def playlist_entry(row, entry, selection=None):
        # Only the caller's explicit source choice becomes a durable override;
        # generated and background selections stay flexible.
        policy = selection.source if selection and selection.source != 'all' else None
        return (row['id'], row['recording_id'], entry.get('recordingReference'),
                policy, selection.source_pin_id if selection else None)

    def add_recording(self, playlist_id, selection, *, allow_version_conflict=False, allow_duplicate=False,
                      version_policy=None):
        playlist = self.playlists.device_playlist(playlist_id)
        if playlist is None:
            raise ValueError('Playlist not found')
        row, source, entry = self.select(selection)
        if not allow_duplicate and any(item['recording_id'] == row['recording_id'] for item in playlist['entries']):
            return {'added': False, 'already_present': True}
        # A generator may already hold these facts for its current selection
        # pass. The write still checks their revision in the append transaction.
        policy = self.tracks.version_policy() if version_policy is None else version_policy
        existing = [item['identity_key'] for item in playlist['entries']]
        if not allow_version_conflict and not VersionSelection(policy, existing=existing).take(row['identity_key']):
            raise ActionInputError('version_conflict')
        if not self.playlists.edit_device_playlist(playlist_id, playlist['content_hash'], 'append',
                added=[self.playlist_entry(row, entry, selection)],
                membership_revision=policy['membership_revision']):
            raise ValueError('Playlist not found')
        return {'added': True, 'already_present': False}

    def queue(self, request):
        if request.kind == 'track':
            return [self.select(TrackSelection(track_id=request.id, source_id=request.source_id, source=request.source))[2]]
        if request.kind == 'album' and self.prepare_album:
            if browse := self.repository.album_browse(request.id):
                self.prepare_album(browse)
        members = self.repository.member_sources(request.kind, request.id)
        if not members:
            raise ValueError('No complete ordered tracklist is available')
        queue = []
        for member in members:
            if member['recording_id'] is None:
                raise ValueError('The saved tracklist contains an unidentified recording')
            if request.kind == 'playlist':
                entry = self._playlist_entry(request.id, member, source=request.source)
                if entry is None:
                    # Keep the saved occurrence and its position. The player
                    # resolves it again at dispatch. Missing audio must not
                    # silently consume saved occurrences; Retry and Next keep
                    # that decision with the listener.
                    entry = {**member['metadata'], 'recordingId': member['recording_id'],
                        'href': track_url({'recording_id': member['recording_id']}),
                        'requestedSource': request.source,
                        'sourceChoiceRequired': member['source_pin_id'] is not None or
                            member['playback_source_policy'] in ('local', 'youtube'),
                        **self._occurrence(request.id, member)}
            else:
                entry = self.select(TrackSelection(track_id=member['recording_id'], source=request.source),
                                    sources=member['sources'])[2]
                entry['albumId'] = request.id
            queue.append(entry)
        return queue

    def radio_seed(self, request):
        if request.track_id is not None:
            track = self.tracks.recording_detail(request.track_id)
            if track is None:
                raise ValueError('Track not found')
            return {'recording_key': track['identity_key']}
        return {'playlist_id': request.playlist_id} if request.playlist_id is not None else {}

    @staticmethod
    def _occurrence(playlist_id, member):
        return {'playlistId': playlist_id, 'occurrenceId': member['occurrence_id'],
                'generated': member['generated'],
                'playbackContext': {'kind': 'playlist', 'title': member['playlist_title'],
                                    'url': playlist_url(playlist_id)}}

    def _playlist_entry(self, playlist_id, member, *, source='all', media_id=None, video_id=None):
        # Carry this playback request through dispatch and continuation without
        # turning it into a saved per-occurrence source policy or exact pin.
        requested_source = source
        # A saved exact pin fails closed if that source disappears. Unpinned
        # occurrences can use another available copy of the same recording.
        sources = playback_sources.playlist_sources(member, source)
        if media_id is not None or video_id is not None:
            sources = [row for row in sources if (media_id is None or row.get('local_id') == media_id)
                       and (video_id is None or row.get('video_id') == video_id)]
        try:
            entry = self.select(TrackSelection(track_id=member['recording_id'], source=source), sources=sources)[2]
        except ValueError:
            return None
        return {**entry, 'requestedSource': requested_source, **self._occurrence(playlist_id, member)}

    def playlist_source(self, playlist_id, occurrence, *, source='all', media_id=None, video_id=None):
        """Resolve the recording's available audio when playback reaches it.

        A seek continues on the copy already playing. A saved source choice
        constrains future dispatch until the user changes that choice.
        """
        members = self.repository.member_sources('playlist', playlist_id, occurrence=occurrence)
        if not members:
            return None
        return self._playlist_entry(playlist_id, members[0], source=source, media_id=media_id, video_id=video_id)

    def playlist_source_choices(self, playlist_id, occurrence):
        """Current exact-recording copies and the occurrence's saved choice."""
        members = self.repository.member_sources('playlist', playlist_id, occurrence=occurrence)
        if not members or self.playlists.device_playlist(playlist_id) is None:
            return None
        member = members[0]
        files = getattr(self.music, 'snapshot', {}).get('files', {})
        counts = {kind: sum(row['source_type'] == kind for row in member['sources'])
                  for kind in ('local', 'youtube')}
        sources = []
        for row in member['sources']:
            source = self.source(row)
            if source['source'] == 'local':
                file = files.get(source['local_id'], {}).get('file')
                source['label'] = ('This local file' if counts['local'] == 1 else
                                   'Local file · ' + (Path(file).name if file else str(source['source_id'])))
            else:
                source['label'] = ('This YouTube source' if counts['youtube'] == 1 else
                                   'YouTube source · ' + (row.get('title') or row.get('video_id') or 'Unknown'))
            sources.append(source)
        return {'policy': member['playback_source_policy'], 'pin': member['source_pin_id'],
                'sources': sources}

    def playlist_unavailable_sources(self, playlist_id):
        """Unplayable occurrences, with whether a saved choice needs attention."""
        unavailable = {}
        for member in self.repository.member_sources('playlist', playlist_id):
            if self._playlist_entry(playlist_id, member) is None:
                unavailable[member['occurrence_id']] = (
                    member['source_pin_id'] is not None or
                    member['playback_source_policy'] in ('local', 'youtube'))
        return unavailable

    def set_playlist_source(self, playlist_id, occurrence, revision, *, policy=None, pin=None):
        """Change an explicit source choice without changing the recording."""
        choices = self.playlist_source_choices(playlist_id, occurrence)
        if choices is None:
            return False
        if policy not in (None, 'local', 'youtube') or (pin is not None and policy is not None):
            raise ActionInputError('device_playlist_source')
        if pin is not None and not any(source['source_id'] == pin and source['available']
                                       for source in choices['sources']):
            raise ActionInputError('device_playlist_source')
        return self.playlists.edit_device_playlist(playlist_id, revision, 'source', occurrence=occurrence,
                                                   source_policy=policy, source_pin_id=pin)

    def copy_playlist(self, identities, name, *, target=None, generated=False):
        members = self.repository.playlist_entries(identities)
        entries = [(m['source_id'], m['recording_id'], m['recording_reference'],
                    m['playback_source_policy'], m['source_pin_id']) for m in members]
        if target is None:
            # Copy saved occurrences exactly, including deliberate repeats.
            pid = self.playlists.create_device_playlist(name, entries, generated=generated)
        else:
            playlist = self.playlists.device_playlist(target)
            if playlist is None:
                raise ValueError('Playlist not found')
            present = {item['recording_id'] for item in playlist['entries']}
            policy = self.tracks.version_policy(destination=[item['identity_key'] for item in playlist['entries']])
            versions = VersionSelection(policy)
            entries = []
            for member in members:
                if member['recording_id'] in present or not versions.take(member['identity_key']):
                    continue
                entries.append((member['source_id'], member['recording_id'], member['recording_reference'],
                                member['playback_source_policy'], member['source_pin_id']))
                present.add(member['recording_id'])
            if entries:
                self.playlists.edit_device_playlist(target, playlist['content_hash'], 'append', added=entries,
                    membership_revision=policy['membership_revision'])
            pid, name = target, playlist['title']
        return {'pid': pid, 'new_ytm': None, 'title': name, 'added': len(entries),
                'skipped': len(members) - len(entries), 'skipped_video_ids': []}

    def _playlist_selections(self, selections):
        rows, rejected = [], []
        sources = self.repository.sources_for({selection.track_id for selection in selections})
        for position, selection in enumerate(selections):
            try:
                row, source, entry = self.select(selection, sources=sources.get(selection.track_id, []))
                rows.append((row, source, entry, selection))
            except ValueError as error:
                rejected.append({'position': position, 'track_id': selection.track_id, 'reason': str(error)})
        return [self.playlist_entry(row, entry, selection) for row, source, entry, selection in rows], rejected

    def create_playlist(self, request):
        """Save explicit selections in order, including repeats and related versions.

        Automatic recommendations apply version exclusion when choosing songs.
        An album or a listener's ordered selection already specifies what to save.
        """
        entries, rejected = self._playlist_selections(request.tracks)
        if rejected:
            return {'status': 'rejected', 'playlist_id': None, 'href': None, 'rejected': rejected}
        pid = self.playlists.create_device_playlist(request.name, entries,
                                                   account_id=request.account_id)
        return {'status': 'confirmed', 'playlist_id': pid, 'href': playlist_url(pid),
                'added': len(entries), 'rejected': []}

    def append_playlist(self, request):
        """Append an explicit ordered selection in one ordinary, undoable edit."""
        saved = self.playlists.device_playlist(request.playlist_id)
        if saved is None:
            raise ValueError('Playlist not found or not editable')
        entries, rejected = self._playlist_selections(request.tracks)
        result = {'playlist_id': request.playlist_id, 'href': playlist_url(request.playlist_id)}
        if rejected:
            return {**result, 'status': 'rejected', 'added': 0, 'rejected': rejected}
        if not self.playlists.edit_device_playlist(request.playlist_id, saved['content_hash'],
                                                   'append', added=entries):
            raise ValueError('Playlist not found or not editable')
        return {**result, 'status': 'confirmed', 'added': len(entries), 'rejected': []}
