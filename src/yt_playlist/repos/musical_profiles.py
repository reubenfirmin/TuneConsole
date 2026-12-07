"""Disposable musical profiles and durable, bounded source dependency work."""
from contextlib import ExitStack
from yt_playlist.repos import runtime_metadata_choices
import json

from yt_playlist.repos import metadata_native
from yt_playlist.repos import content_work
from yt_playlist.repos import metadata_runtime
from yt_playlist.repos import musical_source_queue
from yt_playlist.core.db_revisions import column_group_reads, keyed_reads
from yt_playlist.core.activity import WorkBudgetExceeded
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.core.metadata_file_contract import owner_key
from yt_playlist.repos.base import Repo, synchronized, snapshot_read
from yt_playlist.repos import profile_file_references, profile_file_writes
from yt_playlist.repos.recording_library import RECORDINGS_SQL
from yt_playlist.repos.sql import chunked, in_placeholders

MAX_MASKED_SOURCE_LINKS = 4096
_PREPARED_LIBRARY = f'''WITH library AS ({RECORDINGS_SQL}), subjects AS MATERIALIZED (
    SELECT l.recording_id,l.identity_key FROM library l
    JOIN prepared_recording_inputs p ON p.recording_id=l.recording_id WHERE p.library_present=1)
'''


class MusicalProfilesRepo(Repo):
    @synchronized
    def stale(self, version, limit=32):
        result = []
        # Two index ranges avoid scanning a current corpus on every idle tick.
        for table, key in (('rec_musical_sources', 'source_key'), ('recordings', 'identity_key')):
            values = []
            for operator in ('<', '>'):
                values.extend(r[0] for r in self.conn.execute(
                    f'SELECT {key} FROM {table} WHERE musical_profile_version{operator}? LIMIT ?',
                    (version, limit - len(values))))
            result.append(values)
        return tuple(result)

    @synchronized
    def queue_stale(self, version, limit=32):
        sources, keys = self.stale(version, limit)
        with self.conn.atomic():
            for key in sources:
                musical_source_queue.enqueue(self.conn, key)
            content_work.enqueue(self.conn, keys, bump=False)

    @synchronized
    def pending(self):
        row = self.conn.execute('SELECT source_key FROM rec_musical_sources WHERE pending_position IS NOT NULL '
                                'ORDER BY pending_position LIMIT 1').fetchone()
        return row[0] if row else None

    @synchronized
    def source_dependencies(self, key):
        """Bound a source publication to its current immutable metadata references."""
        dependencies = {(table, 'key:' + key) for table in (
            'rec_musical_sources', 'rec_musical_links')}
        reference = metadata_native.source_reference(self.conn, key)
        dependencies.add(('collection_file_writes', 'key:' + owner_key('native', (key,))))
        return dependencies, ('runtime', reference['revision'], reference.get('file'))

    @synchronized
    def source_facts(self, key, limit=32, max_bytes=256 * 1024, *, observation_ids=None):
        with ExitStack() as guards:
            tables = ('rec_musical_sources', 'rec_musical_links')
            for table in tables:
                guards.enter_context(keyed_reads(self._store, table, [key]))
            source = self.conn.execute('SELECT provider,scope,entity_id,revision,pending_cursor,pending_position '
                                      'FROM rec_musical_sources WHERE source_key=? AND pending_position IS NOT NULL',
                                      (key,)).fetchone()
            if not source:
                return None
            if observation_ids is not None:
                reference = metadata_native.source_reference(self.conn, key, store=self._store)
                current = ('runtime', reference['revision'], reference.get('file'))
                # References may change between dependency selection and reader
                # pinning. Retry with their new scope rather than reading outside it.
                if current != observation_ids:
                    return None
            reference = metadata_native.source_reference(self.conn, key, max_bytes, store=self._store)
            ids = [r[0] for r in self.conn.execute('SELECT recording_id FROM rec_musical_links '
                'WHERE source_key=? AND recording_id>? ORDER BY recording_id LIMIT ?', (key, source['pending_cursor'], limit))]
            return ({'provider': source['provider'], 'scope': source['scope'], 'entity_id': source['entity_id'],
                     'reference': reference}, tuple(source[3:]), ids)

    @finalizer
    @synchronized
    def publish_source(self, key, pending, ids, now, limit, *, reference):
        with self.conn.atomic():
            current = self.conn.execute('SELECT revision,pending_cursor,pending_position FROM rec_musical_sources '
                                        'WHERE source_key=? AND pending_position IS NOT NULL', (key,)).fetchone()
            if current is None or tuple(current) != pending:
                raise ValueError('Stale musical-source publication')
            profile_key, owner, publication, size, version, digest, file_id, _ = reference
            if (profile_key, owner) != (key, key):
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
                pending_cursor=? WHERE source_key=?''',
                (version, digest, now, publication, size, file_id, cursor, key))

    @synchronized
    def rotate(self, key):
        with self.conn.atomic():
            position = musical_source_queue.NEXT_POSITION
            self.conn.execute(f'UPDATE rec_musical_sources SET pending_position={position},last_queue_position={position} '
                              'WHERE source_key=? AND pending_position IS NOT NULL', (key,))

    @synchronized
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
                links = [r[0] for r in self.conn.execute('SELECT l.source_key FROM rec_musical_links l '
                    'JOIN rec_musical_sources s ON s.source_key=l.source_key '
                    "WHERE l.recording_id=? AND s.scope IN ('recording','artist','release') ORDER BY l.source_key LIMIT ?",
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
                            'SELECT source_key,scope FROM rec_musical_sources WHERE source_key IN ('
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

    @synchronized
    def library_recording_facts(self, *, max_sources=64):
        """Read the grooming corpus's sources and corrections in bulk.

        Admit links in source-key order before testing profile availability,
        just like recording_facts: an unprepared source still occupies a slot.
        Separate link and correction relations avoid multiplying their rows.
        """
        result, counts = {}, {}
        rows = self.conn.execute(_PREPARED_LIBRARY + '''
            SELECT r.identity_key,l.source_key,s.musical_profile_version,s.musical_profile_digest,
                s.musical_profile_publication,s.musical_profile_size,s.musical_profile_file_id
            FROM subjects r LEFT JOIN rec_musical_links l ON l.recording_id=r.recording_id
                AND EXISTS(SELECT 1 FROM rec_musical_sources active WHERE active.source_key=l.source_key
                           AND active.scope IN ('recording','artist','release'))
            LEFT JOIN rec_musical_sources s ON s.source_key=l.source_key
            ORDER BY r.identity_key,l.source_key''')
        for key, source, version, digest, publication, size, file_id in rows:
            references, choices, truncated = result.setdefault(key, ([], {}, False))
            if source is None:
                continue
            count = counts[key] = counts.get(key, 0) + 1
            if count > max_sources:
                result[key] = references, choices, True
            elif version is not None:
                head = (publication, file_id) if file_id is not None else publication
                references.append((source, '', version, digest, source, head, size))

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

    @finalizer
    @synchronized
    def publish_recordings(self, rows, now, *, references=()):
        with self.conn.atomic():
            changed = False
            prepared = {reference[0]: reference for reference in references}
            publishing_files = []
            clear_keys = []
            unchanged_checks = []
            for key, payload, version, digest in rows:
                if payload is None:
                    clear_keys.append(key)
                else:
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
        return changed

    @synchronized
    def assert_idle(self):
        if self.conn.in_transaction:
            raise RuntimeError('Musical-profile files must be prepared outside a transaction')

    @synchronized
    def publication_owners(self, kind, keys):
        return {key: profile_file_references.identity(self.conn, kind, key) for key in keys}

    @finalizer
    @synchronized
    def reserve_files(self, records):
        if not records:
            return []
        with self.conn.atomic():
            return profile_file_writes.reserve(self.conn, records)

    @synchronized
    def file_required(self, kind, reference):
        if kind not in profile_file_references.KINDS:
            raise ValueError('Invalid profile kind')
        table = 'recordings' if kind == 'recording' else 'rec_musical_sources'
        clause = ('musical_profile_file_id=?' if type(reference) is int else
                  'musical_profile_publication=? AND musical_profile_file_id IS NULL')
        return self.conn.execute(f'SELECT 1 FROM {table} WHERE {clause} LIMIT 1',
                                 (reference,)).fetchone() is not None

    @finalizer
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
        if not keys:
            return []
        qs = in_placeholders(keys)
        with column_group_reads(self._store, 'recordings', 'identity'):
            ids = [row[0] for row in self.conn.execute(
                f'SELECT id FROM recordings WHERE identity_key IN ({qs})', keys)]
        marks = in_placeholders(ids)
        with keyed_reads(self._store, 'recordings', keys), \
                keyed_reads(self._store, 'recording_vibes', ids):
            return [tuple(row) for row in self.conn.execute(
                'SELECT r.identity_key,r.musical_profile_version,r.musical_profile_digest,'
                'v.vibe,v.score,v.support,v.source FROM recordings r '
                f'LEFT JOIN (SELECT * FROM served_vibe_fits WHERE recording_id IN ({marks})) v ON v.recording_id=r.id '
                + f' WHERE r.identity_key IN ({qs}) ORDER BY r.identity_key,v.vibe', (*ids, *keys)).fetchall()]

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
            'SELECT p.source_key '
            'FROM recordings r JOIN rec_musical_links l ON l.recording_id=r.id '
            'JOIN rec_musical_sources p ON p.source_key=l.source_key '
            f'WHERE r.identity_key=? AND p.musical_profile_digest IN ({qs}) ORDER BY p.source_key LIMIT ?',
            (key, *digests, limit + 1)).fetchall()
        references = {row[0]: row for row in profile_file_references.reference_rows(
            self.conn, 'source', [row[0] for row in rows])}
        return [references[source_key] for source_key, in rows]
