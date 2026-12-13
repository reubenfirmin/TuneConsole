"""SQLite coverage, conflict facts and references to retained provider evidence."""
import json

from yt_playlist.repos import metadata_history, metadata_writes as metadata, metadata_runtime
from yt_playlist.repos import recording_library, catalog_query
from yt_playlist.repos.base import Repo, lookup_read, snapshot_read, synchronized
from yt_playlist.repos.enrichment_sql import TRACKS_CTE, pending_coverage
from yt_playlist.repos import metadata_file_writes, local_document_state
from yt_playlist.core.db_revisions import column_group_reads
from yt_playlist.core.metadata_file_contract import revision_key
from yt_playlist.core.native_metadata_policy import source_key as native_source_key
from yt_playlist.core.sql import in_placeholders


class EnrichmentReportsRepo(Repo):
    @snapshot_read
    def track_metadata_facts(self, recording_id):
        """Detach one recording's exact selections and retained evidence receipts."""
        if self.conn.execute('SELECT 1 FROM recordings WHERE id=?', (recording_id,)).fetchone() is None:
            return None
        tracks = {row['id']: local_document_state.file_facts(self.conn, row) for row in self.conn.execute(f'''
            SELECT t.*,s.local_id,s.source_type,s.local_path,s.corrected_fields_mask,{local_document_state.FILE_COLUMNS}
            FROM catalog_tracks t JOIN track_sources s ON s.id=t.id
            {local_document_state.FILE_JOIN} WHERE t.recording_id=?
        ''', (recording_id,))}
        sources = {entry: metadata.selected_sources(self.conn, entry,
            (*metadata.ITEM_FIELDS, *metadata.RECORDING_FIELDS)) for entry in tracks}
        choices = [dict(row) for row in self.conn.execute('''
            SELECT c.*,p.provider FROM current_runtime_choices c
            JOIN track_sources s ON s.id=c.entry_id
            LEFT JOIN enrichment_provider_config p ON p.metadata_provider_id=c.provider_id
            WHERE s.recording_id=? AND c.kind<>0
        ''', (recording_id,))]
        providers = [dict(row) for row in self.conn.execute('''
            SELECT s.provider,s.at,p.metadata_provider_id provider_id FROM enrichment_provider_state s
            JOIN enrichment_provider_config p ON p.provider=s.provider
            WHERE s.recording_id=? AND p.metadata_provider_id IS NOT NULL
        ''', (recording_id,))]
        native = [dict(row) for row in self.conn.execute('''
            SELECT s.id AS source_id,s.provider,s.scope,s.entity_id,s.revision FROM rec_musical_sources s
            JOIN rec_musical_links l ON l.source_id=s.id WHERE l.recording_id=?
        ''', (recording_id,))]
        for kind, rows in (('choices', choices), ('alternatives', providers), ('native', native)):
            for row in rows:
                owner = ((row['id'],) if kind == 'choices' else
                         (recording_id, row['provider_id']) if kind == 'alternatives' else
                         (native_source_key(row['provider'], row['scope'], row['entity_id']),))
                revision = float(row['at']) if kind == 'alternatives' else row['revision']
                row['document'] = (kind, owner, revision)
                row['file'] = metadata_file_writes.reference(self.conn, kind, owner, revision)
        return dict(tracks=tracks, sources=sources, choices=choices, providers=providers, native=native,
                    selections=metadata_history.event_tuples(self.conn, recording_id, operation='select'),
                    corrections=metadata_history.corrections(self.conn, recording_id))

    @snapshot_read
    def provider_outcome_facts(self):
        """Current Library checks, their retained answers, and selected genre owners.

        Read each relation together, without one query per provider result. The
        runtime file revision is compared in Python because it uses float.hex().
        """
        # The provider card sits beside Library coverage, so both reports must
        # count the same canonical recordings. Discovery-only work has its own
        # enrichment path but does not belong in this comparison.
        scope = 'WITH scope AS (' + catalog_query.LIBRARY_RECORDINGS_SQL + ') '
        outcomes_by_state = {}
        for rec_id, prov, completed_at, found, offered_genre in self.conn.execute(
            scope + 'SELECT o.recording_id,o.provider,o.completed_at,o.found,o.offered_genre '
            'FROM scope JOIN enrichment_provider_outcomes o ON o.recording_id=scope.recording_id '
            'ORDER BY o.recording_id,o.provider,o.position'
        ):
            outcomes_by_state.setdefault((rec_id, prov), []).append((completed_at, bool(found), offered_genre))
        states = []
        for row in self.conn.execute(
            scope + 'SELECT s.recording_id,s.provider,s.at,s.status,p.metadata_provider_id provider_id '
            'FROM scope JOIN enrichment_provider_state s ON s.recording_id=scope.recording_id '
            'LEFT JOIN enrichment_provider_config p ON p.provider=s.provider '
            "WHERE s.status IN ('found','no_match') OR EXISTS ("
            'SELECT 1 FROM enrichment_provider_outcomes o '
            'WHERE o.recording_id=s.recording_id AND o.provider=s.provider)'
        ):
            state = dict(row)
            state['outcomes'] = outcomes_by_state.get((state['recording_id'], state['provider']), [])
            states.append(state)
        runs_by_recording = {}
        for rec_id, run_id_val, completed_at, is_refresh in self.conn.execute(
            scope + 'SELECT er.recording_id,er.run_id,er.completed_at,er.is_refresh '
            'FROM scope JOIN recording_enrichment_runs er ON er.recording_id=scope.recording_id '
            'ORDER BY er.recording_id,er.position'
        ):
            runs_by_recording.setdefault(rec_id, []).append((run_id_val, completed_at, is_refresh))
        corrections_by_recording = {}
        for rec_id, eid, entry_id, field, source_name, op, text_val, num_val, genre_key, changed_at in self.conn.execute(
            scope + "SELECT me.recording_id,me.id,me.entry_id,me.field,me.source,me.operation,"
            "me.text_value,me.number_value,me.genre_key,me.changed_at "
            "FROM scope JOIN recording_metadata_events me ON me.recording_id=scope.recording_id "
            "WHERE me.operation IN ('edit','resolve','reset') AND me.field='genre' ORDER BY me.id"
        ):
            val = num_val if num_val is not None else text_val
            corrections_by_recording.setdefault(rec_id, []).append(
                [eid, entry_id, field, source_name, op, val, genre_key, changed_at]
            )
        tracks = {row['id']: dict(row) for row in self.conn.execute(scope +
            'SELECT t.id,t.recording_id,t.genre,t.mb_recording_id '
            'FROM scope JOIN catalog_tracks t ON t.recording_id=scope.recording_id')}
        for track in tracks.values():
            history = runs_by_recording.get(track['recording_id'], [])
            track['enrichment_runs'] = history
            track['last_run'] = history[-1][0] if history else None
            track['is_refresh'] = history[-1][2] if history else None
            track['metadata_corrections'] = corrections_by_recording.get(track['recording_id'], [])
        providers = dict(self.conn.execute('SELECT metadata_provider_id,provider FROM enrichment_provider_config'))
        sources, overrides, choice_order = {}, {}, {}
        for rec_id, runtime_provider_id, legacy_source in self.conn.execute(
            scope + "SELECT fs.recording_id,fs.runtime_provider_id,fs.legacy_source "
            "FROM scope JOIN field_metadata_selections fs ON fs.recording_id=scope.recording_id "
            "WHERE fs.field='genre'"
        ):
            sources[rec_id, None, 'genre'] = providers.get(runtime_provider_id) or legacy_source
        genre_code = metadata_runtime.code('genre')
        for entry_id, choice_id, provider_id in self.conn.execute(
            scope + 'SELECT sc.entry_id,sc.id,sc.provider_id '
            'FROM scope JOIN track_sources e ON e.recording_id=scope.recording_id '
            'JOIN source_metadata_choices sc ON sc.entry_id=e.id '
            'WHERE sc.field=? AND sc.kind<>0',
            (genre_code,),
        ):
            overrides[entry_id, 'genre'] = providers.get(provider_id)
            choice_order[entry_id] = choice_id
        heads = {(row['recording_id'], row['provider_id']): row for row in states
                 if row['status'] == 'found' and not row['outcomes'] and row['provider_id'] is not None}
        if heads:
            for row in self.conn.execute(scope +
                'SELECT s.recording_id,p.metadata_provider_id provider_id,s.at,'
                'f.owner_revision revision,f.file_address,f.content_digest,f.byte_size '
                'FROM scope JOIN enrichment_provider_state s ON s.recording_id=scope.recording_id '
                'JOIN enrichment_provider_config p ON p.provider=s.provider '
                "JOIN collection_file_writes f ON f.metadata_owner_key=s.recording_id||':'||p.metadata_provider_id "
                "AND f.kind='runtime-metadata' AND f.receipt_subkind='alternatives' AND f.selected=1 "
                "WHERE s.status='found' AND NOT EXISTS ("
                'SELECT 1 FROM enrichment_provider_outcomes o '
                'WHERE o.recording_id=s.recording_id AND o.provider=s.provider)'):
                head = heads.get((row['recording_id'], row['provider_id']))
                if head is not None and row['revision'] == revision_key(float(head['at'])):
                    head['file'] = tuple(row[key] for key in ('file_address', 'content_digest', 'byte_size'))
        configuration = dict(self.conn.execute(
            'SELECT provider,status FROM enrichment_provider_config WHERE status IS NOT NULL'))
        run = self.conn.execute("SELECT value FROM settings WHERE key='enrich_active_run_id'").fetchone()
        return {'states': states, 'tracks': tracks, 'sources': sources, 'overrides': overrides,
                'choice_order': choice_order, 'runtime': True, 'configuration': configuration,
                'run_id': run[0] if run else None}

    @synchronized
    def save_missing_provider_outcomes(self, outcomes):
        """Resume summary preparation without overwriting a concurrent check.

        Older installations keep using their retained answers until each summary
        is saved. No file traversal or bulk conversion runs inside a migration.
        """
        with self.conn.atomic(join=True):
            self.conn.executemany(
                'INSERT INTO enrichment_provider_outcomes('
                'recording_id,provider,position,completed_at,found,offered_genre) '
                'SELECT s.recording_id,s.provider,0,?,?,? '
                'FROM enrichment_provider_state s '
                'WHERE s.recording_id=? AND s.provider=? AND s.at=? '
                'AND NOT EXISTS (SELECT 1 FROM enrichment_provider_outcomes o '
                'WHERE o.recording_id=s.recording_id AND o.provider=s.provider)',
                [(at, int(bool(found)), genre, rec_id, prov, at)
                 for rec_id, prov, at, found, genre in outcomes],
            )

    @synchronized
    def genre_provenance_facts(self, track_id):
        track = self.conn.execute(
            "SELECT id, recording_id, video_id, title, artist, COALESCE(genre, '') genre FROM catalog_tracks WHERE id=?", (track_id,)
        ).fetchone()
        if track is None:
            return None
        references = [dict(row) for row in self.conn.execute(
            'SELECT s.recording_id,s.provider,p.metadata_provider_id provider_id,s.at FROM enrichment_provider_state s '
            'JOIN enrichment_provider_config p ON p.provider=s.provider AND p.metadata_provider_id IS NOT NULL '
            "WHERE s.recording_id=? AND s.status<>'queued'",
            (track['recording_id'],))]
        for reference in references:
            reference['file'] = metadata_file_writes.reference(self.conn, 'alternatives',
                (reference['recording_id'], reference['provider_id']), float(reference['at']))
        conflict = self.conn.execute(
            "SELECT candidates FROM enrichment_conflict WHERE track_id=? AND field='genre'", (track_id,)
        ).fetchone()
        return {'track': dict(track), 'candidates': [], 'runtime': True,
                'provider_references': references,
                'conflict': self._candidate_evidence(track_id, 'genre', conflict['candidates']) if conflict else None}

    def _candidate_evidence(self, track_id, field, encoded):
        row = metadata_runtime.conflict(self.conn, track_id, field)
        return {'reference': (row['id'], row['revision']), 'updated_at': row['updated_at'],
            'file': metadata_file_writes.reference(self.conn, 'conflicts', (row['id'],), row['revision'])} if row else None

    @synchronized
    def conflict_count_for_playlist(self, playlist_id) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) n FROM enrichment_conflict c "
            "JOIN playlist_tracks pt ON pt.track_id=c.track_id "
            "WHERE pt.playlist_id=? AND c.resolved=0 AND c.field<>'energy'", (playlist_id,)).fetchone()
        return row["n"]

    def _conflicts(self, rows) -> list:
        return [{"track_id": r["track_id"], "title": r["title"], "artist": r["artist"],
                 "video_id": r["video_id"], "mb_recording_id": r["mb_recording_id"], "field": r["field"],
                 'evidence': self._candidate_evidence(r['track_id'], r['field'], r['candidates'])} for r in rows]

    @synchronized
    def unresolved_conflicts_for_playlist(self, playlist_id) -> list:
        rows = self.conn.execute(
            "SELECT c.track_id, c.field, c.candidates, t.title, t.artist, t.video_id, t.mb_recording_id "
            "FROM enrichment_conflict c "
            "JOIN playlist_tracks pt ON pt.track_id=c.track_id "
            "JOIN catalog_tracks t ON t.id=c.track_id "
            "WHERE pt.playlist_id=? AND c.resolved=0 AND c.field<>'energy' ORDER BY t.title, c.field",
            (playlist_id,)).fetchall()
        return self._conflicts(rows)

    @synchronized
    def unresolved_conflicts_for_entries(self, entries):
        if not entries:
            return []
        rows = self.conn.execute('''SELECT c.track_id,c.field,c.candidates,t.title,t.artist,t.video_id,t.mb_recording_id
            FROM enrichment_conflict c JOIN catalog_tracks t ON t.id=c.track_id
            WHERE c.track_id IN (''' + in_placeholders(entries) + ''')
            AND c.resolved=0 AND c.field<>'energy' ORDER BY t.title,c.field''', tuple(entries)).fetchall()
        return self._conflicts(rows)

    @snapshot_read
    def coverage_stats(self, include_discovery=False) -> dict:
        # Onboarding measures the library; the enrichment page also includes discovery.
        scope = "" if include_discovery else " WHERE t.in_library"
        r = self.conn.execute(
            "WITH " + TRACKS_CTE + " SELECT COUNT(*) total,"
            "SUM(first_enriched_at IS NOT NULL AND NOT " + pending_coverage() + ") processed,"
            "SUM(genre IS NOT NULL AND genre<>'') genre,SUM(mb_year IS NOT NULL AND mb_year<>'') year,"
            "SUM(bpm IS NOT NULL) bpm,SUM(danceability IS NOT NULL) danceability "
            "FROM enrichment_tracks t" + scope).fetchone()
        return {k: (r[k] or 0) for k in
                ("total", "processed", "genre", "year", "bpm", "danceability")}

    @snapshot_read
    def scope_coverage(self, *, with_unmodeled_keys=False):
        """Recording-level Library and Discovery-only totals for both reports."""
        own_snapshot = not self.conn.in_transaction
        if own_snapshot:
            self.conn.execute('BEGIN')
        try:
            return self._scope_coverage(with_unmodeled_keys=with_unmodeled_keys)
        finally:
            if own_snapshot:
                self.conn.rollback()

    def _scope_coverage(self, *, with_unmodeled_keys):
        columns = ('total', 'processed', 'genre', 'year', 'bpm', 'danceability', 'modeled')
        rows = self.conn.execute(
            'WITH ' + TRACKS_CTE +
            ' SELECT t.in_library,COUNT(*) total,'
            'SUM(t.first_enriched_at IS NOT NULL AND NOT ' + pending_coverage() + ') processed,'
            "SUM(t.genre IS NOT NULL AND t.genre<>'') genre,"
            "SUM(t.mb_year IS NOT NULL AND t.mb_year<>'') year,"
            'SUM(t.bpm IS NOT NULL) bpm,SUM(t.danceability IS NOT NULL) danceability,'
            "SUM(EXISTS(SELECT 1 FROM recording_embedding_files v WHERE v.recording_id=t.recording_id "
            "AND v.space='collaborative')) modeled "
            'FROM enrichment_tracks t '
            'GROUP BY t.in_library').fetchall()
        result = {name: dict.fromkeys(columns, 0) for name in ('library', 'discovery')}
        for row in rows:
            result['library' if row['in_library'] else 'discovery'] = {
                column: row[column] or 0 for column in columns}
        result['all'] = {column: result['library'][column] + result['discovery'][column]
                         for column in columns}
        result['model_built_at'] = self.conn.execute(
            "SELECT MAX(built_at) FROM recording_embedding_files WHERE space='collaborative'").fetchone()[0]
        if with_unmodeled_keys:
            result['unmodeled_keys'] = {row[0] for row in self.conn.execute(
                'WITH ' + TRACKS_CTE +
                ' SELECT t.identity_key FROM enrichment_tracks t '
                "WHERE t.in_library AND NOT EXISTS(SELECT 1 FROM recording_embedding_files v "
                "WHERE v.recording_id=t.recording_id AND v.space='collaborative')")}
        return result

    @snapshot_read
    def queue_remaining(self) -> int:
        return self.conn.execute(
            "WITH " + TRACKS_CTE +
            " SELECT COUNT(*) n FROM enrichment_tracks t WHERE first_enriched_at IS NULL OR " +
            pending_coverage()).fetchone()["n"]

    @snapshot_read
    def checked_count(self) -> int:
        return self.conn.execute(
            "WITH " + TRACKS_CTE +
            " SELECT COUNT(*) FROM enrichment_tracks t WHERE first_enriched_at IS NOT NULL").fetchone()[0]

    @snapshot_read
    def current_run_coverage(self, run_id):
        """Count Library recordings refreshed in this run with each field now present."""
        row = self.conn.execute(
            "WITH " + TRACKS_CTE +
            " SELECT COUNT(*) total,"
            "SUM(t.genre IS NOT NULL AND t.genre<>'') genre,"
            "SUM(t.mb_year IS NOT NULL AND t.mb_year<>'') year,"
            "SUM(t.bpm IS NOT NULL) bpm,"
            "SUM(t.danceability IS NOT NULL) danceability "
            "FROM enrichment_tracks t JOIN recording_enrichment_runs lr "
            "ON lr.recording_id=t.recording_id AND lr.position=("
            "SELECT MAX(position) FROM recording_enrichment_runs WHERE recording_id=t.recording_id) "
            "WHERE t.in_library AND lr.run_id=? AND lr.is_refresh=1", (run_id,)).fetchone()
        return {key: row[key] or 0 for key in ('total', 'genre', 'year', 'bpm', 'danceability')}

    @lookup_read
    def has_pending_tracks(self) -> bool:
        # Pending status needs a usable input, but does not choose which one.
        return self.conn.execute(f'''
            WITH scope AS ({recording_library.ENRICHMENT_SQL})
            SELECT 1 FROM scope JOIN recordings r ON r.id=scope.recording_id
            JOIN track_sources input ON input.recording_id=r.id AND (scope.in_library OR input.id=r.discovery_entry_id)
            LEFT JOIN enrichment_provider_state s ON s.recording_id=r.id AND s.queued=1
            LEFT JOIN enrichment_provider_config c ON c.provider=s.provider AND c.status='available'
            WHERE r.first_enriched_at IS NULL OR c.provider IS NOT NULL
            LIMIT 1
        ''').fetchone() is not None

    @snapshot_read
    def queue_stats(self) -> dict:
        """Separate first passes from refreshes without counting provider jobs as tracks."""
        row = self.conn.execute(
            "WITH " + TRACKS_CTE +
            " SELECT COUNT(*) total, SUM(first_enriched_at IS NULL) first_pass, "
            "SUM(first_enriched_at IS NOT NULL) refresh FROM enrichment_tracks t "
            "WHERE first_enriched_at IS NULL OR " + pending_coverage()).fetchone()
        return {key: row[key] or 0 for key in ("total", "first_pass", "refresh")}

    @synchronized
    def outstanding_conflicts(self) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) n FROM enrichment_conflict WHERE resolved=0 AND field<>'energy'").fetchone()["n"]

    @snapshot_read
    def conflict_support_rows(self, fields):
        """One evidence reference per displayed conflict row, including repeated track sources."""
        columns = ','.join('t.' + column for column in sorted(set(fields.values())))
        rows = self.conn.execute(
            "SELECT c.id conflict_id,c.field,c.candidates,c.updated_at,"
            "m.runtime_revision revision," + columns + " FROM enrichment_conflict c "
            "JOIN catalog_tracks t ON t.id=c.track_id "
            "LEFT JOIN metadata_conflicts m ON m.runtime_id=c.id "
            "WHERE c.resolved=0 AND c.field<>'energy'").fetchall()
        return [dict(row) | {'reference': metadata_file_writes.reference(
                    self.conn, 'conflicts', (row['conflict_id'],), row['revision'])
                    if row['revision'] is not None else None} for row in rows]

    @synchronized
    def recent_enrichment_count(self, since, now) -> int:
        """Count scoped recordings checked by a provider or completed in this window.

        A later provider can defer the full pass after earlier lookups succeeded.
        Those lookups are visible progress even though last_enriched_at has not moved.
        """
        row = self.conn.execute(
            "WITH " + TRACKS_CTE +
            " SELECT COUNT(*) FROM enrichment_tracks t WHERE t.last_enriched_at BETWEEN ? AND ? "
            "OR EXISTS (SELECT 1 FROM enrichment_provider_state s WHERE s.recording_id=t.recording_id "
            "AND s.at BETWEEN ? AND ? AND s.status IN ('found','no_match'))",
            (since, now, since, now)).fetchone()
        return row[0]

    @synchronized
    def enriched_tracks(self, limit, offset) -> list:
        """Completed passes, newest first; missing metadata does not imply a failed pass."""
        rows = self.conn.execute(
            "WITH " + TRACKS_CTE +
            " SELECT id, title, artist, genre, mb_year, bpm, danceability, last_enriched_at "
            "FROM enrichment_tracks t WHERE first_enriched_at IS NOT NULL AND NOT " + pending_coverage() + " "
            "ORDER BY last_enriched_at DESC, queue_order DESC, source ASC LIMIT ? OFFSET ?",
            (limit, offset)).fetchall()
        return [dict(r) for r in rows]

    @synchronized
    def checked_tracks(self, limit, offset) -> list:
        rows = self.conn.execute(
            "WITH " + TRACKS_CTE +
            " SELECT id, title, artist, genre, mb_year, bpm, danceability, last_enriched_at "
            "FROM enrichment_tracks t WHERE first_enriched_at IS NOT NULL "
            "ORDER BY last_enriched_at DESC, queue_order DESC, source ASC LIMIT ? OFFSET ?",
            (limit, offset)).fetchall()
        return [dict(row) for row in rows]

    @synchronized
    def unresolved_enrichment_conflicts(self, limit, offset, *, fields):
        rows = self.conn.execute(
            self._review_select(fields) + " WHERE c.resolved=0 AND c.field<>'energy' "
            "ORDER BY t.title COLLATE NOCASE, t.id, c.field LIMIT ? OFFSET ?",
            (limit, offset)).fetchall()
        return self._review_facts(rows, fields)

    def _review_select(self, fields):
        columns = ", ".join("t." + col for col in sorted(set(fields.values())))
        return ("SELECT c.track_id, c.field, c.candidates, c.resolved_value, "
                "t.title, t.artist, t.video_id, t.mb_recording_id, "
                f"{columns} FROM enrichment_conflict c JOIN catalog_tracks t ON t.id=c.track_id")

    def _review_facts(self, rows, fields):
        result = self._conflicts(rows)
        for conflict, row in zip(result, rows):
            column = fields.get(conflict['field'])
            current = row[column] if column else None
            conflict["current"] = current
            conflict['selected_source'] = (metadata.selected_source(self.conn, conflict['track_id'], column or conflict['field'])
                                           if current not in (None, '') else None)
            conflict['findings'] = self.provider_findings(conflict['track_id'], conflict['field'])
            conflict['overridden'] = metadata.has_choice(self.conn, conflict['track_id'], column or conflict['field'])
        return result

    @synchronized
    def provider_findings(self, track_id, field, *, include_scope=False):
        from yt_playlist.core.metadata_values import scope
        from yt_playlist.core.enrichment_selection_policy import scoped_fields, canonical_fields

        name = 'mb_year' if field == 'year' else field
        try:
            field_scope = scope(name)
        except ValueError:
            return []
        subject = self.conn.execute('SELECT id AS entry_id,recording_id,video_id FROM track_sources WHERE id=?',
                                    (track_id,)).fetchone()
        if subject is None:
            return []
        findings = []
        for row in self.conn.execute("SELECT provider FROM enrichment_provider_state "
            "WHERE recording_id=? AND status<>'queued' ORDER BY provider", (subject['recording_id'],)):
            body = metadata_runtime.alternatives(self.conn, subject['recording_id'], row['provider'])
            fields = canonical_fields(scoped_fields(subject, body))
            values = [fields[name]] if name in fields else []
            values += [item[1] for item in body.get('history', ())
                       if ('mb_year' if item[0] == 'year' else item[0]) == name
                       and (field_scope == 'recording' or len(item) > 5
                            and item[5] == [subject['entry_id'], subject['video_id']])]
            # The document holds timestamps and counts. The review surface
            # needs one provider label for each distinct offered value.
            seen = set()
            for value in values:
                label = '' if value is None else str(value)
                if label in seen:
                    continue
                seen.add(label)
                finding = {'provider': row['provider'], 'value': label}
                if include_scope:
                    finding['field_scope'] = field_scope
                findings.append(finding)
        return findings

    @synchronized
    def enrichment_conflict_detail(self, track_id, field, *, fields):
        if field not in fields:
            return None
        rows = self.conn.execute(self._review_select(fields) + " WHERE c.track_id=? AND c.field=?",
                                 (track_id, field)).fetchall()
        return self._review_facts(rows, fields)[0] if rows else None

    @synchronized
    def processed_timestamps(self):
        with column_group_reads(self._store, 'recordings', 'enrichment_history'):
            rows = self.conn.execute(
                f"WITH scope AS ({recording_library.ENRICHMENT_SQL}) "
                "SELECT r.first_enriched_at AS first,r.last_enriched_at AS last "
                "FROM scope JOIN recordings r ON r.id=scope.recording_id "
                "WHERE r.first_enriched_at IS NOT NULL ORDER BY first").fetchall()
        return [dict(row) for row in rows]

    @snapshot_read
    def run_histories(self):
        """One stored history per eligible recording, ordered by completion."""
        with column_group_reads(self._store, 'recordings', 'enrichment_history'):
            rows = self.conn.execute(
                f"WITH scope AS ({recording_library.ENRICHMENT_SQL}) "
                "SELECT er.recording_id,er.run_id,er.completed_at,er.is_refresh FROM scope "
                "JOIN recording_enrichment_runs er ON er.recording_id=scope.recording_id "
                "ORDER BY er.recording_id,er.position").fetchall()
        by_recording = {}
        for rec_id, run_id, completed_at, is_refresh in rows:
            by_recording.setdefault(rec_id, []).append((run_id, completed_at, int(is_refresh)))
        return list(by_recording.values())

    def run_events(self):
        """Whole-track completion facts for inspecting individual checks."""
        return sorted(({'run_id': run, 'completed_at': at, 'is_refresh': int(refresh)}
                       for history in self.run_histories() for run, at, refresh in history),
                      key=lambda event: (event['completed_at'], event['run_id']))

    def memoized_history(self, key, calculate):
        with self._store.read_view() as reader:
            return reader.memoized_read(('enrichment-history', key),
                                        lambda: calculate(type(self)(reader)))
