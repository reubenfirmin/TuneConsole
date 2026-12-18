"""Merge editor policy and durable draft/application commands."""
from copy import deepcopy
import json

from yt_playlist.core import recording_matching
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.library.merge_order import track_positions
from yt_playlist.util.song_versions import song_title


def liked_id(members):
    return next((m['id'] for m in members if m['ytm'] == 'LM'), None)


def _alt_song_key(title, artist):
    base, _ = song_title(title or '')
    t_key, _ = recording_matching.title_key({'title': base, 'artist': artist or ''})
    a_key = recording_matching.artist_key(artist or '')
    return (a_key, t_key) if a_key and t_key else None


def _nearby_songs(songs):
    """Group spellings within two edits total, without chaining distant titles."""
    # Each insertion or deletion consumes one edit. Skip impossible length pairs.
    offsets = [(da, dt) for da in range(-2, 3) for dt in range(-2, 3)
               if abs(da) + abs(dt) <= 2]
    by_length = {}
    for song in sorted(songs):
        artist, title = song
        candidates = (
            group
            for da, dt in offsets
            for group in by_length.get((len(artist) + da, len(title) + dt), ())
        )
        for group in candidates:
            if all(recording_matching.nearby_spelling(song, other) for other in group):
                group.append(song)
                yield group[0], song
                break
        else:
            by_length.setdefault((len(artist), len(title)), []).append([song])


def _assign_alt_groups(tracks_by_tid, version_groups):
    parent = {tid: tid for tid in tracks_by_tid}

    def find(node):
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left, right):
        r_left, r_right = find(left), find(right)
        if r_left != r_right:
            if r_left < r_right:
                parent[r_right] = r_left
            else:
                parent[r_left] = r_right

    by_song = {}
    by_version_group = {}
    for tid, row in tracks_by_tid.items():
        if song := _alt_song_key(row.get('title'), row.get('artist')):
            by_song.setdefault(song, []).append(tid)
        if version_groups and tid.startswith('k:'):
            for group_id in version_groups.get(tid[2:], ()):
                by_version_group.setdefault(group_id, []).append(tid)
    for bucket in (*by_song.values(), *by_version_group.values()):
        head = bucket[0]
        for tid in bucket[1:]:
            union(head, tid)
    for left, right in _nearby_songs(by_song):
        union(by_song[left][0], by_song[right][0])

    components = {}
    for tid in tracks_by_tid:
        components.setdefault(find(tid), []).append(tid)
    for component in components.values():
        group_id = sorted(component)[0] if len(component) >= 2 else None
        for tid in component:
            tracks_by_tid[tid]['alt_group'] = group_id


def effective_position(track, picks):
    pick, positions = picks.get(track['tid']), track['npos']
    if pick is not None and 0 <= pick < len(positions) and positions[pick] is not None:
        return positions[pick]
    values = [p for p in positions if p is not None]
    return sum(values) / len(values) if values else 1.


def _first_present(track):
    for idx, present in enumerate(track['present']):
        if present:
            return idx
    return len(track['present'])


def ordered(tracks, params):
    title = lambda t: (t['title'] or '').lower()
    groups = {}
    for track in tracks:
        key = track.get('alt_group') or ('singleton:' + track['tid'])
        groups.setdefault(key, []).append(track)

    ordered_groups = []
    for key, members in groups.items():
        if params['sort'] == 'playlist':
            sorted_members = sorted(
                members,
                key=lambda t: (effective_position(t, params['pick']), _first_present(t), title(t), t['tid']),
            )
            group_key = (effective_position(sorted_members[0], params['pick']), title(sorted_members[0]), key)
        else:
            sorted_members = sorted(
                members,
                key=lambda t: (title(t), _first_present(t), t.get('duration') or 0, t['tid']),
            )
            group_key = (title(sorted_members[0]), key)
        shared_bucket = 0
        if params['mode'] == 'ducks':
            span = sum(
                1 for idx in range(len(sorted_members[0]['present']))
                if any(member['present'][idx] for member in sorted_members)
            )
            shared_bucket = 0 if span >= 2 else 1
        ordered_groups.append((shared_bucket, group_key, sorted_members))

    ordered_groups.sort(key=lambda item: (item[0], item[1]))
    return [member for _, _, members in ordered_groups for member in members]


def _legacy_tid_map(tracks):
    return {
        'v:' + vid: track['tid']
        for track in tracks
        for vid in track.get('video_ids', (track.get('video_id'),))
        if vid
    }


def normalize_params(params, tracks):
    legacy = _legacy_tid_map(tracks)
    normalized = deepcopy(params)
    seen, excluded = set(), []
    for item in normalized.get('excluded', ()):
        mapped = legacy.get(item, item)
        if mapped not in seen:
            seen.add(mapped)
            excluded.append(mapped)
    normalized['excluded'] = excluded
    picks = {}
    for key, index in normalized.get('pick', {}).items():
        mapped = legacy.get(key, key)
        if mapped not in picks or mapped == key:
            picks[mapped] = index
    normalized['pick'] = picks
    return normalized


def edit(params, members, tracks, field, value):
    params = normalize_params(params, tracks)
    legacy = _legacy_tid_map(tracks)
    valid = {t['tid'] for t in tracks}
    if field == 'toggle':
        tid = legacy.get(value, value)
        if tid in valid:
            params['excluded'] = list(set(params['excluded']) ^ {tid})
    elif field == 'only':
        tid = legacy.get(value, value)
        track = next((t for t in tracks if t['tid'] == tid), None)
        if track is not None and track.get('alt_group'):
            group_tids = {t['tid'] for t in tracks if t.get('alt_group') == track['alt_group']}
            excluded = set(params['excluded'])
            excluded.discard(tid)
            excluded.update(group_tids - {tid})
            params['excluded'] = list(excluded)
    elif field == 'setall':
        params['excluded'] = [] if value == '1' else list(valid)
    elif field == 'sort' and value in ('alpha', 'playlist'):
        params['sort'] = value
    elif field == 'mode' and value in ('interleaved', 'ducks'):
        params['mode'] = value
    elif field == 'keep' and value in {'all', *(str(m['id']) for m in members)}:
        liked = liked_id(members)
        if liked is None or value in (str(liked), 'all'):
            params['keep'] = value
    elif field == 'pick' and ':' in value:
        raw_tid, _, index = value.rpartition(':')
        tid = legacy.get(raw_tid, raw_tid)
        if tid in valid and index.isdigit() and int(index) < len(members):
            if params['pick'].get(tid) == int(index):
                params['pick'].pop(tid, None)
            else:
                params['pick'][tid] = int(index)
    return params


def member_tracks(playlists, labels, sequences, *, version_groups=None):
    if len(playlists) < 2:
        return None
    members = [dict(id=p.id, letter=chr(65 + n), ident=labels.get(p.account_id, '?'), title=p.title,
                    ytm=p.provider_playlist_id) for n, p in enumerate(playlists)]
    tracks, orders = {}, [[] for _ in playlists]
    for member, rows in enumerate(sequences):
        for position, (key, video, title, artist, duration, available, recording_id) in enumerate(rows):
            tid = 'k:' + key if key else ('v:' + video if video else '')
            row = tracks.setdefault(tid, dict(tid=tid, title=title, artist=artist, video_id=video,
                recording_id=recording_id, video_ids=[], available=available, duration=duration,
                present=[False] * len(playlists), pos=[None] * len(playlists)))
            if video and video not in row['video_ids']:
                row['video_ids'].append(video)
            better_source = bool(video) and available != 0
            current_playable = bool(row['video_id']) and row['available'] != 0
            if better_source and not current_playable:
                row['video_id'] = video
                row['available'] = available
            else:
                if not row['video_id'] and video:
                    row['video_id'] = video
                if row['available'] == 0 and available != 0:
                    row['available'] = available
            if row['duration'] is None and duration is not None:
                row['duration'] = duration
            if not row['present'][member]:
                orders[member].append(tid)
                row['present'][member], row['pos'][member] = True, position + 1
    positions = track_positions(orders)
    lengths = [len(order) for order in orders]
    for row in tracks.values():
        row['order'] = positions.get(row['tid'], 1.)
        row['npos'] = [((row['pos'][i] - 1) / (lengths[i] - 1) if lengths[i] > 1 else 0.)
                       if row['pos'][i] is not None else None for i in range(len(playlists))]
    _assign_alt_groups(tracks, version_groups)
    return members, sorted(tracks.values(), key=lambda row: (row['order'], (row['title'] or '').lower()))


class MergeDrafts:
    def __init__(self, playlists, accounts, actions, *, apply, now, wake_deletions=lambda: None):
        self.playlists, self.accounts, self.actions = playlists, accounts, actions
        self.apply_merge, self.now, self.wake_deletions = apply, now, wake_deletions

    def members_tracks(self, ids):
        playlists = [p for pid in ids if (p := self.playlists.get_playlist(pid)) is not None]
        sequences = [self.playlists.get_playlist_tracks_with_meta(p.id) for p in playlists]
        keys = {key for rows in sequences for key, *_ in rows if key}
        version_groups_fn = getattr(self.playlists, 'version_groups_for_keys', None)
        version_groups = version_groups_fn(keys) if callable(version_groups_fn) else None
        return member_tracks(playlists, {a.id: a.label for a in self.accounts.get_accounts()},
                             sequences, version_groups=version_groups)

    def available(self, ids):
        return all(self.playlists.get_playlist(pid) is not None for pid in ids)

    def get_draft(self, ids, *, return_to=None):
        signature = ','.join(str(pid) for pid in ids)
        draft = self.actions.get_draft(signature)
        if draft is None:
            return None
        if return_to:
            params = json.loads(draft.params_json)
            if params.get('return_to') != return_to:
                return None
        return draft

    def draft(self, ids, members, *, return_to=None):
        signature = ','.join(str(pid) for pid in ids)
        draft = self.actions.get_draft(signature)
        if draft is None:
            liked = liked_id(members)
            params = dict(excluded=[], pick={}, sort='playlist', mode='interleaved',
                          keep=str(liked if liked is not None else members[0]['id']), return_to=return_to or '/cleanup')
            draft_id = self.actions.record_action('merge_draft', json.dumps(params), signature, 'draft', None, self.now())
            draft = self.actions.get_action(draft_id)
        elif return_to:
            params = json.loads(draft.params_json)
            if params['return_to'] != return_to:
                params['return_to'] = return_to
                self.actions.update_draft(draft.id, json.dumps(params))
                draft = self.actions.get_action(draft.id)
        return draft

    def update(self, draft, members, tracks, field, value):
        params = edit(json.loads(draft.params_json), members, tracks, field, value)
        self.actions.update_draft(draft.id, json.dumps(params))
        return self.actions.get_action(draft.id)

    def change(self, ids, field, value):
        contents = self.members_tracks(ids)
        if contents is None:
            return None
        members, tracks = contents
        draft = self.draft(ids, members)
        return members, tracks, self.update(draft, members, tracks, field, value)

    def apply(self, ids):
        signature = ','.join(str(pid) for pid in ids)
        draft = self.actions.get_draft(signature)
        contents = self.members_tracks(ids)
        if contents is None:
            return_to = json.loads(draft.params_json).get('return_to', '/cleanup') if draft else '/cleanup'
            if draft is not None:
                self.actions.delete_action(draft.id)
            completed = self.actions.latest_merge_for_signature(signature)
            if completed is not None:
                saved_params = json.loads(completed.params_json or '{}')
                saved_plan = json.loads(completed.plan_json or '{}')
                kept_ytm = saved_params.get('kept_ytm')
                if kept_ytm is None:
                    members = saved_plan.get('members') or []
                    kept_ytm = members[0].get('provider_playlist_id') if members else None
                receipt = {
                    'added': saved_params.get('added', 0),
                    'removed': saved_params.get('removed', 0),
                    'skipped': saved_params.get('skipped', 0),
                    'deleted': saved_params.get('deleted', []),
                    'kept_ytm': kept_ytm,
                    'kept_title': saved_params.get('kept', ''),
                }
                return receipt, {'return_to': return_to}
            return None, {'return_to': return_to}
        members, tracks = contents
        draft = self.draft(ids, members)
        params = normalize_params(json.loads(draft.params_json), tracks)
        rows = [t for t in ordered(tracks, params) if t['tid'] not in params['excluded']]
        ordered_tids = [t['tid'] for t in rows]
        videos = [t['video_id'] for t in rows if t['video_id']]
        receipt = self.apply_merge([m['id'] for m in members], videos, params['keep'],
                                   reviewed_draft=(draft.id, draft.revision), ordered_tids=ordered_tids)
        self.actions.delete_action(draft.id)
        if receipt.get('has_remote_deletions'):
            self.wake_deletions()
        return receipt, params
