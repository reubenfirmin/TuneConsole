"""SQL representation of explicit catalog metadata choices."""
from contextlib import contextmanager
from yt_playlist.repos import genre_identity
from yt_playlist.repos import content_work
from yt_playlist.repos import metadata_runtime
from yt_playlist.repos import recording_metadata
from yt_playlist.repos import runtime_metadata_choices
from yt_playlist.core.metadata_values import ITEM_FIELDS, RECORDING_FIELDS
from yt_playlist.repos.recommendation_invalidation import queue_refresh
from yt_playlist.repos.base import Repo, synchronized
from yt_playlist.repos import metadata_file_writes
from yt_playlist.repos import provider_query_state
from yt_playlist.repos import metadata_writes


class MetadataChoiceRepo(Repo):
    @contextmanager
    def reservation(self):
        with self._lock:
            if self.conn.in_transaction:
                raise ValueError('Metadata file reservation requires its own transaction')
            with self.conn.atomic():
                yield

    @contextmanager
    def transaction(self):
        # Recheck the selected revision and install the completed file together.
        with self._lock:
            with self.conn.atomic(join=True):
                yield

    @synchronized
    def input(self, entry, field):
        if field not in (*ITEM_FIELDS, *RECORDING_FIELDS):
            raise ValueError('Unknown metadata field')
        row = self.conn.execute('SELECT * FROM catalog_tracks WHERE id=?', (entry,)).fetchone()
        if row is None:
            raise ValueError('Unknown metadata catalog input')
        choice = runtime_metadata_choices.head(self.conn, entry, metadata_runtime.code(field))
        return {'track': dict(row), 'layout': 'runtime', 'choice': dict(choice) if choice else None}

    @synchronized
    def selection_input(self, entry):
        row = self.conn.execute('SELECT id,recording_id,video_id,title,artist,mb_recording_id FROM catalog_tracks WHERE id=?',
                                (entry,)).fetchone()
        if row is None:
            raise ValueError('Unknown metadata catalog input')
        return {'track': dict(row), 'layout': 'runtime'}

    @synchronized
    def genre_matches(self, label, normalized):
        return genre_identity.axis_match_rows(self.conn, [(label, normalized)]).get(label, {})

    @synchronized
    def reserve_identity(self):
        return runtime_metadata_choices.next_identity(self.conn)

    @synchronized
    def reserve_file(self, record):
        return metadata_file_writes.reserve(self.conn, record)

    @synchronized
    def import_inputs(self, entry, source):
        inputs = self.input(entry, 'title')
        return inputs

    @synchronized
    def recording_reuse_inputs(self, previous, target):
        return metadata_writes.recording_reuse_inputs(self.conn, previous, target)

    @synchronized
    def store(self, inputs, field, value, prepared, *, withdraw, source, at, identity=None, revision=None, file_record=None):
        track, layout = inputs['track'], inputs['layout']
        entry, recording, video = track['id'], track['recording_id'], track['video_id']
        with self.conn.atomic(join=True):
            current = self.input(entry, field)
            if current['layout'] != layout or current['track']['recording_id'] != recording or current['choice'] != inputs['choice']:
                raise ValueError('Metadata decision input changed')
            if file_record is None:
                raise ValueError('Runtime metadata choice requires its reserved file')
            metadata_file_writes.complete(self.conn, file_record, kind='choices', owner=(identity,), revision=revision)
            genre = prepared.genre_key
            kind = (0 if withdraw else {'null': 1, 'blank': 2, 'value':
                4 if prepared.number is not None else 5 if genre is not None else 3,
                'unresolved': 6}[prepared.kind])
            runtime_metadata_choices.save(self.conn, entry, metadata_runtime.code(field), identity,
                metadata_runtime.provider_id(self.conn, source), revision, kind,
                None if kind in (0, 1, 5) else prepared.text, None if withdraw else prepared.number,
                None if withdraw else genre)
            queue_refresh(self.conn)
            content_work.for_recording(self.conn, recording)
            recording_metadata.audit_choice(self.conn, entry, recording, field, source, prepared, at)
            return identity

    @synchronized
    def query_identity(self, entry, field='title'):
        return provider_query_state.identity(self.conn, entry, field)

    @synchronized
    def store_base(self, inputs, field, value, prepared, source, at, *, evidence=None):
        self.store_bases(inputs, {field: (value, prepared)}, source, at, evidence={field: evidence} if evidence else None)

    @synchronized
    def store_bases(self, inputs, selections, source, at, *, evidence=None):
        current = self.selection_input(inputs['track']['id'])
        if current['layout'] != inputs['layout'] or current['track']['recording_id'] != inputs['track']['recording_id']:
            raise ValueError('Metadata selection input changed')
        for field, (value, prepared) in selections.items():
            metadata_runtime.select(self.conn, inputs['track']['id'], field, value, source, now=at,
                                    prepared=prepared, evidence=(evidence or {}).get(field))

    @synchronized
    def resume_provider_query(self, recording, provider, *, status=None):
        with self.conn.atomic(join=True):
            if status is None:
                provider_query_state.queue(self.conn, recording, provider)
                return
            self.conn.execute('UPDATE enrichment_provider_state SET failures=0,retry_at=0 '
                              'WHERE recording_id=? AND provider=? AND status=?', (recording, provider, status))
