"""SettingsRepo: small key/value app settings (e.g. the Last.fm API key)."""
from yt_playlist.repos.base import Repo, synchronized, lookup_read, snapshot_read
from yt_playlist.core.db_revisions import setting_reads
from yt_playlist.repos import collection_file_writes, recommendation_file_writes
from yt_playlist.repos import content_preparation_state, experiment_decision_state, recommendation_setting_outputs
from yt_playlist.repos import (
    spotify_job_state, spotify_records,
    sync_state,
    workflow_settings,
)
from yt_playlist.repos import album_tuning_state
from yt_playlist.repos import taste_control_state
from yt_playlist.repos import model_selection_heads
from yt_playlist.repos import worker_documents
from yt_playlist.repos import local_document_state
from yt_playlist.repos.worker_settings import require_plain_setting_key


def _sync_put(conn, values):
    for key, value in values.items():
        sync_state.set_stamp(conn, key, value)


_DOCUMENT_OWNERS = (
    (worker_documents.KEYS, worker_documents.get, worker_documents.read_document, worker_documents.put),
    (album_tuning_state.KEYS, album_tuning_state.get, album_tuning_state.read_document, album_tuning_state.put),
    (model_selection_heads.KEYS, model_selection_heads.get, model_selection_heads.get, model_selection_heads.put),
    (experiment_decision_state.KEYS, experiment_decision_state.get, experiment_decision_state.read_document, experiment_decision_state.put),
    (local_document_state.KEYS, local_document_state.get, local_document_state.read_document, local_document_state.put),
    (content_preparation_state.KEYS, content_preparation_state.get, content_preparation_state.read_checkpoint, content_preparation_state.put),
    (sync_state.STAMPS.keys(), sync_state.stamp, sync_state.stamp, _sync_put),
)


def _owner_for(key):
    for keys, getter, doc_getter, putter in _DOCUMENT_OWNERS:
        if key in keys:
            return getter, doc_getter, putter
    return None, None, None


class SettingsRepo(Repo):
    @synchronized
    def reserve_output_file(self, key, integrity):
        with self.conn.atomic():
            return recommendation_file_writes.reserve(self.conn, recommendation_setting_outputs.OWNERS[key], key, '', integrity)

    @synchronized
    def reserve_file(self, kind, owner, integrity):
        with self.conn.atomic():
            return collection_file_writes.reserve(self.conn, kind, owner, integrity)

    @snapshot_read
    def taste_document(self, key):
        return taste_control_state.document(self.conn, key)

    @snapshot_read
    def import_job_document(self):
        row = spotify_job_state.current(self.conn)
        return dict(row) if row else None

    @snapshot_read
    def import_job_status(self):
        row = spotify_job_state.current(self.conn)
        return {key: row[key] for key in ('status', 'dismissed')} if row else None

    @snapshot_read
    def import_job_facts(self, account):
        return spotify_job_state.capture(self.conn, account)

    @snapshot_read
    def output_document(self, key):
        return recommendation_setting_outputs.reference(self.conn, key)

    @synchronized
    def replace_keys(self, keys, values):
        """Replace a captured set of ordinary taste parameter rows."""
        with self.conn.atomic():
            for key in values:
                require_plain_setting_key(key)
            self.conn.executemany('DELETE FROM settings WHERE key=?', [(key,) for key in keys])
            self.conn.executemany('INSERT INTO settings(key,value) VALUES (?,?)', values.items())

    def _publish_owned(self,values,outputs=None,import_job=None,controls=None,workflow_records=None,file_writes=()):
        for identity, kind, owner, reference in file_writes:
            collection_file_writes.complete(self.conn, identity, kind, owner, reference)
        selected = values.keys() & recommendation_setting_outputs.KEYS
        if selected:
            if outputs is None or set(outputs[0]) != selected:
                raise ValueError('Saved settings require prepared output and file references')
            prepared, durable, identities = outputs
            if set(identities) != set(durable):
                raise ValueError('Saved outputs require their pending SQL identities')
            for key, identity in identities.items():
                recommendation_file_writes.complete(self.conn, identity, recommendation_setting_outputs.OWNERS[key],
                                                     key, '', durable[key])
            recommendation_setting_outputs.register(self.conn, prepared, durable)
            values = {key: value for key, value in values.items() if key not in selected}
        workflows = {key:value for key,value in values.items() if workflow_settings.owns(key)}
        if workflows:
            if workflow_records is None:
                raise ValueError('Workflow settings require prepared state and file references')
            from yt_playlist.repos.setting_workflows import register
            register(self.conn, workflow_records)
            values = {key:value for key,value in values.items() if key not in workflows}
        if spotify_job_state.KEY in values:
            if import_job is None:
                raise ValueError('Import jobs require prepared state and a file reference')
            prepared, reference = import_job
            if prepared is None:
                spotify_job_state.clear(self.conn)
            else:
                spotify_job_state.register(self.conn, prepared, reference)
                collection_file_writes.complete(self.conn, prepared['file_id'], 'spotify-import',
                                                prepared['identity'], reference)
            values = {key: value for key, value in values.items() if key != spotify_job_state.KEY}
        selected = values.keys() & taste_control_state.KEYS
        if selected:
            if controls is None or set(controls) != selected:
                raise ValueError('Taste controls require prepared state and file references')
            for key, (value, reference) in controls.items():
                taste_control_state.register(self.conn, key, value, reference)
            values = {key: value for key, value in values.items() if key not in selected}
        for keys, _getter, _doc_getter, putter in _DOCUMENT_OWNERS:
            selected = {key: value for key, value in values.items() if key in keys}
            if selected:
                putter(self.conn, selected)
                values = {key: value for key, value in values.items() if key not in selected}
        return values

    @lookup_read
    def prefix_documents(self, prefix):
        """Capture a namespace and its native owners in one SQL read."""
        pattern = prefix.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
        values = dict(self.conn.execute(
            "SELECT key,value FROM settings WHERE key LIKE ? ESCAPE '!'", (pattern,)))
        from yt_playlist.repos.setting_workflows import keys
        return values, keys(self.conn, prefix)

    @synchronized
    def set_values(self, values, *, outputs=None, import_job=None, controls=None, workflow_records=None, file_writes=()):
        """Save related settings together, so workers cannot observe half a form."""
        with self.conn.atomic():
            values = self._publish_owned(values, outputs, import_job, controls, workflow_records, file_writes)
            for key in values:
                require_plain_setting_key(key)
            self.conn.executemany('INSERT INTO settings(key,value) VALUES (?,?) '
                'ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                [(key, value or '') for key, value in values.items()])

    @synchronized
    def publish_values(self, values, *, outputs=None, import_job=None, controls=None, workflow_records=None, file_writes=()):
        """Persist supplied serialized settings in this repository's write."""
        with self.conn.atomic(join=True):
            values = self._publish_owned(values, outputs, import_job, controls, workflow_records, file_writes)
            for key in values:
                require_plain_setting_key(key)
            self.conn.executemany('INSERT INTO settings(key,value) VALUES (?,?) '
                'ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE value IS NOT excluded.value',
                values.items())

    @lookup_read
    def get_setting(self, key, default=None):
        with setting_reads(self._store, (key,)):
            return self._get_setting(key, default)

    @lookup_read
    def get_settings(self, keys):
        names = tuple(dict.fromkeys(keys))
        if not names:
            return {}
        with setting_reads(self._store, names):
            result = {}
            plain = []
            for key in names:
                getter, _doc_getter, _putter = _owner_for(key)
                if getter is not None:
                    result[key] = getter(self.conn, key, None)
                else:
                    plain.append(key)
            if plain:
                marks = ','.join('?' for _ in plain)
                rows = dict(self.conn.execute(
                    f"SELECT key, value FROM settings WHERE key IN ({marks})", plain).fetchall())
                for key in plain:
                    result[key] = rows.get(key)
            return result

    def _get_setting(self, key, default):
        getter, _doc_getter, _putter = _owner_for(key)
        if getter is not None:
            return getter(self.conn, key, default)
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row is not None else default

    @lookup_read
    def get_document(self, key, default=None):
        with setting_reads(self._store, (key,)):
            _getter, doc_getter, _putter = _owner_for(key)
            if doc_getter is not None:
                return doc_getter(self.conn, key, default)
            return default

    @synchronized
    def set_document(self, key, value) -> None:
        _, _, putter = _owner_for(key)
        if putter is not None:
            with self.conn.atomic(join=True):
                putter(self.conn, {key: value})
            return
        raise ValueError(f'Unknown document setting {key!r}')

    @synchronized
    def set_setting(self, key, value) -> None:
        _, _, putter = _owner_for(key)
        if putter is not None:
            with self.conn.atomic(join=True):
                putter(self.conn, {key: value})
            return
        require_plain_setting_key(key)
        self.conn.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) "
                          "DO UPDATE SET value=excluded.value WHERE value IS NOT excluded.value",
                          (key, value or ""))
        self.conn.commit()

    @synchronized
    def delete_setting(self, key) -> None:
        _, _, putter = _owner_for(key)
        if putter is not None:
            with self.conn.atomic(join=True):
                putter(self.conn, {key: None})
            return
        with self.conn.atomic(join=True):
            self.conn.execute("DELETE FROM settings WHERE key=?", (key,))

    @synchronized
    def update_spotify_import_header(self, prepared):
        """Keep the existing export and report files when only the status changes."""
        with self.conn.atomic():
            row = spotify_job_state.current(self.conn)
            if row is None or row['revision'] != prepared['value'].get(spotify_job_state.TOKEN):
                raise ValueError('Spotify import job was replaced or updated')
            reference = tuple(row[key] for key in spotify_records.REFERENCE)
            return spotify_job_state.register(self.conn, prepared, reference)

    @synchronized
    def save_spotify_import_job(self, prepared, reference):
        with self.conn.atomic():
            revision = spotify_job_state.register(self.conn, prepared, reference)
            collection_file_writes.complete(self.conn, prepared['file_id'], 'spotify-import',
                                            prepared['identity'], reference)
            return revision

    @snapshot_read
    def workflow_documents(self, kind, account):
        from yt_playlist.repos.setting_workflows import documents
        return documents(self.conn, kind, account)

    @snapshot_read
    def workflow_write_facts(self, kind, account, target):
        return workflow_settings.write_facts(self.conn, kind, account, target)

    @synchronized
    def save_workflows(self, plans):
        from yt_playlist.repos.setting_workflows import register
        with self.conn.atomic():
            return register(self.conn, plans)
