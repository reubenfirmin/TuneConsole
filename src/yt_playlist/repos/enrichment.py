"""Enrichment provider state and conflict persistence."""
from contextlib import contextmanager

from yt_playlist.repos import metadata_writes as metadata
from yt_playlist.core import metadata_values
from yt_playlist.repos import metadata_runtime
from yt_playlist.repos import genre_classifications
from yt_playlist.repos.base import Repo, synchronized, snapshot_read
from yt_playlist.repos import metadata_file_writes
from yt_playlist.core.enrichment_contract import FIELD_COLUMN
from yt_playlist.repos.catalog_query import enrichment_recordings_sql
from yt_playlist.core.sql import in_placeholders

_ALLOWED_RESOLUTION_COLUMNS = frozenset(spec[0] for spec in FIELD_COLUMN.values())

class EnrichmentRepo(Repo):
    @snapshot_read
    def youtube_year_subjects(self):
        """Retained source dates also need comparison after other enrichment finished."""
        scope = enrichment_recordings_sql(
            'SELECT id,identity_key FROM recordings WHERE id=e.recording_id')
        return [dict(row) for row in self.conn.execute(f'''
            SELECT e.id entry_id,e.recording_id FROM track_sources e
            WHERE e.source_type='youtube' AND EXISTS (
                SELECT 1 FROM rec_musical_sources s
                WHERE s.provider='youtube' AND (
                    (s.scope='release' AND s.entity_id=e.album_browse_id)
                    OR (s.scope='item' AND s.entity_id=e.video_id)
                )
            ) AND EXISTS (SELECT 1 FROM ({scope}))
            ORDER BY e.id
        ''')]

    @snapshot_read
    def open_conflict_subjects(self):
        """All addressable conflicts, including recordings outside Library/Discovery.

        Recording fields need one source; release fields must keep their exact
        source. A missing source is not evidence that its conflict was resolved.
        """
        return [dict(row) for row in self.conn.execute('''
            WITH sources AS (
                SELECT recording_id, MIN(id) entry_id FROM track_sources GROUP BY recording_id
            )
            SELECT DISTINCT COALESCE(c.entry_id,s.entry_id) entry_id,
                COALESCE(c.recording_id,e.recording_id) recording_id,c.field
            FROM metadata_conflicts c
            LEFT JOIN sources s ON s.recording_id=c.recording_id
            LEFT JOIN track_sources e ON e.id=c.entry_id
            WHERE c.status='unresolved' AND c.runtime_id IS NOT NULL
                AND COALESCE(c.entry_id,s.entry_id) IS NOT NULL
                AND COALESCE(c.recording_id,e.recording_id) IS NOT NULL
            ORDER BY entry_id,c.field
        ''')]

    @synchronized
    def genre_refresh_input(self, recording_id):
        entry = self.conn.execute('SELECT id FROM track_sources WHERE recording_id=? ORDER BY id LIMIT 1', (recording_id,)).fetchone()
        if entry is None:
            return None
        return {'entry_id': entry[0], 'source': metadata.selected_source(self.conn, entry[0], 'genre'),
                'genre': genre_classifications.read(self.conn, 'recordings', recording_id),
                'attempts': False}

    @snapshot_read
    def provider_inputs(self, entry, provider):
        subject = self.conn.execute('SELECT recording_id,video_id FROM track_sources WHERE id=?', (entry,)).fetchone()
        if subject is None:
            raise ValueError('Unknown provider input')
        state = self.conn.execute("SELECT at FROM enrichment_provider_state WHERE recording_id=? AND provider=? AND status<>'queued'",
                                  (subject['recording_id'], provider)).fetchone()
        return {'entry_id': entry, **dict(subject), 'layout': 'runtime',
                'provider_at': state['at'] if state else None, 'attempts': False,
                'genre': genre_classifications.read(self.conn, 'recordings', subject['recording_id']),
                'sources': metadata.selected_sources(self.conn, entry,
                    (*metadata_values.ITEM_FIELDS, *metadata_values.RECORDING_FIELDS))}

    @snapshot_read
    def hint_inputs(self, entry, fields):
        track = self.conn.execute('SELECT * FROM catalog_tracks WHERE id=?', (entry,)).fetchone()
        if track is None:
            return None
        result = {}
        for field in fields:
            if field not in (*metadata_values.ITEM_FIELDS, *metadata_values.RECORDING_FIELDS):
                continue
            result[field] = {'current': track[field], 'source': metadata.selected_source(self.conn, entry, field), 'hints': []}
        return {'entry_id': entry, 'layout': 'runtime', 'fields': result}

    @contextmanager
    def conflict_transaction(self):
        with self._lock:
            with self.conn.atomic():
                self.conn.execute('UPDATE recordings SET id=id WHERE 0')
                yield

    @contextmanager
    def file_reservation(self):
        with self._lock:
            if self.conn.in_transaction:
                raise ValueError('Metadata file reservation requires its own transaction')
            with self.conn.atomic():
                yield

    @snapshot_read
    def conflict_inputs(self, track_id, field=None):
        subject = self.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (track_id,)).fetchone()
        if subject is None:
            return None
        recording = subject[0]
        result = []
        rows = self.conn.execute(f'SELECT {metadata_runtime.CONFLICT_COLUMNS} FROM metadata_conflicts '
            'WHERE runtime_id IS NOT NULL AND (entry_id=? OR recording_id=?)' +
            (' AND field=?' if field is not None else '') + ' ORDER BY runtime_id',
            (track_id, recording, metadata_runtime.field_name(field)) if field is not None else (track_id, recording))
        for row in rows:
            result.append({**dict(row),
                'evidence': {'reference': (row['id'], row['revision']), 'updated_at': row['updated_at'],
                    'file': metadata_file_writes.reference(self.conn, 'conflicts', (row['id'],), row['revision'])}})
        return {'entry_id': track_id, 'recording_id': recording, 'layout': 'runtime', 'conflicts': result}

    @synchronized
    def alternative_references(self, recording_id, providers):
        if not providers:
            return {}
        return {row['provider']: dict(row) | {'file': metadata_file_writes.reference(self.conn, 'alternatives',
                    (recording_id, row['provider_id']), float(row['at']))} for row in self.conn.execute(
            'SELECT s.provider,p.metadata_provider_id provider_id,s.at FROM enrichment_provider_state s '
            'JOIN enrichment_provider_config p ON p.provider=s.provider AND p.metadata_provider_id IS NOT NULL '
            "WHERE s.recording_id=? AND s.status<>'queued' "
            f'AND s.provider IN ({in_placeholders(providers)})', (recording_id, *providers))}

    @synchronized
    def reserve_conflict_identity(self):
        return metadata_file_writes.next_conflict_id(self.conn)

    @synchronized
    def reserve_file(self, record):
        return metadata_file_writes.reserve(self.conn, record)

    @synchronized
    def store_conflict(self, inputs, field, candidates, status, at, *, scope, identity=None, revision=None, file_record=None):
        entry, recording = inputs['entry_id'], inputs['recording_id']
        with self.conn.atomic(join=True):
            if file_record is None:
                raise ValueError('Runtime metadata conflict requires its reserved file')
            metadata_file_writes.complete(self.conn, file_record, kind='conflicts', owner=(identity,), revision=revision)
            metadata_runtime.store_conflict(self.conn, entry, recording, field, scope, identity, status, revision, at)

    @synchronized
    def mark_converged(self, layout, identities, at):
        self.conn.executemany("UPDATE metadata_conflicts SET status='provider_converged',updated_at=? WHERE runtime_id=?",
                              ((at, identity) for identity in identities))

    @synchronized
    def mark_resolved(self, track_id, field, observation, at, *, revision=None, file_record=None):
        with self.conn.atomic(join=True):
            conflict = metadata_runtime.conflict(self.conn, track_id, field)
            if conflict:
                if file_record is None or revision != conflict['revision'] + 1:
                    raise ValueError('Resolved metadata conflict needs its retained decision')
                metadata_file_writes.complete(self.conn, file_record, kind='conflicts',
                                              owner=(conflict['id'],), revision=revision)
                self.conn.execute("UPDATE metadata_conflicts SET status='user_resolved',updated_at=?,"
                                  'runtime_revision=? WHERE runtime_id=?',
                                  (at, revision, conflict['id']))

    @snapshot_read
    def resolution_inputs(self, track_id, field, *, column):
        if column not in _ALLOWED_RESOLUTION_COLUMNS:
            raise ValueError(f'Invalid enrichment resolution column: {column}')
        row = self.conn.execute(
            f"SELECT c.candidates, t.{column} current_value FROM enrichment_conflict c "
            "JOIN catalog_tracks t ON t.id=c.track_id WHERE c.track_id=? AND c.field=?",
            (track_id, field)).fetchone()
        if row is None:
            return None
        conflict = metadata_runtime.conflict(self.conn, track_id, field)
        evidence = {'reference': (conflict['id'], conflict['revision']), 'updated_at': conflict['updated_at'],
            'file': metadata_file_writes.reference(self.conn, 'conflicts', (conflict['id'],), conflict['revision'])}
        return {'entry_id': track_id, 'current': row['current_value'], 'evidence': evidence}
