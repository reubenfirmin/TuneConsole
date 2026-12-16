"""Disposable musical profiles and durable, bounded source dependency work."""
from contextlib import ExitStack
from yt_playlist.repos import runtime_metadata_choices
import json

from yt_playlist.repos import metadata_native
from yt_playlist.repos import content_work, vibe_model_queries
from yt_playlist.repos import metadata_runtime
from yt_playlist.repos import musical_source_queue
from yt_playlist.repos import prepared_inputs
from yt_playlist.core.db_revisions import column_group_reads, keyed_reads
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.core.metadata_file_contract import owner_key
from yt_playlist.core.native_metadata_policy import source_key as native_source_key
from yt_playlist.repos.base import Repo, lookup_read, synchronized, snapshot_read
from yt_playlist.repos import profile_file_references, profile_file_writes
from yt_playlist.repos.recording_library import RECORDINGS_SQL
from yt_playlist.repos.vibe_predictions import _served_fit_tuples
from yt_playlist.core.sql import chunked, in_placeholders

MAX_MASKED_SOURCE_LINKS = 4096
_PREPARED_LIBRARY = f'''WITH library AS ({RECORDINGS_SQL}), subjects AS MATERIALIZED (
    SELECT l.recording_id,l.identity_key FROM library l
    JOIN prepared_recording_inputs p ON p.recording_id=l.recording_id WHERE p.library_present=1)
'''


def _stale_targets(conn, version, limit):
    result = []
    # Two index ranges avoid scanning a current corpus on every idle tick.
    for table, key in (('rec_musical_sources', 'id'), ('recordings', 'identity_key')):
        values = []
        for operator in ('<', '>'):
            values.extend(r[0] for r in conn.execute(
                f'SELECT {key} FROM {table} WHERE musical_profile_version{operator}? LIMIT ?',
                (version, limit - len(values))))
        result.append(values)
    return tuple(result)


class MusicalProfilesRepo(Repo):
    @lookup_read
    def stale(self, version, limit=32):
        return _stale_targets(self.conn, version, limit)

    @synchronized
    def queue_stale(self, version, limit=32):
        sources, keys = _stale_targets(self.conn, version, limit)
        if not sources and not keys:
            return
        with self.conn.atomic():
            for source_id in sources:
                musical_source_queue.enqueue(self.conn, source_id)
            content_work.enqueue(self.conn, keys, bump=False)

    @lookup_read
    def pending(self):
        row = self.conn.execute('SELECT id FROM rec_musical_sources WHERE pending_position IS NOT NULL '
                                'ORDER BY pending_position LIMIT 1').fetchone()
        return row[0] if row else None

    @snapshot_read
    def source_dependencies(self, source_id):
        """Bound a source publication to its current immutable metadata references."""
        dependencies = {
            ('rec_musical_sources', f'key:{source_id}'),
            ('rec_musical_links', f'key:source:{source_id}'),
        }
        reference = metadata_native.source_reference(self.conn, source_id)
        if reference['key'] is not None:
            dependencies.add(('collection_file_writes', 'key:' + owner_key('native', (reference['key'],))))
        return dependencies, ('runtime', reference['revision'], reference.get('file'))

    @snapshot_read
    def source_facts(self, source_id, limit=32, max_bytes=256 * 1024, *, observation_ids=None):
        with ExitStack() as guards:
            guards.enter_context(keyed_reads(self._store, 'rec_musical_sources', [source_id]))
            guards.enter_context(keyed_reads(self._store, 'rec_musical_links', [source_id], column='source_id'))
            source = self.conn.execute('SELECT provider,scope,entity_id,revision,pending_cursor,pending_position '
                                      'FROM rec_musical_sources WHERE id=? AND pending_position IS NOT NULL',
                                      (source_id,)).fetchone()
            if not source:
                return None
            if observation_ids is not None:
                reference = metadata_native.source_reference(self.conn, source_id, store=self._store)
                current = ('runtime', reference['revision'], reference.get('file'))
                # References may change between dependency selection and reader
                # pinning. Retry with their new scope rather than reading outside it.
                if current != observation_ids:
                    return None
            reference = metadata_native.source_reference(self.conn, source_id, max_bytes, store=self._store)
            ids = [r[0] for r in self.conn.execute('SELECT recording_id FROM rec_musical_links '
                'WHERE source_id=? AND recording_id>? ORDER BY recording_id LIMIT ?',
                (source_id, source['pending_cursor'], limit))]
            return ({'provider': source['provider'], 'scope': source['scope'], 'entity_id': source['entity_id'],
                     'reference': reference}, tuple(source[3:]), ids)

    @synchronized
    def publish_source(self, source_id, pending, ids, now, limit, *, reference):
        with self.conn.atomic():
            current = self.conn.execute('SELECT provider,scope,entity_id,revision,pending_cursor,pending_position,'
                                        'musical_profile_version,musical_profile_digest FROM rec_musical_sources '
                                        'WHERE id=? AND pending_position IS NOT NULL', (source_id,)).fetchone()
            if current is None or tuple(current[3:6]) != pending:
                raise ValueError('Stale musical-source publication')
            profile_key, owner, publication, size, version, digest, file_id, _ = reference
            if (profile_key, owner) != (source_id, native_source_key(*current[:3])):
                raise ValueError('Musical-profile owner changed')
            profile_file_writes.complete(self.conn, 'source', [reference])
            for rid in ids:
                content_work.for_recording(self.conn, rid)
            if len(ids) == limit:
                position, cursor = musical_source_queue.NEXT_POSITION, ids[-1]
                last_position = position
            else:
                position, cursor = 'NULL', None
                last_position = 'last_queue_position'
            self.conn.execute(f'''UPDATE rec_musical_sources SET musical_profile_version=?,musical_profile_digest=?,
                musical_profile_prepared_at=?,musical_profile_publication=?,musical_profile_size=?,
                musical_profile_file_id=?,pending_position={position},last_queue_position={last_position},
                pending_cursor=? WHERE id=?''',
                (version, digest, now, publication, size, file_id, cursor, source_id))
            if tuple(current[6:]) != (version, digest):
                vibe_model_queries.evidence_changed(self.conn)

    @synchronized
    def rotate(self, source_id):
        with self.conn.atomic():
            position = musical_source_queue.NEXT_POSITION
            self.conn.execute(f'UPDATE rec_musical_sources SET pending_position={position},last_queue_position={position} '
                              'WHERE id=? AND pending_position IS NOT NULL', (source_id,))

    @snapshot_read
    def recording_facts(self, keys, *, source_scopes=None, max_sources=64, max_link_scan=MAX_MASKED_SOURCE_LINKS):
        """Bound sources; an evaluation mask precedes slots and file-byte charges.

        Masked admission inspects at most 4096 link identities per recording,
        failing closed above that bound rather than truncating allowed inputs.
        Ordinary preparation keeps its existing first-64/all-source semantics.
        """
        result = {}
        with ExitStack() as guards:
            guards.enter_context(keyed_reads(self._store, 'recordings', keys))
            unique_keys = list(dict.fromkeys(keys))
            ids = {}
            for batch in chunked(unique_keys):
                marks = in_placeholders(batch)
                ids.update(self.conn.execute(
                    f'SELECT identity_key,id FROM recordings WHERE identity_key IN ({marks})', batch))
            present_rids = list(dict.fromkeys(ids.values()))
            entries_by_rid = {rid: [] for rid in present_rids}
            choices_by_entry = {}
            if present_rids:
                guards.enter_context(keyed_reads(self._store, 'rec_musical_links', present_rids))
                guards.enter_context(keyed_reads(self._store, 'track_sources', present_rids))
                all_entries = []
                for batch in chunked(present_rids):
                    marks = in_placeholders(batch)
                    for rid, entry_id in self.conn.execute(
                            f'SELECT recording_id,id FROM track_sources WHERE recording_id IN ({marks})', batch):
                        entries_by_rid[rid].append(entry_id)
                        all_entries.append(entry_id)
                if all_entries:
                    guards.enter_context(keyed_reads(self._store, 'track_sources', all_entries))
                    field_expr = metadata_runtime.field_expression('c')
                    val_expr = metadata_runtime.value_expression('c')
                    for batch in chunked(all_entries):
                        marks = in_placeholders(batch)
                        for entry_id, field, value in self.conn.execute(
                                f'SELECT c.entry_id,{field_expr},json_quote({val_expr}) '
                                f'FROM {runtime_metadata_choices.VIEW} c '
                                f'WHERE c.entry_id IN ({marks}) AND c.kind<>0 AND c.field<>3', batch):
                            choices_by_entry.setdefault(entry_id, []).append((field, value))
            links_by_key = {}
            limit = max_sources + 1 if source_scopes is None else max_link_scan + 1
            for key in keys:
                rid = ids.get(key)
                if rid is None:
                    result[key] = ([], {}, False)
                    continue
                links = [r[0] for r in self.conn.execute('SELECT l.source_id FROM rec_musical_links l '
                    'JOIN rec_musical_sources s ON s.id=l.source_id '
                    "WHERE l.recording_id=? AND s.scope IN ('recording','artist','release') "
                    'ORDER BY s.provider,s.scope,s.entity_id LIMIT ?',
                    (rid, limit))]
                if source_scopes is not None and len(links) > max_link_scan:
                    raise WorkBudgetExceeded('Masked recording source links exceed bounded admission')
                links_by_key[key] = links
            if source_scopes is not None:
                all_links = list(dict.fromkeys(link for links in links_by_key.values() for link in links))
                allowed = set()
                for batch in chunked(all_links, 64):
                    with keyed_reads(self._store, 'rec_musical_sources', batch):
                        allowed.update(row[0] for row in self.conn.execute(
                            'SELECT id,scope FROM rec_musical_sources WHERE id IN ('
                            + in_placeholders(batch) + ')', batch) if row[1] in source_scopes)
                for key, links in links_by_key.items():
                    links_by_key[key] = [link for link in links if link in allowed][:max_sources + 1]
            needed_sources = list(dict.fromkeys(
                link for links in links_by_key.values() for link in links[:max_sources]))
            by_key = {}
            if needed_sources:
                with keyed_reads(self._store, 'rec_musical_sources', needed_sources):
                    for batch in chunked(needed_sources):
                        by_key.update((row[0], row) for row in profile_file_references.reference_rows(
                            self.conn, 'source', batch))
            for key, links in links_by_key.items():
                rid = ids[key]
                references = [by_key[link] for link in links[:max_sources] if link in by_key]
                choices = {}
                for entry_id in entries_by_rid.get(rid, ()):
                    for field, value in choices_by_entry.get(entry_id, ()):
                        choices.setdefault(field, set()).add(value)
                result[key] = (references, choices, len(links) > max_sources)
        return result

    @snapshot_read
    def library_recording_facts(self, *, max_sources=64):
        """Read the grooming corpus's sources and corrections in bulk.

        Admit links in source-key order before testing profile availability,
        just like recording_facts: an unprepared source still occupies a slot.
        Separate link and correction relations avoid multiplying their rows.
        """
        result, counts = {}, {}
        rows = self.conn.execute(_PREPARED_LIBRARY + '''
            SELECT r.identity_key,l.source_id,s.provider,s.scope,s.entity_id,
                s.musical_profile_version,s.musical_profile_digest,
                s.musical_profile_publication,s.musical_profile_size,s.musical_profile_file_id
            FROM subjects r LEFT JOIN rec_musical_links l ON l.recording_id=r.recording_id
                AND EXISTS(SELECT 1 FROM rec_musical_sources active WHERE active.id=l.source_id
                           AND active.scope IN ('recording','artist','release'))
            LEFT JOIN rec_musical_sources s ON s.id=l.source_id
            ORDER BY r.identity_key,s.provider,s.scope,s.entity_id''')
        for key, source_id, provider, scope, entity_id, version, digest, publication, size, file_id in rows:
            references, choices, truncated = result.setdefault(key, ([], {}, False))
            if source_id is None:
                continue
            count = counts[key] = counts.get(key, 0) + 1
            if count > max_sources:
                result[key] = references, choices, True
            elif version is not None:
                references.append((source_id, '', version, digest,
                                   native_source_key(provider, scope, entity_id), (publication, file_id), size))

        rows = self.conn.execute(_PREPARED_LIBRARY + '''
            SELECT r.identity_key,''' + metadata_runtime.field_expression('c') + ''',
                CASE c.kind WHEN 4 THEN c.number_value WHEN 5 THEN g.name ELSE c.text_value END
            FROM subjects r JOIN track_sources s ON s.recording_id=r.recording_id
            JOIN ''' + runtime_metadata_choices.VIEW + ''' c ON c.entry_id=s.id
            LEFT JOIN genre_catalog original ON original.key=c.genre_key
            LEFT JOIN genre_catalog g ON g.key=COALESCE(original.redirect_key,c.genre_key)
            WHERE c.kind<>0 AND c.field<>3''')
        for key, field, value in rows:
            result[key][1].setdefault(field, set()).add(json.dumps(value))
        return result

    @synchronized
    def publish_recordings(self, rows, now, *, references=()):
        with self.conn.atomic():
            changed = False
            prepared = {reference[0]: reference for reference in references}
            publishing_files = []
            clear_keys = []
            unchanged_checks = []
            unchanged_digests = []
            for key, payload, version, digest in rows:
                if payload is None:
                    clear_keys.append(key)
                elif key in prepared:
                    reference = prepared[key]
                    _, recording, publication, size, file_version, file_digest = reference[:6]
                    if (file_version, file_digest) != (version, digest):
                        raise ValueError('Stale musical-profile publication')
                    cursor = self.conn.execute('''UPDATE recordings SET musical_profile_version=?,
                        musical_profile_digest=?,musical_profile_prepared_at=?,musical_profile_publication=?,
                        musical_profile_size=?,musical_profile_file_id=? WHERE id=? AND identity_key=?
                        AND (musical_profile_version IS NOT ? OR musical_profile_digest IS NOT ?)''',
                        (version, digest, now, publication, size, reference[6], recording, key, version, digest))
                    if cursor.rowcount:
                        publishing_files.append(reference)
                        changed = True
                    else:
                        unchanged_checks.append((recording, key))
                else:
                    unchanged_digests.append((key, version, digest))
            if unchanged_digests:
                check_keys = list(dict.fromkeys(key for key, _, _ in unchanged_digests))
                current = {}
                for batch in chunked(check_keys):
                    marks = in_placeholders(batch)
                    for key, cur_v, cur_d in self.conn.execute(
                            f'SELECT identity_key,musical_profile_version,musical_profile_digest '
                            f'FROM recordings WHERE identity_key IN ({marks})', batch):
                        current[key] = (cur_v, cur_d)
                for key, version, digest in unchanged_digests:
                    if key not in current:
                        raise ValueError('Musical-profile owner changed')
                    if current[key] != (version, digest):
                        raise KeyError(key)
            if clear_keys:
                unique_clear = list(dict.fromkeys(clear_keys))
                for batch in chunked(unique_clear):
                    marks = in_placeholders(batch)
                    cursor = self.conn.execute(
                        'UPDATE recordings SET musical_profile_version=NULL,'
                        'musical_profile_digest=NULL,musical_profile_prepared_at=NULL,'
                        'musical_profile_publication=NULL,musical_profile_size=NULL,'
                        f'musical_profile_file_id=NULL WHERE identity_key IN ({marks}) '
                        'AND musical_profile_version IS NOT NULL', batch)
                    changed = changed or cursor.rowcount > 0
            if unchanged_checks:
                check_ids = list(dict.fromkeys(recording for recording, _ in unchanged_checks))
                owners = {}
                for batch in chunked(check_ids):
                    marks = in_placeholders(batch)
                    owners.update(self.conn.execute(
                        f'SELECT id,identity_key FROM recordings WHERE id IN ({marks})', batch))
                for recording, key in unchanged_checks:
                    if owners.get(recording) != key:
                        raise ValueError('Musical-profile owner changed')
            profile_file_writes.complete(self.conn, 'recording', publishing_files)
            prepared_inputs.publish_changes(self.conn, group=changed)
        return changed

    @synchronized
    def assert_idle(self):
        if self.conn.in_transaction:
            raise RuntimeError('Musical-profile files must be prepared outside a transaction')

    @lookup_read
    def publication_owners(self, kind, keys):
        return {key: profile_file_references.identity(self.conn, kind, key) for key in keys}

    @snapshot_read
    def recording_publication_state(self, keys):
        unique = list(dict.fromkeys(keys))
        if not unique:
            return {}
        state = {}
        with keyed_reads(self._store, 'recordings', unique):
            for batch in chunked(unique):
                marks = in_placeholders(batch)
                for key, rid, version, digest in self.conn.execute(
                        f'SELECT identity_key,id,musical_profile_version,musical_profile_digest '
                        f'FROM recordings WHERE identity_key IN ({marks})', batch):
                    state[key] = (rid, version, digest)
        if len(state) != len(unique):
            raise ValueError('Unknown recording profile owner')
        return {key: state[key] for key in keys}

    @synchronized
    def reserve_files(self, records):
        if not records:
            return []
        with self.conn.atomic():
            return profile_file_writes.reserve(self.conn, records)

    @lookup_read
    def file_required(self, kind, reference):
        if kind not in profile_file_references.KINDS:
            raise ValueError('Invalid profile kind')
        table = 'recordings' if kind == 'recording' else 'rec_musical_sources'
        return self.conn.execute(f'SELECT 1 FROM {table} WHERE musical_profile_file_id=? LIMIT 1',
                                 (reference,)).fetchone() is not None

    @synchronized
    def delete_unreferenced_receipts(self, identities):
        ids = [int(identity) for identity in dict.fromkeys(identities) if type(identity) is int and identity > 0]
        if not ids:
            return 0
        removed = 0
        with self.conn.atomic():
            for batch in chunked(ids):
                marks = in_placeholders(batch)
                removed += self.conn.execute(
                    f"DELETE FROM collection_file_writes WHERE kind='profile' AND file_address IN ({marks}) "
                    'AND NOT EXISTS(SELECT 1 FROM recordings WHERE musical_profile_file_id=collection_file_writes.file_address) '
                    'AND NOT EXISTS(SELECT 1 FROM rec_musical_sources WHERE musical_profile_file_id=collection_file_writes.file_address)',
                    batch).rowcount
        return removed

    @snapshot_read
    def readiness_rows(self, keys):
        """Read the current ranking and support for the prepared candidates."""
        keys = list(dict.fromkeys(keys))
        if not keys:
            return []
        recordings = []
        with keyed_reads(self._store, 'recordings', keys):
            for batch in chunked(keys):
                qs = in_placeholders(batch)
                recordings.extend(self.conn.execute(
                    'SELECT id,identity_key,musical_profile_version,musical_profile_digest '
                    f'FROM recordings WHERE identity_key IN ({qs})', batch).fetchall())
            if not recordings:
                return []
            ids = [row[0] for row in recordings]
            fits_by_id = {}
            with keyed_reads(self._store, 'recording_vibes', ids):
                for fit in _served_fit_tuples(self.conn, ids, full_columns=False):
                    fits_by_id.setdefault(fit[0], []).append(fit)
        recordings.sort(key=lambda row: row[1])
        rows = []
        for rid, identity_key, version, digest in recordings:
            fits = fits_by_id.get(rid)
            if not fits:
                rows.append((identity_key, version, digest, None, None, None, None))
                continue
            if len(fits) > 1:
                fits.sort(key=lambda fit: fit[1])
            for _, vibe, score, support, source in fits:
                rows.append((identity_key, version, digest, vibe, score, support, source))
        return rows

    @snapshot_read
    def profile_references(self, keys):
        with keyed_reads(self._store, 'recordings', keys):
            return profile_file_references.reference_rows(self.conn, 'recording', keys)

    @snapshot_read
    def provenance_references(self, key, digests, *, limit=16):
        if not digests:
            return []
        qs = in_placeholders(digests)
        rows = self.conn.execute(
            'SELECT p.id '
            'FROM recordings r JOIN rec_musical_links l ON l.recording_id=r.id '
            'JOIN rec_musical_sources p ON p.id=l.source_id '
            f'WHERE r.identity_key=? AND p.musical_profile_digest IN ({qs}) '
            'ORDER BY p.provider,p.scope,p.entity_id LIMIT ?',
            (key, *digests, limit + 1)).fetchall()
        references = {row[0]: row for row in profile_file_references.reference_rows(
            self.conn, 'source', [row[0] for row in rows])}
        return [references[source_id] for source_id, in rows]

    @snapshot_read
    def sparse_pack_heads(self, kind, *, min_rows=8, limit=128):
        if kind not in profile_file_references.KINDS:
            raise ValueError('Invalid profile kind')
        table = 'recordings' if kind == 'recording' else 'rec_musical_sources'
        sparse_packs = [
            row[0] for row in self.conn.execute(
                f'SELECT musical_profile_file_id FROM {table} '
                'WHERE musical_profile_file_id IS NOT NULL AND musical_profile_version IS NOT NULL '
                'GROUP BY musical_profile_file_id HAVING count(*)<? '
                'ORDER BY musical_profile_file_id LIMIT ?',
                (min_rows, limit),
            )
        ]
        if not sparse_packs:
            return [], 0
        marks = in_placeholders(sparse_packs)
        if kind == 'recording':
            keys = [
                row[0] for row in self.conn.execute(
                    f'SELECT identity_key FROM recordings WHERE musical_profile_file_id IN ({marks}) '
                    'ORDER BY musical_profile_publication, id LIMIT ?',
                    (*sparse_packs, limit),
                )
            ]
        else:
            keys = [
                row[0] for row in self.conn.execute(
                    f'SELECT id FROM rec_musical_sources WHERE musical_profile_file_id IN ({marks}) '
                    'ORDER BY musical_profile_publication, id LIMIT ?',
                    (*sparse_packs, limit),
                )
            ]
        return profile_file_references.reference_rows(self.conn, kind, keys), len(sparse_packs)

    @synchronized
    def commit_coalesced_pack(self, kind, references):
        if not references:
            return 0
        if kind not in profile_file_references.KINDS:
            raise ValueError('Invalid profile kind')
        table = 'recordings' if kind == 'recording' else 'rec_musical_sources'
        committed = []
        with self.conn.atomic():
            for ref in references:
                _key, owner, publication, _size, version, digest, file_id, _pack_size = ref
                changed = self.conn.execute(
                    f'UPDATE {table} SET musical_profile_publication=?, musical_profile_file_id=? '
                    'WHERE id=? AND musical_profile_version=? AND musical_profile_digest=?',
                    (publication, file_id, owner, version, digest),
                ).rowcount
                if changed:
                    committed.append(ref)
            if committed:
                profile_file_writes.complete(self.conn, kind, committed)
        return len(committed)
