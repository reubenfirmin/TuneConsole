"""SQL inventory and admission facts for retained group evidence."""
from yt_playlist.core import recommendation_references
from yt_playlist.repos import mix_choices
from yt_playlist.repos import recommendation_custody
from yt_playlist.core.group_admission import writer
from yt_playlist.core.worker_coordinator import finalizer
from yt_playlist.repos.base import Repo, lookup_read, snapshot_read, synchronized


class GroupEvidenceRepo(Repo):
    @finalizer
    @synchronized
    def replace_prepared(self, kind, surface, operations, generations):
        with self.conn.atomic(join=True):
            source = 'proposal:' + surface
            recommendation_custody.release(self.conn, kind, source + ':recommendations')
            recommendation_references.retain(self.conn, kind, source + ':recommendations', generations)
            for identity, references in operations:
                recommendation_custody.release(self.conn, kind, identity)
                recommendation_references.retain(self.conn, kind, identity, references)

    @finalizer
    def retain(self, owner, *, strict, recommendations):
        with writer(self._store) as conn:
            if recommendations:
                recommendation_references.retain(conn, owner.kind, owner.identity, recommendations)
            # PendingRoots needs a close callback for SQL publication custody.
            return bool(recommendations)

    @finalizer
    def release(self, kind, identity):
        with writer(self._store) as conn:
            recommendation_custody.release(conn, kind, identity)

    @finalizer
    def retire(self, kind, identities, *, mixes):
        with writer(self._store) as conn:
            if mixes:
                mix_choices.retire(conn, identities)
            for identity in identities:
                recommendation_custody.release(conn, kind, identity)

    @finalizer
    def collect_mix_dictionary(self):
        with writer(self._store) as conn:
            return mix_choices.collect_dictionary(conn)

    @lookup_read
    def mix_menu_ids(self, after, limit):
        return [row[0] for row in self.conn.execute('SELECT opportunity_id FROM mix_choice_menus '
            'WHERE opportunity_id>? ORDER BY opportunity_id LIMIT ?', (after, limit))]

    @finalizer
    @synchronized
    def remove_unpublished_mixes(self, identities, limit):
        with self.conn.atomic(join=True):
            mix_choices.retire(self.conn, identities)
            mix_choices.collect_dictionary(self.conn, limit)

    @snapshot_read
    def protected_output_files(self, names, owners):
        from yt_playlist.core import recommendation_outputs
        from yt_playlist.repos import publication_files
        from yt_playlist.repos import recommendation_chunks

        if self.conn.in_transaction:
            raise ValueError('Prepared output collection requires an idle connection')
        owned = set()
        if names:
            marks = ','.join('?' for _ in names)
            for owner, column in owners:
                if owner in recommendation_outputs.SAVED_OUTPUTS:
                    owned.update(recommendation_outputs.protected_saved(self.conn, owner, names))
                    continue
                if owner in recommendation_outputs.PUBLICATION_TABLES:
                    prefix = publication_files.PREFIXES[recommendation_outputs.PUBLICATION_TABLES[owner]]
                    owned.update(publication_files.protected_parts(self.conn, prefix, names))
                    continue
                if owner == recommendation_chunks.OWNER:
                    owner = recommendation_chunks.VIEW
                owned.update(row[0] for row in self.conn.execute(
                    f'SELECT DISTINCT {column} FROM {owner} WHERE {column} IN ({marks})', names))
        return owned

    @finalizer
    @synchronized
    def delete_unowned_output_receipts(self, identities):
        ids = [int(identity) for identity in dict.fromkeys(identities) if type(identity) is int and identity > 0]
        if not ids:
            return 0
        removed = 0
        with self.conn.atomic():
            for start in range(0, len(ids), 128):
                batch = ids[start:start + 128]
                marks = ','.join('?' for _ in batch)
                removed += self.conn.execute(
                    f"DELETE FROM collection_file_writes WHERE kind='recommendation-output' "
                    f'AND file_address IN ({marks}) AND chunk_id IS NULL AND display_key IS NULL',
                    batch).rowcount
        return removed

    @lookup_read
    def identities(self, kind, after, limit):
        if kind == 'pending':
            return [row[0] for row in self.conn.execute(
                f'SELECT DISTINCT root.value->>1 FROM {recommendation_custody.ROOTS} '
                "AND root.value->>0='pending' AND root.value->>1>? "
                'ORDER BY 1 LIMIT ?', (after, limit))]

    @lookup_read
    def roots_complete(self):
        # Issued offers own their captured descriptors; no group archive exists.
        return True

