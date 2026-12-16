"""Guarded, restartable content inputs; no provider calls or fitting on the writer."""
from contextlib import contextmanager, ExitStack

from yt_playlist.core.db_revisions import column_group_reads, keyed_reads
from yt_playlist.repos import embedding_file_references, prepared_inputs
from yt_playlist.repos import content_preparation_state, content_work
from yt_playlist.repos.catalog_query import library_recordings_sql
from yt_playlist.repos.base import Repo, synchronized
from yt_playlist.core.sql import in_placeholders


class PreparedContentRepo(Repo):
    @synchronized
    def requeue_recording(self, recording_id):
        with self.conn.atomic(join=True):
            content_work.for_recording(self.conn, recording_id)

    @synchronized
    def pending(self, limit=32):
        return content_work.pending(self.conn, limit)

    @synchronized
    def has_pending(self):
        return bool(content_work.pending(self.conn, 1))

    @synchronized
    def recording_owners(self, keys):
        marks = in_placeholders(keys)
        return dict(self.conn.execute('SELECT identity_key,id FROM recordings '
            f'WHERE identity_key IN ({marks}) AND redirect_recording_id IS NULL', keys))

    @synchronized
    def progress(self):
        return {'pending': content_work.count(self.conn),
                'prepared': self.conn.execute('SELECT COUNT(*) FROM prepared_recording_inputs '
                    "WHERE recording_id IS NOT NULL OR reason='empty_retraction'").fetchone()[0],
                'library_vectors': embedding_file_references.count(self.conn, 'rec_content_vectors'),
                'discovered_vectors': embedding_file_references.count(self.conn, 'rec_discovered_content_vectors')}

    @synchronized
    def changed_since(self, revision):
        return self.conn.execute('SELECT COUNT(*) FROM prepared_recording_inputs WHERE input_revision>? '
            "AND (recording_id IS NOT NULL OR reason='empty_retraction')", (revision,)).fetchone()[0]

    @contextmanager
    def capture_reads(self, keys):
        """Declare dependent base-table keys for a bounded catalog read.

        Counter keys match the TEMP write triggers, including both sides of a
        reassociation. Queries remain constrained even when a catalog view
        authorizes columns which its caller did not select.
        """
        qs = in_placeholders(keys)
        with self._lock, ExitStack() as guards:
            guards.enter_context(keyed_reads(self._store, 'recordings', keys))
            recordings = [r[0] for r in self.conn.execute(
                f'SELECT id FROM recordings WHERE identity_key IN ({qs})', keys)]
            guards.enter_context(keyed_reads(self._store, 'track_sources', recordings))
            rqs = in_placeholders(recordings)
            entry_ids = [r[0] for r in self.conn.execute(
                f'SELECT id FROM track_sources WHERE recording_id IN ({rqs})', recordings)]
            guards.enter_context(keyed_reads(self._store, 'track_sources', entry_ids))
            guards.enter_context(keyed_reads(self._store, 'discovery_sources', recordings))
            guards.enter_context(keyed_reads(self._store, 'prepared_recording_inputs', (*recordings, *keys)))
            yield

    @synchronized
    def capture_facts(self, keys, *, mask_numeric=False):
        qs = in_placeholders(keys)
        requested = f'SELECT id,identity_key FROM recordings WHERE identity_key IN ({qs})'
        library = {r[0] for r in self.conn.execute(
            f'SELECT identity_key FROM ({library_recordings_sql(requested)})', keys)}
        if library:
            lqs = in_placeholders(library)
            content, audio = self._library_payloads(sorted(library), lqs, mask_numeric)
        else:
            content, audio = {}, {}
        previous = dict(self.conn.execute(
                'SELECT r.identity_key,p.digest FROM prepared_recording_inputs p '
                f'JOIN recordings r ON r.id=p.recording_id WHERE r.identity_key IN ({qs})', keys))
        # Admission must promote a raw retraction even when both cohorts are empty.
        previous.update(self.conn.execute('SELECT p.raw_key,p.digest FROM prepared_recording_inputs p '
                f'WHERE p.raw_key IN ({qs}) AND NOT EXISTS(SELECT 1 FROM recordings r '
                'WHERE r.identity_key=p.raw_key AND r.redirect_recording_id IS NULL)', keys))
        return {'library': library, 'content': content, 'audio': audio, 'previous': previous}

    def _library_payloads(self, library, qs, mask_numeric):
        content = {r['identity_key']: (r['genre'], r['year']) for r in self.conn.execute(
            'SELECT identity_key,MIN(genre) genre,MIN(mb_year) year FROM catalog_tracks '
            f"WHERE identity_key IN ({qs}) AND (genre<>'' OR mb_year<>'') GROUP BY identity_key", library)}
        cols = prepared_inputs.AUDIO
        sel = ','.join(f'MIN({c}) AS {c}' for c in cols)
        where = ' OR '.join(f'{c} IS NOT NULL' for c in cols)
        audio = {} if mask_numeric else {r['identity_key']: {c: r[c] for c in cols if r[c] not in (None, '')}
                     for r in self.conn.execute(f'SELECT identity_key,{sel} FROM catalog_tracks '
                         f'WHERE identity_key IN ({qs}) AND ({where}) GROUP BY identity_key', library)}
        return content, audio

    @synchronized
    def publish_capture(self, rows, now):
        rows = list(rows)
        with self.conn.atomic(join=True):
            if not rows:
                prepared_inputs.publish_changes(self.conn, group=False, evidence=False)
                return 0
            changed = 0
            group = evidence = False
            serial = max(self.serial(), content_preparation_state.fitted_revision(self.conn))
            keys = list(dict.fromkeys(row[0] for row in rows))
            marks = in_placeholders(keys)
            owners = dict(self.conn.execute(
                f'SELECT identity_key,id FROM recordings WHERE identity_key IN ({marks}) '
                'AND redirect_recording_id IS NULL', keys))
            owner_ids = list(owners.values())
            previous_by_owner = (dict(self.conn.execute(
                f'SELECT recording_id,digest FROM prepared_recording_inputs '
                f'WHERE recording_id IN ({in_placeholders(owner_ids)})', owner_ids)) if owner_ids else {})
            unresolved = [key for key in keys if key not in owners]
            previous_by_raw = (dict(self.conn.execute(
                f'SELECT raw_key,digest FROM prepared_recording_inputs '
                f'WHERE raw_key IN ({in_placeholders(unresolved)})', unresolved)) if unresolved else {})
            for key, fields, digest, empty in rows:
                rid = owners.get(key)
                prev_digest = previous_by_owner.get(rid) if rid is not None else previous_by_raw.get(key)
                if prev_digest == digest:
                    continue
                changed += 1
                updated_group, updated_evidence = prepared_inputs.upsert_values(
                    self.conn, key, fields, digest, now, serial + changed, empty=empty, notify=False,
                    owner_id=rid, previous_digest=prev_digest if rid is not None else None)
                if rid is not None:
                    previous_by_owner[rid] = digest
                else:
                    previous_by_raw[key] = digest
                group |= updated_group
                evidence |= updated_evidence
            prepared_inputs.publish_changes(self.conn, group=group, evidence=evidence)
        return changed

    @synchronized
    def acknowledge(self, pending):
        with self.conn.atomic(join=True):
            content_work.acknowledge(self.conn, pending)

    @synchronized
    def rotate(self, pending):
        """Yield a hot batch's place without dropping arrivals or acknowledging it."""
        with self.conn.atomic(join=True):
            content_work.rotate(self.conn, pending)

    @synchronized
    def corpus(self, limit, *, max_bytes=None):
        """Check row and decoded-byte budgets before fetching accepted inputs."""
        with column_group_reads(self._store,'recordings','identity'):
            return self._corpus(limit,max_bytes=max_bytes)

    @synchronized
    def _corpus(self, limit, *, max_bytes=None):
        count = self.conn.execute('SELECT COUNT(*) FROM (SELECT 1 FROM prepared_recording_inputs '
                                  "WHERE recording_id IS NOT NULL OR reason='empty_retraction' LIMIT ?)",
                                  (limit + 1,)).fetchone()[0]
        if count > limit:
            return None
        if max_bytes is not None:
            estimate = prepared_inputs.byte_bound()
            size = self.conn.execute('SELECT COALESCE(SUM(bytes),0) FROM ('
                f'SELECT {estimate}+4*length(CAST(r.identity_key AS BLOB))+512 bytes '
                'FROM prepared_recording_inputs p JOIN recordings r ON r.id=p.recording_id UNION ALL '
                f'SELECT {estimate}+4*length(CAST(p.raw_key AS BLOB))+512 bytes '
                "FROM prepared_recording_inputs p WHERE p.reason='empty_retraction')").fetchone()[0]
            if size > max_bytes:
                return None
        columns = ','.join('p.' + field for field in prepared_inputs.COLUMNS)
        return [(r['identity_key'], prepared_inputs.payload(r), r['digest']) for r in self.conn.execute(
            f'SELECT r.identity_key,{columns} FROM prepared_recording_inputs p '
            'JOIN recordings r ON r.id=p.recording_id UNION ALL '
            f'SELECT p.raw_key identity_key,{columns} FROM prepared_recording_inputs p '
            "WHERE p.reason='empty_retraction' ORDER BY identity_key LIMIT ?", (limit,))]

    @synchronized
    def missing_previous_inputs(self):
        """Bootstrap a previously fitted catalog without shrinking its usable cohort."""
        table = embedding_file_references.relation('recording')
        return self.conn.execute(
            f'SELECT EXISTS(SELECT 1 FROM {table} v '
            'LEFT JOIN prepared_recording_inputs p ON p.recording_id=v.recording_id '
            "WHERE v.space IN ('content_library','content_discovery') AND p.recording_id IS NULL)").fetchone()[0]

    @synchronized
    def missing_unqueued(self, limit=32, *, after=None):
        """Find lost bootstrap work, including old vectors needing a retraction.

        Each indexed anti-join returns at most one batch. Already queued work
        keeps its revision and position; no accepted input is discarded.
        """
        cursor = 'AND r.identity_key>? ' if after is not None else ''
        args = (after, limit) if after is not None else (limit,)
        with column_group_reads(self._store, 'prepared_recording_inputs', 'repair'):
            return [row[0] for row in self.conn.execute(
                'SELECT r.identity_key FROM recordings r '
                'LEFT JOIN prepared_recording_inputs p ON p.recording_id=r.id '
                'LEFT JOIN content_refresh_queue q ON q.identity_key=r.identity_key '
                'WHERE p.recording_id IS NULL AND q.identity_key IS NULL AND r.redirect_recording_id IS NULL '
                + cursor + 'ORDER BY r.identity_key LIMIT ?', args)]

    @synchronized
    def enqueue_missing(self, keys):
        """Called only inside the maintenance snapshot's guarded publication."""
        if not self.conn.in_transaction:
            raise RuntimeError('Preparation repair requires guarded publication')
        content_work.enqueue(self.conn, keys, bump=False)

    @synchronized
    def vector_storage_bytes(self):
        """Bound old serialized vectors and Python lookup overhead during publication prep."""
        with column_group_reads(self._store,'recordings','identity'):
            table = embedding_file_references.relation('recording')
            return self.conn.execute('SELECT COALESCE(SUM(e.dimensions*4+4*length(r.identity_key)+512),0) '
                f'FROM {table} e JOIN recordings r ON r.id=e.recording_id '
                "WHERE e.space IN ('content_library','content_discovery')").fetchone()[0]

    @synchronized
    def serial(self):
        return self.conn.execute('SELECT COALESCE(MAX(input_revision),0) FROM prepared_recording_inputs').fetchone()[0]
