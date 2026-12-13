"""OverlapRepo: the Cleanup page's dismissal state: suppressed overlap pairs, overlap-ignored
playlists, kept pairs, plus the category-scoped cleanup ignores (per-playlist empty/tiny dismissals
and per-merge dismissals)."""
import math

from yt_playlist.repos import playlist_scope_state as scope_state
from yt_playlist.repos.playlist_scopes import ensure
from yt_playlist.repos.base import Repo, synchronized
from yt_playlist.repos.models import CleanupPreferences


_SUPPRESS = '''INSERT INTO playlist_overlap_decisions
    (first_playlist_scope_id,second_playlist_scope_id,suppressed_at) VALUES (?,?,?)
    ON CONFLICT(first_playlist_scope_id,second_playlist_scope_id) DO UPDATE
    SET is_suppressed=1,suppressed_at=excluded.suppressed_at WHERE is_suppressed=0'''
_PAIR = 'first_playlist_scope_id=? AND second_playlist_scope_id=?'
_CLEANUP_COLUMNS = {'empty': 'empty_ignored_at', 'tiny': 'tiny_ignored_at'}


class OverlapRepo(Repo):
    def _scope_pair(self, first, second):
        return tuple(sorted((ensure(self.conn, first), ensure(self.conn, second))))

    @synchronized
    def cleanup_preferences(self) -> CleanupPreferences:
        """Read preferences for a cleanup calculation on the caller's snapshot."""
        return CleanupPreferences(
            self.get_cleanup_ignored(), self.get_suppressed_overlaps(),
            self.get_overlap_ignored(), self.get_overlap_kept_pairs(),
            self.get_ignored_merges())

    @synchronized
    def suppress_overlap(self, ytm_a, ytm_b, now) -> None:
        with self.conn:
            self.conn.execute(_SUPPRESS, (*self._scope_pair(ytm_a, ytm_b), now))

    @synchronized
    def suppress_overlaps(self, pairs, now) -> None:
        """Publish one bulk dismissal, preserving timestamps of previously hidden pairs."""
        if not isinstance(pairs, (list, tuple)):
            return
        pairs = {tuple(pair) for pair in pairs
                 if isinstance(pair, (list, tuple)) and len(pair) == 2
                 and all(isinstance(ref, str) and ref for ref in pair)}
        if not pairs:
            return
        with self.conn:
            refs = {ref: ensure(self.conn, ref) for ref in sorted({ref for pair in pairs for ref in pair})}
            normalized = {tuple(sorted((refs[first], refs[second]))) for first, second in pairs}
            self.conn.executemany(_SUPPRESS, [(*pair, now) for pair in sorted(normalized)])

    @synchronized
    def unsuppress_overlap(self, ytm_a, ytm_b) -> None:
        with self.conn:
            pair = self._scope_pair(ytm_a, ytm_b)
            self.conn.execute(f'DELETE FROM playlist_overlap_decisions WHERE {_PAIR} AND is_kept=0', pair)
            self.conn.execute('UPDATE playlist_overlap_decisions SET is_suppressed=0,suppressed_at=NULL '
                              f'WHERE {_PAIR} AND is_suppressed=1', pair)

    @synchronized
    def get_suppressed_overlap_pairs(self) -> set:
        rows = self.conn.execute('SELECT first_playlist_scope_id,second_playlist_scope_id '
                                 'FROM playlist_overlap_decisions WHERE is_suppressed=1')
        return {frozenset(row) for row in rows}

    @synchronized
    def get_suppressed_overlaps(self) -> list[tuple]:
        rows = self.conn.execute('SELECT first_playlist_scope_id,second_playlist_scope_id,suppressed_at '
                                 'FROM playlist_overlap_decisions WHERE is_suppressed=1 ORDER BY suppressed_at DESC')
        return [tuple(row) for row in rows]

    @synchronized
    def ignore_overlap_playlist(self, ytm, now) -> None:
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute('BEGIN IMMEDIATE')
            ytm = ensure(self.conn,ytm)
            scope_state.ignore_overlap(self.conn, ytm, now)

    @synchronized
    def unignore_overlap_playlist(self, ytm) -> None:
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute('BEGIN IMMEDIATE')
            ytm = ensure(self.conn,ytm)
            scope_state.unignore_overlap(self.conn, ytm)

    @synchronized
    def get_overlap_ignored(self) -> set:
        return scope_state.overlap_ignored(self.conn)

    @synchronized
    def keep_overlap_pair(self, ytm_a, ytm_b, now) -> None:
        with self.conn:
            self.conn.execute('''INSERT INTO playlist_overlap_decisions
                (first_playlist_scope_id,second_playlist_scope_id,is_suppressed,is_kept,kept_at) VALUES (?,?,0,1,?)
                ON CONFLICT(first_playlist_scope_id,second_playlist_scope_id) DO UPDATE
                SET is_kept=1,kept_at=excluded.kept_at WHERE is_kept=0''',
                (*self._scope_pair(ytm_a, ytm_b), now))

    @synchronized
    def get_overlap_kept_pairs(self) -> set:
        rows = self.conn.execute('SELECT first_playlist_scope_id,second_playlist_scope_id '
                                 'FROM playlist_overlap_decisions WHERE is_kept=1')
        return {frozenset(row) for row in rows}

    # --- category-scoped per-playlist ignores (Empty / Tiny sections) ---------------------------
    @synchronized
    def ignore_cleanup(self, ytm, category, now) -> None:
        """Dismiss one playlist from ONE cleanup category (e.g. 'this is empty, stop suggesting it').
        Scoped: it stays eligible in every other category."""
        if category is None:
            return
        column = _CLEANUP_COLUMNS.get(category)
        if column is None:
            raise ValueError(f'Unknown cleanup dismissal category: {category}')
        timestamp = 0.0 if now is None else float(now)
        if not math.isfinite(timestamp):
            raise ValueError('Cleanup dismissal time must be finite')
        with self.conn:
            scope = ensure(self.conn, ytm)
            self.conn.execute(
                f'UPDATE playlist_scopes SET {column}=? WHERE id=? AND {column} IS NULL',
                (timestamp, scope),
            )

    @synchronized
    def unignore_cleanup(self, ytm, category) -> None:
        column = _CLEANUP_COLUMNS.get(category)
        if column is None:
            return
        with self.conn:
            scope = ensure(self.conn, ytm)
            self.conn.execute(
                f'UPDATE playlist_scopes SET {column}=NULL WHERE id=? AND {column} IS NOT NULL',
                (scope,),
            )

    @synchronized
    def get_cleanup_ignored(self) -> dict:
        """{category: set(ytm)} of per-playlist cleanup dismissals."""
        out: dict = {}
        for scope, empty_at, tiny_at in self.conn.execute(
            'SELECT id,empty_ignored_at,tiny_ignored_at FROM playlist_scopes '
            'WHERE empty_ignored_at IS NOT NULL OR tiny_ignored_at IS NOT NULL'
        ):
            if empty_at is not None:
                out.setdefault('empty', set()).add(scope)
            if tiny_at is not None:
                out.setdefault('tiny', set()).add(scope)
        return out

    # --- per-merge ignores (Exact / Near-duplicate groups) ---------------------------------------
    # A changed member set has a new signature and produces a new suggestion.
    @synchronized
    def ignore_merge(self, signature, members, now) -> None:
        with self.conn.atomic(join=True):
            members = sorted({ensure(self.conn, member) for member in members})
            signature = '|'.join(members)
            inserted = self.conn.execute('INSERT INTO playlist_merge_dismissals(signature,created_at) VALUES (?,?) '
                                         'ON CONFLICT(signature) DO NOTHING', (signature, now)).rowcount
            if inserted:
                self.conn.executemany('INSERT INTO playlist_merge_dismissal_members VALUES (?,?)',
                                      [(signature, member) for member in members])

    @synchronized
    def unignore_merge(self, signature) -> None:
        with self.conn.atomic(join=True):
            self.conn.execute('DELETE FROM playlist_merge_dismissals WHERE signature=?', (signature,))

    @synchronized
    def get_ignored_merge_sigs(self) -> set:
        """Just the signatures, for filtering groups out of the cleanup view and the home count."""
        return {row[0] for row in self.conn.execute('SELECT signature FROM playlist_merge_dismissals')}

    @synchronized
    def get_ignored_merges(self) -> list:
        """[{signature, members:[ytm]}] newest-first, for the 'Ignored cleanups' display + un-ignore."""
        groups = {}
        for signature, member in self.conn.execute('''SELECT d.signature,m.playlist_scope_id
                FROM playlist_merge_dismissals d LEFT JOIN playlist_merge_dismissal_members m USING(signature)
                ORDER BY d.created_at DESC,d.signature,m.playlist_scope_id'''):
            groups.setdefault(signature, [])
            if member is not None:
                groups[signature].append(member)
        return [{'signature': signature, 'members': members} for signature, members in groups.items()]
