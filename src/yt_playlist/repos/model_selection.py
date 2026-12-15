"""Queryable model run headers with comparison, forecast and restore files."""
import json
from base64 import b64decode, b64encode

from yt_playlist.repos import recommendation_work
from yt_playlist.repos.state_document_files import MODEL_RUNS
from yt_playlist.core.db_revisions import setting_reads
from yt_playlist.repos.base import Repo, synchronized, snapshot_read, lookup_read
from yt_playlist.core.sql import in_placeholders


class ModelSelectionRepo(Repo):
    @lookup_read
    def schedule_state(self):
        with setting_reads(self._store, ('daily_model_schedule',)):
            return recommendation_work.read(self.conn, 'daily_model_schedule')

    @synchronized
    def publish_schedule(self, next_at, now):
        with self.conn.atomic():
            recommendation_work.write(self.conn, 'daily_model_schedule', {'next_at': next_at}, now)

    @lookup_read
    def latest_daily_selection(self):
        row = self.conn.execute("SELECT id FROM rec_model_selection_runs "
            "WHERE result_kind='daily' ORDER BY id DESC LIMIT 1").fetchone()
        return self.selection_run(row[0]) if row else None

    @snapshot_read
    def retention_facts(self, limit, cutoff):
        expired = [row[0] for row in self.conn.execute(
            "SELECT id FROM rec_model_selection_runs WHERE forecast_started_at<?", (cutoff,))]
        return {'recent': [row[0] for row in self.conn.execute(
                    'SELECT id FROM rec_model_selection_runs ORDER BY id DESC LIMIT ?', (limit,))],
                'expired': [run for run_id in expired if (run := self.selection_run(run_id)) is not None]}

    @synchronized
    def prune(self, keep, frozen, expired):
        with self.conn.atomic():
            qs = in_placeholders(keep) or 'NULL'
            for identity, in self.conn.execute(f'SELECT id FROM rec_model_selection_runs WHERE id NOT IN ({qs})', tuple(keep)):
                MODEL_RUNS.clear(self.conn, f'restore:{identity}')
            for encoded, identity in frozen:
                self._write_result(identity, json.loads(encoded))
            for identity in expired:
                MODEL_RUNS.clear(self.conn, f'forecast:{identity}')
                self.conn.execute('UPDATE rec_model_selection_runs SET forecast_started_at=NULL WHERE id=?', (identity,))

    @lookup_read
    def selection_runs_count(self) -> int:
        return int(self.conn.execute('SELECT COUNT(*) FROM rec_model_selection_runs').fetchone()[0])

    @lookup_read
    def selection_runs(self, limit=6, offset=0):
        return [self.selection_run(row[0]) for row in self.conn.execute(
            'SELECT id FROM rec_model_selection_runs ORDER BY id DESC LIMIT ? OFFSET ?',
            (int(limit), max(0, int(offset))))]

    @lookup_read
    def selection_run(self, run_id):
        row = self.conn.execute('SELECT id FROM rec_model_selection_runs WHERE id=?', (run_id,)).fetchone()
        return {'id': row['id'], **MODEL_RUNS.read(self.conn, f'result:{run_id}')} if row else None

    @synchronized
    def start_selection(self, now, result):
        if result.get('kind') == 'product':
            raise ValueError('Live recommendation trials are retired')
        with self.conn.atomic():
            cur = self.conn.execute(
                'INSERT INTO rec_model_selection_runs(started_at,result_kind,identity_version) VALUES (?,?,2)',
                (now, result.get('kind')))
            MODEL_RUNS.write(self.conn, f'result:{cur.lastrowid}', result)
        return cur.lastrowid

    @synchronized
    def save_previous(self, run_id, rows):
        with self.conn.atomic():
            run = self.conn.execute('SELECT id FROM rec_model_selection_runs WHERE id=?',
                                    (run_id,)).fetchone()
            if run and MODEL_RUNS.reference(self.conn, f'restore:{run_id}') is not None:
                return
            rows = sorted(rows)
            if not rows:
                return
            if run is None:
                raise ValueError('Model restore artifact has no selection run')
            if len({key for key, _ in rows}) != len(rows):
                raise ValueError('Duplicate recording in model restore artifact')
            MODEL_RUNS.write(self.conn, f'restore:{run_id}', [(key, b64encode(vector).decode('ascii')) for key, vector in rows])

    @synchronized
    def write_result(self, run_id, encoded):
        with self.conn.atomic():
            self._write_result(run_id, json.loads(encoded))

    def _write_result(self, run_id, value):
        if self.conn.execute('UPDATE rec_model_selection_runs SET result_kind=? WHERE id=?', (value.get('kind'), run_id)).rowcount:
            MODEL_RUNS.write(self.conn, f'result:{run_id}', value)

    @synchronized
    def insert_forecast(self, run_id, now, encoded):
        with self.conn.atomic():
            row = self.conn.execute('SELECT id FROM rec_model_selection_runs WHERE id=?', (run_id,)).fetchone()
            if row is None:
                raise ValueError('Model forecast has no selection run')
            series = MODEL_RUNS.read(self.conn, f'forecast:{run_id}') or []
            if any(at == now for at, _ in series):
                return
            series.append([now, encoded])
            series.sort(key=lambda entry: entry[0])
            MODEL_RUNS.write(self.conn, f'forecast:{run_id}', series)
            self.conn.execute('UPDATE rec_model_selection_runs SET forecast_started_at=? WHERE id=?', (series[0][0], run_id))

    @lookup_read
    def model_forecasts(self, run_id):
        return [{'made_at': at, **json.loads(value)} for at, value in MODEL_RUNS.read(self.conn, f'forecast:{run_id}') or []]

    @snapshot_read
    def restore_facts(self, run_id):
        row = self.conn.execute('SELECT identity_version FROM rec_model_selection_runs '
                                'WHERE id=?', (run_id,)).fetchone()
        return {'identity_version': row['identity_version'], 'result': MODEL_RUNS.read(self.conn, f'result:{run_id}'),
                'vectors': [(key, b64decode(vector, validate=True)) for key, vector in
                            MODEL_RUNS.read(self.conn, f'restore:{run_id}') or []]} if row else None

    @lookup_read
    def selection_play_keys(self, start, end):
        return {row['identity_key'] for row in self.conn.execute(
            'SELECT DISTINCT identity_key FROM play_event_subjects WHERE played_at>=? AND played_at<?', (start, end))}
