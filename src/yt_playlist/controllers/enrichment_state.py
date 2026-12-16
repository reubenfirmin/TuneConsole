"""Coordinate provider evidence, retries and restartable configuration refreshes."""
from contextlib import nullcontext
import time

from yt_playlist.core import enrichment_state_policy as policy, file_collection
from yt_playlist.core import enrichment_selection_policy as selections, metadata_values
from yt_playlist.core import native_metadata_policy as native
from yt_playlist.core.activity import check_cancellable_work, WorkBudgetExceeded
from yt_playlist.core.worker_coordinator import finalize, finalizer
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.core.metadata_contract import Capture, clock
from yt_playlist.repos.metadata_observations import SubjectChanged
from yt_playlist.repos.metadata_runtime_files import MAX_BYTES
from yt_playlist.core.metadata_file_contract import describe
from yt_playlist.util.music_catalog import release_year

RECONCILE_BATCH = 64


class EnrichmentState:
    def __init__(self, repository, choices, files, enrichment, provider_order):
        self.repository, self.choices = repository, choices
        self.files = files
        self.enrichment, self.provider_order = enrichment, provider_order
        self.pending_expiry = False

    def subject_guard(self, entry_id, recording_id):
        return self.repository.subject_guard(entry_id, recording_id)

    @finalizer
    def finish_provider_job(self, entry_id, recording_id, provider):
        with self.subject_guard(entry_id, recording_id):
            self.repository.finish_provider_job(recording_id, provider)

    @finalizer
    def queue_provider_jobs(self, entry_id, recording_id, providers):
        with self.subject_guard(entry_id, recording_id):
            self.repository.queue_provider_jobs(recording_id, providers)

    def capture_provider_result(self, entry_id, provider, fields, *, run_id, now=None, genre_tags=()):
        inputs = self.repository.capture_inputs(entry_id)
        captured = selections.result_fields(provider, fields, run_id)
        for field, value in captured.items():
            metadata_values.prepare_value(field, value,
                unit=metadata_values.DEFAULT_UNIT.get(field) if value not in (None, '') else None)
        encoded = canonical(fields)
        if len(encoded) > MAX_BYTES - 4096:
            raise ValueError('Provider result exceeds its byte budget')
        return Capture(inputs['entry_id'], inputs['recording_id'], inputs['video_id'], provider, encoded, run_id, clock(now)), {}

    @finalizer
    def record_metadata_observations(self, entry_id, provider, observations, *, run_id, now=None, expected_recording_id=None):
        inputs = self.repository.capture_inputs(entry_id)
        if expected_recording_id is not None and expected_recording_id != inputs['recording_id']:
            raise SubjectChanged('Observation catalog subject changed during lookup')
        at = clock(now)
        _, groups = native.prepare(provider, observations, run_id, at, native=True)
        for (scope, entity), values in groups.items():
            self._record_native_source(inputs, provider, scope, entity, values, run_id, at)

    def _record_native_source(self, subject, provider, scope, entity, values, run_id, now):
        file_key = native.source_key(provider, scope, entity)
        with self.files.retained():
            inputs = self.repository.native_source_inputs(subject, provider, scope, entity)
            source = inputs['source']
            previous = self.files.read('native', (file_key,), source['revision'],
                **({'reference': inputs['file']} if inputs.get('file') else {})) if source else {}
            head = inputs['head']
            update = native.runtime_update(subject, provider, source, previous, head, values, run_id, now)
            if update is None:
                return
            record = None
            if update['revision'] is not None:
                record = describe('native', (file_key,), update['revision'], update['document'])
                record['file_id'] = self.repository.reserve_file(record)
            with self.files.write_reserved([record]) if record else nullcontext():
                with self.repository.state_transaction():
                    if self.repository.native_source_inputs(subject, provider, scope, entity) != inputs:
                        raise SubjectChanged('Native metadata source changed during file publication')
                    self.repository.store_native_source(subject, provider, scope, entity, update, run_id,
                        **({'file_record': record} if record else {}))

    def source_observation(self, entry_id, provider, scope, entity, field):
        """Read one retained provider fact without scanning the recording's history."""
        fact = self._source_fact(entry_id, provider, scope, entity, field)
        return fact['value'] if fact is not None else None

    def source_observation_fact(self, entry_id, provider, scope, entity, field):
        """Read one retained provider fact with its observation timestamp."""
        return self._source_fact(entry_id, provider, scope, entity, field)

    def genre_work(self, recording_id, reference):
        return self.repository.genre_work(recording_id, reference)

    def _source_fact(self, entry_id, provider, scope, entity, field):
        subject = self.repository.capture_inputs(entry_id)
        file_key = native.source_key(provider, scope, entity)
        with self.files.retained():
            inputs = self.repository.native_source_inputs(subject, provider, scope, entity)
            if inputs['source'] is None:
                return None
            document = self.files.read('native', (file_key,), inputs['source']['revision'],
                reference=inputs['file'])
            observation = document.get('observations', {}).get(field)
            if observation is None:
                return None
            origin = document.get('field_sources', {}).get(field, (None, document.get('at')))
            return {**observation, 'at': origin[1]}

    def youtube_year_candidate(self, entry_id):
        """Use the current source's release, never another edition of its recording.

        These are already retained facts. Conflict detection must not perform a
        YouTube request or turn upload/publication dates into release years.
        """
        subject = self.repository.youtube_year_subject(entry_id)
        if subject is None or not subject['video_id']:
            return None
        sources = [('release', subject['album_browse_id'])] if subject['album_browse_id'] else []
        sources.append(('item', subject['video_id']))
        for scope, entity in sources:
            fact = self._source_fact(entry_id, 'youtube', scope, entity, 'year')
            value = release_year(fact['value']) if fact is not None else None
            if value is not None:
                return {'provider': 'youtube', 'value': value, 'at': fact['at']}
        return None

    def metadata_observations(self, identity_key, *, after_id=0, limit=100):
        policy.observation_page_bounds(after_id, limit)
        with self.files.retained():
            inputs = self.repository.observation_inputs(identity_key, after_id=after_id, limit=limit)
            result, used = [], 0
            for row in inputs['rows']:
                data = self.files.read('native', (row['file_key'],), row['revision'],
                    **({'reference': row['file']} if row.get('file') else {}))
                for observation in policy.runtime_observations(row, data, after_id):
                    used += len(canonical({'value': observation['value'], 'provenance': observation['provenance']}))
                    if used > MAX_BYTES:
                        raise WorkBudgetExceeded('Native metadata page exceeds byte budget')
                    result.append(observation)
                    if len(result) == limit:
                        return result
            return result

    def integration_cooldown(self, provider):
        return self.repository.integration_cooldown(provider)

    @finalizer
    def defer_integration(self, provider, *, now, retry_after, error):
        with self.repository.state_transaction():
            result = policy.integration_retry(provider, self.repository.integration_cooldown(provider),
                                              now=now, retry_after=retry_after, error=error)
            self.repository.store_integration_cooldown(result)
        return result

    @finalizer
    def clear_integration_cooldown(self, provider, admitted_deadline):
        return self.repository.clear_integration_cooldown(provider, admitted_deadline)

    def release_check(self):
        return self.repository.release_check()

    @finalizer
    def schedule_release_check(self, deadline):
        self.repository.schedule_release_check(deadline)

    @finalizer
    def record_release_check(self, now, latest):
        self.repository.record_release_check(now, latest)

    @finalizer
    def record_enrichment_attempt(self, identity_key, provider, fields, *, retry=False, now=None,
                                  video_id=None, error='', retry_after=0, providers=(), run_id=None,
                                  delivery_id=None, genre_tags=()):
        at, retry_after = float(clock(now)), clock(retry_after)
        entry = delivery_id.entry if isinstance(delivery_id, Capture) else None
        inputs = self.repository.attempt_context(identity_key, provider, video_id, entry_id=entry)
        subject = inputs['subject']
        if subject is None:
            raise ValueError('Provider attempt needs a current catalog input')
        if delivery_id is None:
            delivery_id, _ = self.capture_provider_result(subject['entry_id'], provider, fields, run_id=run_id, now=at)
        with self.files.retained():
            current = self.repository.attempt_context(identity_key, provider, video_id, entry_id=subject['entry_id'])
            if current['subject'] != subject:
                raise SubjectChanged('Provider attempt catalog subject changed during lookup')
            selections.validate_capture(subject, provider, fields, delivery_id, run_id=run_id, complete=True)
            previous = current['previous']
            prior = self._attempt_alternatives(current, at)
            if policy.stale_attempt(previous, prior, delivery_id, run_id, at):
                return
            retained = selections.scoped_fields(subject, prior)
            result = policy.attempt_state(current['previous'], current['cycle'], fields, now=at, retry=retry,
                retry_after=retry_after, error=error, prior=retained, runtime=True)
            provider_id = current['provider_id']
            if provider_id is None:
                provider_id = self.repository.reserve_provider_identity(provider)
                current = {**current, 'provider_id': provider_id}
            retained_tags = (prior.get('genre_tags', ()) if retry and
                             current['previous'] is not None and
                             current['previous']['cycle'] == current['cycle'] else genre_tags)
            document = policy.attempt_document(subject, provider, result, run_id, error, retained_tags)
            history = policy.answer_history(prior, result['fields'])
            if history:
                document['history'] = history
            empty_retry = (retry and not result['fields'] and not retained_tags
                           and not history and current.get('file') is None)
            empty_miss = (not retry and result['status'] == 'no_match' and not result['fields']
                          and not retained_tags and not history and not error)
            if empty_retry or empty_miss:
                stored_result = {**result, 'error': error or ''} if retry else result
                with self.repository.state_transaction():
                    checked = self.repository.attempt_context(identity_key, provider, video_id,
                        entry_id=subject['entry_id'])
                    if checked != current:
                        raise SubjectChanged('Provider attempt changed during state update')
                    self.repository.store_attempt(current, provider, fields, stored_result, file_record=None)
            else:
                record = describe('alternatives', (subject['recording_id'], provider_id), at, document)
                record['file_id'] = self.repository.reserve_file(record)
                with self.files.write_reserved([record]):
                    with self.repository.state_transaction():
                        checked = self.repository.attempt_context(identity_key, provider, video_id,
                            entry_id=subject['entry_id'])
                        if checked != current:
                            raise SubjectChanged('Provider attempt changed during file publication')
                        self.repository.store_attempt(current, provider, fields, result, file_record=record)
        if not retry:
            self._complete_provider(subject['recording_id'], provider, fields, providers, at)

    def _attempt_alternatives(self, inputs, now):
        previous = inputs['previous']
        if previous is None or not policy.alternative_available({'provider_id': inputs['provider_id'], 'state': previous}, now):
            return {}
        return self.files.read('alternatives', (inputs['recording_id'], inputs['provider_id']), float(previous['at']), missing=True,
            **({'reference': inputs['file']} if inputs.get('file') else {})) or {}

    def _complete_provider(self, recording_id, provider, fields, providers, now):
        with self.files.retained():
            inputs = self.repository.completion_inputs(recording_id, provider)
            answers = {name: state['fields'].get('genre') for name, state in self._provider_states(inputs['states'], now).items()}
        answers[provider] = fields.get('genre')
        self.enrichment.refresh_genre(recording_id, answers, providers or self.provider_order(), now=now)
        self.repository.finish_provider_job(recording_id, provider)

    def enrichment_provider_state(self, recording_id, *, include_previous=False, entry_id=None):
        with self.files.retained():
            inputs = self.repository.provider_state_inputs(recording_id, include_previous=include_previous, entry_id=entry_id)
            return self._provider_states(inputs, clock(None))

    def _provider_states(self, inputs, now, *, video_id=None):
        result = {}
        for row in inputs['rows']:
            state = row['state']
            document = None
            has_file_ref = state['status'] != 'no_match' or 'file' not in row or row['file'] is not None
            if policy.alternative_available(row, now) and has_file_ref:
                document = self.files.read('alternatives', (state['recording_id'], row['provider_id']),
                    float(state['at']), missing=True, **({'reference': row['file']} if row.get('file') else {}))
            data = document or {}
            if video_id is not None and document is not None and data.get('input_video_id') != video_id:
                continue
            fields = selections.scoped_fields(inputs['subject'], data) if inputs['subject'] else data.get('fields', {})
            state = {**state, 'error': data.get('error', state.get('error', '')), 'run_id': data.get('run_id'),
                     **({'genre_tags': tuple(data['genre_tags'])} if 'genre_tags' in data else {})}
            result[state['provider']] = {**state, 'fields': fields,
                'evidence_available': document is not None or (
                    state['status'] == 'no_match' and 'file' in row and row['file'] is None),
                'unavailable_fields': tuple(field for field in data.get('fields', {}) if field not in fields)}
        return result

    def expire_provider_alternatives(self, now=None):
        now = clock(now)
        self.pending_expiry = False
        if self.repository.expiry_state() is None:
            return 0
        return self._expire_provider_alternatives(now)

    @finalizer
    def _expire_provider_alternatives(self, now):
        if self.repository.expiry_state() is None:
            return 0
        # Provider publication can pin these files while owning the writer.
        with self.repository.expiry_guard(), self.files.collecting() as acquired:
            if not acquired:
                self.pending_expiry = True
                return 0
            state = self.repository.expiry_state()
            # Current provider answers and unresolved offers are metadata
            # provenance. Only superseded revisions can be collected.
            removed = 0
            receipt_deadline = time.monotonic() + 0.5
            while True:
                unselected = self.repository.unselected_metadata_receipts(limit=256)
                if not isinstance(unselected, (list, tuple)) or not unselected:
                    break
                deleted_files, removable_ids = self.files.delete_expired_or_missing_reserved(
                    unselected, now - file_collection.ORPHAN_GRACE_SECONDS)
                removed += deleted_files
                if removable_ids:
                    self.repository.delete_metadata_receipts(removable_ids)
                if len(unselected) < 256 or not removable_ids:
                    break
                if time.monotonic() >= receipt_deadline:
                    self.pending_expiry = True
                    break
            if state['gc_after'] > now:
                return removed
            rows = self.repository.expiry_page(state['gc_cursor'], limit=128)
            for row in rows:
                for conflict in row['conflicts']:
                    removed += self._prune_conflict_revisions(conflict)
                for source in row['sources']:
                    owner, keep = (source['file_key'],), (source['revision'],)
                    identities = self.repository.retire_file_revisions('native', owner, keep)
                    removed += self.files.delete_reserved(identities)
                    self.repository.delete_metadata_receipts(identities)
                alt_ids = self.repository.retire_recording_alternatives(
                    row['recording_id'], row.get('alternatives', ()))
                if isinstance(alt_ids, (list, tuple)) and alt_ids:
                    removed += self.files.delete_reserved(alt_ids)
                    self.repository.delete_metadata_receipts(alt_ids)
            if rows:
                self.pending_expiry = True
            self.repository.store_expiry_cursor(rows[-1]['recording_id'] if rows else 0, 0 if rows else now + 3600)
            return removed

    def _prune_conflict_revisions(self, row):
        identity, revision = row['id'], row['revision']
        keep = (revision,)
        identities = self.repository.retire_file_revisions('conflicts', (identity,), keep)
        removed = self.files.delete_reserved(identities)
        self.repository.delete_metadata_receipts(identities)
        return removed

    def enrichment_cooldowns(self):
        return self.repository.enrichment_cooldowns()

    def enrichment_retry_status(self):
        row = self.repository.retry_status_inputs()
        return {'count': row['count'] if row else 0, 'retry_at': row['retry_at'] if row else None, 'error': row['error'] if row else ''}

    @finalizer
    def record_artwork_result(self, entry_id, release_ids, outcome, now):
        with self.repository.state_transaction():
            result = policy.artwork_retry(self.repository.artwork_state(entry_id), outcome, now)
            self.repository.store_artwork_result(entry_id, release_ids, result)

    def due_artwork_retries(self, now, limit=1):
        return self.repository.due_artwork_retries(now, limit=limit)

    def artwork_retry_status(self):
        return self.repository.artwork_retry_status()

    def reconcile_provider_configuration(self, configuration):
        if policy.configuration_changes(configuration, self.repository.configuration_inputs(configuration)):
            self._configure_providers(configuration)
        available = {provider: current for provider, current in configuration.items()
                     if current['status'] == 'available'}
        for provider, current in available.items():
            if not self.repository.provider_refresh_pending(provider):
                continue
            while self._advance_provider_refresh(provider, current):
                pass
        pages = self.repository.missing_provider_coverages(available, limit=RECONCILE_BATCH) if available else {}
        for provider, current in available.items():
            candidates = pages[provider]
            while candidates:
                check_cancellable_work()
                if not finalize(self.repository.admit_provider_coverage, provider, current, candidates):
                    break
                if len(candidates) < RECONCILE_BATCH:
                    break
                candidates = self.repository.missing_provider_coverage(
                    provider, after_id=candidates[-1], limit=RECONCILE_BATCH)

    @finalizer
    def _configure_providers(self, configuration):
        check_cancellable_work()
        if not policy.configuration_changes(configuration, self.repository.configuration_inputs(configuration)):
            return
        with self.repository.state_transaction():
            inputs = self.repository.configuration_inputs(configuration)
            changes = policy.configuration_changes(configuration, inputs)
            cutoff = int(clock(None) * 1_000_000) if inputs['runtime'] else inputs['last_attempt']
            self.repository.store_configuration_changes(changes, cutoff)

    @finalizer
    def _advance_provider_refresh(self, provider, current):
        check_cancellable_work()
        if not self.repository.provider_refresh_pending(provider):
            return False
        with self.repository.state_transaction():
            inputs = self.repository.refresh_inputs(provider, RECONCILE_BATCH)
            refresh = inputs['frontier']
            if inputs['configuration'] != current or refresh is None:
                return False
            if refresh['fingerprint'] != current['fingerprint']:
                raise RuntimeError('Provider refresh does not match its configuration')
            if not inputs['rows']:
                self.repository.clear_provider_refresh(provider)
                return False
            jobs = policy.refresh_page(inputs['rows'], refresh['cutoff'], runtime=inputs['runtime'])
            self.repository.store_refresh_page(provider, refresh, jobs, inputs['rows'][-1]['id'])
        return True

    def provider_refresh_pending(self, provider):
        return self.repository.provider_refresh_pending(provider)

    def enrichment_provider_jobs(self, recording_id):
        return self.repository.enrichment_provider_jobs(recording_id)

    @finalizer
    def queue_missing_ranked_genres(self, recording_id, saved, available, covered):
        """Recheck pre-rank genre answers when adding provider coverage to a recording."""
        missing = [name for name in available if name not in covered
                   and (prior := saved.get(name, {})).get('status') in ('found', 'no_match')
                   and (not prior.get('evidence_available', True)
                        or (prior['status'] == 'found' and 'genre_tags' not in prior
                            and (prior.get('fields', {}).get('genre') or not prior.get('fields'))))]
        self.repository.queue_provider_jobs(recording_id, missing)
        return missing

    def provider_coverage(self, recording_id):
        return {row['provider']: policy.coverage_status(row['configured'], row['status'], row['pending'])
                for row in self.repository.coverage_inputs(recording_id)}

    def enrichment_attempts(self, identity_key, video_id=None):
        with self.files.retained():
            inputs = self.repository.attempt_inputs(identity_key, video_id)
            return self._provider_states(inputs, clock(None), video_id=video_id)

    @finalizer
    def log_enrichment(self, track_id, run_id, provider, field, value, now=None, *, delivery_id=None):
        inputs, at = self.repository.capture_inputs(track_id), clock(now)
        selections.validate_capture(inputs, provider, {field: value}, delivery_id, run_id=run_id)
        scheme, identifiers = policy.identifiers(field, value, strict=False)
        self.repository.store_enrichment_log(inputs, run_id, provider, field, value, at, scope=policy.log_scope(field),
            scheme=scheme, identifiers=identifiers)
        return None
