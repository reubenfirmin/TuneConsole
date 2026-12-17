"""Application settings workflows with explicit SQL and file collaborators."""
from contextlib import ExitStack
import json

from yt_playlist.repos import recommendation_setting_outputs as outputs
from yt_playlist.repos import spotify_job_state
from yt_playlist.repos import taste_control_state
from yt_playlist.repos import workflow_settings
from yt_playlist.controllers.workflow_settings import WorkflowSettings
from yt_playlist.core.worker_coordinator import finalize, finalizer
from yt_playlist.providers.enrichment_policy import SETTING_KEYS as ENRICHMENT_SETTINGS

FILE_SETTINGS = outputs.KEYS | taste_control_state.KEYS | {spotify_job_state.KEY}

class Settings:
    def __init__(self, repository, files, recovery, *, onboarding_configuration=None):
        self.repository, self.files = repository, files
        self.recovery = recovery
        self.onboarding_configuration = onboarding_configuration
        self.workflows = WorkflowSettings(repository, recovery)

    def get_setting(self, key, default=None):
        if workflow_settings.owns(key):
            return self.workflows.get(key, default)
        if key in taste_control_state.KEYS:
            with self.recovery.retained():
                document = self.repository.taste_document(key)
                if document is None:
                    return default
                row = document['header']
                reference = tuple(row[field] for field in ('recovery_filename', 'recovery_digest', 'recovery_bytes'))
                kind = 'taste-checkpoint' if key == taste_control_state.CHECKPOINT else 'taste-comparison'
                opaque = self.recovery.read(reference, kind=kind, owner=1)
                return taste_control_state.restore(key, document, opaque)
        if key == spotify_job_state.KEY:
            job = self._load_job()
            return json.dumps(job) if job is not None else default
        if key in outputs.KEYS:
            with self.files.retained():
                reference = self.repository.output_document(key)
                if reference is None:
                    return default
                try:
                    return self.files.read(reference, surface=key, chunk_key='')
                except (OSError, ValueError):
                    return default
        return self.repository.get_setting(key, default)

    def get_document(self, key, default=None):
        return self.repository.get_document(key, default)

    def get_settings(self, keys):
        names = tuple(keys)
        if any(workflow_settings.owns(key) or key in FILE_SETTINGS for key in names):
            return {key: self.get_setting(key) for key in names}
        return self.repository.get_settings(names)

    def _write(self, values, writer):
        selected = {key: raw for key, raw in values.items() if key in outputs.KEYS}
        import_job = spotify_job_state.KEY in values
        controls = {key: raw for key, raw in values.items() if key in taste_control_state.KEYS}
        workflows = {key: raw for key, raw in values.items() if workflow_settings.owns(key)}
        if not (selected or import_job or controls or workflows):
            return finalize(writer, values)
        prepared = {key: outputs.prepare_record(key, raw) if raw else None for key, raw in selected.items()}
        raw_job = values.get(spotify_job_state.KEY)
        job = self._prepare_job(json.loads(raw_job)) if raw_job else None
        taste = {key: taste_control_state.prepare(key, raw) for key, raw in controls.items()}
        with ExitStack() as stack:
            arguments = {}
            file_writes = []
            if workflows:
                stack.enter_context(self.recovery.retained())
                arguments['workflow_records'] = self.workflows.prepare_values(workflows)
            if selected:
                stack.enter_context(self.files.retained())
                durable, output_ids = {}, {}
                for key, output in prepared.items():
                    if output is None:
                        continue
                    integrity = self.files.describe(output['encoded'])
                    identity = finalize(self.repository.reserve_output_file, key, integrity)
                    durable[key] = self.files.publish_reserved(identity, output['encoded'], expected=integrity)
                    output_ids[key] = identity
                arguments['outputs'] = prepared, durable, output_ids
            if import_job:
                stack.enter_context(self.recovery.retained())
                arguments['import_job'] = job, self._publish_job(job) if job is not None else None
            if controls:
                stack.enter_context(self.recovery.retained())
                arguments['controls'] = {key: (value, self._publish_recovery(kind, 1, opaque, file_writes) if value is not None else None)
                                         for key, (value, kind, opaque) in taste.items()}
            if file_writes:
                arguments['file_writes'] = file_writes
            return finalize(writer, values, **arguments)

    def _publish_recovery(self, kind, owner, value, file_writes):
        integrity = self.recovery.describe(kind, owner, value)
        file_id = finalize(self.repository.reserve_file, kind, owner, integrity)
        reference = self.recovery.publish_reserved(file_id, kind, owner, value, expected=integrity)
        file_writes.append((file_id, kind, owner, reference))
        return reference

    def set_values(self, values):
        result = self._write(values, self.repository.set_values)
        self._onboarding(values)
        return result

    def _onboarding(self, values):
        if self.onboarding_configuration is not None and set(values).intersection({
                'lastfm_api_key', 'deepseek_api_key', 'deepseek_daily_limit',
                'home_format', 'takeout_imported_at', 'last_sync_at', *ENRICHMENT_SETTINGS}):
            self.onboarding_configuration()

    def publish_values(self, values):
        return self._write(values, self.repository.publish_values)

    def set_setting(self, key, value):
        if key in FILE_SETTINGS or workflow_settings.owns(key):
            return self.set_values({key: value})
        result = finalize(self.repository.set_setting, key, value)
        self._onboarding({key: value})
        return result

    def set_document(self, key, value):
        result = finalize(self.repository.set_document, key, value)
        self._onboarding({key: value})
        return result

    def delete_setting(self, key):
        if key in FILE_SETTINGS or workflow_settings.owns(key):
            return self.set_values({key: None})
        result = finalize(self.repository.delete_setting, key)
        self._onboarding({key: None})
        return result

    def get_settings_with_prefix(self, prefix):
        with self.files.retained(), self.recovery.retained():
            values, workflow_keys = self.repository.prefix_documents(prefix)
            values.update((key, self.workflows.get(key)) for key in workflow_keys)
            return values

    @finalizer
    def replace_keys(self, keys, values):
        return self.repository.replace_keys(keys, values)

    def spotify_import_job(self):
        return self._load_job(token=True)

    def spotify_import_id(self):
        return self.repository.import_job_document()['id']

    def spotify_import_status(self):
        return self.repository.import_job_status()

    def spotify_import_header(self):
        row = self.repository.import_job_document()
        return spotify_job_state.restore(row, {}, token=True) if row else None

    def save_spotify_import_header(self, job):
        return self.repository.update_spotify_import_header(self._prepare_job(job))

    def save_spotify_import_job(self, job):
        prepared = self._prepare_job(job)
        with self.recovery.retained():
            reference = self._publish_job(prepared)
            return finalize(self.repository.save_spotify_import_job, prepared, reference)

    def _prepare_job(self, job):
        account = job.get('account_id') if isinstance(job, dict) else None
        return spotify_job_state.prepare(job, self.repository.import_job_facts(account))

    def _publish_job(self, prepared):
        job = prepared['value']
        value = {key: job[key] for key in spotify_job_state.OPAQUE if key in job}
        integrity = self.recovery.describe('spotify-import', prepared['identity'], value)
        prepared['file_id'] = finalize(self.repository.reserve_file, 'spotify-import', prepared['identity'], integrity)
        return self.recovery.publish_reserved(prepared['file_id'], 'spotify-import', prepared['identity'], value,
                                               expected=integrity)

    def _load_job(self, *, token=False):
        with self.recovery.retained():
            row = self.repository.import_job_document()
            if row is None:
                return None
            reference = tuple(row[key] for key in ('recovery_filename', 'recovery_digest', 'recovery_bytes'))
            value = self.recovery.read(reference, kind='spotify-import', owner=row['id'])
            return spotify_job_state.restore(row, value, token=token)

    def spotify_transfer_receipts(self, account_id):
        return self.workflows.receipts(account_id, token=True)

    @finalizer
    def save_spotify_transfer(self, account_id, fingerprint, value):
        return self.workflows.save_transfer(account_id, fingerprint, value)
