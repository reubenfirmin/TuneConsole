"""Persist source corrections, recording redirects and their recovery steps."""
from yt_playlist.repos import association_work, catalog_keys, discovery_sources, metadata_runtime
from yt_playlist.repos import recording_library, recording_work_references, track_sources
from yt_playlist.repos import prepared_inputs
from yt_playlist.repos.base import Repo, snapshot_read, synchronized


class RecordingAssociationsRepo(Repo):
    @snapshot_read
    def association_subjects(self, video_id, recording_id):
        recording_id = catalog_keys.resolve_recording(self.conn, recording_id)
        previous = self.conn.execute('SELECT recording_id FROM track_sources WHERE video_id=?', (video_id,)).fetchone()
        target = self.conn.execute('SELECT id FROM recordings WHERE id=?', (recording_id,)).fetchone()
        if previous is None or target is None:
            raise ValueError('Unknown item or recording')
        keys = {row['id']: row['identity_key'] for row in self.conn.execute(
            'SELECT id,identity_key FROM recordings WHERE id IN (?,?)', (previous[0], target[0]))}
        remaining = self.conn.execute('SELECT MIN(id) FROM track_sources WHERE recording_id=? AND video_id IS NOT ?',
            (previous[0], video_id)).fetchone()[0]
        aliases = [row[0] for row in self.conn.execute(
            'SELECT alias FROM recording_aliases WHERE recording_id=?', (previous[0],))]
        return dict(previous=previous[0], target=target[0], previous_key=keys[previous[0]],
            target_key=keys[target[0]], remaining=remaining, aliases=aliases)

    @synchronized
    def copy_provider_answers(self, previous, target):
        with self.conn.atomic(join=True):
            metadata_runtime.copy_provider_answers(self.conn, previous, target)

    @synchronized
    def association_work(self, video):
        return association_work.pending(self.conn, video)

    @synchronized
    def save_association_work(self, video, association, plan_json):
        with self.conn.atomic(join=True):
            association_work.save(self.conn, video, association, plan_json)

    @synchronized
    def finish_association_work(self, association):
        with self.conn.atomic(join=True):
            association_work.finish(self.conn, association)

    @synchronized
    def record_association(self, video, previous, target, source, evidence_json, now):
        with self.conn.atomic(join=True):
            return association_work.append(self.conn, video, target, previous, source, evidence_json, now)

    @synchronized
    def assign_recording(self, video, previous, target, *, association=None):
        with self.conn.atomic(join=True):
            subjects = self.conn.execute('SELECT recording_id,unresolved_subject_key FROM play_events WHERE video_id=?',
                                         (video,)).fetchall()
            self.conn.execute('DELETE FROM recording_embedding_files WHERE recording_id IN (?,?)', (previous, target))
            group, evidence = prepared_inputs.retire(self.conn, (previous, target), notify=False)
            discovery_sources.prepare_reassociation(self.conn, video, previous)
            reassigned = track_sources.reassign(self.conn, video, target)
            recording_work_references.source_reassociated(self.conn, previous, target)
            self.conn.execute('UPDATE radio_queue_items SET recording_id=? WHERE video_id=?', (target, video))
            self.conn.execute('UPDATE main.play_events SET recording_id=?,unresolved_subject_key=NULL WHERE video_id=?',
                              (target, video))
            self.conn.execute('UPDATE recordings SET provisional=0 WHERE id=?', (target,))
            association_work.complete(self.conn, association, 'assigned')
            entries = [row[0] for row in self.conn.execute('SELECT id FROM track_sources WHERE video_id=?', (video,))]
            recording_library.refresh(self.conn,
                {previous, target, *(row[0] for row in subjects)} | recording_library.affected(self.conn, entries=entries),
                keys={row[1] for row in subjects if row[1] is not None})
            if subjects:
                from yt_playlist.repos import recommendation_invalidation
                recommendation_invalidation.queue_refresh(self.conn)
            prepared_inputs.publish_changes(self.conn, group=group, evidence=evidence or reassigned)

    @synchronized
    def redirect_recording(self, previous, target, source, evidence_json, *, association=None):
        with self.conn.atomic(join=True):
            catalog_keys.redirect(self.conn, previous, target, source, evidence_json)
            recording_work_references.source_reassociated(self.conn, previous, target)
            aliases = [dict(row) for row in self.conn.execute('SELECT alias,source FROM recording_aliases WHERE recording_id=?', (previous,))]
            self.conn.executemany('INSERT OR IGNORE INTO recording_aliases VALUES (?,?,?)',
                [(row['alias'], target, row['source']) for row in aliases])
            self.conn.execute('DELETE FROM recording_aliases WHERE recording_id=?', (previous,))
            association_work.complete(self.conn, association, 'redirected')
        return [row['alias'] for row in aliases]
