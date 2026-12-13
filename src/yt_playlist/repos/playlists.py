"""Storage of ordered playlists, imports, snapshots, groups and hidden flags."""
from collections import defaultdict
import json
import time
from uuid import uuid4

from yt_playlist.repos.playlist_scopes import (
    ensure,
    require_active_item_owner,
    require_retire_empty,
    require_scope_owner,
    resolve,
    update_app_scope_provider,
)
from yt_playlist.repos import playlist_cleanup_state
from yt_playlist.repos import playlist_undo
from yt_playlist.repos import recording_library, recommendation_invalidation
from yt_playlist.repos import playlist_scope_state as scope_state, track_sources
from yt_playlist.repos.playlist_entry_rules import resolved_recording_id_sql
from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.action_policy import UNDO_RETENTION_SECONDS
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.repos.recording_versions import revision as version_revision

from yt_playlist.repos.base import Repo, synchronized, lookup_read, snapshot_read
from yt_playlist.repos.models import Playlist
from yt_playlist.core.sql import chunked, in_placeholders


_FIRST_TRACK_THUMBNAIL = (
    "(SELECT t.thumbnail FROM playlist_tracks pt JOIN catalog_tracks t ON t.id=pt.track_id "
    "WHERE pt.playlist_id=p.id AND NULLIF(t.thumbnail, '') IS NOT NULL "
    "ORDER BY pt.position, pt.track_id LIMIT 1)"
)

_LOCAL_OWNER = ("is_current=1 AND EXISTS(SELECT 1 FROM playlist_scopes owned "
                "WHERE owned.id=playlists.playlist_scope_id AND "
                "(owned.kind='app' OR (owned.kind='shared' AND playlists.account_id IS NOT NULL "
                "AND owned.provider_playlist_id NOT IN ('LM','SE'))))")
_ITEM_COLUMNS = ('track_source_id,recording_id,recording_reference,'
                 'playback_source_policy,source_pin_id')


def _saved_item(item):
    if len(item) == 3:
        return (*item, None, None)
    if len(item) == 5:
        return tuple(item)
    raise ValueError('Playlist occurrence needs a source, recording, reference, policy and pin')


def _local_entries(conn, playlist_id, occurrence=None):
    return [dict(row) for row in conn.execute(f'''
        SELECT i.id,i.position,i.track_source_id,saved.id AS recording_id,i.recording_reference,
               s.source_ref,s.source_type,s.local_id,s.video_id AS primary_video_id,
               i.playback_source_policy,i.source_pin_id,
               t.title,t.artist,t.album,t.duration_s,t.thumbnail,
               saved.identity_key,p.device_generated
          FROM playlists p JOIN playlist_items i ON i.playlist_id=p.id
          JOIN track_sources s ON s.id=i.track_source_id JOIN catalog_tracks t ON t.id=s.id
          JOIN recordings origin ON origin.id=COALESCE(i.recording_id,s.recording_id)
          JOIN recordings current ON current.id=s.recording_id
          JOIN recordings saved ON saved.id={resolved_recording_id_sql()}
         WHERE p.is_current=1 AND EXISTS(SELECT 1 FROM playlist_scopes owned
             WHERE owned.id=p.playlist_scope_id AND (owned.kind='app' OR
               (owned.kind='shared' AND p.account_id IS NOT NULL
                AND owned.provider_playlist_id NOT IN ('LM','SE'))))
           AND p.id=? AND (? IS NULL OR i.id=?)
         ORDER BY i.position
    ''', (playlist_id, occurrence, occurrence))]


class PlaylistRepo(Repo):
    @snapshot_read
    def import_comparison_rows(self, account):
        rows = [dict(row) for row in self.conn.execute(
            "SELECT p.id AS playlist_id,p.title AS playlist_title,c.id AS source_id,c.title,c.artist,c.album,c.duration_s,"
            "c.recording_id,c.video_id,c.mb_recording_id FROM active_playlists p "
            "LEFT JOIN quarantined_playlists q ON q.playlist_scope_id=p.playlist_scope_id "
            "LEFT JOIN playlist_tracks pt ON pt.playlist_id=p.id "
            "LEFT JOIN catalog_tracks c ON c.id=pt.track_id "
            "WHERE p.account_id=? AND COALESCE(p.provider_playlist_id,'')<>'LM' "
            "AND COALESCE(p.provider_playlist_id,'') NOT LIKE 'RD%' AND q.playlist_scope_id IS NULL "
            "ORDER BY p.id,pt.position", (account,))]
        credits = {}
        for row in self.conn.execute('SELECT entry_id,credit FROM entry_artists ORDER BY entry_id,position'):
            credits.setdefault(row['entry_id'], []).append({'name': row['credit']})
        for row in rows:
            if row['source_id'] in credits:
                row['credits'] = credits[row['source_id']]
        return rows

    @snapshot_read
    def list_device_playlists(self):
        return [dict(row) for row in self.conn.execute(
            "SELECT p.id,p.title,p.track_count FROM playlists p JOIN playlist_scopes s "
            "ON s.id=p.playlist_scope_id WHERE p.is_current=1 AND s.kind='app' "
            "ORDER BY p.title COLLATE NOCASE,p.id")]

    @snapshot_read
    def device_playlist(self, playlist_id):
        playlist = self.conn.execute(
            f'SELECT id,title,local_revision AS content_hash,device_generated '
            f'FROM playlists WHERE id=? AND {_LOCAL_OWNER}', (playlist_id,)).fetchone()
        if playlist is not None:
            return {**dict(playlist), 'can_undo': playlist_undo.present(self.conn, playlist_id),
                    'entries': _local_entries(self.conn, playlist_id)}

    @lookup_read
    def device_playlist_entry(self, playlist_id, occurrence):
        return next(iter(_local_entries(self.conn, playlist_id, occurrence)), None)

    @synchronized
    def restore_saved_playlist(self, title, entries, *, account_id, remote, remote_positions,
                               generated, now):
        """Attach a verified recovery mirror to the restored authoritative sequence."""
        with self.conn.atomic(join=True):
            if self.get_playlist_for_account(account_id, remote) is not None:
                raise ValueError('The recovery playlist already has a saved copy')
            revision = uuid4().hex
            # The recovery journal already owns this account/provider scope.
            # Reuse it rather than attaching a second scope to the same mirror.
            playlist_id = self._upsert_playlist(account_id, remote, title, len(entries),
                                                revision, now, created_at=now, notify=False)
            self.conn.execute('UPDATE playlists SET device_generated=? WHERE id=?',
                              (generated, playlist_id))
            prepared_items = [(playlist_id, pos, *_saved_item(item)) for pos, item in enumerate(entries)]
            for flag in {row[3] is not None for row in prepared_items}:
                require_active_item_owner(self.conn, playlist_id, has_recording=flag)
            self.conn.executemany(f'INSERT INTO playlist_items(playlist_id,position,{_ITEM_COLUMNS}) '
                                  'VALUES (?,?,?,?,?,?,?)',
                                  prepared_items)
            state = self.device_playlist(playlist_id)
            baseline = {'title': title, 'local_revision': state['content_hash'], 'confirmed_at': now,
                        'items': [{**item, 'local_id': state['entries'][position]['id']}
                                  for position, item in remote_positions]}
            from yt_playlist.repos.playlist_mirrors import write_mirror_baseline
            baseline_rev = write_mirror_baseline(self.conn, playlist_id, baseline)
            self.conn.execute('UPDATE playlists SET mirror_baseline_revision=? WHERE id=?',
                              (baseline_rev, playlist_id))
            recording_library.refresh(self.conn, recording_library.affected(self.conn, playlists=(playlist_id,), include_sources=False), saved=False, listened=False)
            recommendation_invalidation.queue_refresh(self.conn)
            return playlist_id

    @synchronized
    def create_device_playlist(self, title, entries, *, generated=False, membership_revision=None,
                               account_id=None, now=None, creation_key=None, mirror_attempt=None,
                               allow_empty=False):
        title = title.strip()
        if not title:
            raise ActionInputError('playlist_name_required')
        if not entries and not allow_empty:
            raise ActionInputError('playlist_tracks_required')
        # A generated recipe or canvas can join this transaction without a second writer.
        with self.conn.atomic(join=True):
            # Import retries must find the same local playlist even if the
            # process stopped between its SQL commit and a workflow receipt.
            scope = '@playlist:import:' + creation_key if creation_key else '@playlist:' + uuid4().hex
            if creation_key:
                existing = self.conn.execute('''
                    SELECT p.id FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
                    WHERE s.id=? AND s.kind='app' AND p.account_id=? AND p.is_current=1
                ''', (scope, account_id)).fetchone()
                if existing is not None:
                    return existing[0]
            if membership_revision is not None:
                if version_revision(self.conn) != membership_revision:
                    raise ActionInputError('version_preview_changed')
            now = time.time() if now is None else now
            self.conn.execute('INSERT INTO playlist_scopes(id,kind,origin,adopted,group_name) '
                              "VALUES (?,'app',?,?,?)", (scope, 'tuneconsole' if generated else None,
                                                        0 if generated else None, 'Generated' if generated else None))
            require_scope_owner(self.conn, scope, account_id)
            revision = uuid4().hex
            playlist_id = self.conn.execute(
                'INSERT INTO playlists(account_id,title,track_count,content_hash,local_revision,first_seen,last_seen,last_changed,created_at,'
                "created_at_source,device_generated,playlist_scope_id) VALUES (?,?,?,?,?,?,?,?,?,'local',?,?) RETURNING id",
                (account_id, title, len(entries), revision, revision, now, now, now, now, generated, scope)).fetchone()[0]
            if mirror_attempt:
                from yt_playlist.repos.playlist_mirrors import write_mirror_attempt
                active = write_mirror_attempt(self.conn, playlist_id, {**mirror_attempt, 'local_revision': revision})
                self.conn.execute('UPDATE playlists SET mirror_attempt_active=? WHERE id=?', (active, playlist_id))
            prepared_items = [(playlist_id, pos, *_saved_item(item)) for pos, item in enumerate(entries)]
            for flag in {row[3] is not None for row in prepared_items}:
                require_active_item_owner(self.conn, playlist_id, has_recording=flag)
            self.conn.executemany(f'INSERT INTO playlist_items(playlist_id,position,{_ITEM_COLUMNS}) VALUES (?,?,?,?,?,?,?)',
                                  prepared_items)
            self.conn.execute('WITH cover AS (SELECT t.thumbnail FROM playlist_items i '
                              'JOIN catalog_tracks t ON t.id=i.track_source_id WHERE i.playlist_id=? '
                              "AND t.thumbnail IS NOT NULL AND t.thumbnail<>'' ORDER BY i.position LIMIT 1) "
                              'UPDATE playlists SET thumbnail=cover.thumbnail FROM cover WHERE playlists.id=?',
                              (playlist_id, playlist_id))
            recording_library.refresh(self.conn, recording_library.affected(self.conn, playlists=(playlist_id,), include_sources=False), saved=False, listened=False)
            recommendation_invalidation.queue_refresh(self.conn)
            return playlist_id

    @synchronized
    def add_import_matches(self, playlist_id, entries):
        """Insert newly resolved import slots without rewriting existing user edits."""
        with self.conn.atomic():
            owner = self.conn.execute(
                f'SELECT local_revision FROM playlists WHERE id=? AND {_LOCAL_OWNER}',
                (playlist_id,)).fetchone()
            if owner is None:
                raise ActionInputError('playlist_missing')
            current = [list(row) for row in self.conn.execute(
                f'SELECT id,{_ITEM_COLUMNS} FROM playlist_items WHERE playlist_id=? ORDER BY position',
                (playlist_id,))]
            original = [item.copy() for item in current]
            additions = sorted(entries, key=lambda candidate: candidate[0])

            def place_source_slots(items, *, identities=None):
                if not additions:
                    return
                prefix = additions[0][1][2].rsplit(':', 1)[0] + ':'
                def same_import(item):
                    value = item[3]
                    return value and value.startswith(prefix) and value[len(prefix):].isdecimal()

                source_rows = [item for item in items if same_import(item)]
                known = {item[3] for item in source_rows}
                for _, (source_id, recording_id, reference) in additions:
                    if reference not in known:
                        source_rows.append([identities[reference] if identities else None,
                                            source_id, recording_id, reference, None, None])
                        known.add(reference)
                source_rows.sort(key=lambda item: int(item[3][len(prefix):]))
                # Existing non-source occurrences keep their absolute slots.
                # Resolved source songs fill the source slots in Spotify order;
                # any extra resolved song extends the sequence at the end.
                ordered = []
                source_iter = iter(source_rows)
                for item in items:
                    ordered.append(next(source_iter) if same_import(item) else item)
                ordered.extend(source_iter)
                items[:] = ordered

            place_source_slots(current)
            if current == original:
                return False
            previous = recording_library.affected(self.conn, playlists=(playlist_id,), include_sources=False)
            self.conn.execute('DELETE FROM playlist_items WHERE playlist_id=?', (playlist_id,))
            self.conn.executemany(
                f'INSERT INTO playlist_items(id,playlist_id,position,{_ITEM_COLUMNS}) VALUES (?,?,?,?,?,?,?,?)',
                ((item[0], playlist_id, position, *item[1:]) for position, item in enumerate(current)))
            undo = playlist_undo.read(self.conn, playlist_id)
            if undo is not None:
                # A later match must survive Undo of an earlier manual edit.
                references = {entry[2] for _, entry in additions}
                identities = {item['recording_reference']: item['id'] for item in self.conn.execute('''
                    SELECT id,recording_reference FROM playlist_items WHERE playlist_id=?
                ''', (playlist_id,)) if item['recording_reference'] in references}
                place_source_slots(undo['entries'], identities=identities)
            now = time.time()
            self.conn.execute('''
                UPDATE playlists SET track_count=?,local_revision=?,last_seen=?,last_changed=? WHERE id=?
            ''', (len(current), uuid4().hex, now, now, playlist_id))
            playlist_undo.save(self.conn, playlist_id, json.dumps(undo) if undo is not None else None)
            recording_library.refresh(self.conn, previous | recording_library.affected(self.conn, playlists=(playlist_id,), include_sources=False), saved=False, listened=False)
            recommendation_invalidation.playlist_items_changed(self.conn, playlist_id)
            return True

    @synchronized
    def claim_import_occurrences(self, playlist_id, entries, *, now, library_origin=None):
        """Associate an existing prefix's slots and optionally save its sources.

        A stopped import may already have published a confirmed remote prefix.
        Claim each matching occurrence once, so the missing slots can be added
        locally without duplicating that prefix or replacing user edits.
        """
        with self.conn.atomic():
            owner = self.conn.execute('SELECT id FROM playlists WHERE id=? AND is_current=1',
                                      (playlist_id,)).fetchone()
            if owner is None:
                raise ActionInputError('playlist_missing')
            # Only a deliberate Library import opts in. Generated queue recovery
            # also claims source slots, without saving recommendations as owned.
            if library_origin is not None:
                track_sources.save_to_library(self.conn, (entry[1] for entry in entries), now,
                                              origin=library_origin)
            rows = self.conn.execute('''
                SELECT i.id,s.video_id,i.recording_reference FROM playlist_items i
                JOIN track_sources s ON s.id=i.track_source_id
                WHERE i.playlist_id=? ORDER BY i.position
            ''', (playlist_id,)).fetchall()
            claimed = {row['recording_reference'] for row in rows if row['recording_reference']}
            available = {}
            for row in rows:
                if not row['recording_reference']:
                    available.setdefault(row['video_id'], []).append(row['id'])
            assignments = {}
            for _, _, video, reference, recording_id in sorted(entries):
                if reference in claimed or not available.get(video):
                    continue
                occurrence = available[video].pop(0)
                self.conn.execute('''
                    UPDATE playlist_items SET recording_reference=?,recording_id=COALESCE(recording_id,?)
                    WHERE id=?
                ''', (reference, recording_id, occurrence))
                claimed.add(reference)
                assignments[occurrence] = (reference, recording_id)
            undo = playlist_undo.read(self.conn, playlist_id) if assignments else None
            if undo:
                for item in undo['entries']:
                    if item[0] in assignments:
                        reference, recording_id = assignments[item[0]]
                        item[2] = item[2] or recording_id
                        item[3] = reference
                playlist_undo.save(self.conn, playlist_id, json.dumps(undo))

    @synchronized
    def prepare_transfer_copy(self, source_id, account_id, title, now, projection):
        """Commit the complete ordered copy and its create marker before network I/O."""
        from yt_playlist.repos.playlist_mirrors import (
            read_mirror_attempt,
            write_mirror_attempt,
        )
        with self.conn.atomic():
            existing_id = None
            attempt = None
            for candidate_id, in self.conn.execute('''
                SELECT id FROM playlists
                WHERE account_id=? AND is_current=1 AND mirror_attempt_active=1
                ORDER BY id DESC
            ''', (account_id,)):
                candidate = read_mirror_attempt(self.conn, candidate_id, 1)
                if candidate and candidate.get('kind') == 'transfer_create' and candidate.get('source_id') == source_id:
                    existing_id = candidate_id
                    attempt = candidate
                    break
            if existing_id is not None:
                create_remote = attempt.pop('create_rejected', False)
                if create_remote:
                    # A definite rejection permits another create, using the
                    # same local copy. Commit its new marker before network I/O
                    # so a lost response to this retry remains uncertain.
                    attempt['marker'] = 'TuneConsole mirror ' + uuid4().hex
                    attempt['started_at'] = now
                    write_mirror_attempt(self.conn, existing_id, attempt)
                return existing_id, attempt, create_remote, False
            source = self.conn.execute('''
                SELECT id FROM playlists WHERE id=? AND is_current=1
            ''', (source_id,)).fetchone()
            if source is None:
                raise ActionInputError('playlist_missing')
            items = list(self.conn.execute('''
                SELECT i.id,i.track_source_id,i.recording_id,i.recording_reference,
                       i.playback_source_policy,i.source_pin_id
                FROM playlist_items i
                WHERE i.playlist_id=? ORDER BY i.position
            ''', (source_id,)))
            positions = {item['id']: position for position, item in enumerate(items)}
            marker = 'TuneConsole mirror ' + uuid4().hex
            attempt = {'kind': 'transfer_create', 'marker': marker, 'source_id': source_id,
                       'projection': [{'position': positions[item['local_id']],
                                       'video_id': item['video_id']} for item in projection],
                       'started_at': now}
            entries = [(item['track_source_id'], item['recording_id'],
                        item['recording_reference'], item['playback_source_policy'],
                        item['source_pin_id']) for item in items]
            playlist_id = self.create_device_playlist(
                title, entries, account_id=account_id, now=now, mirror_attempt=attempt)
            copied = list(self.conn.execute('''
                SELECT id FROM playlist_items WHERE playlist_id=? ORDER BY position
            ''', (playlist_id,)))
            attempt['projection'] = [{'local_id': copied[item['position']]['id'],
                                      'video_id': item['video_id']}
                                     for item in attempt['projection']]
            attempt['local_revision'] = self.conn.execute(
                'SELECT local_revision FROM playlists WHERE id=?', (playlist_id,)).fetchone()[0]
            write_mirror_attempt(self.conn, playlist_id, attempt)
            return playlist_id, attempt, True, True

    @synchronized
    def reject_transfer_create(self, playlist_id, marker):
        """Retain the local copy while allowing a definitely rejected create to retry."""
        from yt_playlist.repos.playlist_mirrors import read_mirror_attempt, write_mirror_attempt
        with self.conn.atomic():
            row = self.conn.execute('''
                SELECT p.mirror_attempt_active
                FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
                WHERE p.id=? AND p.is_current=1 AND s.provider_playlist_id IS NULL
            ''', (playlist_id,)).fetchone()
            if row is None or not row[0]:
                return False
            attempt = read_mirror_attempt(self.conn, playlist_id, row[0])
            if not attempt or attempt.get('kind') != 'transfer_create' or attempt.get('marker') != marker:
                return False
            attempt = {**attempt, 'create_rejected': True}
            write_mirror_attempt(self.conn, playlist_id, attempt)
            return True

    @synchronized
    def publish_transfer_copy(self, playlist_id, account_id, provider_playlist_id, marker,
                              title, now, remote_post, *, pending=False):
        """Link a precommitted local copy to its observed YouTube mirror."""
        from yt_playlist.repos.playlist_mirrors import (
            read_mirror_attempt,
            write_mirror_attempt,
            write_mirror_baseline,
        )
        with self.conn.atomic():
            row = self.conn.execute('''
                SELECT p.local_revision,p.mirror_attempt_active,p.playlist_scope_id,s.provider_playlist_id
                FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
                WHERE p.id=? AND p.account_id=? AND p.is_current=1 AND s.kind='app'
            ''', (playlist_id, account_id)).fetchone()
            if row is None:
                raise ActionInputError('playlist_missing')
            attempt = read_mirror_attempt(self.conn, playlist_id, row['mirror_attempt_active'])
            if (attempt is None or attempt.get('kind') != 'transfer_create'
                    or attempt.get('marker') != marker
                    or row['provider_playlist_id'] not in (None, provider_playlist_id)):
                raise ValueError('Transfer destination changed before publication')
            other = self.conn.execute('''
                SELECT id FROM active_playlists WHERE account_id=? AND provider_playlist_id=?
            ''', (account_id, provider_playlist_id)).fetchone()
            if other is not None and other['id'] != playlist_id:
                raise ValueError('Transfer destination already exists')
            update_app_scope_provider(self.conn, row['playlist_scope_id'], provider_playlist_id)
            if remote_post is None:
                # Retain the transfer marker and local copy for a later readback.
                # Clearing it here would let the next retry create another mirror.
                return playlist_id
            available = [(item['local_id'], item['video_id']) for item in attempt['projection']]
            baseline_items = []
            for video, handle in zip(remote_post['videos'], remote_post['handles']):
                match = next((entry for entry in available if entry[1] == video), None)
                if match is not None:
                    available.remove(match)
                baseline_items.append({'local_id': match[0] if match else None,
                                       'video_id': video, 'handle': handle})
            baseline = {'title': remote_post.get('title') or title, 'items': baseline_items,
                        'local_revision': attempt['local_revision'], 'confirmed_at': now}
            baseline_rev = write_mirror_baseline(self.conn, playlist_id, baseline)
            active = write_mirror_attempt(self.conn, playlist_id, attempt if pending else None)
            self.conn.execute('UPDATE playlists SET mirror_baseline_revision=?,mirror_attempt_active=? WHERE id=?',
                              (baseline_rev, active, playlist_id))
            return playlist_id

    @synchronized
    def edit_device_playlist(self, playlist_id, revision, action, *, occurrence=None, title='',
                             added=(), membership_revision=None, before=None,
                             source_policy=None, source_pin_id=None, now=None):
        with self.conn.atomic():
            row = self.conn.execute(
                f'SELECT title,local_revision,last_changed,playlist_scope_id FROM playlists WHERE id=? AND {_LOCAL_OWNER}',
                (playlist_id,)).fetchone()
            if row is None:
                return False
            if row['local_revision'] != revision:
                raise ActionInputError('device_playlist_changed')
            if (membership_revision is not None
                    and version_revision(self.conn) != membership_revision):
                raise ActionInputError('version_preview_changed')
            prior = [list(item) for item in self.conn.execute(
                f'SELECT id,{_ITEM_COLUMNS} FROM playlist_items WHERE playlist_id=? ORDER BY position', (playlist_id,))]
            name = row['title']
            undo = json.dumps({'title': name, 'entries': prior})
            items = [item.copy() for item in prior]
            current_time = time.time() if now is None else now
            if action == 'undo':
                restored = playlist_undo.read(self.conn, playlist_id)
                if restored is None:
                    return True
                if (row['last_changed'] is not None
                        and row['last_changed'] < current_time - UNDO_RETENTION_SECONDS):
                    playlist_undo.save(self.conn, playlist_id, None)
                    return True
                name = restored['title']
                items = [[entry[0], *_saved_item(entry[1:])] for entry in restored['entries']]
                undo = None
            elif action == 'settings':
                name = title.strip()
                if not name:
                    raise ActionInputError('playlist_name_required')
            elif action in ('append', 'insert_after'):
                additions = [[None, *_saved_item(item)] for item in added]
                if action == 'append':
                    items.extend(additions)
                else:
                    position = next((i for i, item in enumerate(items) if item[0] == occurrence), None)
                    if position is None:
                        raise ActionInputError('playlist_song_missing')
                    items[position + 1:position + 1] = additions
            else:
                position = next((i for i, item in enumerate(items) if item[0] == occurrence), None)
                if position is None:
                    raise ActionInputError('playlist_song_missing')
                item = items[position]
                if action == 'remove':
                    items.pop(position)
                elif action == 'truncate_after':
                    items = items[:position + 1]
                elif action == 'source':
                    # Only the source-choice fields change. The saved recording,
                    # occurrence ID and its mirror projection stay the same.
                    item[4], item[5] = source_policy, source_pin_id
                elif action in ('up', 'down'):
                    new_position = position + (-1 if action == 'up' else 1)
                    if 0 <= new_position < len(items):
                        items.insert(new_position, items.pop(position))
                elif action == 'move':
                    if before != occurrence:
                        items.pop(position)
                        new_position = next((i for i, item in enumerate(items) if item[0] == before), None)
                        if before is not None and new_position is None:
                            raise ActionInputError('playlist_song_missing')
                        items.insert(len(items) if new_position is None else new_position, item)
                else:
                    raise ValueError('Unsupported playlist edit')
            if items == prior and name == row['title']:
                return True
            # Ordered occurrences retain IDs through reordering and undo.
            # Avoid rewriting untouched prefix/other rows on common suffix or source edits.
            if items != prior:
                prior_sources = {item[1] for item in prior if item[1] is not None}
                new_sources = {item[1] for item in items if item[1] is not None}
                changed_sources = prior_sources ^ new_sources
                if action == 'append' and items[:len(prior)] == prior:
                    self.conn.executemany(
                        f'INSERT INTO playlist_items(id,playlist_id,position,{_ITEM_COLUMNS}) VALUES (?,?,?,?,?,?,?,?)',
                        ((item[0], playlist_id, position, *item[1:])
                         for position, item in enumerate(items[len(prior):], start=len(prior))))
                elif action == 'truncate_after' and prior[:len(items)] == items:
                    self.conn.execute(
                        'DELETE FROM playlist_items WHERE playlist_id=? AND position>=?',
                        (playlist_id, len(items)))
                elif action == 'source' and len(items) == len(prior):
                    self.conn.execute(
                        'UPDATE playlist_items SET playback_source_policy=?, source_pin_id=? '
                        'WHERE id=? AND playlist_id=?',
                        (source_policy, source_pin_id, occurrence, playlist_id))
                else:
                    self.conn.execute('DELETE FROM playlist_items WHERE playlist_id=?', (playlist_id,))
                    self.conn.executemany(
                        f'INSERT INTO playlist_items(id,playlist_id,position,{_ITEM_COLUMNS}) VALUES (?,?,?,?,?,?,?,?)',
                        ((item[0], playlist_id, position, *item[1:]) for position, item in enumerate(items)))
            else:
                changed_sources = set()
            self.conn.execute('UPDATE playlists SET title=?,track_count=?,local_revision=?, '
                              'last_seen=?,last_changed=? WHERE id=?',
                              (name, len(items), uuid4().hex, current_time, current_time, playlist_id))
            playlist_undo.save(self.conn, playlist_id, undo)
            self.conn.execute(
                f"UPDATE main.playlists AS p SET thumbnail={_FIRST_TRACK_THUMBNAIL} "
                "WHERE p.id=? AND NULLIF(p.thumbnail, '') IS NULL", (playlist_id,))
            if items != prior:
                if changed_sources:
                    recording_library.refresh(
                        self.conn,
                        recording_library.affected(self.conn, entries=changed_sources, include_sources=False),
                        saved=False, listened=False,
                    )
                if action != 'source':
                    recommendation_invalidation.playlist_items_changed(self.conn, playlist_id)
            return True

    @synchronized
    def replace_device_playlist(self, playlist_id, entries, *, now=None):
        """Atomically replace a local-owner playlist's ordered occurrences."""
        with self.conn.atomic(join=True):
            row = self.conn.execute(
                f'SELECT title,local_revision FROM playlists WHERE id=? AND {_LOCAL_OWNER}',
                (playlist_id,)).fetchone()
            if row is None:
                return None
            prior = [list(item) for item in self.conn.execute(
                f'SELECT id,{_ITEM_COLUMNS} FROM playlist_items WHERE playlist_id=? ORDER BY position',
                (playlist_id,))]
            items = [[entry[0], *_saved_item(entry[1:])] for entry in entries]
            current_time = time.time() if now is None else now
            if items == prior:
                return row['local_revision']
            undo = json.dumps({'title': row['title'], 'entries': prior})
            changed_sources = ({item[1] for item in prior if item[1] is not None}
                               ^ {item[1] for item in items if item[1] is not None})
            self.conn.execute('DELETE FROM playlist_items WHERE playlist_id=?', (playlist_id,))
            self.conn.executemany(
                f'INSERT INTO playlist_items(id,playlist_id,position,{_ITEM_COLUMNS}) VALUES (?,?,?,?,?,?,?,?)',
                ((item[0], playlist_id, position, *item[1:]) for position, item in enumerate(items)))
            revision = uuid4().hex
            self.conn.execute(
                'UPDATE playlists SET track_count=?,local_revision=?,last_seen=?,last_changed=? WHERE id=?',
                (len(items), revision, current_time, current_time, playlist_id))
            playlist_undo.save(self.conn, playlist_id, undo)
            self.conn.execute(
                f"UPDATE main.playlists AS p SET thumbnail={_FIRST_TRACK_THUMBNAIL} "
                "WHERE p.id=? AND NULLIF(p.thumbnail, '') IS NULL", (playlist_id,))
            if changed_sources:
                recording_library.refresh(
                    self.conn,
                    recording_library.affected(self.conn, entries=changed_sources, include_sources=False),
                    saved=False, listened=False,
                )
            recommendation_invalidation.playlist_items_changed(self.conn, playlist_id)
            return revision

    @snapshot_read
    def cleanup_attempts(self):
        return playlist_cleanup_state.states(self.conn)

    @snapshot_read
    def cleanup_retry_deadlines(self):
        return playlist_cleanup_state.deadlines(self.conn)

    @snapshot_read
    def cleanup_attempt(self, account_id, remote):
        return playlist_cleanup_state.read(self.conn, account_id, remote)

    @synchronized
    def set_cleanup_attempt(self, account_id, remote, state):
        with self.conn.atomic():
            playlist_cleanup_state.save(self.conn, account_id, remote, state)

    @lookup_read
    def playlist_reference(self, ytm, account_id=None):
        return resolve(self.conn,ytm,account_id)

    @lookup_read
    def playlist_provenance(self, ytm, *, account_id=None) -> dict:
        return scope_state.provenance(self.conn, resolve(self.conn, ytm, account_id))

    @synchronized
    def set_playlist_provenance(self, ytm, *, origin, adopted, description=None, account_id=None) -> None:
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute('BEGIN IMMEDIATE')
            scope = ensure(self.conn, ytm, account_id)
            scope_state.set_provenance(self.conn, scope, origin=origin, adopted=adopted, description=description)

    @synchronized
    def adopt_generated_playlist(self, ytm, description) -> None:
        with self.conn.atomic():
            scope_state.adopt(self.conn, ensure(self.conn, ytm), description)

    @lookup_read
    def is_quarantined_playlist(self, ytm, *, account_id=None) -> bool:
        ytm = resolve(self.conn,ytm,account_id)
        return self.conn.execute('SELECT 1 FROM quarantined_playlists WHERE playlist_scope_id=?', (ytm,)).fetchone() is not None

    @snapshot_read
    def quarantined_playlist_scope_ids(self) -> frozenset[int]:
        return frozenset(row[0] for row in self.conn.execute('SELECT playlist_scope_id FROM quarantined_playlists'))

    @snapshot_read
    def playlist_video_types(self, playlist_id):
        return [row[0] for row in self.conn.execute(
            "SELECT t.video_type FROM playlist_tracks pt JOIN catalog_tracks t ON t.id=pt.track_id "
            "WHERE pt.playlist_id=?", (playlist_id,))]

    @synchronized
    def upsert_playlist(self, account_id, provider_playlist_id, title, track_count, content_hash, now,
                        thumbnail=None, *, created_at=None) -> int:
        """Sync metadata, preserving the actual creation date when one is known."""
        with self.conn:
            return self._upsert_playlist(account_id, provider_playlist_id, title, track_count,
                                         content_hash, now, thumbnail, created_at=created_at)

    def _upsert_playlist(self, account_id, provider_playlist_id, title, track_count, content_hash, now,
                         thumbnail=None, *, created_at=None, scope=None, current=None, notify=True):
        """Caller owns the transaction; never commit a partial snapshot."""
        ref = ensure(self.conn, provider_playlist_id, account_id) if scope is None else scope
        if scope is not None and ref != resolve(self.conn, provider_playlist_id, account_id):
            raise ValueError('Playlist scope does not match its account and provider')
        row = current if scope is not None else self.conn.execute(
            "SELECT id,content_hash,last_changed FROM main.playlists "
            "WHERE account_id=? AND playlist_scope_id=? AND is_current=1", (account_id, ref)).fetchone()
        if row is None:
            require_scope_owner(self.conn, ref, account_id)
            revision = uuid4().hex if provider_playlist_id not in ('LM', 'SE') else None
            playlist_id = self.conn.execute(
                'INSERT INTO playlists(account_id,title,track_count,'
                'content_hash,local_revision,first_seen,last_seen,last_changed,thumbnail,created_at,created_at_source,playlist_scope_id) '
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
                (account_id, title, track_count, content_hash, revision, now, now, now, thumbnail,
                 created_at, "local" if created_at is not None else None, ref)).fetchone()[0]
            if notify:
                recommendation_invalidation.queue_refresh(self.conn)
            return playlist_id
        last_changed = now if row["content_hash"] != content_hash else row["last_changed"]
        self.conn.execute(
            "UPDATE main.playlists SET title=?, track_count=?, content_hash=?, last_seen=?, last_changed=?, "
            "thumbnail=COALESCE(NULLIF(?, ''), thumbnail), created_at=COALESCE(created_at, ?), "
            "created_at_source=COALESCE(created_at_source, ?) WHERE id=? AND is_current=1",
            (title, track_count, content_hash, now, last_changed, thumbnail, created_at,
             "local" if created_at is not None else None, row["id"]))
        return row["id"]

    @lookup_read
    def count_title_prefix(self, prefix):
        return self.conn.execute('SELECT COUNT(*) FROM active_playlists WHERE substr(title,1,length(?))=?',
                                 (prefix, prefix)).fetchone()[0]

    def _insert_video_items(self, playlist_id, videos, start=0):
        if videos:
            require_active_item_owner(self.conn, playlist_id, has_recording=False)
        self.conn.execute('''INSERT INTO playlist_items(playlist_id,track_source_id,position)
            SELECT ?,(SELECT id FROM track_sources WHERE video_id=v.value),?+v.key
            FROM json_each(?) v''', (playlist_id, start, json.dumps(videos)))
        recording_library.refresh(self.conn, recording_library.affected(self.conn, playlists=(playlist_id,), include_sources=False), saved=False, listened=False)
        if videos:
            recommendation_invalidation.playlist_items_changed(self.conn, playlist_id)

    def _playlist_videos(self, playlist_id):
        return [row[0] for row in self.conn.execute(
            'SELECT s.video_id FROM playlist_items p JOIN track_sources s ON s.id=p.track_source_id '
            'WHERE p.playlist_id=? ORDER BY p.position', (playlist_id,))]

    @synchronized
    def set_playlist_tracks(self, playlist_id, track_ids) -> None:
        with self.conn:
            self._set_playlist_tracks(playlist_id, track_ids)

    def _set_playlist_tracks(self, playlist_id, track_ids, *, notify=True):
        if not self.conn.in_transaction:
            self.conn.execute('BEGIN IMMEDIATE')
        # A playlist is an ordered list of occurrences. A repeated source can be
        # intentional, including when a guest collection is copied verbatim.
        ordered = list(track_ids)
        current = [(row[0], row[1]) for row in self.conn.execute(
            'SELECT track_source_id,position FROM playlist_items WHERE playlist_id=? ORDER BY position',
            (playlist_id,))]
        if current == [(track_id, position) for position, track_id in enumerate(ordered)]:
            return False
        source_ids = json.dumps(ordered)
        if self.conn.execute('SELECT count(*) FROM json_each(?) item JOIN track_sources s ON item.value=s.id',
                             (source_ids,)).fetchone()[0] != len(ordered):
            raise ValueError('Unknown track reference')
        previous = recording_library.affected(self.conn, playlists=(playlist_id,), include_sources=False)
        if ordered:
            require_active_item_owner(self.conn, playlist_id, has_recording=False)
        self.conn.execute("DELETE FROM playlist_items WHERE playlist_id=?", (playlist_id,))
        self.conn.execute('INSERT INTO playlist_items(playlist_id,track_source_id,position) '
                          'SELECT ?,value,key FROM json_each(?)', (playlist_id, source_ids))
        recording_library.refresh(self.conn, previous | recording_library.affected(self.conn, playlists=(playlist_id,), include_sources=False), saved=False, listened=False)
        if notify:
            recommendation_invalidation.playlist_items_changed(self.conn, playlist_id)
        return True

    @synchronized
    def playlist_revision(self, account_id, provider_playlist_id):
        """Capture before remote work; retained tokens also detect delete/recreate."""
        account = int(account_id)
        ref = resolve(self.conn, provider_playlist_id, account)
        playlists_rows = tuple(tuple(row) for row in self.conn.execute(
            'SELECT id,account_id,title,track_count,content_hash,first_seen,last_seen,last_changed,'
            'created_at,created_at_source,thumbnail,playlist_scope_id,is_current '
            'FROM main.playlists WHERE account_id=? AND playlist_scope_id=? ORDER BY id',
            (account, ref),
        ))
        items_rows = tuple(tuple(row) for row in self.conn.execute(
            'SELECT i.playlist_id,i.id,i.position,i.track_source_id,i.recording_id,'
            'i.recording_reference,i.playback_source_policy,i.source_pin_id '
            'FROM playlist_items i JOIN main.playlists p ON p.id=i.playlist_id '
            'WHERE p.account_id=? AND p.playlist_scope_id=? '
            'ORDER BY i.playlist_id,i.position,i.id',
            (account, ref),
        ))
        placement_rows = tuple(tuple(row) for row in self.conn.execute(
            'SELECT t.id,t.action_id,a.status '
            'FROM action_targets t JOIN actions a ON a.id=t.action_id '
            "WHERE t.role='placement' AND a.kind='add_tracks' AND t.account_id=? AND t.playlist_scope_id=? "
            'ORDER BY t.id',
            (account, ref),
        ))
        if not playlists_rows and not items_rows and not placement_rows:
            return 0
        return (playlists_rows, items_rows, placement_rows)

    @synchronized
    def playlist_revisions(self, account_id):
        """Include tombstones before a library listing supplies remote titles/absence."""
        account = int(account_id)
        playlists_by_scope = defaultdict(list)
        for row in self.conn.execute(
            'SELECT playlist_scope_id,id,account_id,title,track_count,content_hash,first_seen,last_seen,'
            'last_changed,created_at,created_at_source,thumbnail,playlist_scope_id,is_current '
            'FROM main.playlists WHERE account_id=? AND playlist_scope_id IS NOT NULL '
            'ORDER BY playlist_scope_id,id',
            (account,),
        ):
            playlists_by_scope[row[0]].append(tuple(row[1:]))
        items_by_scope = defaultdict(list)
        for row in self.conn.execute(
            'SELECT p.playlist_scope_id,i.playlist_id,i.id,i.position,i.track_source_id,i.recording_id,'
            'i.recording_reference,i.playback_source_policy,i.source_pin_id '
            'FROM playlist_items i JOIN main.playlists p ON p.id=i.playlist_id '
            'WHERE p.account_id=? AND p.playlist_scope_id IS NOT NULL '
            'ORDER BY p.playlist_scope_id,i.playlist_id,i.position,i.id',
            (account,),
        ):
            items_by_scope[row[0]].append(tuple(row[1:]))
        placements_by_scope = defaultdict(list)
        for row in self.conn.execute(
            'SELECT t.playlist_scope_id,t.id,t.action_id,a.status '
            'FROM action_targets t JOIN actions a ON a.id=t.action_id '
            "WHERE t.role='placement' AND a.kind='add_tracks' AND t.account_id=? AND t.playlist_scope_id IS NOT NULL "
            'ORDER BY t.playlist_scope_id,t.id',
            (account,),
        ):
            placements_by_scope[row[0]].append(tuple(row[1:]))
        scopes = set(playlists_by_scope) | set(items_by_scope) | set(placements_by_scope)
        return {
            scope: (
                tuple(playlists_by_scope[scope]),
                tuple(items_by_scope[scope]),
                tuple(placements_by_scope[scope]),
            )
            for scope in scopes
        }

    @synchronized
    def publish_playlist_snapshot(self, account_id, provider_playlist_id, title, track_ids, now, *,
                                  expected_revision, digest=None, thumbnail=None, created_at=None,
                                  remote_items=None):
        """Publish complete remote metadata/membership iff its pre-fetch owner survives.

        Catalog observations may be retained before this call, but acquire library
        membership only on acceptance. Network I/O must remain outside this transaction.
        A rejected read returns None and cannot advance freshness or placement work.
        """
        with self.conn.atomic():
            if self.playlist_revision(account_id, provider_playlist_id) != expected_revision:
                return None
            ids = list(track_ids)
            existing = self.conn.execute('''
                SELECT p.id FROM active_playlists p WHERE p.account_id=? AND p.provider_playlist_id=?
            ''', (account_id, provider_playlist_id)).fetchone()
            if existing is not None and provider_playlist_id not in ('LM','SE'):
                # Sync observes the provider but never replaces the authoritative
                # local sequence. The mirror worker merges this read against its
                # saved baseline with occurrence IDs and local edits intact.
                # Artwork is provider metadata, so a complete newer snapshot
                # may refresh it without changing the saved local membership.
                if thumbnail:
                    self.conn.execute('UPDATE playlists SET thumbnail=? WHERE id=?',
                                      (thumbnail, existing[0]))
                track_sources.save_to_library(self.conn, ids, now)
                return existing[0]
            pid = self._upsert_playlist(account_id, provider_playlist_id, title, len(ids), digest,
                                        now, thumbnail, created_at=created_at, notify=False)
            changed = self._set_playlist_tracks(pid, ids, notify=False)
            if provider_playlist_id not in ('LM','SE'):
                revision = uuid4().hex
                self.conn.execute('UPDATE playlists SET local_revision=? WHERE id=?', (revision, pid))
                if remote_items is not None and len(remote_items) == len(ids):
                    occurrences = self.conn.execute('''
                        SELECT id FROM playlist_items WHERE playlist_id=? ORDER BY position
                    ''', (pid,)).fetchall()
                    baseline = {'title': title, 'items': [
                        {'local_id': occurrence[0], 'video_id': item['video_id'],
                         'handle': item.get('handle')}
                        for occurrence, item in zip(occurrences, remote_items)],
                        'local_revision': revision, 'confirmed_at': now}
                    from yt_playlist.repos.playlist_mirrors import write_mirror_baseline
                    baseline_rev = write_mirror_baseline(self.conn, pid, baseline)
                    self.conn.execute('UPDATE playlists SET mirror_baseline_revision=? WHERE id=?',
                                      (baseline_rev, pid))
            track_sources.save_to_library(self.conn, ids, now)
            if existing is None:
                recommendation_invalidation.queue_refresh(self.conn)
            elif changed:
                recommendation_invalidation.playlist_items_changed(self.conn, pid)
            return pid

    @synchronized
    def liked_membership_playlist(self, account_id, provider_playlist_id):
        lm = self.conn.execute(
            "SELECT id FROM active_playlists WHERE account_id=? AND provider_playlist_id=?",
            (account_id, provider_playlist_id)).fetchone()
        return lm['id'] if lm is not None else None

    @synchronized
    def liked_membership_target(self, account_id, provider_playlist_id, video_id):
        lm_id = self.liked_membership_playlist(account_id, provider_playlist_id)
        if lm_id is None:
            return None
        row = self.conn.execute(
            "SELECT id FROM track_sources WHERE video_id=? AND library_origin IS NOT NULL", (video_id,)).fetchone()
        return lm_id if row is not None else None

    @synchronized
    def set_liked_membership(self, lm_id, video_id, on):
        self.set_liked_memberships(lm_id, {video_id: on})

    @synchronized
    def set_liked_memberships(self, lm_id, updates, *, require_library=False):
        if not updates:
            return
        with self.conn.atomic(join=True):
            videos = list(updates)
            sources = {}
            library_filter = ' AND library_origin IS NOT NULL' if require_library else ''
            for page in chunked(videos):
                marks = in_placeholders(page)
                for row in self.conn.execute(
                        f'SELECT video_id,id FROM track_sources WHERE video_id IN ({marks}){library_filter}', page):
                    sources.setdefault(row['video_id'], row['id'])
            if not sources:
                return
            to_add = [sources[video] for video, on in updates.items() if on and video in sources]
            to_remove = [sources[video] for video, on in updates.items() if not on and video in sources]
            previous = recording_library.affected(self.conn, entries=sources.values(), include_sources=False)
            if to_add:
                existing = set()
                for page in chunked(to_add):
                    marks = in_placeholders(page)
                    existing.update(row[0] for row in self.conn.execute(
                        f'SELECT track_source_id FROM playlist_items WHERE playlist_id=? '
                        f'AND track_source_id IN ({marks})', (lm_id, *page)))
                insert_ids = [sid for sid in dict.fromkeys(to_add) if sid not in existing]
                if insert_ids:
                    require_active_item_owner(self.conn, lm_id, has_recording=False)
                    next_pos = self.conn.execute(
                        'SELECT IFNULL(MAX(position),-1)+1 FROM playlist_items WHERE playlist_id=?',
                        (lm_id,)).fetchone()[0]
                    self.conn.executemany(
                        'INSERT INTO playlist_items(playlist_id,track_source_id,position) VALUES (?,?,?)',
                        [(lm_id, sid, next_pos + offset) for offset, sid in enumerate(insert_ids)])
            if to_remove:
                unique_remove = list(dict.fromkeys(to_remove))
                for page in chunked(unique_remove):
                    marks = in_placeholders(page)
                    self.conn.execute(
                        f'DELETE FROM playlist_items WHERE playlist_id=? AND track_source_id IN ({marks})',
                        (lm_id, *page))
            self.conn.execute(
                "UPDATE main.playlists SET track_count=("
                "SELECT COUNT(*) FROM playlist_items WHERE playlist_id=?) WHERE id=?", (lm_id, lm_id))
            recording_library.refresh(self.conn, previous, saved=False, listened=False)
            recommendation_invalidation.playlist_items_changed(self.conn, lm_id)

    @snapshot_read
    def get_playlist_track_ids(self, playlist_id) -> list:
        rows = self.conn.execute(
            "SELECT track_id FROM playlist_tracks WHERE playlist_id=? ORDER BY position",
            (playlist_id,)).fetchall()
        return [r["track_id"] for r in rows]

    @snapshot_read
    def playlist_ids_for_video(self, video_id) -> set[int]:
        """Exact-video membership for the song destination picker, without loading every track."""
        rows = self.conn.execute(
            "SELECT DISTINCT pt.playlist_id FROM playlist_tracks pt "
            "JOIN catalog_tracks t ON t.id=pt.track_id WHERE t.video_id=?", (video_id,)).fetchall()
        return {r["playlist_id"] for r in rows}

    @synchronized
    def set_playlist_title(self, playlist_id, title, now) -> None:
        self.conn.execute("UPDATE main.playlists SET title=?, last_changed=? WHERE id=? AND is_current=1",
                          (title, now, playlist_id))
        self.conn.commit()

    @synchronized
    def set_playlist_track_count(self, playlist_id, count, now) -> None:
        with self.conn:
            self.conn.execute("UPDATE main.playlists SET track_count=?, last_changed=?, last_seen=? WHERE id=? AND is_current=1",
                              (count, now, now, playlist_id))

    @synchronized
    def remove_playlist(self, playlist_id, *, require_empty=False, expected_revision=None,
                        expected_local_revision=None):
        """Remove this account membership. Durable scope and curation survive reappearance."""
        with self.conn:
            if expected_revision is not None or expected_local_revision is not None:
                self.conn.execute('BEGIN IMMEDIATE')
            if expected_local_revision is not None:
                local = self.conn.execute('SELECT local_revision FROM playlists WHERE id=? AND is_current=1',
                                          (playlist_id,)).fetchone()
                if local is None or local['local_revision'] != expected_local_revision:
                    return False
            if expected_revision is not None:
                owner = self.conn.execute('SELECT account_id,provider_playlist_id FROM active_playlists WHERE id=?',
                                          (playlist_id,)).fetchone()
                if owner is None or self.playlist_revision(*owner) != expected_revision:
                    return False
            if require_empty:
                playlist = self.conn.execute(
                    "SELECT track_count FROM active_playlists WHERE id=?", (playlist_id,)).fetchone()
                if playlist is None:
                    raise ActionInputError('playlist_missing')
                if playlist[0] != 0 or self.conn.execute(
                        "SELECT 1 FROM playlist_tracks WHERE playlist_id=? LIMIT 1",
                        (playlist_id,)).fetchone():
                    raise ActionInputError('playlist_cached_tracks')
            previous = recording_library.affected(self.conn, playlists=(playlist_id,), include_sources=False)
            self.conn.execute("DELETE FROM playlist_items WHERE playlist_id=?", (playlist_id,))
            require_retire_empty(self.conn, playlist_id)
            from yt_playlist.repos.playlist_mirrors import write_mirror_attempt, write_mirror_baseline
            write_mirror_baseline(self.conn, playlist_id, None)
            write_mirror_attempt(self.conn, playlist_id, None)
            retired = self.conn.execute(
                "UPDATE main.playlists SET is_current=0,mirror_baseline_revision=NULL,mirror_attempt_active=0 "
                "WHERE id=? AND is_current=1",
                (playlist_id,),
            ).rowcount
            recording_library.refresh(self.conn, previous, saved=False, listened=False)
            if retired:
                recommendation_invalidation.queue_refresh(self.conn)
            return True

    @snapshot_read
    def get_playlists(self, *, quarantined_only=False) -> list[Playlist]:
        join = ('JOIN quarantined_playlists q ON q.playlist_scope_id=p.playlist_scope_id '
                if quarantined_only else '')
        rows = self.conn.execute(f"SELECT p.* FROM active_playlists p {join}").fetchall()
        return [Playlist(r["id"], r["account_id"], r["provider_playlist_id"], r["title"],
                         r["track_count"], r["content_hash"], r["first_seen"],
                         r["last_seen"], r["last_changed"], r["thumbnail"], r["created_at"],
                         r["created_at_source"], r["playlist_scope_id"], playlist_undo.present(self.conn, r['id'])) for r in rows]

    @snapshot_read
    def listing_rows(self, *, gap_seconds, playlist_ids=None):
        from yt_playlist.repos.library_pages import playlist_rows
        return playlist_rows(self.conn, gap_seconds=gap_seconds, playlist_ids=playlist_ids)

    @synchronized
    def ensure_playlist_thumbnail(self, playlist_id) -> None:
        """Save initial cover art after songs are added, without replacing an existing cover.

        Use persisted membership so rejected songs cannot supply the cover. A later
        YouTube sync can replace this initial artwork with its canonical playlist cover.
        """
        with self.conn:
            self.conn.execute(
                f"UPDATE main.playlists AS p SET thumbnail={_FIRST_TRACK_THUMBNAIL} "
                "WHERE p.id=? AND p.is_current=1 AND NULLIF(p.thumbnail, '') IS NULL", (playlist_id,))

    @snapshot_read
    def home_preview(self, playlist_id):
        """Current metadata and all current members in playlist order for Home."""
        row = self.conn.execute('SELECT * FROM active_playlists WHERE id=?', (playlist_id,)).fetchone()
        if (not row or not row['track_count'] or self.is_quarantined_playlist(row['playlist_scope_id'])):
            return None
        tracks = [dict(r) for r in self.conn.execute(
            'SELECT t.identity_key key,t.title,t.artist,t.video_id,t.thumbnail FROM playlist_tracks p '
            'JOIN catalog_tracks t ON t.id=p.track_id WHERE p.playlist_id=? '
            'ORDER BY p.position', (playlist_id,))]
        if not tracks:
            return None
        return {'id': row['id'], 'ytm': row['provider_playlist_id'], 'title': row['title'],
                'track_count': row['track_count'], 'thumbnail': row['thumbnail'], 'tracks': tracks}

    @lookup_read
    def get_playlist(self, playlist_id) -> Playlist | None:
        row = self.conn.execute("SELECT * FROM active_playlists WHERE id=?", (playlist_id,)).fetchone()
        return None if row is None else Playlist(
            row["id"], row["account_id"], row["provider_playlist_id"], row["title"],
            row["track_count"], row["content_hash"], row["first_seen"],
            row["last_seen"], row["last_changed"], row["thumbnail"], row["created_at"], row["created_at_source"], row["playlist_scope_id"], playlist_undo.present(self.conn, row['id']))

    @lookup_read
    def get_playlist_for_account(self, account_id, provider_playlist_id) -> Playlist | None:
        """Resolve a remote target afresh after sync may have replaced its local row."""
        row = self.conn.execute(
            "SELECT id FROM active_playlists WHERE account_id=? AND provider_playlist_id=?",
            (account_id, provider_playlist_id)).fetchone()
        return self.get_playlist(row[0]) if row else None

    @lookup_read
    def get_playlist_by_provider_id(self, provider_playlist_id) -> Playlist | None:
        """Indexed lookup by provider playlist ID without scanning all playlists."""
        row = self.conn.execute(
            "SELECT id FROM active_playlists WHERE provider_playlist_id=? LIMIT 1",
            (provider_playlist_id,)).fetchone()
        return self.get_playlist(row[0]) if row else None

    @snapshot_read
    def playback_context_playlist(self, account_id, reference):
        """Resolve an extension's candidate context in its observed account."""
        row = self.conn.execute('''
            SELECT p.id FROM active_playlists p
            WHERE (p.playlist_scope_id=? OR p.provider_playlist_id=?)
              AND (p.account_id=? OR (p.account_id IS NULL AND p.playlist_scope_id LIKE '@playlist:%'))
            ORDER BY p.account_id IS NULL,p.id LIMIT 1
        ''', (reference, reference, account_id)).fetchone()
        return self.get_playlist(row[0]) if row else None

    @snapshot_read
    def playback_context_entries(self, playlist_id):
        members = {}
        rows = self.conn.execute(f'''
            WITH members AS MATERIALIZED (
                SELECT {resolved_recording_id_sql()} recording_id,i.id occurrence_id,i.position
                FROM playlists p JOIN playlist_items i ON i.playlist_id=p.id
                JOIN track_sources s ON s.id=i.track_source_id
                JOIN recordings origin ON origin.id=COALESCE(i.recording_id,s.recording_id)
                JOIN recordings current ON current.id=s.recording_id
                WHERE p.id=? AND p.is_current=1
            ), requested AS MATERIALIZED (
                SELECT DISTINCT recording_id FROM members
            ), choices AS MATERIALIZED (
                SELECT e.id,e.recording_id,e.video_id,e.effective_thumbnail AS thumbnail,e.playback_preferred,
                       CASE WHEN e.source_type='local' THEN e.available ELSE e.effective_available END AS source_available
                FROM requested q CROSS JOIN track_sources e ON e.recording_id=q.recording_id
            )
            SELECT m.occurrence_id,m.recording_id,r.title,r.artist,r.effective_album AS album,
                   c.id AS choice_id,c.video_id,c.thumbnail
            FROM members m LEFT JOIN recordings r ON r.id=m.recording_id
            LEFT JOIN choices c ON c.recording_id=m.recording_id
            ORDER BY m.position,m.occurrence_id,
                     COALESCE(c.source_available,1) DESC,c.playback_preferred DESC,c.id
        ''', (playlist_id,))
        for row in rows:
            entry = members.setdefault(row['occurrence_id'], {
                'id': row['occurrence_id'],
                'recording_id': row['recording_id'],
                'title': row['title'],
                'artist': row['artist'],
                'album': row['album'],
                'thumbnail': row['thumbnail'],
                'youtube_ids': [],
            })
            if row['choice_id'] is not None and row['video_id']:
                entry['youtube_ids'].append(row['video_id'])
        return list(members.values())

    @snapshot_read
    def get_playlist_track_keys(self, playlist_id) -> set[str]:
        return self.get_playlists_track_keys((playlist_id,)).get(playlist_id, set())

    @snapshot_read
    def get_playlists_track_keys(self, playlist_ids) -> dict[int, set[str]]:
        requested = list(dict.fromkeys(playlist_ids))
        result = {pid: set() for pid in requested}
        for page in chunked(requested):
            marks = in_placeholders(page)
            for row in self.conn.execute(
                "SELECT pt.playlist_id, COALESCE(saved.identity_key,t.identity_key) AS identity_key "
                "FROM playlist_items pt "
                "JOIN catalog_tracks t ON t.id=pt.track_source_id "
                "LEFT JOIN recordings origin ON origin.id=pt.recording_id "
                "LEFT JOIN recordings saved ON saved.id=COALESCE(origin.redirect_recording_id,origin.id) "
                f"WHERE pt.playlist_id IN ({marks})", page):
                result[row["playlist_id"]].add(row["identity_key"])
        return result

    @snapshot_read
    def cleanup_membership_facts(self, excluded_group):
        """Bulk membership read for Cleanup, independent of pair-analysis policy.

        Count unique recordings as get_playlist_track_keys does. Kinds still use
        every YouTube source, including multiple sources of the same recording.
        """
        playlists = self.get_playlists()
        keys = {p.id: set() for p in playlists}
        types = {p.id: set() for p in playlists}
        for row in self.conn.execute(
                'SELECT pt.playlist_id,t.identity_key,t.video_type FROM playlist_tracks pt '
                'JOIN catalog_tracks t ON t.id=pt.track_id').fetchall():
            keys[row['playlist_id']].add(row['identity_key'])
            if row['video_type'] is not None:
                types[row['playlist_id']].add(row['video_type'])
        excluded = {r[0] for r in self.conn.execute(
            'SELECT p.id FROM active_playlists p JOIN quarantined_playlists q ON q.playlist_scope_id=p.playlist_scope_id '
            'WHERE q.name=?', (excluded_group,))}
        hidden = scope_state.hidden(self.conn)
        excluded.update(p.id for p in playlists if p.playlist_scope_id in hidden)
        return {'playlists': playlists, 'keys': keys, 'types': types, 'excluded': excluded}

    @snapshot_read
    def snapshot_track_facts(self, track_ids):
        ordered = list(track_ids)
        if not ordered:
            return []
        unique = list(dict.fromkeys(ordered))
        by_id = {}
        for page in chunked(unique):
            marks = in_placeholders(page)
            for row in self.conn.execute(f'SELECT id,identity_key FROM catalog_tracks WHERE id IN ({marks})', page):
                by_id[row['id']] = dict(row)
        result = []
        for entry in ordered:
            row = by_id.get(entry)
            if row is None:
                raise ValueError('Unknown track reference')
            result.append(dict(row))
        return result

    @snapshot_read
    def get_playlist_tracks_with_meta(self, playlist_id) -> list[tuple]:
        rows = self.conn.execute(
            "SELECT t.identity_key, t.video_id, t.title, t.artist, t.duration_s, t.available "
            "FROM playlist_tracks pt JOIN catalog_tracks t ON t.id=pt.track_id "
            "WHERE pt.playlist_id=? ORDER BY pt.position", (playlist_id,)).fetchall()
        return [(r["identity_key"], r["video_id"], r["title"], r["artist"], r["duration_s"], r["available"])
                for r in rows]

    @synchronized
    def set_playlist_group(self, ytm, name, *, account_id=None) -> None:
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute('BEGIN IMMEDIATE')
            scope_state.set_group(self.conn, ensure(self.conn, ytm, account_id), name or None)

    @synchronized
    def hide_playlist(self, ytm, *, account_id=None) -> None:
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute('BEGIN IMMEDIATE')
            scope_state.set_hidden(self.conn, ensure(self.conn, ytm, account_id), True)

    @synchronized
    def unhide_playlist(self, ytm, *, account_id=None) -> None:
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute('BEGIN IMMEDIATE')
            scope_state.set_hidden(self.conn, ensure(self.conn, ytm, account_id), False)

    @snapshot_read
    def get_hidden_playlists(self) -> set:
        return scope_state.hidden(self.conn)

    @snapshot_read
    def get_playlist_groups(self) -> dict:
        return scope_state.groups(self.conn)
