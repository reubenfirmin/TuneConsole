"""Own model preparation and guarded publication, independently of worker scheduling."""
from yt_playlist.core.db_revisions import column_group_reads


def _destination_mismatch(expected, current):
    reasons = set()
    if current.get('restore_pending'):
        reasons.add('model-restore-pending')
    if any(expected.get(key) != current.get(key) for key in ('method', 'dim', 'cooc_weighting')):
        reasons.add('model-config-changed')
    if (expected.get('heads') != current.get('heads')
            or expected.get('recording_generation') != current.get('recording_generation')
            or expected.get('recording_fit') != current.get('recording_fit')
            or expected.get('artist_fit') != current.get('artist_fit')):
        reasons.add('model-basis-changed')
    return reasons


class ModelPreparation:
    def __init__(self, *, snapshot, refresh, model, prepare,
                 capture_destination=None, current_destination=None, record_deferred=None):
        self.snapshot, self.refresh, self.model = snapshot, refresh, model
        self.prepare = prepare
        self.capture_destination = capture_destination
        self.current_destination = current_destination
        self.record_deferred = record_deferred

    def rebuild(self, now, **options):
        revision = self.refresh.revision()
        with self.snapshot() as snapshot:
            # Provider scheduling stamps cannot invalidate a catalog-only fit.
            with column_group_reads(snapshot.store, 'recordings', 'catalog'):
                prepared = self.prepare(snapshot.store, now, **options)
            recording, artist = prepared['recording'], prepared['artist']
            check_kwargs = {'check_recording': recording is not None, 'check_artist': artist is not None}
            expected = (self.capture_destination(snapshot.store, prepared['vectors'], **check_kwargs)
                        if self.capture_destination is not None else None)
            if expected is not None and self.current_destination is not None:
                reasons = _destination_mismatch(expected, self.current_destination(prepared['vectors'], **check_kwargs))
                if reasons:
                    if self.record_deferred is not None:
                        self.record_deferred(reasons)
                    return None
            changes = snapshot.store.rec_model.prepare_training_changes(prepared['vectors'],
                recording=recording, artist=artist)
            prepared['vector_changes'] = changes
            expected = (self.capture_destination(snapshot.store, changes, **check_kwargs)
                        if self.capture_destination is not None else None)
            installed = False

            def publish():
                nonlocal installed
                if expected is not None and self.current_destination is not None:
                    current = self.current_destination(changes, **check_kwargs)
                    reasons = _destination_mismatch(expected, current)
                    if reasons:
                        if self.record_deferred is not None:
                            self.record_deferred(reasons)
                        return
                self.model.publish_training_generation(changes)
                self.model.publish_model_state(recording=recording, artist=artist)
                self.refresh.complete_fit(revision)
                installed = True

            # Publish completed coherent fits even when ordinary listening or metadata
            # advanced; complete_fit leaves newer revisions queued for the next pass.
            published = snapshot.publish_ordered(publish, validate_inputs=False) and installed
            return prepared if published else None
