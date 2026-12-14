"""SQL helpers for local-owner playlists, imports, edits, undo, and transfer copies."""
import json
import time
from uuid import uuid4

from yt_playlist.core.action_errors import ActionInputError
from yt_playlist.core.action_policy import UNDO_RETENTION_SECONDS
from yt_playlist.repos import playlist_undo
from yt_playlist.repos import recording_library, recommendation_invalidation
from yt_playlist.repos import track_sources
from yt_playlist.repos.playlist_entry_rules import resolved_recording_id_sql
from yt_playlist.repos.playlist_scopes import (
    require_active_item_owner,
    require_scope_owner,
    update_app_scope_provider,
)
from yt_playlist.repos.recording_versions import revision as version_revision

FIRST_TRACK_THUMBNAIL = (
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


def import_comparison_rows(conn, account):
    rows = [dict(row) for row in conn.execute(
        "SELECT p.id AS playlist_id,p.title AS playlist_title,c.id AS source_id,c.title,c.artist,c.album,c.duration_s,"
        "c.recording_id,c.video_id,c.mb_recording_id FROM active_playlists p "
        "LEFT JOIN quarantined_playlists q ON q.playlist_scope_id=p.playlist_scope_id "
        "LEFT JOIN playlist_tracks pt ON pt.playlist_id=p.id "
        "LEFT JOIN catalog_tracks c ON c.id=pt.track_id "
        "WHERE p.account_id=? AND COALESCE(p.provider_playlist_id,'')<>'LM' "
        "AND COALESCE(p.provider_playlist_id,'') NOT LIKE 'RD%' AND q.playlist_scope_id IS NULL "
        "ORDER BY p.id,pt.position", (account,))]
    credits = {}
    for row in conn.execute('SELECT entry_id,credit FROM entry_artists ORDER BY entry_id,position'):
        credits.setdefault(row['entry_id'], []).append({'name': row['credit']})
    for row in rows:
        if row['source_id'] in credits:
            row['credits'] = credits[row['source_id']]
    return rows


def list_device_playlists(conn):
    return [dict(row) for row in conn.execute(
        "SELECT p.id,p.title,p.track_count FROM playlists p JOIN playlist_scopes s "
        "ON s.id=p.playlist_scope_id WHERE p.is_current=1 AND s.kind='app' "
        "ORDER BY p.title COLLATE NOCASE,p.id")]


def device_playlist(conn, playlist_id):
    playlist = conn.execute(
        f'SELECT id,title,local_revision AS content_hash,device_generated '
        f'FROM playlists WHERE id=? AND {_LOCAL_OWNER}', (playlist_id,)).fetchone()
    if playlist is not None:
        return {**dict(playlist), 'can_undo': playlist_undo.present(conn, playlist_id),
                'entries': _local_entries(conn, playlist_id)}


def device_playlist_entry(conn, playlist_id, occurrence):
    return next(iter(_local_entries(conn, playlist_id, occurrence)), None)


def restore_saved_playlist(conn, title, entries, *, account_id, remote, remote_positions,
                           generated, now, upsert_playlist, exists):
    """Attach a verified recovery mirror to the restored authoritative sequence."""
    with conn.atomic(join=True):
        if exists:
            raise ValueError('The recovery playlist already has a saved copy')
        revision = uuid4().hex
        # The recovery journal already owns this account/provider scope.
        # Reuse it rather than attaching a second scope to the same mirror.
        playlist_id = upsert_playlist(account_id, remote, title, len(entries),
                                      revision, now, created_at=now, notify=False)
        conn.execute('UPDATE playlists SET device_generated=? WHERE id=?',
                     (generated, playlist_id))
        prepared_items = [(playlist_id, pos, *_saved_item(item)) for pos, item in enumerate(entries)]
        for flag in {row[3] is not None for row in prepared_items}:
            require_active_item_owner(conn, playlist_id, has_recording=flag)
        conn.executemany(f'INSERT INTO playlist_items(playlist_id,position,{_ITEM_COLUMNS}) '
                         'VALUES (?,?,?,?,?,?,?)',
                         prepared_items)
        state = device_playlist(conn, playlist_id)
        baseline = {'title': title, 'local_revision': state['content_hash'], 'confirmed_at': now,
                    'items': [{**item, 'local_id': state['entries'][position]['id']}
                              for position, item in remote_positions]}
        from yt_playlist.repos.playlist_mirrors import write_mirror_baseline
        baseline_rev = write_mirror_baseline(conn, playlist_id, baseline)
        conn.execute('UPDATE playlists SET mirror_baseline_revision=? WHERE id=?',
                     (baseline_rev, playlist_id))
        recording_library.refresh(conn, recording_library.affected(conn, playlists=(playlist_id,), include_sources=False), saved=False, listened=False)
        recommendation_invalidation.queue_refresh(conn)
        return playlist_id


def create_device_playlist(conn, title, entries, *, generated=False, membership_revision=None,
                           account_id=None, now=None, creation_key=None, mirror_attempt=None,
                           allow_empty=False):
    title = title.strip()
    if not title:
        raise ActionInputError('playlist_name_required')
    if not entries and not allow_empty:
        raise ActionInputError('playlist_tracks_required')
    # A generated recipe or canvas can join this transaction without a second writer.
    with conn.atomic(join=True):
        # Import retries must find the same local playlist even if the
        # process stopped between its SQL commit and a workflow receipt.
        scope = '@playlist:import:' + creation_key if creation_key else '@playlist:' + uuid4().hex
        if creation_key:
            existing = conn.execute('''
                SELECT p.id FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
                WHERE s.id=? AND s.kind='app' AND p.account_id=? AND p.is_current=1
            ''', (scope, account_id)).fetchone()
            if existing is not None:
                return existing[0]
        if membership_revision is not None:
            if version_revision(conn) != membership_revision:
                raise ActionInputError('version_preview_changed')
        now = time.time() if now is None else now
        conn.execute('INSERT INTO playlist_scopes(id,kind,origin,adopted,group_name) '
                     "VALUES (?,'app',?,?,?)", (scope, 'tuneconsole' if generated else None,
                                               0 if generated else None, 'Generated' if generated else None))
        require_scope_owner(conn, scope, account_id)
        revision = uuid4().hex
        playlist_id = conn.execute(
            'INSERT INTO playlists(account_id,title,track_count,content_hash,local_revision,first_seen,last_seen,last_changed,created_at,'
            "created_at_source,device_generated,playlist_scope_id) VALUES (?,?,?,?,?,?,?,?,?,'local',?,?) RETURNING id",
            (account_id, title, len(entries), revision, revision, now, now, now, now, generated, scope)).fetchone()[0]
        if mirror_attempt:
            from yt_playlist.repos.playlist_mirrors import write_mirror_attempt
            active = write_mirror_attempt(conn, playlist_id, {**mirror_attempt, 'local_revision': revision})
            conn.execute('UPDATE playlists SET mirror_attempt_active=? WHERE id=?', (active, playlist_id))
        prepared_items = [(playlist_id, pos, *_saved_item(item)) for pos, item in enumerate(entries)]
        for flag in {row[3] is not None for row in prepared_items}:
            require_active_item_owner(conn, playlist_id, has_recording=flag)
        conn.executemany(f'INSERT INTO playlist_items(playlist_id,position,{_ITEM_COLUMNS}) VALUES (?,?,?,?,?,?,?)',
                         prepared_items)
        conn.execute('WITH cover AS (SELECT t.thumbnail FROM playlist_items i '
                     'JOIN catalog_tracks t ON t.id=i.track_source_id WHERE i.playlist_id=? '
                     "AND t.thumbnail IS NOT NULL AND t.thumbnail<>'' ORDER BY i.position LIMIT 1) "
                     'UPDATE playlists SET thumbnail=cover.thumbnail FROM cover WHERE playlists.id=?',
                     (playlist_id, playlist_id))
        recording_library.refresh(conn, recording_library.affected(conn, playlists=(playlist_id,), include_sources=False), saved=False, listened=False)
        recommendation_invalidation.queue_refresh(conn)
        return playlist_id


def add_import_matches(conn, playlist_id, entries):
    """Insert newly resolved import slots without rewriting existing user edits."""
    with conn.atomic():
        owner = conn.execute(
            f'SELECT local_revision FROM playlists WHERE id=? AND {_LOCAL_OWNER}',
            (playlist_id,)).fetchone()
        if owner is None:
            raise ActionInputError('playlist_missing')
        current = [list(row) for row in conn.execute(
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
        previous = recording_library.affected(conn, playlists=(playlist_id,), include_sources=False)
        conn.execute('DELETE FROM playlist_items WHERE playlist_id=?', (playlist_id,))
        conn.executemany(
            f'INSERT INTO playlist_items(id,playlist_id,position,{_ITEM_COLUMNS}) VALUES (?,?,?,?,?,?,?,?)',
            ((item[0], playlist_id, position, *item[1:]) for position, item in enumerate(current)))
        undo = playlist_undo.read(conn, playlist_id)
        if undo is not None:
            # A later match must survive Undo of an earlier manual edit.
            references = {entry[2] for _, entry in additions}
            identities = {item['recording_reference']: item['id'] for item in conn.execute('''
                SELECT id,recording_reference FROM playlist_items WHERE playlist_id=?
            ''', (playlist_id,)) if item['recording_reference'] in references}
            place_source_slots(undo['entries'], identities=identities)
        now = time.time()
        conn.execute('''
            UPDATE playlists SET track_count=?,local_revision=?,last_seen=?,last_changed=? WHERE id=?
        ''', (len(current), uuid4().hex, now, now, playlist_id))
        playlist_undo.save(conn, playlist_id, json.dumps(undo) if undo is not None else None)
        recording_library.refresh(conn, previous | recording_library.affected(conn, playlists=(playlist_id,), include_sources=False), saved=False, listened=False)
        recommendation_invalidation.playlist_items_changed(conn, playlist_id)
        return True


def claim_import_occurrences(conn, playlist_id, entries, *, now, library_origin=None):
    """Associate an existing prefix's slots and optionally save its sources.

    A stopped import may already have published a confirmed remote prefix.
    Claim each matching occurrence once, so the missing slots can be added
    locally without duplicating that prefix or replacing user edits.
    """
    with conn.atomic():
        owner = conn.execute('SELECT id FROM playlists WHERE id=? AND is_current=1',
                             (playlist_id,)).fetchone()
        if owner is None:
            raise ActionInputError('playlist_missing')
        # Only a deliberate Library import opts in. Generated queue recovery
        # also claims source slots, without saving recommendations as owned.
        if library_origin is not None:
            track_sources.save_to_library(conn, (entry[1] for entry in entries), now,
                                          origin=library_origin)
        rows = conn.execute('''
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
            conn.execute('''
                UPDATE playlist_items SET recording_reference=?,recording_id=COALESCE(recording_id,?)
                WHERE id=?
            ''', (reference, recording_id, occurrence))
            claimed.add(reference)
            assignments[occurrence] = (reference, recording_id)
        undo = playlist_undo.read(conn, playlist_id) if assignments else None
        if undo:
            for item in undo['entries']:
                if item[0] in assignments:
                    reference, recording_id = assignments[item[0]]
                    item[2] = item[2] or recording_id
                    item[3] = reference
            playlist_undo.save(conn, playlist_id, json.dumps(undo))


def prepare_transfer_copy(conn, source_id, account_id, title, now, projection):
    """Commit the complete ordered copy and its create marker before network I/O."""
    from yt_playlist.repos.playlist_mirrors import (
        read_mirror_attempt,
        write_mirror_attempt,
    )
    with conn.atomic():
        existing_id = None
        attempt = None
        for candidate_id, in conn.execute('''
            SELECT id FROM playlists
            WHERE account_id=? AND is_current=1 AND mirror_attempt_active=1
            ORDER BY id DESC
        ''', (account_id,)):
            candidate = read_mirror_attempt(conn, candidate_id, 1)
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
                write_mirror_attempt(conn, existing_id, attempt)
            return existing_id, attempt, create_remote, False
        source = conn.execute('''
            SELECT id FROM playlists WHERE id=? AND is_current=1
        ''', (source_id,)).fetchone()
        if source is None:
            raise ActionInputError('playlist_missing')
        items = list(conn.execute('''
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
        playlist_id = create_device_playlist(
            conn, title, entries, account_id=account_id, now=now, mirror_attempt=attempt)
        copied = list(conn.execute('''
            SELECT id FROM playlist_items WHERE playlist_id=? ORDER BY position
        ''', (playlist_id,)))
        attempt['projection'] = [{'local_id': copied[item['position']]['id'],
                                  'video_id': item['video_id']}
                                 for item in attempt['projection']]
        attempt['local_revision'] = conn.execute(
            'SELECT local_revision FROM playlists WHERE id=?', (playlist_id,)).fetchone()[0]
        write_mirror_attempt(conn, playlist_id, attempt)
        return playlist_id, attempt, True, True


def reject_transfer_create(conn, playlist_id, marker):
    """Retain the local copy while allowing a definitely rejected create to retry."""
    from yt_playlist.repos.playlist_mirrors import read_mirror_attempt, write_mirror_attempt
    with conn.atomic():
        row = conn.execute('''
            SELECT p.mirror_attempt_active
            FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
            WHERE p.id=? AND p.is_current=1 AND s.provider_playlist_id IS NULL
        ''', (playlist_id,)).fetchone()
        if row is None or not row[0]:
            return False
        attempt = read_mirror_attempt(conn, playlist_id, row[0])
        if not attempt or attempt.get('kind') != 'transfer_create' or attempt.get('marker') != marker:
            return False
        attempt = {**attempt, 'create_rejected': True}
        write_mirror_attempt(conn, playlist_id, attempt)
        return True


def publish_transfer_copy(conn, playlist_id, account_id, provider_playlist_id, marker,
                          title, now, remote_post, *, pending=False):
    """Link a precommitted local copy to its observed YouTube mirror."""
    from yt_playlist.repos.playlist_mirrors import (
        read_mirror_attempt,
        write_mirror_attempt,
        write_mirror_baseline,
    )
    with conn.atomic():
        row = conn.execute('''
            SELECT p.local_revision,p.mirror_attempt_active,p.playlist_scope_id,s.provider_playlist_id
            FROM playlists p JOIN playlist_scopes s ON s.id=p.playlist_scope_id
            WHERE p.id=? AND p.account_id=? AND p.is_current=1 AND s.kind='app'
        ''', (playlist_id, account_id)).fetchone()
        if row is None:
            raise ActionInputError('playlist_missing')
        attempt = read_mirror_attempt(conn, playlist_id, row['mirror_attempt_active'])
        if (attempt is None or attempt.get('kind') != 'transfer_create'
                or attempt.get('marker') != marker
                or row['provider_playlist_id'] not in (None, provider_playlist_id)):
            raise ValueError('Transfer destination changed before publication')
        other = conn.execute('''
            SELECT id FROM active_playlists WHERE account_id=? AND provider_playlist_id=?
        ''', (account_id, provider_playlist_id)).fetchone()
        if other is not None and other['id'] != playlist_id:
            raise ValueError('Transfer destination already exists')
        update_app_scope_provider(conn, row['playlist_scope_id'], provider_playlist_id)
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
        baseline_rev = write_mirror_baseline(conn, playlist_id, baseline)
        active = write_mirror_attempt(conn, playlist_id, attempt if pending else None)
        conn.execute('UPDATE playlists SET mirror_baseline_revision=?,mirror_attempt_active=? WHERE id=?',
                     (baseline_rev, active, playlist_id))
        return playlist_id


def edit_device_playlist(conn, playlist_id, revision, action, *, occurrence=None, title='',
                         added=(), membership_revision=None, before=None,
                         source_policy=None, source_pin_id=None, now=None):
    with conn.atomic():
        row = conn.execute(
            f'SELECT title,local_revision,last_changed,playlist_scope_id FROM playlists WHERE id=? AND {_LOCAL_OWNER}',
            (playlist_id,)).fetchone()
        if row is None:
            return False
        if row['local_revision'] != revision:
            raise ActionInputError('device_playlist_changed')
        if (membership_revision is not None
                and version_revision(conn) != membership_revision):
            raise ActionInputError('version_preview_changed')
        prior = [list(item) for item in conn.execute(
            f'SELECT id,{_ITEM_COLUMNS} FROM playlist_items WHERE playlist_id=? ORDER BY position', (playlist_id,))]
        name = row['title']
        undo = json.dumps({'title': name, 'entries': prior})
        items = [item.copy() for item in prior]
        current_time = time.time() if now is None else now
        if action == 'undo':
            restored = playlist_undo.read(conn, playlist_id)
            if restored is None:
                return True
            if (row['last_changed'] is not None
                    and row['last_changed'] < current_time - UNDO_RETENTION_SECONDS):
                playlist_undo.save(conn, playlist_id, None)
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
                conn.executemany(
                    f'INSERT INTO playlist_items(id,playlist_id,position,{_ITEM_COLUMNS}) VALUES (?,?,?,?,?,?,?,?)',
                    ((item[0], playlist_id, position, *item[1:])
                     for position, item in enumerate(items[len(prior):], start=len(prior))))
            elif action == 'truncate_after' and prior[:len(items)] == items:
                conn.execute(
                    'DELETE FROM playlist_items WHERE playlist_id=? AND position>=?',
                    (playlist_id, len(items)))
            elif action == 'source' and len(items) == len(prior):
                conn.execute(
                    'UPDATE playlist_items SET playback_source_policy=?, source_pin_id=? '
                    'WHERE id=? AND playlist_id=?',
                    (source_policy, source_pin_id, occurrence, playlist_id))
            else:
                conn.execute('DELETE FROM playlist_items WHERE playlist_id=?', (playlist_id,))
                conn.executemany(
                    f'INSERT INTO playlist_items(id,playlist_id,position,{_ITEM_COLUMNS}) VALUES (?,?,?,?,?,?,?,?)',
                    ((item[0], playlist_id, position, *item[1:]) for position, item in enumerate(items)))
        else:
            changed_sources = set()
        conn.execute('UPDATE playlists SET title=?,track_count=?,local_revision=?, '
                     'last_seen=?,last_changed=? WHERE id=?',
                     (name, len(items), uuid4().hex, current_time, current_time, playlist_id))
        playlist_undo.save(conn, playlist_id, undo)
        conn.execute(
            f"UPDATE main.playlists AS p SET thumbnail={FIRST_TRACK_THUMBNAIL} "
            "WHERE p.id=? AND NULLIF(p.thumbnail, '') IS NULL", (playlist_id,))
        if items != prior:
            if changed_sources:
                recording_library.refresh(
                    conn,
                    recording_library.affected(conn, entries=changed_sources, include_sources=False),
                    saved=False, listened=False,
                )
            if action != 'source':
                recommendation_invalidation.playlist_items_changed(conn, playlist_id)
        return True


def replace_device_playlist(conn, playlist_id, entries, *, now=None):
    """Atomically replace a local-owner playlist's ordered occurrences."""
    with conn.atomic(join=True):
        row = conn.execute(
            f'SELECT title,local_revision FROM playlists WHERE id=? AND {_LOCAL_OWNER}',
            (playlist_id,)).fetchone()
        if row is None:
            return None
        prior = [list(item) for item in conn.execute(
            f'SELECT id,{_ITEM_COLUMNS} FROM playlist_items WHERE playlist_id=? ORDER BY position',
            (playlist_id,))]
        items = [[entry[0], *_saved_item(entry[1:])] for entry in entries]
        current_time = time.time() if now is None else now
        if items == prior:
            return row['local_revision']
        undo = json.dumps({'title': row['title'], 'entries': prior})
        changed_sources = ({item[1] for item in prior if item[1] is not None}
                           ^ {item[1] for item in items if item[1] is not None})
        conn.execute('DELETE FROM playlist_items WHERE playlist_id=?', (playlist_id,))
        conn.executemany(
            f'INSERT INTO playlist_items(id,playlist_id,position,{_ITEM_COLUMNS}) VALUES (?,?,?,?,?,?,?,?)',
            ((item[0], playlist_id, position, *item[1:]) for position, item in enumerate(items)))
        revision = uuid4().hex
        conn.execute(
            'UPDATE playlists SET track_count=?,local_revision=?,last_seen=?,last_changed=? WHERE id=?',
            (len(items), revision, current_time, current_time, playlist_id))
        playlist_undo.save(conn, playlist_id, undo)
        conn.execute(
            f"UPDATE main.playlists AS p SET thumbnail={FIRST_TRACK_THUMBNAIL} "
            "WHERE p.id=? AND NULLIF(p.thumbnail, '') IS NULL", (playlist_id,))
        if changed_sources:
            recording_library.refresh(
                conn,
                recording_library.affected(conn, entries=changed_sources, include_sources=False),
                saved=False, listened=False,
            )
        recommendation_invalidation.playlist_items_changed(conn, playlist_id)
        return revision
