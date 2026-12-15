"""Storage of the relationship between saved occurrences and a YouTube copy."""
import json
import time
from uuid import uuid4

from yt_playlist.core.sql import chunked, in_placeholders
from yt_playlist.repos import recording_selection, recommendation_invalidation
from yt_playlist.repos import playlist_undo
from yt_playlist.repos.base import Repo, snapshot_read, synchronized
from yt_playlist.repos.music_api import MusicAPIRepo
from yt_playlist.repos.playlist_entry_rules import resolved_recording_id_sql
from yt_playlist.repos.state_document_files import PLAYBACK


def baseline_revision_token(baseline):
    if baseline is None:
        return None
    revision = baseline.get('local_revision')
    return '' if revision is None else str(revision)


def read_mirror_baseline(conn, playlist_id, baseline_revision):
    if baseline_revision is None:
        return None
    return PLAYBACK.read(conn, f'mirror-baseline:{playlist_id}')


def write_mirror_baseline(conn, playlist_id, baseline):
    if baseline is None:
        PLAYBACK.clear(conn, f'mirror-baseline:{playlist_id}')
        return None
    PLAYBACK.write(conn, f'mirror-baseline:{playlist_id}', baseline)
    return baseline_revision_token(baseline)


def read_mirror_attempt(conn, playlist_id, active):
    if not active:
        return None
    return PLAYBACK.read(conn, f'mirror-attempt:{playlist_id}')


def write_mirror_attempt(conn, playlist_id, attempt):
    if attempt is None:
        PLAYBACK.clear(conn, f'mirror-attempt:{playlist_id}')
        return 0
    PLAYBACK.write(conn, f'mirror-attempt:{playlist_id}', attempt)
    return 1


class PlaylistMirrorRepo(Repo):
    @snapshot_read
    def mirror_batch(self, after=0, limit=12, *, dirty_only=False):
        """Bounded cursor over ordinary playlists; each pass sees new evidence."""
        dirty = (
            ' AND (s.provider_playlist_id IS NULL OR p.mirror_attempt_active=1 '
            'OR p.mirror_baseline_revision IS NULL '
            'OR p.mirror_baseline_revision IS NOT p.local_revision)'
            if dirty_only else ''
        )
        return [row[0] for row in self.conn.execute(f'''
            SELECT p.id FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
            WHERE p.is_current=1 AND p.id>? AND
              (s.kind='app' OR (s.kind='shared' AND p.account_id IS NOT NULL
               AND s.provider_playlist_id NOT IN ('LM','SE'))){dirty}
            ORDER BY p.id LIMIT ?
        ''', (after, limit))]

    @snapshot_read
    def preferred_mirror_account(self, connected):
        accounts = tuple(connected)
        if not accounts:
            return None
        slots = in_placeholders(accounts)
        row = self.conn.execute(
            f'SELECT id FROM accounts WHERE active=1 AND is_master=1 AND id IN ({slots}) LIMIT 1',
            accounts).fetchone()
        return row[0] if row else None

    @snapshot_read
    def mirror_header(self, playlist_id):
        row = self.conn.execute('''
            SELECT p.id,p.account_id,s.provider_playlist_id
            FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
            WHERE p.id=? AND p.is_current=1 AND
              (s.kind='app' OR (s.kind='shared' AND p.account_id IS NOT NULL
               AND s.provider_playlist_id NOT IN ('LM','SE')))
        ''', (playlist_id,)).fetchone()
        return dict(row) if row is not None else None

    @snapshot_read
    def mirror_state(self, playlist_id):
        row = self.conn.execute('''
            SELECT p.id,p.account_id,p.title,p.device_generated,p.local_revision,
                   p.mirror_baseline_revision,p.mirror_attempt_active,
                   p.playlist_scope_id,s.provider_playlist_id,s.kind AS scope_kind,
                   radio.playlist_scope_id IS NOT NULL AS seed_on_create
            FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
            LEFT JOIN radio_sessions radio ON radio.playlist_scope_id=s.id
            WHERE p.id=? AND p.is_current=1 AND
              (s.kind='app' OR (s.kind='shared' AND p.account_id IS NOT NULL
               AND s.provider_playlist_id NOT IN ('LM','SE')))
        ''', (playlist_id,)).fetchone()
        if row is None:
            return None
        header = dict(row)
        baseline_rev = header.pop('mirror_baseline_revision')
        attempt_active = header.pop('mirror_attempt_active')
        header['mirror_baseline'] = read_mirror_baseline(self.conn, playlist_id, baseline_rev)
        header['mirror_attempt'] = read_mirror_attempt(self.conn, playlist_id, attempt_active)
        entries = [dict(item) for item in self.conn.execute(f'''
            SELECT i.id,i.position,i.track_source_id,
                   source.source_type,source.video_id,source.available,
                   effective.id AS recording_id,
                   CASE WHEN source.source_type='youtube' AND source.available IS NOT 0
                        THEN NULL ELSE ({recording_selection.confirmed_exact_video_sql('effective.id')}) END AS exact_video
            FROM playlist_items i JOIN track_sources source ON source.id=i.track_source_id
            JOIN recordings origin ON origin.id=COALESCE(i.recording_id,source.recording_id)
            JOIN recordings current ON current.id=source.recording_id
            JOIN recordings effective ON effective.id={resolved_recording_id_sql('source')}
            WHERE i.playlist_id=? ORDER BY i.position
        ''', (playlist_id,))]
        videos = {}
        recordings = list(dict.fromkeys(item['recording_id'] for item in entries))
        for page in chunked(recordings):
            placeholders = in_placeholders(page)
            for source in self.conn.execute(f'''
                WITH target_recordings(id, canonical_id) AS (
                    SELECT id,id FROM recordings WHERE id IN ({placeholders}) AND redirect_recording_id IS NULL
                    UNION ALL
                    SELECT id,redirect_recording_id FROM recordings WHERE redirect_recording_id IN ({placeholders})
                )
                SELECT r.canonical_id AS recording_id,s.video_id
                FROM target_recordings r JOIN track_sources s ON s.recording_id=r.id
                WHERE s.source_type='youtube' AND s.video_id IS NOT NULL
                ORDER BY s.id
            ''', (*page, *page)):
                videos.setdefault(source['recording_id'], []).append(source['video_id'])
        for item in entries:
            item['youtube_ids'] = videos.get(item['recording_id'], [])
        members = MusicAPIRepo(self._store).member_sources('playlist', playlist_id) if row['seed_on_create'] else []
        return {**header, 'entries': entries, 'member_sources': members}

    @synchronized
    def choose_mirror_account(self, playlist_id, account_id):
        with self.conn.atomic():
            row = self.conn.execute('''
                SELECT p.account_id FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
                WHERE p.id=? AND p.is_current=1 AND s.kind='app'
            ''', (playlist_id,)).fetchone()
            if row is None or row[0] not in (None, account_id):
                return False
            if row[0] is None:
                from yt_playlist.repos.playlist_scopes import require_membership_update
                require_membership_update(self.conn, playlist_id, new_account_id=account_id)
                self.conn.execute('UPDATE playlists SET account_id=? WHERE id=?', (account_id, playlist_id))
            return True

    @synchronized
    def set_mirror_attempt(self, playlist_id, revision, attempt, *, require_unlinked=False):
        with self.conn.atomic():
            active = 1 if attempt is not None else 0
            if require_unlinked:
                changed = self.conn.execute('''
                    UPDATE playlists SET mirror_attempt_active=?
                    WHERE id=? AND is_current=1 AND local_revision=?
                      AND mirror_attempt_active=0
                      AND EXISTS (SELECT 1 FROM playlist_scopes s
                                  WHERE s.id=playlists.playlist_scope_id AND s.provider_playlist_id IS NULL)
                ''', (active, playlist_id, revision))
            else:
                changed = self.conn.execute('''
                    UPDATE playlists SET mirror_attempt_active=? WHERE id=? AND is_current=1 AND local_revision=?
                ''', (active, playlist_id, revision))
            if changed.rowcount != 1:
                return False
            write_mirror_attempt(self.conn, playlist_id, attempt)
            return True

    @synchronized
    def clear_rejected_mirror_create(self, playlist_id, marker):
        # A provider rejection proves this create did not happen. Match the
        # attempt marker so a concurrent edit or newer retry remains intact.
        with self.conn.atomic():
            row = self.conn.execute('''
                SELECT p.mirror_attempt_active
                FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
                WHERE p.id=? AND p.is_current=1 AND s.provider_playlist_id IS NULL
            ''', (playlist_id,)).fetchone()
            if row is None or not row[0]:
                return False
            attempt = read_mirror_attempt(self.conn, playlist_id, row[0])
            if not attempt or attempt.get('kind') not in ('create', 'radio_launch') or attempt.get('marker') != marker:
                return False
            self.conn.execute('UPDATE playlists SET mirror_attempt_active=0 WHERE id=?', (playlist_id,))
            write_mirror_attempt(self.conn, playlist_id, None)
            return True

    @synchronized
    def link_mirror(self, playlist_id, account_id, remote, marker):
        with self.conn.atomic():
            row = self.conn.execute('''
                SELECT p.playlist_scope_id,p.mirror_attempt_active,s.provider_playlist_id
                FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
                WHERE p.id=? AND p.is_current=1 AND p.account_id=? AND s.kind='app'
            ''', (playlist_id, account_id)).fetchone()
            if row is None:
                return False
            attempt = read_mirror_attempt(self.conn, playlist_id, row['mirror_attempt_active'])
            if attempt is None or attempt.get('marker') != marker:
                return False
            if row['provider_playlist_id'] not in (None, remote):
                return False
            from yt_playlist.repos.playlist_scopes import update_app_scope_provider
            update_app_scope_provider(self.conn, row['playlist_scope_id'], remote)
            return True

    @synchronized
    def confirm_mirror(self, playlist_id, baseline, *, attempt_marker=None):
        with self.conn.atomic():
            row = self.conn.execute('SELECT mirror_attempt_active,local_revision FROM playlists WHERE id=? AND is_current=1',
                                    (playlist_id,)).fetchone()
            if row is None or row['local_revision'] != baseline['local_revision']:
                return False
            attempt = read_mirror_attempt(self.conn, playlist_id, row[0])
            if attempt_marker is not None and (attempt is None or attempt.get('marker') != attempt_marker):
                return False
            baseline_rev = write_mirror_baseline(self.conn, playlist_id, baseline)
            write_mirror_attempt(self.conn, playlist_id, None)
            self.conn.execute('UPDATE playlists SET mirror_baseline_revision=?,mirror_attempt_active=0 WHERE id=?',
                              (baseline_rev, playlist_id))
            return True

    @synchronized
    def retire_mirror(self, playlist_id, expected_remote):
        with self.conn.atomic():
            row = self.conn.execute('''
                SELECT s.id FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
                WHERE p.id=? AND p.is_current=1 AND s.kind='app' AND s.provider_playlist_id=?
            ''', (playlist_id, expected_remote)).fetchone()
            if row is None:
                return False
            from yt_playlist.repos.playlist_scopes import update_app_scope_provider
            update_app_scope_provider(self.conn, row[0], None)
            write_mirror_baseline(self.conn, playlist_id, None)
            write_mirror_attempt(self.conn, playlist_id, None)
            self.conn.execute('UPDATE playlists SET mirror_baseline_revision=NULL,mirror_attempt_active=0 WHERE id=?',
                              (playlist_id,))
            return True

    @synchronized
    def import_remote_projection(self, playlist_id, revision, expected_baseline, remote, *, title,
                                 replace_projected_ids=None):
        """Merge remote occurrences while retaining local-only songs in anchored gaps."""
        with self.conn.atomic():
            owner = self.conn.execute('''
                SELECT p.title,p.local_revision,p.mirror_baseline_revision,p.playlist_scope_id
                FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
                WHERE p.id=? AND p.is_current=1 AND
                  (s.kind='app' OR (s.kind='shared' AND p.account_id IS NOT NULL
                   AND s.provider_playlist_id NOT IN ('LM','SE')))
            ''', (playlist_id,)).fetchone()
            if owner is None or owner['local_revision'] != revision:
                return False
            current_baseline = read_mirror_baseline(self.conn, playlist_id, owner['mirror_baseline_revision'])
            if current_baseline != expected_baseline:
                return False
            baseline = current_baseline or {'items': []}
            baseline_ids = ({item['local_id'] for item in baseline['items']}
                            if replace_projected_ids is None else set(replace_projected_ids))
            surviving = {item['local_id'] for item in remote if item.get('local_id') is not None}
            old = [list(item) for item in self.conn.execute('''
                SELECT id,track_source_id,recording_id,recording_reference
                FROM playlist_items WHERE playlist_id=? ORDER BY position
            ''', (playlist_id,))]
            by_id = {item[0]: item for item in old}
            if not surviving <= baseline_ids or not baseline_ids <= by_id.keys():
                return False
            buckets = {None: []}
            anchor = None
            for item in old:
                if item[0] in surviving:
                    anchor = item[0]
                elif item[0] not in baseline_ids:
                    buckets.setdefault(anchor, []).append(item)
            missing_videos = list(dict.fromkeys(
                item['video_id'] for item in remote if item.get('local_id') is None))
            sources_by_video = {}
            for page in chunked(missing_videos):
                marks = in_placeholders(page)
                for row in self.conn.execute(
                        f'SELECT video_id,id,recording_id FROM track_sources WHERE video_id IN ({marks})', page):
                    sources_by_video.setdefault(row['video_id'], (row['id'], row['recording_id']))
            ordered = list(buckets[None])
            for item in remote:
                local_id = item.get('local_id')
                if local_id is not None:
                    ordered.append(by_id[local_id])
                else:
                    source = sources_by_video.get(item['video_id'])
                    if source is None:
                        return False
                    ordered.append([None, source[0], source[1], None])
                ordered.extend(buckets.get(local_id, ()))
            from yt_playlist.repos import recording_library
            previous = recording_library.affected(self.conn, playlists=(playlist_id,), include_sources=False)
            undo = json.dumps({'title': owner['title'], 'entries': old})
            self.conn.execute('DELETE FROM playlist_items WHERE playlist_id=?', (playlist_id,))
            if ordered:
                from yt_playlist.repos.playlist_scopes import require_active_item_owner
                for flag in {item[2] is not None for item in ordered}:
                    require_active_item_owner(self.conn, playlist_id, has_recording=flag)
            existing_rows = [(item[0], playlist_id, position, *item[1:])
                             for position, item in enumerate(ordered) if item[0] is not None]
            if existing_rows:
                self.conn.executemany('''
                    INSERT INTO playlist_items(id,playlist_id,position,track_source_id,recording_id,
                        recording_reference)
                    VALUES (?,?,?,?,?,?)
                ''', existing_rows)
            for position, item in enumerate(ordered):
                if item[0] is None:
                    cursor = self.conn.execute('''
                        INSERT INTO playlist_items(id,playlist_id,position,track_source_id,recording_id,
                            recording_reference)
                        VALUES (?,?,?,?,?,?)
                    ''', (None, playlist_id, position, *item[1:]))
                    item[0] = cursor.lastrowid
            new_by_video = {}
            for item in ordered:
                if item[0] not in by_id:
                    new_by_video.setdefault(item[1], []).append(item[0])
            final_remote = []
            for item in remote:
                if item.get('local_id') is not None:
                    local_id = item['local_id']
                else:
                    source_id = sources_by_video[item['video_id']][0]
                    local_id = new_by_video[source_id].pop(0)
                final_remote.append({**item, 'local_id': local_id})
            now = time.time()
            token = uuid4().hex
            confirmed = {'title': title, 'items': final_remote,
                         'local_revision': token, 'confirmed_at': now}
            baseline_rev = write_mirror_baseline(self.conn, playlist_id, confirmed)
            write_mirror_attempt(self.conn, playlist_id, None)
            self.conn.execute('''
                UPDATE playlists SET title=?,track_count=?,local_revision=?,last_seen=?,last_changed=?,
                    mirror_baseline_revision=?,mirror_attempt_active=0 WHERE id=?
            ''', (title, len(ordered), token, now, now, baseline_rev, playlist_id))
            playlist_undo.save(self.conn, playlist_id, undo)
            recording_library.refresh(self.conn, previous | recording_library.affected(self.conn, playlists=(playlist_id,), include_sources=False), saved=False, listened=False)
            recommendation_invalidation.playlist_items_changed(self.conn, playlist_id)
            return True

    @synchronized
    def seed_import_baseline(self, playlist_id, remote_title, remote_items):
        """Adopt a complete pre-migration read only when it matches the saved row."""
        with self.conn.atomic():
            row = self.conn.execute('''
                SELECT local_revision,mirror_baseline_revision FROM playlists
                WHERE id=? AND is_current=1
            ''', (playlist_id,)).fetchone()
            if row is None or row['mirror_baseline_revision'] is not None:
                return
            local = self.conn.execute('''
                SELECT i.id,s.video_id FROM playlist_items i
                JOIN track_sources s ON s.id=i.track_source_id
                WHERE i.playlist_id=? ORDER BY i.position
            ''', (playlist_id,)).fetchall()
            if [item['video_id'] for item in local] != [item['video_id'] for item in remote_items]:
                return
            baseline = {'title': remote_title, 'items': [
                {'local_id': item['id'], 'video_id': item['video_id'], 'handle': remote['handle']}
                for item, remote in zip(local, remote_items)],
                'local_revision': row['local_revision'], 'confirmed_at': time.time()}
            baseline_rev = write_mirror_baseline(self.conn, playlist_id, baseline)
            self.conn.execute('UPDATE playlists SET mirror_baseline_revision=? WHERE id=?',
                              (baseline_rev, playlist_id))
