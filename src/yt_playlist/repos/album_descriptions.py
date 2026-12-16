"""Paid requests, results and usage in one SQLite transaction."""
from contextlib import contextmanager
import json

from yt_playlist.repos import paid_description_access
from yt_playlist.repos import album_catalog as albums
from yt_playlist.repos.base import Repo, lookup_read, synchronized
from yt_playlist.core.sql import in_placeholders
from yt_playlist.repos.state_document_files import PROVIDERS


REQUEST_COLUMNS = (
    'id', 'album_id', 'request_key', 'prompt_key', 'resolution_status', 'legacy_identity',
    'status', 'claim_token', 'lease_until', 'attempt_count', 'credential_key', 'authorized_at',
    'retry_at', 'created_at', 'updated_at',
)


class AlbumDescriptionsRepo(Repo):
    @contextmanager
    def transaction(self):
        """Reserve the writer before making an admission or completion decision."""
        with self._lock:
            if self.conn.in_transaction:
                raise ValueError('Paid request admission requires its own transaction')
            self.conn.execute('BEGIN IMMEDIATE')
            try:
                yield
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

    @lookup_read
    def summary(self, completed_status, pending_states):
        completed = self.conn.execute(
            'SELECT COUNT(DISTINCT album_id) FROM album_description_requests WHERE status=?',
            (completed_status,)).fetchone()[0]
        pending = self.conn.execute('SELECT 1 FROM album_description_requests WHERE status IN ('
            + in_placeholders(pending_states) + ') LIMIT 1', pending_states).fetchone() is not None
        return completed, pending

    @lookup_read
    def album_by_id(self, album_id):
        row = self.conn.execute('SELECT id FROM albums WHERE id=?', (album_id,)).fetchone()
        return self.canonical_album(row[0]) if row else None

    @lookup_read
    def album_by_browse_id(self, browse_id):
        return albums.lookup(self.conn, browse_id)

    @lookup_read
    def canonical_album(self, album_id):
        row = self.conn.execute('SELECT COALESCE(canonical_album_id,id) FROM albums WHERE id=?',
                                (album_id,)).fetchone()
        return row[0] if row else album_id

    @lookup_read
    def request_for(self, album_id, prompt_key, status_order):
        album_id = self.canonical_album(album_id)
        ordering = 'CASE status ' + ' '.join('WHEN ? THEN ?' for _ in status_order) + ' ELSE ? END'
        parameters = [value for index, status in enumerate(status_order) for value in (status, index)]
        row = self.conn.execute('SELECT id FROM album_description_requests WHERE prompt_key=? AND '
            'album_id IN (SELECT ? UNION ALL SELECT id FROM albums WHERE canonical_album_id=?) '
            'ORDER BY ' + ordering + ',id LIMIT 1',
            (prompt_key, album_id, album_id, *parameters, len(status_order))).fetchone()
        return row[0] if row else None

    @lookup_read
    def request(self, request_id):
        row = self.conn.execute(
            f'SELECT {", ".join(REQUEST_COLUMNS)} FROM album_description_requests WHERE id=? AND usage_id IS NULL',
            (request_id,)).fetchone()
        if row is None:
            return None
        result = dict(zip(REQUEST_COLUMNS, row, strict=True))
        value = PROVIDERS.read(self.conn, f'description:{request_id}')
        result['outcome_json'] = json.dumps(value) if value is not None else None
        return result

    @lookup_read
    def successful_result(self, album_id):
        album_id = self.canonical_album(album_id)
        row = self.conn.execute("SELECT id FROM album_description_requests WHERE status='ready' AND album_id IN "
            '(SELECT ? UNION ALL SELECT id FROM albums WHERE canonical_album_id=?) '
            "AND outcome_status IS NOT 'unavailable' "
            'ORDER BY result_created_at DESC,result_order DESC LIMIT 1', (album_id, album_id)).fetchone()
        return json.dumps(PROVIDERS.read(self.conn, f'description:{row[0]}')) if row else None

    @lookup_read
    def usage(self, period):
        return self.conn.execute('SELECT COALESCE(sum(units),0) FROM album_description_requests '
            "WHERE usage_id IS NOT NULL AND provider='deepseek' AND period=? AND usage_kind='requests'",
            (period,)).fetchone()[0]

    @lookup_read
    def access_rows(self, credential, now, sticky_status):
        states = (paid_description_access.read(self.conn, 'credential', credential),
                  paid_description_access.read(self.conn, 'host', ''))
        return [{'status': row['status'], 'retry_at': row['retry_at']} for row in states
                if row and row.get('status') is not None
                and (row['status'] == sticky_status or (row.get('retry_at') or 0) > now)]

    @lookup_read
    def access_state(self, scope, credential):
        return paid_description_access.read(self.conn, scope, credential)

    @lookup_read
    def active_request(self, states):
        cursor = self.conn.execute('SELECT id,status,lease_until FROM album_description_requests WHERE status IN ('
                                  + in_placeholders(states) + ') LIMIT 1', states)
        row = cursor.fetchone()
        return dict(zip(('id', 'status', 'lease_until'), row)) if row else None

    @lookup_read
    def counted_attempt(self, request_id, attempt):
        row = self.conn.execute('SELECT period,units FROM album_description_requests WHERE request_id=? '
            "AND attempt_number=? AND usage_kind='requests'", (request_id, attempt)).fetchone()
        return tuple(row) if row else None

    @synchronized
    def expire_request(self, request_id, status, keep_token, now):
        self._writable_request(request_id)
        self.conn.execute('UPDATE album_description_requests SET status=?,lease_until=0,'
            'claim_token=CASE WHEN ? THEN claim_token ELSE NULL END,updated_at=? WHERE id=? AND usage_id IS NULL',
            (status, keep_token, now, request_id))

    @synchronized
    def reserve(self, album_id, prompt_key, key, request_id, attempt, token, credential, lease_until, period, now,
                *, initial_status, claimed_status):
        if request_id is not None:
            prior = self._writable_request(request_id)
            if (self.canonical_album(prior['album_id']), prior['prompt_key']) != (self.canonical_album(album_id), prompt_key):
                raise ValueError('Album description request ownership is immutable')
            if attempt < prior['attempt_count']:
                raise ValueError('Counted description attempts cannot be reset')
        if type(attempt) is not int or attempt < 1:
            raise ValueError('Usage requires its actual request attempt')
        if request_id is None:
            request_id = self.conn.execute('INSERT INTO album_description_requests('
                'album_id,request_key,prompt_key,resolution_status,status,attempt_count,created_at,updated_at) '
                "VALUES (?,?,?,'resolved',?,0,?,?)", (album_id, key, prompt_key, initial_status, now, now)).lastrowid
        self.conn.execute('UPDATE album_description_requests SET status=?,claim_token=?,lease_until=?,'
            'attempt_count=?,credential_key=?,authorized_at=NULL,retry_at=0,updated_at=? WHERE id=?',
            (claimed_status, token, lease_until, attempt, credential, now, request_id))
        self._usage(request_id, attempt, period, 'requests', 1, now)
        return request_id

    def _usage(self, request_id, attempt, period, kind, units, now):
        row = self.request(request_id)
        if row is None or not ((row['resolution_status'] == 'resolved' and type(attempt) is int
                               and 1 <= attempt <= row['attempt_count'])
                              or (row['resolution_status'] == 'legacy_unresolved' and attempt is None)):
            raise ValueError('Usage requires its actual request attempt')
        self.conn.execute('INSERT INTO album_description_requests('
            'usage_id,request_id,attempt_number,reservation_key,provider,period,usage_kind,units,created_at) '
            "SELECT COALESCE(max(usage_id),0)+1,?,?,?,'deepseek',?,?,?,? FROM album_description_requests",
            (request_id, attempt, f'request:{request_id}:{attempt}:{kind}', period, kind, units, now))

    @synchronized
    def mark_sent(self, request_id, token, lease_until, now, *, expected_status, status):
        row = self.request(request_id)
        if row is None or row['claim_token'] != token or row['status'] != expected_status:
            return False
        self._writable_request(request_id)
        return self.conn.execute('UPDATE album_description_requests SET status=?,authorized_at=?,'
            'lease_until=?,updated_at=? WHERE id=? AND claim_token=? AND status=?',
            (status, now, lease_until, now, request_id, token, expected_status)).rowcount == 1

    @synchronized
    def complete(self, request_id, attempt, expected_token, decision, raw, tokens, period, now):
        row = self._writable_request(request_id)
        if row['claim_token'] != expected_token:
            raise ValueError('Album description completion belongs to a stale worker')
        for kind, units in tokens.items():
            self._usage(request_id, attempt, period, kind, units, now)
        result_at = now if decision['status'] == 'ready' else None
        self.conn.execute('UPDATE album_description_requests SET status=?,claim_token=?,lease_until=0,retry_at=?,'
            'updated_at=?,outcome_status=?,result_created_at=?,result_order=CASE WHEN ? IS NOT NULL '
            'THEN (SELECT COALESCE(MAX(result_order),0)+1 FROM album_description_requests) END '
            'WHERE id=? AND claim_token=?',
            (decision['status'], decision['token'], decision['retry_at'], now,
             json.loads(raw).get('status') if raw is not None else None, result_at, result_at,
             request_id, expected_token))
        if raw is None:
            PROVIDERS.clear(self.conn, f'description:{request_id}')
        else:
            PROVIDERS.write(self.conn, f'description:{request_id}', json.loads(raw))
        access = decision['access']
        if access is not None:
            paid_description_access.write(self.conn, access)

    def _writable_request(self, request_id):
        row = self.request(request_id)
        if row is None:
            raise ValueError('Unknown album description request')
        if row['status'] == 'ready':
            raise ValueError('Successful album description cannot be replaced')
        return row
