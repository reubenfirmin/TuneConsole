"""SQL state for provider attempts, configuration, cooldowns and artwork retries."""
import json
from contextlib import contextmanager

from yt_playlist.repos import metadata_runtime
from yt_playlist.repos import metadata_observations
from yt_playlist.repos import catalog_keys as catalog
from yt_playlist.repos import metadata_native, vibe_model_queries
from yt_playlist.repos import provider_frontiers
from yt_playlist.repos.base import Repo, lookup_read, snapshot_read, synchronized
from yt_playlist.core.db_writes import atomic_write
from yt_playlist.repos.catalog_query import enrichment_tracks_sql
from yt_playlist.core.metadata_contract import EXPIRY
from yt_playlist.core.native_metadata_policy import source_key as native_source_key
from yt_playlist.repos import metadata_file_writes
from yt_playlist.repos.enrichment_sql import LASTFM_READY, QUEUE_PROVIDER, QUEUED_VALUES, SET_QUEUED
from yt_playlist.repos.recording_library import ENRICHMENT_SQL
from yt_playlist.core.sql import chunked, in_placeholders


# The shared maintained scope avoids rebuilding Collection album membership
# once for every candidate in every provider coverage scan.
_ENRICHMENT_SUBJECT = f'SELECT 1 FROM ({ENRICHMENT_SQL}) scope WHERE scope.recording_id=r.id'
_ENRICHMENT_ENTRY = f'SELECT 1 FROM ({ENRICHMENT_SQL}) scope WHERE scope.recording_id=e.recording_id'
_LOCAL_ABSENT_ARTWORK = (
    "e.source_type='local' AND e.local_present=1 AND e.effective_thumbnail IS NULL "
    "AND e.artwork_status='absent' AND COALESCE(e.artwork_error,'')=''"
)
_ENRICHMENT_SELECTED = enrichment_tracks_sql(
    'SELECT id,identity_key FROM recordings WHERE id IN (SELECT value FROM json_each(:ids))'
)
_RESULT_COLUMNS = 's.recording_id,s.provider,s.cycle,s.at,s.status,s.failures,s.retry_at,s.error,s.queued'
_WIKIDATA_STALE = ("s.provider='wikidata' AND s.status='no_match' AND EXISTS ("
    "SELECT 1 FROM recording_identifiers i WHERE i.recording_id=r.id AND i.scheme='musicbrainz' "
    "AND i.entity_type='recording' AND i.value=r.effective_mb_recording_id AND i.observed_at>s.at)")


class EnrichmentStateRepo(Repo):
    @synchronized
    def reserve_file(self, record):
        if self.conn.in_transaction:
            raise ValueError('Metadata file reservation requires its own transaction')
        with self.conn.atomic():
            return metadata_file_writes.reserve(self.conn, record)

    @contextmanager
    def state_transaction(self):
        with atomic_write(self._store):
            yield

    @contextmanager
    def subject_guard(self, entry_id, recording_id):
        """Publish a complete result/attempt before another thread can reassociate its entry.

        Provider requests run outside this scope. Nested repository operations
        share the serving lock; no network call may run while it is held.
        """
        with self._lock:
            subject = self.conn.execute('SELECT recording_id FROM track_sources WHERE id=?', (entry_id,)).fetchone()
            if subject is None or subject[0] != recording_id:
                raise metadata_observations.SubjectChanged('Enrichment catalog subject changed during lookup')
            yield

    @synchronized
    def capture_inputs(self, entry_id):
        row = self.conn.execute('SELECT recording_id,video_id FROM track_sources WHERE id=?', (entry_id,)).fetchone()
        if row is None:
            raise ValueError('Unknown provider result input')
        return {'entry_id': entry_id, **dict(row), 'attempts': False,
                'layout': 'runtime'}

    @synchronized
    def youtube_year_subject(self, entry_id):
        row = self.conn.execute('SELECT video_id,album_browse_id FROM track_sources WHERE id=?',
                                (entry_id,)).fetchone()
        return dict(row) if row else None

    @lookup_read
    def genre_work(self, recording_id, reference):
        from yt_playlist.repos.recording_work_references import genre_work
        return genre_work(self.conn, recording_id, reference)

    def _check_subject(self, inputs):
        current = self.conn.execute('SELECT recording_id,video_id FROM track_sources WHERE id=?',
                                    (inputs['entry_id'],)).fetchone()
        if current is None or tuple(current) != (inputs['recording_id'], inputs['video_id']):
            raise metadata_observations.SubjectChanged('Observation catalog subject changed during lookup')

    @synchronized
    def native_source_inputs(self, inputs, provider, scope, entity):
        self._check_subject(inputs)
        file_key = native_source_key(provider, scope, entity)
        source = self.conn.execute(
            'SELECT id,revision FROM rec_musical_sources WHERE provider=? AND scope=? AND entity_id=?',
            (provider, scope, entity),
        ).fetchone()
        head = metadata_native.runtime_head(self.conn, provider, scope, entity)
        return {'source': dict(source) if source else None, 'head': dict(head) if head else None,
                'file': metadata_file_writes.reference(self.conn, 'native', (file_key,), source['revision']) if source else None}

    @synchronized
    def store_native_source(self, inputs, provider, scope, entity, update, run_id, *, file_record=None):
        from yt_playlist.repos import musical_source_queue, content_work
        file_key = native_source_key(provider, scope, entity)
        with self.conn.atomic(join=True):
            self._check_subject(inputs)
            existing = self.conn.execute(
                'SELECT id FROM rec_musical_sources WHERE provider=? AND scope=? AND entity_id=?',
                (provider, scope, entity),
            ).fetchone()
            source_id = existing[0] if existing else None
            if update['revision'] is not None:
                if file_record is None:
                    raise ValueError('Native metadata source requires its reserved file')
                metadata_file_writes.complete(self.conn, file_record, kind='native', owner=(file_key,), revision=update['revision'])
                if source_id is None:
                    source_id = self.conn.execute(
                        'INSERT INTO rec_musical_sources(provider,scope,entity_id,revision) VALUES (?,?,?,?)',
                        (provider, scope, entity, update['revision']),
                    ).lastrowid
                else:
                    self.conn.execute('UPDATE rec_musical_sources SET revision=? WHERE id=?',
                                      (update['revision'], source_id))
                musical_source_queue.enqueue(self.conn, source_id, restart=True)
            if update['head'] is not None:
                if source_id is None:
                    source_id = self.conn.execute(
                        'SELECT id FROM rec_musical_sources WHERE provider=? AND scope=? AND entity_id=?',
                        (provider, scope, entity),
                    ).fetchone()[0]
                metadata_native.retain_runtime_head(self.conn, source_id, update['head'])
            if scope not in ('recording', 'artist', 'release') and source_id is not None:
                # Retain every native response for provenance, but only the
                # model scopes participate in musical-profile preparation.
                self.conn.execute('UPDATE rec_musical_sources SET pending_position=NULL,pending_cursor=NULL,'
                                  'last_queue_position=NULL WHERE id=?', (source_id,))
            if metadata_native.replace_links(self.conn, inputs['recording_id'], source_id, provider, scope, run_id):
                vibe_model_queries.evidence_changed(self.conn)
                content_work.for_recording(self.conn, inputs['recording_id'])

    @synchronized
    def observation_inputs(self, identity_key, *, after_id, limit):
        """One recording's evidence in bounded, restartable ID order."""
        key = catalog.resolve_key(self.conn, identity_key)
        rows = self.conn.execute('SELECT s.id AS cursor,s.provider,s.scope,s.entity_id,s.revision '
            'FROM rec_musical_sources s JOIN rec_musical_links l ON l.source_id=s.id '
            'JOIN recordings r ON r.id=l.recording_id WHERE r.identity_key=? AND s.id>=? '
            'ORDER BY s.id LIMIT ?', (key, after_id // (1 << 32), limit + 1))
        result = []
        for row in rows:
            item = dict(row)
            file_key = native_source_key(item['provider'], item['scope'], item['entity_id'])
            item['file_key'] = file_key
            item['file'] = metadata_file_writes.reference(self.conn, 'native', (file_key,), item['revision'])
            result.append(item)
        return {'layout': 'runtime', 'rows': result}

    @synchronized
    def integration_cooldown(self, provider):
        row = self.conn.execute('SELECT provider,cooldown_failures failures,cooldown_retry_at retry_at,cooldown_error error '
                                'FROM enrichment_provider_config WHERE provider=? AND cooldown_failures IS NOT NULL',
                                (provider,)).fetchone()
        return dict(row) if row else None

    @synchronized
    def store_integration_cooldown(self, result):
        with self.conn.atomic(join=True):
            self.conn.execute('INSERT INTO enrichment_provider_config(provider,cooldown_failures,cooldown_retry_at,cooldown_error) '
                              'VALUES (?,?,?,?) ON CONFLICT(provider) DO UPDATE SET cooldown_failures=excluded.cooldown_failures,'
                              'cooldown_retry_at=excluded.cooldown_retry_at,cooldown_error=excluded.cooldown_error',
                              tuple(result[key] for key in ('provider', 'failures', 'retry_at', 'error')))

    @synchronized
    def clear_integration_cooldown(self, provider, admitted_deadline):
        """A completed request cannot erase a newer outage from another process."""
        with self.conn:
            self.conn.execute('UPDATE enrichment_provider_config SET cooldown_failures=NULL,cooldown_retry_at=NULL,cooldown_error=NULL '
                              'WHERE provider=? AND cooldown_retry_at<=?',
                              (provider, admitted_deadline))

    @lookup_read
    def release_check(self):
        row = self.conn.execute('SELECT release_checked_at,release_check_after,latest_release '
                                "FROM enrichment_provider_config WHERE provider='github'").fetchone()
        return tuple(row) if row else (None, None, None)

    @synchronized
    def schedule_release_check(self, deadline):
        with self.conn.atomic():
            self.conn.execute("INSERT INTO enrichment_provider_config(provider,release_check_after) VALUES ('github',?) "
                'ON CONFLICT(provider) DO UPDATE SET release_check_after=excluded.release_check_after '
                'WHERE release_checked_at IS NULL AND release_check_after IS NULL AND latest_release IS NULL', (deadline,))

    @synchronized
    def record_release_check(self, now, latest):
        with self.conn.atomic():
            self.conn.execute('INSERT INTO enrichment_provider_config(provider,release_checked_at,latest_release) '
                "VALUES ('github',?,?) ON CONFLICT(provider) DO UPDATE SET release_checked_at=excluded.release_checked_at,"
                'latest_release=coalesce(excluded.latest_release,enrichment_provider_config.latest_release) '
                'WHERE release_checked_at IS NULL OR release_checked_at<=excluded.release_checked_at', (now, latest))

    @synchronized
    def attempt_context(self, identity_key, provider, video_id=None, *, entry_id=None):
        key = catalog.resolve_key(self.conn, identity_key, video_id)
        row = self.conn.execute('SELECT id,COALESCE(last_enriched_at,-1) cycle FROM recordings WHERE identity_key=?', (key,)).fetchone()
        if row is None:
            return {'layout': 'runtime', 'subject': None}
        entry = self.conn.execute('SELECT id AS entry_id,recording_id,video_id FROM track_sources WHERE recording_id=? '
            'AND (? IS NULL OR video_id=?) AND (? IS NULL OR id=?) ORDER BY id LIMIT 1',
            (row['id'], video_id, video_id, entry_id, entry_id)).fetchone()
        previous = self.conn.execute(f"SELECT {_RESULT_COLUMNS} FROM enrichment_provider_state s "
                                     "WHERE recording_id=? AND provider=? AND status<>'queued'",
                                     (row['id'], provider)).fetchone()
        provider_id = metadata_runtime.provider_id(self.conn, provider, create=False)
        return {'layout': 'runtime', 'subject': dict(entry) if entry else None, 'recording_id': row['id'],
                'cycle': row['cycle'], 'previous': dict(previous) if previous else None,
                'provider_id': provider_id,
                'file': metadata_file_writes.reference(self.conn, 'alternatives', (row['id'], provider_id),
                    float(previous['at'])) if previous and provider_id else None}

    @synchronized
    def reserve_provider_identity(self, provider):
        if self.conn.in_transaction:
            raise ValueError('Metadata provider reservation requires its own transaction')
        with self.conn.atomic():
            return metadata_runtime.provider_id(self.conn, provider)

    @synchronized
    def store_attempt(self, inputs, provider, fields, result, *, file_record=None):
        subject = inputs['subject']
        recording, cycle = inputs['recording_id'], inputs['cycle']
        with self.conn.atomic(join=True):
            self._check_subject(subject)
            if file_record is not None:
                metadata_file_writes.complete(self.conn, file_record, kind='alternatives',
                    owner=(recording, inputs['provider_id']), revision=result['at'])
            elif result['status'] not in ('retry', 'no_match') or result.get('fields'):
                raise ValueError('Provider attempt requires its reserved file')
            elif result['status'] == 'no_match' and inputs.get('provider_id') is not None:
                from yt_playlist.core.metadata_file_contract import owner_key
                self.conn.execute(
                    "UPDATE collection_file_writes SET selected=0 "
                    "WHERE kind='runtime-metadata' AND receipt_subkind='alternatives' "
                    "AND metadata_owner_key=? AND selected=1",
                    (owner_key('alternatives', (recording, inputs['provider_id'])),),
                )
            self.conn.execute('INSERT INTO enrichment_provider_state(recording_id,provider,cycle,at,status,failures,retry_at,error) '
                'VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(recording_id,provider) DO UPDATE SET '
                'cycle=excluded.cycle,at=excluded.at,status=excluded.status,failures=excluded.failures,'
                'retry_at=excluded.retry_at,error=excluded.error',
                (recording, provider, cycle, result['at'], result['status'], result['failures'], result['retry_at'], result['error']))
            self._save_outcome(recording, provider, fields, result)

    def _save_outcome(self, recording, provider, fields, result):
        # A retry does not replace a completed check. Keep these small facts
        # after the detailed alternative answer has passed its retention date.
        if result['status'] != 'retry':
            self.conn.execute(
                'INSERT INTO enrichment_provider_outcomes('
                'recording_id,provider,position,completed_at,found,offered_genre) '
                'SELECT ?,?,COALESCE(MAX(position),-1)+1,?,?,? '
                'FROM enrichment_provider_outcomes WHERE recording_id=? AND provider=?',
                (recording, provider, result['at'], int(result['status'] == 'found'),
                 fields.get('genre'), recording, provider),
            )

    @synchronized
    def completion_inputs(self, recording_id, provider):
        rows = self.conn.execute(f'SELECT {_RESULT_COLUMNS},p.metadata_provider_id provider_id FROM enrichment_provider_state s '
            'LEFT JOIN enrichment_provider_config p ON p.provider=s.provider '
            "WHERE s.recording_id=? AND s.status<>'retry' AND s.queued=0", (recording_id,))
        states = []
        for row in rows:
            state = dict(row)
            provider_id = state.pop('provider_id')
            states.append({'provider_id': provider_id, 'state': state,
                'file': metadata_file_writes.reference(self.conn, 'alternatives',
                    (recording_id, provider_id), float(state['at'])) if provider_id else None})
        return {'states': {'runtime': True, 'subject': None, 'rows': states}}

    @synchronized
    def finish_provider_job(self, recording_id, provider):
        with self.conn.atomic():
            args = (recording_id, provider)
            latest = self.conn.execute(
                'SELECT completed_at,found FROM enrichment_provider_outcomes '
                'WHERE recording_id=? AND provider=? ORDER BY position DESC LIMIT 1',
                args,
            ).fetchone()
            if latest is None:
                self.conn.execute(
                    "DELETE FROM enrichment_provider_state WHERE recording_id=? AND provider=? AND status='queued'",
                    args,
                )
            else:
                self.conn.execute(
                    'UPDATE enrichment_provider_state SET status=?,at=? '
                    "WHERE recording_id=? AND provider=? AND status='queued'",
                    ('found' if latest[1] else 'no_match', latest[0], recording_id, provider),
                )
            self.conn.execute('UPDATE enrichment_provider_state SET queued=0 WHERE recording_id=? AND provider=? AND queued=1', args)

    @synchronized
    def provider_state_inputs(self, recording_id, *, include_previous=False, entry_id=None):
        rows = [dict(row) for row in self.conn.execute(f'SELECT {_RESULT_COLUMNS},p.metadata_provider_id provider_id '
            'FROM enrichment_provider_state s JOIN recordings r ON r.id=s.recording_id '
            'LEFT JOIN enrichment_provider_config p ON p.provider=s.provider '
            "WHERE s.recording_id=? AND s.status<>'queued' AND (? OR s.cycle=COALESCE(r.last_enriched_at,-1))"
            f' AND NOT ({_WIKIDATA_STALE})',
            (recording_id, include_previous))]
        subject = None
        if entry_id is not None and rows:
            recording, video = metadata_runtime.subject(self.conn, entry_id)
            subject = {'entry_id': entry_id, 'recording_id': recording, 'video_id': video}
        result = []
        for row in rows:
            provider_id = row.pop('provider_id')
            result.append({'provider_id': provider_id, 'state': row,
                'file': metadata_file_writes.reference(self.conn, 'alternatives',
                    (recording_id, provider_id), float(row['at'])) if provider_id else None})
        return {'runtime': True, 'subject': subject, 'rows': result}

    def expiry_guard(self):
        """Keep writer ownership across the expiry slice and its separate commits."""
        return self._lock

    @snapshot_read
    def expiry_state(self):
        from yt_playlist.repos import worker_documents
        return dict(worker_documents.read_document(self.conn, EXPIRY))

    @synchronized
    def expiry_page(self, cursor, *, limit):
        recordings = [row[0] for row in self.conn.execute(
            'SELECT id FROM recordings WHERE id>? ORDER BY id LIMIT ?', (cursor, limit)).fetchall()]
        if not recordings:
            return []
        conflicts_by_rec = {rid: [] for rid in recordings}
        seen_conflicts = {rid: set() for rid in recordings}
        sources_by_rec = {rid: [] for rid in recordings}
        alternatives_by_rec = {rid: [] for rid in recordings}
        all_conflicts = []
        for batch in chunked(recordings):
            marks = in_placeholders(batch)
            entry_to_rec = dict(self.conn.execute(
                f'SELECT id,recording_id FROM track_sources WHERE recording_id IN ({marks})', batch))
            for row in self.conn.execute(
                    f'SELECT {metadata_runtime.CONFLICT_COLUMNS} FROM metadata_conflicts '
                    f'WHERE runtime_id IS NOT NULL AND recording_id IN ({marks})', batch):
                conflict = dict(row)
                rid = conflict['recording_id']
                if conflict['id'] not in seen_conflicts[rid]:
                    seen_conflicts[rid].add(conflict['id'])
                    conflicts_by_rec[rid].append(conflict)
                    all_conflicts.append(conflict)
            if entry_to_rec:
                entry_ids = list(entry_to_rec)
                for ebatch in chunked(entry_ids):
                    emarks = in_placeholders(ebatch)
                    for row in self.conn.execute(
                            f'SELECT {metadata_runtime.CONFLICT_COLUMNS} FROM metadata_conflicts '
                            f'WHERE runtime_id IS NOT NULL AND entry_id IN ({emarks})', ebatch):
                        conflict = dict(row)
                        rid = entry_to_rec[conflict['entry_id']]
                        if conflict['id'] not in seen_conflicts[rid]:
                            seen_conflicts[rid].add(conflict['id'])
                            conflicts_by_rec[rid].append(conflict)
                            all_conflicts.append(conflict)
            for row in self.conn.execute(
                    'SELECT l.recording_id,s.provider,s.scope,s.entity_id,s.revision FROM rec_musical_sources s '
                    f'JOIN rec_musical_links l ON l.source_id=s.id WHERE l.recording_id IN ({marks})',
                    batch):
                sources_by_rec[row['recording_id']].append({
                    'file_key': native_source_key(row['provider'], row['scope'], row['entity_id']),
                    'revision': row['revision'],
                })
            for rid, provider_id, at in self.conn.execute(
                    'SELECT s.recording_id,p.metadata_provider_id,s.at FROM enrichment_provider_state s '
                    'JOIN enrichment_provider_config p ON p.provider=s.provider '
                    f"WHERE s.recording_id IN ({marks}) AND s.status<>'queued' "
                    'AND p.metadata_provider_id IS NOT NULL', batch):
                alternatives_by_rec[rid].append((provider_id, float(at)))
        if all_conflicts:
            refs = metadata_file_writes.references(
                self.conn, 'conflicts', [((c['id'],), c['revision']) for c in all_conflicts])
            for conflict in all_conflicts:
                conflict['file'] = refs[((conflict['id'],), conflict['revision'])]
        return [{'recording_id': rid, 'conflicts': conflicts_by_rec[rid],
                 'sources': sources_by_rec[rid], 'alternatives': alternatives_by_rec[rid]}
                for rid in recordings]

    @synchronized
    def store_expiry_cursor(self, cursor, after):
        from yt_playlist.repos import worker_documents
        with self.conn.atomic():
            state = dict(worker_documents.read_document(self.conn, EXPIRY))
            state.update(gc_cursor=cursor, gc_after=metadata_runtime.clock(after))
            worker_documents.write_document(self.conn, EXPIRY, state)

    @synchronized
    def retire_file_revisions(self, kind, owner, keep, *, limit=128):
        from yt_playlist.core.metadata_file_contract import owner_key, revision_key
        if kind not in ('native', 'conflicts') or not keep:
            raise ValueError('Metadata revision collection requires a current revision')
        with self.conn.atomic():
            # Seek this owner's selected revisions instead of walking the file journal.
            identities = [row[0] for row in self.conn.execute(
                'SELECT file_address FROM collection_file_writes INDEXED BY ix_collection_selected_metadata '
                "WHERE kind='runtime-metadata' "
                'AND receipt_subkind=? AND metadata_owner_key=? AND selected=1 '
                f'AND owner_revision NOT IN ({in_placeholders(keep)}) ORDER BY file_address LIMIT ?',
                (kind, owner_key(kind, owner), *(revision_key(revision) for revision in keep), limit))]
            self.conn.executemany("UPDATE collection_file_writes SET selected=0 WHERE kind='runtime-metadata' "
                                  'AND file_address=?', [(identity,) for identity in identities])
            return identities

    @synchronized
    def retire_recording_alternatives(self, recording_id, keep_pairs, *, limit=256):
        from yt_playlist.core.metadata_file_contract import owner_key, revision_key
        keep = {(owner_key('alternatives', (recording_id, provider_id)), revision_key(at))
                for provider_id, at in keep_pairs}
        with self.conn.atomic():
            rows = self.conn.execute(
                'SELECT file_address,metadata_owner_key,owner_revision FROM collection_file_writes '
                "INDEXED BY ix_collection_metadata_subject WHERE kind='runtime-metadata' "
                "AND receipt_subkind='alternatives' AND subject_id=? AND selected=1 ORDER BY file_address",
                (recording_id,)).fetchall()
            identities = [row[0] for row in rows if (row[1], row[2]) not in keep][:limit]
            if identities:
                self.conn.executemany("UPDATE collection_file_writes SET selected=0 WHERE kind='runtime-metadata' "
                                      'AND file_address=?', [(identity,) for identity in identities])
            return identities

    @synchronized
    def delete_metadata_receipts(self, identities):
        if not identities:
            return 0
        with self.conn.atomic():
            return metadata_file_writes.delete_unselected(self.conn, identities)

    @snapshot_read
    def unselected_metadata_receipts(self, *, limit=256):
        return [row[0] for row in self.conn.execute(
            "SELECT file_address FROM collection_file_writes WHERE kind='runtime-metadata' "
            "AND selected=0 AND file_status='ready' ORDER BY file_address LIMIT ?", (limit,))]

    @synchronized
    def enrichment_cooldowns(self):
        return {r["provider"]: dict(r) for r in self.conn.execute(
            'SELECT provider,cooldown_failures failures,cooldown_retry_at retry_at,cooldown_error error '
            'FROM enrichment_provider_config WHERE cooldown_failures IS NOT NULL')}

    @snapshot_read
    def retry_status_inputs(self):
        tracks = enrichment_tracks_sql('SELECT r.id,r.identity_key')
        row = self.conn.execute(
            "SELECT COUNT(*) OVER () AS count,s.error,"
            "MAX(s.retry_at,COALESCE(cfg.cooldown_retry_at,0),COALESCE(auth.cooldown_retry_at,0)) retry_at "
            "FROM enrichment_provider_state s JOIN recordings r ON r.id=s.recording_id "
            "LEFT JOIN enrichment_provider_config cfg ON cfg.provider=s.provider "
            "LEFT JOIN enrichment_provider_config auth ON auth.provider=s.provider || ':auth' "
            "WHERE s.status='retry' AND s.cycle=COALESCE(r.last_enriched_at,-1) "
            f"AND EXISTS ({_ENRICHMENT_SUBJECT}) "
            "AND (cfg.status IS NULL OR cfg.status='available') "
            f"AND (s.provider<>'lastfm' OR EXISTS (SELECT 1 FROM ({tracks}) t WHERE {LASTFM_READY})) "
            "ORDER BY retry_at,s.at LIMIT 1").fetchone()
        return dict(row) if row else None

    @synchronized
    def artwork_state(self, entry_id):
        previous = self.conn.execute("SELECT artwork_failures AS failures, artwork_status AS status FROM track_sources "
                                     "WHERE id=? AND artwork_status IS NOT NULL",
                                     (entry_id,)).fetchone()
        return dict(previous) if previous else None

    @synchronized
    def store_artwork_result(self, entry_id, release_ids, result):
        with self.conn.atomic(join=True):
            updated = self.conn.execute(
                'UPDATE track_sources SET artwork_status=?,artwork_failures=?,'
                'artwork_retry_at=?,artwork_error=? WHERE id=?',
                (*(result[key] for key in ('status', 'failures', 'retry_at', 'error')), entry_id),
            )
            self.conn.execute('DELETE FROM track_source_artwork_releases WHERE entry_id=?', (entry_id,))
            if updated.rowcount and release_ids:
                cleaned = [str(rid).strip() for rid in release_ids if str(rid).strip()]
                if cleaned:
                    self.conn.executemany(
                        'INSERT INTO track_source_artwork_releases(entry_id,position,release_id) VALUES (?,?,?)',
                        [(entry_id, pos, rid) for pos, rid in enumerate(cleaned)],
                    )

    @synchronized
    def due_artwork_retries(self, now, limit=1):
        rows = self.conn.execute(
            'SELECT id AS entry_id,source_type,artwork_status AS status,artwork_failures AS failures,'
            'artwork_retry_at AS retry_at,artwork_error AS error '
            f"FROM track_sources e WHERE ((artwork_status='retry' AND artwork_retry_at<=?) "
            f"OR ({_LOCAL_ABSENT_ARTWORK})) AND EXISTS ({_ENRICHMENT_ENTRY}) "
            "ORDER BY (artwork_status<>'retry'),artwork_retry_at,id LIMIT ?",
            (now, limit),
        ).fetchall()
        if not rows:
            return []
        entry_ids = [row['entry_id'] for row in rows]
        marks = in_placeholders(entry_ids)
        releases_by_entry = {eid: [] for eid in entry_ids}
        for eid, release_id in self.conn.execute(
            f'SELECT entry_id,release_id FROM track_source_artwork_releases WHERE entry_id IN ({marks}) ORDER BY entry_id,position',
            entry_ids,
        ):
            releases_by_entry[eid].append(release_id)
        return [{**dict(row), 'release_ids': releases_by_entry[row['entry_id']]} for row in rows]

    @synchronized
    def artwork_retry_status(self):
        row = self.conn.execute(
            'SELECT COUNT(*) count,'
            "MIN(CASE WHEN artwork_status='retry' THEN artwork_retry_at ELSE 0 END) retry_at "
            f"FROM track_sources e WHERE (artwork_status='retry' OR ({_LOCAL_ABSENT_ARTWORK})) AND "
            f"EXISTS ({_ENRICHMENT_ENTRY})").fetchone()
        return dict(row)

    def _provider_matches(self, provider, current):
        row = self.conn.execute('SELECT fingerprint,status FROM enrichment_provider_config WHERE provider=?',
                                (provider,)).fetchone()
        return row is not None and tuple(row) == (current['fingerprint'], current['status'])

    @snapshot_read
    def configuration_inputs(self, providers):
        return {'runtime': True,
                'configuration': {row['provider']: {'fingerprint': row['fingerprint'], 'status': row['status']}
                                  for row in self.conn.execute('SELECT provider,fingerprint,status FROM enrichment_provider_config WHERE status IS NOT NULL')},
                'frontiers': {provider: provider_frontiers.read(self.conn, provider) for provider in providers}}

    @synchronized
    def store_configuration_changes(self, changes, cutoff):
        with self.conn.atomic(join=True):
            for change in changes:
                provider, current = change['provider'], change['current']
                if change['replace']:
                    self.conn.execute("INSERT INTO enrichment_provider_config(provider,fingerprint,status) VALUES (?,?,?) "
                                      "ON CONFLICT(provider) DO UPDATE SET fingerprint=excluded.fingerprint,status=excluded.status",
                                      (provider,current["fingerprint"],current["status"]))
                    self.conn.execute('UPDATE enrichment_provider_config SET cooldown_failures=NULL,cooldown_retry_at=NULL,cooldown_error=NULL '
                                      'WHERE provider=?', (f'{provider}:auth',))
                if change['clear']:
                    provider_frontiers.clear(self.conn, provider)
                if change['restart']:
                    self.conn.execute('UPDATE enrichment_provider_config SET cooldown_failures=NULL,cooldown_retry_at=NULL,cooldown_error=NULL '
                                      'WHERE provider IN (?,?)', (provider, f'{provider}:auth'))
                    self.conn.execute("UPDATE enrichment_provider_state SET retry_at=0,failures=0 WHERE provider=? AND status='retry'",
                                      (provider,))
                    provider_frontiers.start(self.conn, provider, cutoff, current['fingerprint'])

    @synchronized
    def refresh_inputs(self, provider, limit):
        refresh = provider_frontiers.read(self.conn, provider)
        configuration = self.conn.execute('SELECT fingerprint,status FROM enrichment_provider_config WHERE provider=? '
                                          'AND status IS NOT NULL', (provider,)).fetchone()
        rows = []
        if refresh is not None:
            rows = [dict(row) for row in self.conn.execute("SELECT r.id,r.first_enriched_at,s.at,s.status"
                " FROM recordings r "
                "LEFT JOIN enrichment_provider_state s ON s.recording_id=r.id AND s.provider=:provider AND s.status<>'queued' "
                'WHERE r.id>:cursor ORDER BY r.id LIMIT :limit', dict(provider=provider, cursor=refresh['cursor'], limit=limit))]
        return {'frontier': refresh, 'configuration': dict(configuration) if configuration else None, 'runtime': True, 'rows': rows}

    @synchronized
    def clear_provider_refresh(self, provider):
        with self.conn.atomic(join=True):
            provider_frontiers.clear(self.conn, provider)

    @synchronized
    def store_refresh_page(self, provider, refresh, jobs, cursor):
        with self.conn.atomic(join=True):
            # A refresh adds pending work while the previous answer remains
            # visible. The new result replaces its operational state on finish.
            self.conn.executemany(QUEUE_PROVIDER + 'VALUES (?,?' + QUEUED_VALUES + ')' + SET_QUEUED,
                                  [(identity, provider) for identity in jobs])
            provider_frontiers.advance(self.conn, provider, refresh, cursor)

    @snapshot_read
    def provider_refresh_pending(self, provider):
        return provider_frontiers.read(self.conn,provider) is not None

    @snapshot_read
    def missing_provider_coverages(self, providers, *, limit):
        # Share one bounded private reader for the usual unchanged-provider
        # poll instead of reopening the database once for every provider.
        return {provider: self.missing_provider_coverage(provider, after_id=0, limit=limit)
                for provider in providers}

    @snapshot_read
    def missing_provider_coverage(self, provider, *, after_id, limit):
        # Wikidata has no answer to cache until the recording has its MusicBrainz ID.
        ready = " AND r.effective_mb_recording_id IS NOT NULL AND r.effective_mb_recording_id<>''" if provider == 'wikidata' else ''
        prior = '' if provider == 'wikidata' else (" AND EXISTS (SELECT 1 FROM enrichment_provider_state s "
                                                  "WHERE s.recording_id=r.id AND s.status<>'queued')")
        return [row[0] for row in self.conn.execute(
            'SELECT r.id FROM recordings r '
            'WHERE r.id>? AND r.first_enriched_at IS NOT NULL' + prior + ' '
            'AND NOT EXISTS (SELECT 1 FROM enrichment_provider_state s WHERE s.recording_id=r.id '
            f"AND s.provider=? AND (s.queued=1 OR (s.status<>'retry' AND NOT ({_WIKIDATA_STALE})))) "
            f'AND EXISTS ({_ENRICHMENT_SUBJECT})' + ready + ' ORDER BY r.id LIMIT ?',
            (after_id, provider, limit))]

    @synchronized
    def admit_provider_coverage(self, provider, current, candidates):
        with self.conn.atomic():
            if not self._provider_matches(provider, current):
                return False
            ready = " AND r.effective_mb_recording_id IS NOT NULL AND r.effective_mb_recording_id<>''" if provider == 'wikidata' else ''
            prior = '' if provider == 'wikidata' else (" AND EXISTS (SELECT 1 FROM enrichment_provider_state s "
                "WHERE s.recording_id=t.recording_id AND s.status<>'queued')")
            self.conn.execute(QUEUE_PROVIDER + 'SELECT t.recording_id,:provider' + QUEUED_VALUES +
                f' FROM ({_ENRICHMENT_SELECTED}) t JOIN recordings r ON r.id=t.recording_id '
                'WHERE t.first_enriched_at IS NOT NULL' + prior + ready + ' AND NOT EXISTS '
                '(SELECT 1 FROM enrichment_provider_state s WHERE s.recording_id=t.recording_id '
                f"AND s.provider=:provider AND (s.queued=1 OR (s.status<>'retry' AND NOT ({_WIKIDATA_STALE}))))" +
                SET_QUEUED,
                dict(ids=json.dumps(candidates), provider=provider))
        return True

    @synchronized
    def enrichment_provider_jobs(self, recording_id):
        return [r[0] for r in self.conn.execute(
            "SELECT s.provider FROM enrichment_provider_state s JOIN enrichment_provider_config c "
            "ON c.provider=s.provider WHERE s.recording_id=? AND s.queued=1 AND c.status='available'", (recording_id,))]

    @synchronized
    def queue_provider_jobs(self, recording_id, providers):
        if not providers:
            return
        with self.conn.atomic(join=True):
            self.conn.executemany(QUEUE_PROVIDER + 'VALUES (?,?' + QUEUED_VALUES + ')' + SET_QUEUED,
                                  [(recording_id, provider) for provider in providers])

    @synchronized
    def coverage_inputs(self, recording_id):
        return [dict(row) for row in self.conn.execute("SELECT c.provider,c.status configured,NULLIF(s.status,'queued') status,COALESCE(s.queued,0) pending "
            'FROM enrichment_provider_config c LEFT JOIN enrichment_provider_state s ON s.provider=c.provider AND s.recording_id=? '
            'WHERE c.status IS NOT NULL', (recording_id,))]

    @synchronized
    def attempt_inputs(self, identity_key, video_id=None):
        key = catalog.resolve_key(self.conn,identity_key,video_id)
        recording = self.conn.execute('SELECT id FROM recordings WHERE identity_key=?', (key,)).fetchone()
        if recording is None:
            return {'runtime': True, 'subject': None, 'rows': []}
        return self.provider_state_inputs(recording[0], include_previous=True)

    @synchronized
    def store_enrichment_log(self, inputs, run_id, provider, field, value, at, *, scope, scheme, identifiers):
        from yt_playlist.repos import content_work
        entry, recording, video = inputs['entry_id'], inputs['recording_id'], inputs['video_id']
        with self.conn.atomic():
            current = self.conn.execute('SELECT recording_id,video_id FROM track_sources WHERE id=?', (entry,)).fetchone()
            if current is None or tuple(current) != (recording, video):
                raise metadata_observations.SubjectChanged('Enrichment catalog subject changed during lookup')
            changed = False
            for identifier in identifiers:
                changed |= bool(self.conn.execute("INSERT INTO recording_identifiers(recording_id,scheme,entity_type,value,source,input_video_id,status,observed_at,delivery_key) "
                    "SELECT ?,?,'recording',?,?,?,'candidate',?,? WHERE NOT EXISTS (SELECT 1 FROM recording_identifiers "
                    "WHERE recording_id=? AND scheme=? AND entity_type='recording' AND value=? AND source=? AND input_video_id IS ?)",
                    (recording, scheme, identifier, provider, video, at, run_id,
                     recording, scheme, identifier, provider, video)).rowcount)
            if changed and provider == scheme == 'musicbrainz':
                content_work.for_recording(self.conn, recording)
