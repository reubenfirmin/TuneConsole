"""Portable, read-only taste snapshots for a temporary guest session.

The file contains fitted outputs and catalog metadata, never account credentials,
listening events, audio files, or local filesystem paths.
"""
from __future__ import annotations

import io
import json
import math
import zipfile
from dataclasses import dataclass, field
from uuid import uuid4

import numpy as np

from yt_playlist.rec import artist_model, embedding_vectors, group_learning, rec_params, score_weights, taste_context
from yt_playlist.rec.taste_context import PlaylistTaste
from yt_playlist.library.cleanup_analysis import SYSTEM_PLAYLIST_IDS
from yt_playlist.repos import taste_share as taste_share_rows
from yt_playlist.util.version_policy import VersionSelection

FORMAT = 'tuneconsole.taste.v2'
MAX_SHARE_FILE = 32 * 1024 * 1024
MAX_DOCUMENT = 128 * 1024 * 1024


def _song(row):
    return {key: row.get(key) for key in ('key', 'video_id', 'title', 'artist', 'album',
                                           'thumbnail', 'genre', 'year', 'duration')}


def _ordered_tracks(rows, exact_videos):
    return [{'key': row['key'], 'video_id': video, 'title': row['title'], 'artist': row['artist']}
            for row in rows
            if (video := exact_videos.get(row['occurrence_id']) or row['video_id'])]


def _contexts(taste):
    return {'titles': taste.titles, 'weights': taste.weights.tolist(),
            'centroids': taste.centroids.astype(np.float32).tolist() if taste else []}


def _vectors(space, allowed):
    if space.matrix is None:
        return {'keys': [], 'rows': []}
    indices = [i for i, key in enumerate(space.keys) if key in allowed]
    return {'keys': [space.keys[i] for i in indices],
            'rows': space.matrix[indices].astype(np.float32).tolist()}


def _axis_multipliers(reader, keys, now):
    """Freeze the sender's aggregate facet fit without exporting listening events."""
    keys = list(keys)
    weights = reader.rec_model.baseline_weights(now=now,
        revert_halflife_d=rec_params.get_param(reader, 'weight_revert_halflife_d'))
    standing = reader.rec_model.get_leans()
    if not weights and not standing:
        return {}
    genres = reader.rec_query.track_genres(keys)
    inputs = {
        'keys': keys,
        'gw': {axis[6:]: value for axis, value in weights.items() if axis.startswith('genre:')},
        'ew': {axis[4:]: value for axis, value in weights.items() if axis.startswith('era:')},
        'aw': {axis[7:]: value for axis, value in weights.items() if axis.startswith('artist:')},
        'pw': {axis[4:]: value for axis, value in weights.items() if axis.startswith('pop:')},
        'leans': {}, 'standing': standing, 'bfac': {},
        'genres': genres, 'decades': reader.rec_query.track_decades(keys),
        'artists': reader.rec_query.track_artists(keys),
        'pops': reader.rec_query.track_popularity(keys),
        'pop_min': rec_params.get_param(reader, 'pop_mainstream_min'),
        'fparams': tuple(rec_params.get_param(reader, name) for name in
                         ('facet_gain', 'facet_mult_min', 'facet_mult_max')),
        'genre_axes': reader.genres.feature_axes(genres.values()),
    }
    return score_weights._compute_axis_weights(inputs)


def _album_tracks(reader, album, by_video):
    shared = reader.collection.cached_album_share(album['browse']) if album['browse'] else None
    if shared:
        rows = [(video, '', '') for video in shared['video_ids']]
    else:
        rows = taste_share_rows.album_tracks(reader.conn, album['id'])
    return [{'video_id': video,
             'title': by_video.get(video, {}).get('title') or title or video,
             'artist': by_video.get(video, {}).get('artist') or artist or ''}
            for video, title, artist in rows if video]


def build_profile(store, now):
    """Capture one self-contained share from the current Library and Discovery scope."""
    with store.read_view(seconds=120) as reader:
        playlists, liked = [], []
        for playlist in reader.playlists.get_playlists():
            mirror = reader.youtube.mirror_state(playlist.id)
            exact_videos = ({entry['id']: entry['exact_video'] for entry in mirror['entries']
                             if entry['exact_video']} if mirror else {})
            tracks = _ordered_tracks(taste_share_rows.playlist_tracks(reader.conn, playlist.id), exact_videos)
            if playlist.provider_playlist_id == 'LM':
                liked.extend(tracks)
            elif (playlist.provider_playlist_id not in SYSTEM_PLAYLIST_IDS and
                  not reader.playlists.is_quarantined_playlist(playlist.playlist_scope_id)):
                playlists.append({'title': playlist.title, 'tracks': tracks})
        library_rows = reader.rec_query.library_songs()
        discovery_rows = reader.discovery.get_discovered_tracks()
        exact_sources = taste_share_rows.confirmed_youtube_sources(reader.conn,
            [row.get('recording_id') for row in (*library_rows, *discovery_rows) if not row.get('video_id')])
        catalog = {row['key']: _song({**row, 'video_id': video}) for row in library_rows
                   if (video := row.get('video_id') or exact_sources.get(row['recording_id']))}
        for row in discovery_rows:
            video = row.get('video_id') or exact_sources.get(row.get('recording_id'))
            if video and row['identity_key'] not in catalog:
                catalog[row['identity_key']] = _song({**row, 'key': row['identity_key'], 'video_id': video})
        allowed = set(catalog)
        artist_ids = reader.rec_query.artist_memberships(allowed)
        for key, identities in artist_ids.items():
            if key in catalog:
                catalog[key]['artist_ids'] = sorted(identities)
        matching_artists = {identity for identities in artist_ids.values() for identity in identities}
        by_video = {song['video_id']: song for song in catalog.values()}
        albums = []
        for album in taste_share_rows.saved_albums(reader.conn):
            albums.append({key: album[key] for key in
                           ('browse', 'title', 'artist', 'year', 'type', 'thumbnail')} |
                          {'tracks': _album_tracks(reader, album, by_video)})
        policy = reader.tracks.version_policy()
        groups = {key: sorted(value) for key, value in policy['confirmed_memberships'].items()
                  if key in allowed}
        group_head = reader.taste_groups.head()
        musical_groups = {
            'members': taste_share_rows.current_groups(reader.conn, allowed),
            'allocation': group_learning.mix_allocation(reader, group_head, now) if group_head else {},
            'names': {group['group_id']: group['name'] for group in group_head['groups']} if group_head else {},
        }
        vibes = {}
        for row in taste_share_rows.served_vibes(reader.conn):
            if row[0] in allowed:
                vibes.setdefault(row[0], {})[row[1]] = row[2]
        cooccurrence = embedding_vectors.load_vectors(reader)
        content = embedding_vectors.content_space(reader, True)
        artist_cooccurrence = artist_model.load_artist_vectors(reader)
        artist_content = artist_model.load_artist_content_vectors(reader)
        interests = taste_context.playlist_taste(reader, now=now)
        content_interests = taste_context.content_taste(reader, now=now)
        weights = reader.rec_model.baseline_weights(now=now,
            revert_halflife_d=rec_params.get_param(reader, 'weight_revert_halflife_d'))
        return {
            'format': FORMAT, 'created_at': now,
            'playlists': playlists, 'liked_songs': liked, 'albums': albums,
            'catalog': list(catalog.values()), 'version_groups': groups, 'vibes': vibes,
            'groups': musical_groups,
            'taste': {'cooccurrence': _contexts(interests), 'content': _contexts(content_interests),
                      'weights': weights,
                      'leans': reader.rec_model.get_leans(),
                      'axis_multipliers': _axis_multipliers(reader, allowed, now),
                      'axis_weight_cap': rec_params.get_param(reader, 'axis_weight_cap'),
                      'muted_artists': sorted(reader.rec_model.muted_artists(now)),
                      'suppressed_keys': sorted(set(reader.rec_model.suppressed_keys('radio', now)) |
                          set(reader.rec_model.suppressed_keys('for_you', now)))},
            'vectors': {'cooccurrence': _vectors(cooccurrence, allowed),
                        'content': _vectors(content, allowed),
                        'artist_cooccurrence': _vectors(artist_cooccurrence, matching_artists),
                        'artist_content': _vectors(artist_content, matching_artists)},
            'content_encoder': json.loads(reader.rec_model.recording_encoder() or 'null'),
            'artist_encoder': json.loads(reader.rec_model.artist_encoder() or 'null'),
        }


def encode_profile(profile):
    payload = json.dumps(profile, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        archive.writestr('profile.json', payload)
    return buffer.getvalue()


def decode_profile(data):
    if len(data) > MAX_SHARE_FILE:
        raise ValueError('The share file is too large.')
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            files = archive.infolist()
            if len(files) != 1 or files[0].filename != 'profile.json' or files[0].file_size > MAX_DOCUMENT:
                raise ValueError('This is not a supported taste share.')
            with archive.open(files[0]) as stream:
                payload = stream.read(MAX_DOCUMENT + 1)
            if len(payload) > MAX_DOCUMENT:
                raise ValueError('The share file is too large.')
        profile = json.loads(payload)
    except (zipfile.BadZipFile, UnicodeDecodeError, json.JSONDecodeError, OSError, EOFError,
            RuntimeError) as exc:
        raise ValueError('This is not a supported taste share.') from exc
    return validate_profile(profile)


def _number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def validate_profile(profile):
    """Validate every imported field consumed by guest ranking and playback.

    Both archive and resolved text imports use this contract before replacing
    the current guest. Optional artist IDs may be absent, but supplied IDs must
    be a list of strings; missing evidence and malformed evidence differ.
    """
    if not isinstance(profile, dict) or profile.get('format') != FORMAT:
        raise ValueError('This taste share uses an unsupported version.')
    for field in ('playlists', 'liked_songs', 'albums', 'catalog'):
        if not isinstance(profile.get(field), list):
            raise ValueError('The taste share is incomplete.')
    for field in ('taste', 'vectors', 'version_groups', 'vibes', 'groups'):
        if not isinstance(profile.get(field), dict):
            raise ValueError('The taste share is incomplete.')
    groups = profile['groups']
    if (not all(isinstance(groups.get(field), dict) for field in ('members', 'allocation', 'names'))
            or any(not isinstance(key, str) or not isinstance(value, str)
                   for field in ('members', 'names') for key, value in groups[field].items())
            or any(not isinstance(key, str) or not _number(value) or value < 0
                   for key, value in groups['allocation'].items())):
        raise ValueError('The taste share has invalid groups.')
    if any(not isinstance(key, str) or not _strings(value)
           for key, value in profile['version_groups'].items()):
        raise ValueError('The taste share has invalid groups.')
    if any(not isinstance(key, str) or not isinstance(scores, dict)
           or any(not isinstance(name, str) or not _number(score) for name, score in scores.items())
           for key, scores in profile['vibes'].items()):
        raise ValueError('The taste share has invalid preferences.')

    def song_valid(song):
        # Radio continuation tokens are generated by this guest session, not imported.
        return (isinstance(song, dict) and isinstance(song.get('video_id'), str) and
                'guest_radio' not in song and
                0 < len(song['video_id']) <= 128 and
                all(isinstance(song.get(field, ''), str) for field in ('title', 'artist')) and
                all(song.get(field) is None or isinstance(song[field], str)
                    for field in ('key', 'album', 'thumbnail')) and
                _strings(song.get('artist_ids', [])))

    if any(not song_valid(song) or not isinstance(song.get('key'), str)
           for song in profile['catalog']):
        raise ValueError('The taste share has invalid songs.')
    for field in ('playlists', 'albums'):
        for collection in profile[field]:
            if (not isinstance(collection, dict) or not isinstance(collection.get('title'), str)
                    or any(collection.get(name) is not None and not isinstance(collection[name], str)
                           for name in ('artist', 'browse', 'thumbnail'))
                    or not isinstance(collection.get('tracks'), list)
                    or any(not song_valid(song) for song in collection['tracks'])):
                raise ValueError('The taste share has invalid collections.')
    if any(not song_valid(song) for song in profile['liked_songs']):
        raise ValueError('The taste share has invalid Liked Songs.')
    taste = profile['taste']
    if (not isinstance(taste.get('weights'), dict) or not isinstance(taste.get('leans'), dict)
            or not isinstance(taste.get('axis_multipliers'), dict)
            or not _number(taste.get('axis_weight_cap'))
            or not _strings(taste.get('muted_artists'))
            or not _strings(taste.get('suppressed_keys'))
            or any(not isinstance(key, str) or not _number(value)
                   for field in ('weights', 'leans', 'axis_multipliers')
                   for key, value in taste[field].items())):
        raise ValueError('The taste share has invalid preferences.')
    for name in ('cooccurrence', 'content', 'artist_cooccurrence', 'artist_content'):
        vectors = profile['vectors'].get(name, {})
        if (not isinstance(vectors, dict) or not isinstance(vectors.get('keys'), list)
                or not isinstance(vectors.get('rows'), list)
                or len(vectors['keys']) != len(vectors['rows'])
                or any(not isinstance(key, str) for key in vectors['keys'])):
            raise ValueError('The taste share has invalid vectors.')
        context = taste.get(name, {}) if name in ('cooccurrence', 'content') else {
            'titles': [], 'weights': [], 'centroids': []}
        if (not isinstance(context, dict) or not isinstance(context.get('titles'), list)
                or not isinstance(context.get('weights'), list)
                or not isinstance(context.get('centroids'), list)
                or not (len(context['titles']) == len(context['weights']) == len(context['centroids']))
                or any(not isinstance(title, str) for title in context['titles'])
                or any(not _number(weight) or weight < 0
                       for weight in context['weights'])):
            raise ValueError('The taste share has invalid interests.')
        for row in (*vectors['rows'], *context['centroids']):
            if not isinstance(row, list) or any(not _number(x) for x in row):
                raise ValueError('The taste share has invalid vectors.')
        widths = {len(row) for row in (*vectors['rows'], *context['centroids'])}
        if len(widths) > 1 or (widths and min(widths) == 0):
            raise ValueError('The taste share has incompatible vectors.')
    return profile


@dataclass
class GuestProfile:
    document: dict
    focus: str = ''
    vibe: str = ''
    radio_session: str = field(default_factory=lambda: uuid4().hex)
    radio_queue: list = field(default_factory=list)
    radio_seen: set = field(default_factory=set)
    radio_serial: int = 0
    _rank_signature: tuple | None = field(default=None, repr=False)
    _ranked: list = field(default_factory=list, repr=False)
    _vector_indices: dict = field(default_factory=dict, repr=False)
    _artwork_cache: dict | None = field(default=None, repr=False)
    _collections_cache: list | None = field(default=None, repr=False)

    def catalog(self):
        return {song['key']: song for song in self.document['catalog']}

    def _ranked_songs(self):
        signature = (self.focus, self.vibe, tuple(self.document['taste'].get('suppressed_keys', ())))
        if signature == self._rank_signature:
            return self._ranked
        catalog = self.catalog()
        blocked = set(self.document['taste'].get('suppressed_keys', ()))
        muted = {name.casefold() for name in self.document['taste'].get('muted_artists', ())}
        keys = [key for key, song in catalog.items() if key not in blocked and
                (song.get('artist') or '').casefold() not in muted]
        if not keys:
            self._ranked = []
            self._rank_signature = signature
            return []
        scores = np.full(len(keys), np.nan, dtype=np.float64)
        for name in ('cooccurrence', 'content'):
            saved = self.document['taste'][name]
            vectors = self.document['vectors'][name]
            if not saved['titles'] or not vectors['keys']:
                continue
            index = {key: i for i, key in enumerate(vectors['keys'])}
            # Collaborative fit is the normal serving space; content fills gaps.
            valid = [i for i, key in enumerate(keys) if np.isnan(scores[i]) and key in index]
            if not valid:
                continue
            matrix = np.asarray([vectors['rows'][index[keys[i]]] for i in valid], dtype=np.float32)
            selected = [i for i, title in enumerate(saved['titles']) if title == self.focus]
            if selected:
                taste = PlaylistTaste([saved['titles'][i] for i in selected],
                    np.asarray([saved['centroids'][i] for i in selected]),
                    np.asarray([1.0]))
            else:
                taste = PlaylistTaste(saved['titles'], np.asarray(saved['centroids']),
                    np.asarray(saved['weights']))
            ranked = taste.allocated_scores(matrix)
            scores[valid] = ranked
        scores = np.nan_to_num(scores)
        if self.document['taste']['axis_multipliers']:
            adjusted = score_weights.axis_adjusted_scores(dict(zip(keys, scores)),
                self.document['taste']['axis_multipliers'],
                cap=self.document['taste']['axis_weight_cap'])
            scores = np.asarray([adjusted[key] for key in keys])
        membership = self.document['groups']['members']
        allocation = self.document['groups']['allocation']
        sizes = {}
        for key in keys:
            if group := membership.get(key):
                sizes[group] = sizes.get(group, 0) + 1
        vibes = self.document['vibes']
        for i, key in enumerate(keys):
            group = membership.get(key)
            if group in allocation and sizes.get(group):
                per_song = allocation[group] / sizes[group]
                scores[i] += min(.3, .15 * math.log1p(per_song * len(keys)))
            fit = vibes.get(key, {}).get(self.vibe) if self.vibe else None
            if isinstance(fit, (int, float)) and math.isfinite(fit):
                scores[i] += .3 * (max(0., min(1., fit)) - .5)
        order = sorted(range(len(keys)), key=lambda i: (-scores[i], keys[i]))
        selection = VersionSelection({'confirmed_memberships': self.document['version_groups']})
        distinct = [i for i in order if selection.take(keys[i])]
        self._ranked = [{**catalog[keys[i]], 'fit': round(float(scores[i]), 3)} for i in distinct]
        self._rank_signature = signature
        return self._ranked

    def ranked(self, *, limit=60, offset=0):
        """Rank the shared catalog using fitted taste, current groups and optional Vibe."""
        return self._ranked_songs()[offset:offset + limit]

    def _vector_index(self, name):
        if name not in self._vector_indices:
            self._vector_indices[name] = {key: i for i, key in enumerate(self.document['vectors'][name]['keys'])}
        return self._vector_indices[name]

    def _neighbor_fit(self, left, right):
        """Link a stream step through saved song, artist, group and sound evidence."""
        scores = []
        for name in ('cooccurrence', 'content'):
            space = self.document['vectors'][name]
            index = self._vector_index(name)
            if left['key'] in index and right['key'] in index:
                a, b = space['rows'][index[left['key']]], space['rows'][index[right['key']]]
                scores.append((float(np.dot(a, b)) + 1) / 2)
        for name in ('artist_cooccurrence', 'artist_content'):
            space = self.document['vectors'][name]
            index = self._vector_index(name)
            pairs = [(a, b) for a in left.get('artist_ids', ()) for b in right.get('artist_ids', ())
                     if a in index and b in index]
            if pairs:
                scores.append(max((float(np.dot(space['rows'][index[a]], space['rows'][index[b]])) + 1) / 2
                                  for a, b in pairs))
        members = self.document['groups']['members']
        if members.get(left['key']) and members.get(left['key']) == members.get(right['key']):
            scores.append(.8)
        left_vibes, right_vibes = self.document['vibes'].get(left['key'], {}), self.document['vibes'].get(right['key'], {})
        common = left_vibes.keys() & right_vibes.keys()
        if common:
            scores.append(sum(1 - abs(left_vibes[name] - right_vibes[name]) for name in common) / len(common))
        return sum(scores) / len(scores) if scores else 0.

    def _fill_radio(self):
        ranked = self._ranked_songs()
        positions = {song['key']: index for index, song in enumerate(ranked)}
        while len(self.radio_queue) < 12:
            excluded = self.radio_seen | {row['song']['key'] for row in self.radio_queue}
            # Search a bounded live window. As songs play, the window advances through
            # the catalog; after a full pass it can start over without a session reset.
            choices = [song for song in ranked if song['key'] not in excluded][:500]
            if not choices and self.radio_seen:
                self.radio_seen.clear()
                excluded = {row['song']['key'] for row in self.radio_queue}
                choices = [song for song in ranked if song['key'] not in excluded][:500]
            if not choices:
                break
            previous = self.radio_queue[-1]['song'] if self.radio_queue else None
            if previous is None:
                chosen = choices[0]
            else:
                chosen = max(choices, key=lambda song: (
                    .65 * (1 - positions[song['key']] / max(1, len(ranked)))
                    + .35 * self._neighbor_fit(previous, song)
                    - (.25 if song.get('artist') == previous.get('artist') else 0.),
                    -positions[song['key']]))
            self.radio_serial += 1
            self.radio_queue.append({'id': str(self.radio_serial), 'song': chosen})

    def radio_rows(self):
        self._fill_radio()
        return [row['song'] for row in self.radio_queue]

    def radio_entries(self):
        self._fill_radio()
        return [dict(row['song'], guest_radio={'session': self.radio_session, 'occurrence': row['id']})
                for row in self.radio_queue]

    def advance_radio(self, session, occurrence):
        if session != self.radio_session or not self.radio_queue or self.radio_queue[0]['id'] != occurrence:
            return None
        self.radio_seen.add(self.radio_queue.pop(0)['song']['key'])
        self._fill_radio()
        return self.radio_entries()

    def next_radio_set(self):
        # The player may still hold the first occurrence. Keep its continuation
        # token valid while replacing the unplayed suggestions.
        self.radio_seen.update(row['song']['key'] for row in self.radio_queue[1:])
        self.radio_queue = self.radio_queue[:1]
        self._fill_radio()

    def steer_radio(self):
        # Focus and Vibe affect the future queue; the current song must still
        # be able to report completion under the same guest session.
        self.radio_queue = self.radio_queue[:1]
        self._fill_radio()
