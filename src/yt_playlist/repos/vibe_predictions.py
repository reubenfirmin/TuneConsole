"""SQL facts, immutable calculation writes and bounded dependency queues."""
from contextlib import ExitStack, contextmanager
import json
import logging

from yt_playlist.repos import recording_library
from yt_playlist.repos import audio_vibe_inputs
from yt_playlist.repos import acousticbrainz_projection, vibe_model_queries
from yt_playlist.repos import content_work
from yt_playlist.repos.acousticbrainz_vibe_schema import LINKED_CLASSIFIERS
from yt_playlist.core.activity import check_stopping
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.core.db_revisions import column_group_reads, keyed_reads
from yt_playlist.repos.base import Repo, lookup_read, snapshot_read, synchronized
from yt_playlist.repos.recommendation_invalidation import queue_refresh
from yt_playlist.repos import acousticbrainz_vibes, provenance_file_writes
from yt_playlist.repos import vibe_score_labels
from yt_playlist.core.sql import chunked, in_placeholders

log = logging.getLogger(__name__)
ORIGINALS = '*originals'
REFRESH = '*'
FOLLOWING = '*next'
ACOUSTICBRAINZ = '*acousticbrainz'
JOINT_ARTIST = '@joint-artist:'
RECORDING_ARTIST = '@recording-artist:'
CAPTURE_RUN_PAGE = 16
_UNSET = object()


class VibePredictionsRepo(Repo):
    @synchronized
    def publication_facts(self, keys, requests, originals, artists):
        if not getattr(self._store, '_read_only', False):
            raise RuntimeError('Vibe preparation requires a guarded private snapshot')
        ids = {}
        with keyed_reads(self._store, 'recordings', keys):
            for batch in chunked(keys):
                qs = in_placeholders(batch)
                ids.update(self.conn.execute(
                    f'SELECT identity_key,id FROM recordings WHERE identity_key IN ({qs})', batch))
        previous, estimates = {}, {}
        id_values = list(ids.values())
        labeled = vibe_score_labels.available(self.conn)
        label = (', (v.inputs_version_id IS NOT NULL OR m.model_version_id IS NOT NULL '
                 'OR p.policy_version_id IS NOT NULL) AS retired_label' if labeled else '')
        joins = (' LEFT JOIN measurements m ON m.id=v.measurement_id '
                 'LEFT JOIN predictions p ON p.id=v.prediction_id ' if labeled else '')
        for batch in chunked(id_values):
            marks = in_placeholders(batch)
            for row in self.conn.execute(
                    f'SELECT v.*{label} FROM recording_vibes v {joins}'
                    f'WHERE v.recording_id IN ({marks})', batch):
                previous.setdefault(row['recording_id'], {})[row['vibe']] = dict(row)
        classifier_inputs = {}
        with keyed_reads(self._store, 'rec_musical_links', id_values), \
                keyed_reads(self._store, 'recordings', ids):
            for batch in chunked(id_values):
                marks = in_placeholders(batch)
                for rid, source, mbid, values in self.conn.execute(
                        f'SELECT * FROM ({LINKED_CLASSIFIERS}) WHERE recording_id IN ({marks})', batch):
                    classifier_inputs[rid] = (source, mbid, values)
                for rid, value in self.conn.execute(
                        f'SELECT id,acousticbrainz_estimates FROM recordings WHERE id IN ({marks}) '
                        f'AND {acousticbrainz_projection.PRESENT}', batch):
                    estimates[rid] = json.loads(value)
        requests = [(ids[key], digest) for key, digest in requests if key in ids]
        measurements = {}
        for batch in chunked(requests, 200):
            wanted = ','.join('(?,?)' for _ in batch)
            for row in self.conn.execute(
                    'WITH wanted(recording_id,digest) AS (VALUES ' + wanted + ') '
                    'SELECT m.recording_id,m.vibe,m.id,m.score,m.support,m.source FROM wanted w '
                    'JOIN measurements m ON m.recording_id=w.recording_id AND m.input_digest=w.digest '
                    "AND m.source='audio_measurement' ORDER BY m.id",
                    [value for request in batch for value in request]):
                measurements[(row[0], row[1], *row[3:])] = tuple(row[2:])
        prediction_ids = {row['prediction_id'] for fits in previous.values() for row in fits.values()
                          if row['prediction_id'] is not None}
        provenance = vibe_model_queries.receipt_markers(self.conn, prediction_ids) if prediction_ids else {}
        present_artists = set()
        artists = list(artists)
        for batch in chunked(artists):
            present_artists.update(row[0] for row in self.conn.execute(
                'SELECT id FROM artists WHERE id IN (' + in_placeholders(batch) + ')', batch))
        return {'ids': ids, 'next_measurement': self.conn.execute(
                    'SELECT coalesce(max(id),0)+1 FROM measurements').fetchone()[0],
                'next_prediction': provenance_file_writes.next_id(self.conn), 'previous': previous,
                'measurements': measurements, 'originals': self.measurement_subjects(originals),
                'artists': present_artists, 'provenance': provenance, 'classifier_inputs': classifier_inputs,
                'estimates': estimates}

    @synchronized
    def measurement_subjects(self, identities):
        result = {}
        for batch in chunked(identities):
            check_stopping()
            result.update((row[0], tuple(row[1:])) for row in self.conn.execute(
                'SELECT id,vibe,recording_id FROM measurements WHERE id IN ('
                + in_placeholders(batch) + ')', batch))
        return result

    @synchronized
    def assert_idle(self):
        if self.conn.in_transaction:
            raise RuntimeError('Vibe files must be published outside a transaction')

    @finalizer
    @synchronized
    def reserve_provenance(self, records):
        with self.conn.atomic():
            return provenance_file_writes.reserve(self.conn, records)

    @finalizer
    @synchronized
    def expire_provenance(self, now):
        with self.conn.atomic():
            return provenance_file_writes.maintain(self.conn, now)

    @synchronized
    def provenance_owners(self, identity, group):
        # The caller holds the file-reader fence. Opening another application
        # reader here would wait for that same fence; use the current SQL owner.
        if identity is not None:
            ready = self.conn.execute("SELECT 1 FROM predictions WHERE provenance_file_id=? AND "
                                      "provenance_state='ready' LIMIT 1", (identity,)).fetchone() is not None
            return ready, None
        rows = self.conn.execute('SELECT id,provenance_state FROM predictions '
            'WHERE id>=? AND id<? AND provenance_file_id IS NULL AND provenance_state IS NOT NULL',
            (group * 128, (group + 1) * 128)).fetchall()
        return {str(pid) for pid, state in rows if state == 'ready'}, {str(pid) for pid, state in rows}

    @finalizer
    @synchronized
    def delete_unreferenced_provenance_receipts(self, identities):
        ids = [int(identity) for identity in dict.fromkeys(identities) if type(identity) is int and identity > 0]
        if not ids:
            return 0
        removed = 0
        with self.conn.atomic():
            for batch in chunked(ids):
                marks = in_placeholders(batch)
                removed += self.conn.execute(
                    f"DELETE FROM collection_file_writes WHERE kind='prediction-provenance' "
                    f'AND file_address IN ({marks}) '
                    'AND NOT EXISTS(SELECT 1 FROM predictions WHERE provenance_file_id=collection_file_writes.file_address)',
                    batch).rowcount
        return removed

    @finalizer
    @synchronized
    def retire_history(self, now, after, limit=128):
        from yt_playlist.core.vibe_history import RETAIN_SECONDS
        if type(limit) is not int or not 1 <= limit <= 1024:
            raise ValueError('Invalid vibe history collection budget')
        removed = 0
        with self.conn.atomic():
            rows = self.conn.execute('SELECT id,predicted_at FROM predictions '
                'WHERE id>? ORDER BY id LIMIT ?', (after, limit)).fetchall()
            expired = [pid for pid, at in rows if at is not None and at < now - RETAIN_SECONDS]
            for batch in chunked(expired):
                marks = in_placeholders(batch)
                removed += self.conn.execute(
                    f'DELETE FROM predictions WHERE id IN ({marks}) '
                    'AND NOT EXISTS (SELECT 1 FROM recording_vibes rv '
                    'WHERE rv.recording_id=predictions.recording_id '
                    'AND rv.vibe=predictions.vibe AND rv.prediction_id=predictions.id)',
                    batch).rowcount
        return removed, rows[-1][0] if len(rows) == limit else 0

    @finalizer
    @synchronized
    def publish_prepared(self, plan, *, cohorts=()):
        with self.conn.atomic():
            provenance_file_writes.complete(self.conn, plan.file_records)
            vibe_model_queries.insert_measurements(self.conn, plan.measurements)
            self.conn.executemany('INSERT OR IGNORE INTO measurement_samples VALUES (?,?)', plan.samples)
            vibe_model_queries.retain_measurements(self.conn, plan.roots)
            markers = {pid: (fingerprint, size, identity) for pid, fingerprint, size, identity in plan.markers}
            self.conn.executemany('INSERT INTO predictions '
                '(id,recording_id,vibe,score,support,subgenre_key,kind,predicted_at,'
                'provenance_fingerprint,provenance_bytes,provenance_file_id,provenance_state) '
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,'ready')",
                ((*row, *markers[row[0]])
                 for row in plan.predictions))
            self.conn.executemany('DELETE FROM recording_vibes WHERE recording_id=? AND vibe=?', plan.deleted)
            labels = ',inputs_version_id=NULL' if vibe_score_labels.available(self.conn) else ''
            self.conn.executemany('INSERT INTO recording_vibes '
                '(recording_id,vibe,score,support,source,measurement_id,prediction_id,'
                'artist_key,subgenre_key,recordings,variance) VALUES (?,?,?,?,?,?,?,?,?,?,?) '
                'ON CONFLICT(recording_id,vibe) DO UPDATE SET score=excluded.score,support=excluded.support,'
                'source=excluded.source,measurement_id=excluded.measurement_id,prediction_id=excluded.prediction_id,'
                'artist_key=excluded.artist_key,subgenre_key=excluded.subgenre_key,'
                'recordings=excluded.recordings,variance=excluded.variance' + labels, plan.publications)
            vibe_score_labels.clear(self.conn, plan.measurement_labels, plan.prediction_labels)
            acousticbrainz_vibes.publish(self.conn, plan)
            self._queue(cohorts)

    @synchronized
    def acousticbrainz_matches(self, keys):
        with keyed_reads(self._store, 'recordings', keys):
            return acousticbrainz_vibes.matches(self.conn, keys)

    @synchronized
    def acousticbrainz_training_rows(self):
        return acousticbrainz_vibes.training_rows(self.conn)

    @lookup_read
    def acousticbrainz_model(self):
        return self.conn.execute('SELECT acousticbrainz_fit FROM rec_vibe_pending WHERE position=0').fetchone()[0]

    @finalizer
    @synchronized
    def install_acousticbrainz_model(self, previous, state, *, refresh):
        with self.conn.atomic():
            updated = self.conn.execute('UPDATE rec_vibe_pending SET acousticbrainz_fit=? '
                                        'WHERE position=0 AND acousticbrainz_fit IS ?', (state, previous)).rowcount
            if not updated:
                return False
            if refresh:
                self._queue((ACOUSTICBRAINZ,))
            return True

    @synchronized
    def acousticbrainz_pending(self):
        return self.conn.execute('SELECT revision,cursor FROM rec_vibe_pending WHERE group_key=?',
                                 (ACOUSTICBRAINZ,)).fetchone()

    @synchronized
    def acousticbrainz_estimate_page(self, cursor, limit):
        return acousticbrainz_vibes.estimate_page(self.conn, cursor, limit)

    @finalizer
    @synchronized
    def publish_acousticbrainz_page(self, updates, cursor, *, expected_model=_UNSET,
                                    expected_revision=None, expected_cursor=_UNSET,
                                    expected_sources=None):
        with self.conn.atomic(join=True):
            if expected_model is not _UNSET:
                current_model = self.conn.execute(
                    'SELECT acousticbrainz_fit FROM rec_vibe_pending WHERE position=0').fetchone()[0]
                if current_model != expected_model:
                    return False
            if expected_revision is not None or expected_cursor is not _UNSET:
                pending = self.conn.execute(
                    'SELECT revision,cursor FROM rec_vibe_pending WHERE group_key=?',
                    (ACOUSTICBRAINZ,)).fetchone()
                if pending is None:
                    return False
                if expected_revision is not None and pending['revision'] != expected_revision:
                    return False
                if expected_cursor is not _UNSET and pending['cursor'] != expected_cursor:
                    return False
            wrote = False
            if updates:
                valid = None
                if expected_sources is not None:
                    ids = sorted({recording for _score, recording, _vibe in updates})
                    marks = in_placeholders(ids)
                    live_sources = {
                        row['recording_id']: (row['source_key'], row['mbid'], row['classifiers'])
                        for row in self.conn.execute(
                            f'SELECT i.recording_id,i.source_key,i.mbid,i.classifiers FROM ({LINKED_CLASSIFIERS}) i '
                            f'JOIN recordings r ON r.id=i.recording_id '
                            f'WHERE r.redirect_recording_id IS NULL AND i.recording_id IN ({marks})', ids)
                    }
                    valid = {rid for rid in ids if live_sources.get(rid) == expected_sources.get(rid)}
                for score, recording, vibe in updates:
                    if valid is not None and recording not in valid:
                        continue
                    wrote = acousticbrainz_projection.put(
                        self.conn, recording, vibe, score, existing=True) or wrote
                if wrote:
                    queue_refresh(self.conn)
            where = 'WHERE group_key=?'
            params = [ACOUSTICBRAINZ]
            if expected_revision is not None:
                where += ' AND revision=?'
                params.append(expected_revision)
            if expected_cursor is not _UNSET:
                where += ' AND cursor=?'
                params.append(expected_cursor)
            if cursor is None:
                self.conn.execute('DELETE FROM rec_vibe_pending ' + where, params)
            else:
                self.conn.execute('UPDATE rec_vibe_pending SET cursor=? ' + where, [str(cursor), *params])
            return True

    @synchronized
    def pending(self, *, include_acousticbrainz=True):
        select = 'SELECT group_key,revision,cursor FROM rec_vibe_pending '
        return (self.conn.execute(select + 'WHERE group_key=?', (ORIGINALS,)).fetchone()
                or self.conn.execute(select + 'NOT INDEXED WHERE group_key GLOB ? ORDER BY position LIMIT 1',
                                     (JOINT_ARTIST + '*',)).fetchone()
                or self.conn.execute(select + 'WHERE group_key=?', (REFRESH,)).fetchone()
                or self.conn.execute(select + 'WHERE position>0 AND group_key<>? ORDER BY position LIMIT 1',
                                     ('' if include_acousticbrainz else ACOUSTICBRAINZ,)).fetchone())

    @finalizer
    @synchronized
    def fanout(self, limit=32):
        worked, remaining = False, limit
        identities = {}
        with self.conn.atomic():
            for _ in range(limit):
                if not remaining:
                    break
                check_stopping()
                pending = self.pending(include_acousticbrainz=False)
                if not pending:
                    break
                worked = True
                key, revision, cursor = pending
                joint = key.startswith(JOINT_ARTIST)
                if joint:
                    rows = self._joint_artist_page(key, cursor, remaining)
                elif key.startswith(RECORDING_ARTIST):
                    rows = self.conn.execute('SELECT r.identity_key FROM recordings r JOIN ('
                        + recording_library.ENRICHMENT_SQL + ') scope ON scope.recording_id=r.id '
                        'WHERE COALESCE(r.effective_artist,r.artist)=(SELECT COALESCE(effective_artist,artist) '
                        'FROM recordings WHERE id=?) AND r.identity_key>? '
                        'ORDER BY r.identity_key LIMIT ?',
                        (int(key[len(RECORDING_ARTIST):]), cursor, remaining)).fetchall()
                elif key == REFRESH:
                    rows = self.conn.execute('SELECT r.identity_key FROM recordings r JOIN ('
                        + recording_library.ENRICHMENT_SQL + ') scope ON scope.recording_id=r.id '
                        'WHERE r.identity_key>? ORDER BY r.identity_key LIMIT ?', (cursor, remaining)).fetchall()
                elif key == ORIGINALS:
                    rows = self.conn.execute('SELECT r.identity_key FROM recordings r JOIN ('
                        + recording_library.ENRICHMENT_SQL + ') scope ON scope.recording_id=r.id '
                        'WHERE r.identity_key>? AND ('
                        'EXISTS (SELECT 1 FROM recording_vibes v WHERE v.recording_id=r.id AND v.measurement_id IS NOT NULL) '
                        'OR EXISTS (SELECT 1 FROM sample_attributes s WHERE s.recording_id=r.id AND s.file_status=\'ready\')) '
                        'ORDER BY r.identity_key LIMIT ?', (cursor, remaining)).fetchall()
                else:
                    where, args = self._cohort(*json.loads(key))
                    # Own measurements do not consume cohort estimates. A
                    # partial recording still appears through any fallback
                    # channel; cyclic refreshes above visit Library and Discovery.
                    rows = self.conn.execute('SELECT DISTINCT r.identity_key FROM recording_vibes v '
                        'JOIN (' + recording_library.ENRICHMENT_SQL + ') scope ON scope.recording_id=v.recording_id '
                        f'JOIN recordings r ON r.id=v.recording_id WHERE {where} AND v.measurement_id IS NULL '
                        'AND r.identity_key>? '
                        'ORDER BY r.identity_key LIMIT ?', (*args, cursor, remaining)).fetchall()
                identities.update(dict.fromkeys(row[-1] for row in rows if row[-1] is not None))
                self.conn.execute('DELETE FROM rec_vibe_pending WHERE group_key=? AND revision=? AND cursor=?',
                                  (key, revision, cursor))
                if len(rows) == remaining:
                    self.conn.execute('INSERT INTO rec_vibe_pending(group_key,revision,cursor) VALUES (?,?,?)',
                                      (key, revision, rows[-1][0]))
                elif key == REFRESH:
                    # Changes behind the completed cursor get one follow-up pass.
                    self.conn.execute('UPDATE rec_vibe_pending SET group_key=? WHERE group_key=?', (REFRESH, FOLLOWING))
                elif joint and revision > 1:
                    self.conn.execute('INSERT INTO rec_vibe_pending(group_key) VALUES (?)', (key,))
                log.debug('Vibe dispatch phase=%s count=%d done=%s', key, len(rows), len(rows) < remaining)
                remaining -= len(rows)
            content_work.enqueue(self.conn, identities)
        return worked

    def _joint_artist_page(self, key, cursor, limit):
        vibe, artist = key[len(JOINT_ARTIST):].split(':')
        # Page the artist index before checking targets. A full page can contain
        # only sampled recordings or duplicate YouTube sources and still advance.
        return self.conn.execute(f'''WITH page AS MATERIALIZED (
                SELECT DISTINCT c.entry_id,e.recording_id FROM {self.entry_artists_table} c
                JOIN track_sources e ON e.id=c.entry_id
                WHERE c.artist_id=? AND c.entry_id>? ORDER BY c.entry_id LIMIT ?)
            SELECT page.entry_id, CASE WHEN NOT EXISTS (
                SELECT 1 FROM recording_vibes v WHERE v.recording_id=r.id AND v.vibe=?
                AND v.source='audio_measurement'
            ) AND NOT EXISTS (
                SELECT 1 FROM track_sources e JOIN {self.entry_artists_table} c ON c.entry_id=e.id
                WHERE e.recording_id=r.id AND c.artist_id=? AND c.entry_id<page.entry_id
            ) THEN r.identity_key END
            FROM page JOIN recordings r ON r.id=page.recording_id ORDER BY page.entry_id''',
            (int(artist), int(cursor) if cursor else -1, limit, vibe, int(artist))).fetchall()

    @staticmethod
    def _cohort(kind, artist, genre):
        return {'artist_genre': ('v.artist_key=? AND v.subgenre_key=?', (artist, genre)),
                'artist': ('v.artist_key=?', (artist,)), 'genre': ('v.subgenre_key=?', (genre,))}[kind]

    @finalizer
    @synchronized
    def queue(self, keys):
        keys = tuple(keys)
        with self.conn.atomic():
            self._queue(key for key in keys if key != REFRESH)
            if REFRESH in keys:
                self._request_refresh('manual')

    @snapshot_read
    def labeled(self, limit):
        return vibe_score_labels.pending(self.conn, recording_library.ENRICHMENT_SQL, limit)

    @snapshot_read
    def unused_labels(self, limit):
        return vibe_score_labels.unused(self.conn, limit)

    @snapshot_read
    def label_cleanup_due(self):
        return vibe_score_labels.cleanup_pending(self.conn)

    @finalizer
    @synchronized
    def retire_labels(self, measurements, predictions, limit):
        with self.conn.atomic():
            return vibe_score_labels.retire(self.conn, measurements, predictions, limit)

    @finalizer
    @synchronized
    def queue_recordings(self, keys):
        with self.conn.atomic():
            content_work.enqueue(self.conn, keys, bump=False)

    def _queue(self, keys):
        self.conn.executemany('INSERT INTO rec_vibe_pending(group_key) VALUES (?) '
            "ON CONFLICT(group_key) DO UPDATE SET revision=revision+1,cursor=''", [(key,) for key in keys])

    def _request_refresh(self, reason):
        active = self.conn.execute('SELECT cursor FROM rec_vibe_pending WHERE group_key=?', (REFRESH,)).fetchone()
        phase = FOLLOWING if active and active[0] else REFRESH
        queued = bool(self.conn.execute('INSERT OR IGNORE INTO rec_vibe_pending(group_key) VALUES (?)', (phase,)).rowcount)
        log.debug('Vibe refresh requested reason=%s phase=%s queued=%s', reason, phase, queued)

    @synchronized
    def current_facts(self, rid):
        rows = [dict(row) for row in self.conn.execute(
            'SELECT v.*,m.input_digest FROM recording_vibes v LEFT JOIN measurements m ON m.id=v.measurement_id '
            'WHERE v.recording_id=? ORDER BY v.vibe', (rid,))]
        ids = [sid for sid, in self.conn.execute('SELECT s.sample_id FROM recording_vibes v '
            'JOIN measurement_samples s ON s.measurement_id=v.measurement_id '
            'WHERE v.recording_id=? ORDER BY v.vibe,s.sample_id', (rid,))]
        return rows, ids

    @synchronized
    def input_facts(self, keys, *, run_offset=0):
        result = {}
        with ExitStack() as guards:
            guards.enter_context(keyed_reads(self._store, 'recordings', keys))
            unique_keys = list(dict.fromkeys(keys))
            ids = {}
            for batch in chunked(unique_keys):
                marks = in_placeholders(batch)
                ids.update(self.conn.execute(
                    f'SELECT identity_key,id FROM recordings WHERE identity_key IN ({marks})', batch))
            for table in ('sample_attributes', 'track_sources', 'rec_musical_links'):
                guards.enter_context(keyed_reads(self._store, table, ids.values()))
            unique_rids = list(dict.fromkeys(ids.values()))
            entries = []
            sources = set()
            artists_by_rid = {rid: [] for rid in unique_rids}
            for batch in chunked(unique_rids):
                marks = in_placeholders(batch)
                entries.extend(r[0] for r in self.conn.execute(
                    f'SELECT id FROM track_sources WHERE recording_id IN ({marks})', batch))
                sources.update(r[0] for r in self.conn.execute(
                    'SELECT DISTINCT l.source_key FROM rec_musical_links l '
                    'JOIN rec_musical_sources s USING(source_key) '
                    f"WHERE l.recording_id IN ({marks}) AND s.scope IN ('recording','artist','release')",
                    batch))
                for rid, aid in self.conn.execute(
                        'SELECT DISTINCT e.recording_id,a.artist_id FROM track_sources e '
                        f'JOIN {self.entry_artists_table} a ON a.entry_id=e.id '
                        f'WHERE e.recording_id IN ({marks}) ORDER BY e.recording_id,a.artist_id',
                        batch):
                    bucket = artists_by_rid[rid]
                    if len(bucket) < 17:
                        bucket.append(aid)
            for table in (self.entry_artists_table, 'track_sources', 'unresolved_items'):
                guards.enter_context(keyed_reads(self._store, table, entries))
            guards.enter_context(keyed_reads(self._store, 'rec_musical_sources', sources))
            video_cache = {}
            for key in keys:
                check_stopping()
                rid = ids.get(key)
                artists = artists_by_rid.get(rid, []) if rid is not None else []
                rows = self.conn.execute(
                    'WITH runs AS (SELECT run_id,video_id,MAX(captured_at) AS captured,COUNT(*) AS ready_count '
                    "FROM sample_attributes WHERE recording_id=? AND file_status='ready' GROUP BY run_id,video_id "
                    'ORDER BY ready_count DESC,captured DESC,video_id DESC,run_id DESC LIMIT ? OFFSET ?) '
                    'SELECT s.id,s.run_id,s.point,s.video_id,s.filename,s.content_digest,r.captured '
                    'FROM runs r JOIN sample_attributes s ON s.run_id=r.run_id AND s.video_id=r.video_id '
                    "WHERE s.recording_id=? AND s.file_status='ready' "
                    'ORDER BY r.ready_count DESC,r.captured DESC,r.video_id DESC,r.run_id DESC,s.point',
                    (rid, CAPTURE_RUN_PAGE + 1, run_offset, rid)) if rid is not None else ()
                runs = {}
                next_run_offset = None
                for row in rows:
                    sample = dict(row)
                    order = (sample.pop('captured'), sample['video_id'], sample['run_id'])
                    if len(runs) == CAPTURE_RUN_PAGE and order not in runs:
                        next_run_offset = run_offset + CAPTURE_RUN_PAGE
                        break
                    runs.setdefault(order, []).append(sample)
                sources_by_video = {}
                for video in sorted({order[1] for order in runs}):
                    if video not in video_cache:
                        video_cache[video] = audio_vibe_inputs.read_facts(self.conn, video, store=self._store)
                    sources_by_video[video] = video_cache[video]
                result[key] = {'artists': artists, 'runs': runs, 'sources': sources_by_video, 'recording': rid,
                               'next_run_offset': next_run_offset}
        return result

    @synchronized
    def cohort_rows(self, key, after, limit):
        where, args = self._cohort(*json.loads(key))
        with keyed_reads(self._store, 'measurements', []), column_group_reads(self._store, 'recordings', 'identity'):
            return [tuple(row) for row in self.conn.execute(
                'SELECT v.recording_id,r.identity_key,m.id,m.vibe,m.score,m.support FROM recording_vibes v '
                'JOIN (' + recording_library.ENRICHMENT_SQL + ') scope ON scope.recording_id=v.recording_id '
                'JOIN recordings r ON r.id=v.recording_id JOIN measurements m ON m.id=v.measurement_id '
                f"WHERE {where} AND m.source='audio_measurement' AND v.source='audio_measurement' "
                'AND m.support>0 '
                'AND (v.recording_id,v.vibe)>(?,?) ORDER BY v.recording_id,v.vibe LIMIT ?',
                (*args, *after, limit))]

    @synchronized
    def joint_training_rows(self, vibe, limit):
        return vibe_model_queries.training_rows(self.conn, vibe, limit)

    @synchronized
    def album_facts(self, recordings):
        return vibe_model_queries.album_facts(self.conn, recordings)

    @synchronized
    def joint_album_facts(self, keys):
        ids = {}
        with keyed_reads(self._store, 'recordings', keys):
            for batch in chunked(keys):
                marks = in_placeholders(batch)
                ids.update(self.conn.execute(
                    f'SELECT identity_key,id FROM recordings WHERE identity_key IN ({marks})', batch))
        with keyed_reads(self._store, 'track_sources', ids.values()):
            albums = vibe_model_queries.album_facts(self.conn, ids.values())
        return ids, albums

    @lookup_read
    def joint_revision(self):
        return str(self.conn.execute('SELECT evidence_revision FROM rec_vibe_pending WHERE position=0').fetchone()[0])

    @synchronized
    def accuracy_revision(self):
        # TEMP snapshot revisions cannot see another connection. This durable
        # counter changes only with evidence consumed by retrospective accuracy.
        revisions = getattr(self._store, '_snapshot_revisions', None)
        if revisions is not None:
            row = self.conn.execute('SELECT accuracy_revision FROM rec_vibe_pending WHERE position=0').fetchone()
            return (revisions, row[0]) if row is not None else None

    @synchronized
    def accuracy_observations(self, vibe):
        # The shared Library-plus-Discovery scope prevents orphaned scored rows
        # from changing what the listener sees. Undated audio cannot prove the
        # holdout order, even when another measurement has a date.
        # Scan measurement history sequentially, then look up forecasts only for
        # its eligible recordings. Otherwise SQLite may scan all predictions to
        # satisfy the window order, despite the much smaller first_audio set.
        return [tuple(row) for row in self.conn.execute(f'''
            WITH scope AS NOT MATERIALIZED ({recording_library.ENRICHMENT_SQL}),
            first_audio AS MATERIALIZED (
                SELECT m.recording_id,min(m.measured_at) FILTER (WHERE m.support>0) AS first_at
                FROM measurements m NOT INDEXED JOIN scope USING(recording_id)
                WHERE m.vibe=? AND m.source='audio_measurement'
                GROUP BY m.recording_id
                HAVING count(*)=count(m.measured_at)
                   AND count(*) FILTER (WHERE m.support>0)>0
            ), scored AS (
                SELECT m.recording_id,m.score,a.first_at,
                       row_number() OVER (PARTITION BY m.recording_id ORDER BY m.measured_at,m.id) AS ordinal
                FROM first_audio a JOIN measurements m USING(recording_id)
                WHERE m.vibe=? AND m.source='audio_measurement' AND m.support>0
            ), recent AS (
                SELECT recording_id,score,
                       row_number() OVER (PARTITION BY recording_id ORDER BY predicted_at DESC,id DESC) AS ordinal
                FROM first_audio a CROSS JOIN predictions p USING(recording_id)
                WHERE p.vibe=? AND p.support>0 AND p.predicted_at<a.first_at
            )
            SELECT s.recording_id,s.score,s.first_at,
                   max(r.score) FILTER (WHERE r.ordinal=2),
                   max(r.score) FILTER (WHERE r.ordinal=1),count(r.recording_id)
            FROM scored s LEFT JOIN recent r
              ON r.recording_id=s.recording_id AND r.ordinal<=2
            WHERE s.ordinal=1
            GROUP BY s.recording_id
        ''', (vibe, vibe, vibe))]

    @synchronized
    def overlay_rows(self, keys):
        ids = {}
        with column_group_reads(self._store, 'recordings', 'identity'):
            for batch in chunked(keys):
                ids.update(self.conn.execute(
                    'SELECT id,identity_key FROM recordings WHERE identity_key IN ('
                    + in_placeholders(batch) + ')', batch))
        # The served fits view checks the selected MusicBrainz ID for provider
        # estimates. Other recording metadata cannot change these results.
        rows = []
        with column_group_reads(self._store, 'recordings', 'vibe_evidence'), \
                keyed_reads(self._store, 'recording_vibes', ids):
            for batch in chunked(ids):
                rows.extend((ids[row['recording_id']], dict(row)) for row in self.conn.execute(
                    'SELECT recording_id,vibe,score,support,source,recordings,variance,prediction_id '
                    'FROM served_vibe_fits WHERE recording_id IN (' + in_placeholders(batch) + ') AND support>0',
                    batch))
        return rows

    @snapshot_read
    def fit_scores(self, keys, preset):
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        result = {}
        with keyed_reads(self._store, 'recordings', keys):
            for batch in chunked(keys):
                marks = in_placeholders(batch)
                result.update(self.conn.execute(f'''
                    WITH requested AS MATERIALIZED (
                        SELECT id,identity_key FROM recordings
                        WHERE identity_key IN ({marks})
                    )
                    SELECT r.identity_key, max(fit.score)
                    FROM served_vibe_fits fit JOIN requested r ON r.id=fit.recording_id
                    WHERE fit.recording_id IN (SELECT id FROM requested)
                      AND fit.vibe=? AND fit.support>0
                    GROUP BY r.identity_key
                ''', (*batch, preset)))
        return result

    @snapshot_read
    def ranking_fits(self, keys, preset):
        """Read score and confidence inputs together, without opening profiles."""
        keys = tuple(dict.fromkeys(keys))
        if not keys:
            return {}
        result = {}
        with keyed_reads(self._store, 'recordings', keys):
            for batch in chunked(keys):
                marks = in_placeholders(batch)
                for row in self.conn.execute(f'''
                    WITH requested AS MATERIALIZED (
                        SELECT id,identity_key FROM recordings
                        WHERE identity_key IN ({marks})
                    )
                    SELECT r.identity_key,fit.score,fit.support,fit.source,fit.variance
                    FROM served_vibe_fits fit JOIN requested r ON r.id=fit.recording_id
                    WHERE fit.recording_id IN (SELECT id FROM requested)
                      AND fit.vibe=? AND fit.support>0
                ''', (*batch, preset)):
                    result[row['identity_key']] = dict(row)
        return result

    @snapshot_read
    def confidence_rows(self):
        return self.conn.execute(f'''
            WITH eligible AS NOT MATERIALIZED ({recording_library.ENRICHMENT_SQL})
            SELECT fit.vibe,fit.support,fit.variance
            FROM served_vibe_fits fit
            JOIN eligible USING(recording_id)
            JOIN vibe_definitions d ON d.vibe=fit.vibe AND d.kind='specialist'
            WHERE fit.source IN ('artist','artist_genre','genre')
              AND fit.variance IS NOT NULL AND fit.support>0
        ''').fetchall()

    @contextmanager
    def report_reader(self):
        if getattr(self._store, '_read_only', False) or getattr(self._lock, 'held_by_current_thread', False):
            yield self
        else:
            with self._store.read_view(pinned=True) as view:
                yield type(self)(view)

    @snapshot_read
    def measured_scores(self, *, preset=None):
        selection = 'AND fit.vibe=?' if preset is not None else ''
        params = () if preset is None else (preset,)
        return self.conn.execute(f'''
            WITH eligible AS NOT MATERIALIZED ({recording_library.ENRICHMENT_SQL})
            SELECT fit.vibe, fit.score
            FROM recording_vibes fit
            JOIN vibe_definitions d ON fit.vibe=d.vibe AND d.kind='specialist'
            JOIN eligible USING(recording_id)
            WHERE fit.source='audio_measurement' AND fit.support>0 {selection}
        ''', params).fetchall()

    def memoized_report(self, key, calculate):
        source = getattr(self._store, '_evidence_source', self._store)
        cache = getattr(source, '_vibe_report_cache', None)
        if key == 'vibe-category-boundaries':
            if not getattr(self._store, '_read_only', False) and not getattr(self._lock, 'held_by_current_thread', False):
                with self._store.read_view(pinned=False) as view:
                    stamp = source.db_epoch(view.conn)
                    if stamp is not None and cache is not None and (entry := cache.get(key)) is not None and entry[0] == stamp:
                        return entry[1]
                    value = calculate(type(self)(view))
                    if stamp is not None:
                        if cache is None:
                            cache = {}
                            source._vibe_report_cache = cache
                        cache[key] = (stamp, value)
                    return value
            with self._lock:
                stamp = source.db_epoch(self.conn)
                if stamp is not None and cache is not None and (entry := cache.get(key)) is not None and entry[0] == stamp:
                    return entry[1]
                value = self._store.memoized_read(key, lambda: calculate(self))
                if stamp is not None:
                    if cache is None:
                        cache = {}
                        source._vibe_report_cache = cache
                    cache[key] = (stamp, value)
                return value
        with self.report_reader() as reader:
            return reader._store.memoized_read(key, lambda: calculate(reader))

    @snapshot_read
    def training_coverage(self, *, boundaries):
        values = ','.join('(?, ?)' for _ in boundaries)
        parameters = tuple(value for entry in boundaries.items() for value in entry)
        rows = self.conn.execute(f'''
            WITH eligible AS NOT MATERIALIZED ({recording_library.ENRICHMENT_SQL}),
            match_ranges(vibe, floor) AS (VALUES {values}),
            recording_scores AS MATERIALIZED (
                SELECT fit.vibe, fit.recording_id,
                       max(fit.score) FILTER (WHERE fit.source='audio_measurement') AS sample_score,
                       max(fit.score) AS score
                FROM served_vibe_fits fit CROSS JOIN vibe_definitions d ON fit.vibe=d.vibe AND d.kind='specialist'
                JOIN eligible e USING(recording_id)
                WHERE fit.support>0
                GROUP BY fit.vibe, fit.recording_id
            ), play_counts AS MATERIALIZED (
                SELECT e.recording_id, count(*) AS plays
                FROM play_event_subjects p
                LEFT JOIN recordings r ON p.recording_id IS NULL AND r.identity_key=p.identity_key
                JOIN eligible e ON e.recording_id=coalesce(p.recording_id, r.id)
                GROUP BY e.recording_id
            ), play_total AS (
                SELECT coalesce(sum(plays), 0) AS total FROM play_counts
            ), eligible_total AS (
                SELECT count(*) AS total FROM eligible
            ), playback AS (
                SELECT f.vibe, sum(p.plays) AS matching_plays
                FROM play_counts p JOIN recording_scores f USING(recording_id)
                JOIN match_ranges r USING(vibe)
                WHERE f.score>=r.floor
                GROUP BY f.vibe
            ), coverage AS (
                SELECT f.vibe,
                       count(f.sample_score) AS sampled_total,
                       count(*) FILTER (WHERE f.sample_score IS NULL) AS predicted_total,
                       count(f.sample_score) FILTER (WHERE f.score>=r.floor) AS sampled_matches,
                       count(*) FILTER (WHERE f.sample_score IS NULL AND f.score>=r.floor) AS predicted_matches
                FROM recording_scores f
                JOIN match_ranges r USING(vibe)
                GROUP BY f.vibe
            )
            SELECT d.vibe, e.total AS eligible_total,
                   coalesce(c.sampled_total, 0) AS sampled_total,
                   coalesce(c.predicted_total, 0) AS predicted_total,
                   c.sampled_matches, c.predicted_matches,
                   coalesce(b.matching_plays, 0) AS matching_plays,
                   plays.total AS play_total, r.floor IS NOT NULL AS has_reference
            FROM vibe_definitions d JOIN match_ranges r USING(vibe) LEFT JOIN coverage c USING(vibe)
            LEFT JOIN playback b USING(vibe)
            CROSS JOIN eligible_total e CROSS JOIN play_total plays
            WHERE d.kind='specialist'
        ''', parameters)
        stats = {row['vibe']: dict(row) for row in rows}
        distributions = self.conn.execute(f'''
            WITH eligible AS NOT MATERIALIZED ({recording_library.ENRICHMENT_SQL})
            , score_bands AS (
                SELECT fit.vibe, fit.recording_id,
                       CASE WHEN fit.source='audio_measurement' THEN 'sample' ELSE 'predicted' END AS kind,
                       min(9, max(0, CAST(fit.score * 10 AS INTEGER))) AS band
                FROM served_vibe_fits fit
                JOIN vibe_definitions d ON d.vibe=fit.vibe AND d.kind='specialist'
                JOIN eligible USING(recording_id)
                WHERE fit.support>0
            )
            SELECT vibe, kind, band, count(DISTINCT recording_id) AS songs
            FROM score_bands
            GROUP BY vibe, kind, band
        ''')
        for row in stats.values():
            row['sample_distribution'] = [0] * 10
            row['predicted_distribution'] = [0] * 10
        for row in distributions:
            stats[row['vibe']][f"{row['kind']}_distribution"][row['band']] = row['songs']
        return stats

    @synchronized
    def ranked(self, vibe, limit):
        return [dict(row) for row in self.conn.execute(
            'SELECT fit.recording_id,fit.score,fit.support,fit.source '
            'FROM served_vibe_fits fit '
            f'JOIN ({recording_library.ENRICHMENT_SQL}) e ON e.recording_id=fit.recording_id '
            'WHERE fit.vibe=? ORDER BY fit.score DESC,fit.recording_id LIMIT ?', (vibe, limit))]
