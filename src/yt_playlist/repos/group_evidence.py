"""SQL inventory and admission facts for retained group evidence."""
from yt_playlist.repos import mix_choices
from yt_playlist.core.group_admission import writer
from yt_playlist.repos.base import Repo, lookup_read, snapshot_read, synchronized
from yt_playlist.core.sql import chunked, in_placeholders


class GroupEvidenceRepo(Repo):
    def retire(self, identities):
        with writer(self._store) as conn:
            mix_choices.retire(conn, identities)

    def collect_mix_dictionary(self):
        with writer(self._store) as conn:
            return mix_choices.collect_dictionary(conn)

    @lookup_read
    def mix_menu_ids(self, after, limit):
        return [row[0] for row in self.conn.execute('SELECT opportunity_id FROM mix_choice_menus '
            'WHERE opportunity_id>? ORDER BY opportunity_id LIMIT ?', (after, limit))]

    @synchronized
    def remove_unpublished_mixes(self, identities, limit):
        with self.conn.atomic(join=True):
            mix_choices.retire(self.conn, identities)
            mix_choices.collect_dictionary(self.conn, limit)

    @snapshot_read
    def protected_output_files(self, names, owners):
        from yt_playlist.repos import recommendation_outputs
        from yt_playlist.repos import publication_files

        if self.conn.in_transaction:
            raise ValueError('Prepared output collection requires an idle connection')
        owned = set()
        if names:
            marks = in_placeholders(names)
            for owner, column in owners:
                if owner in recommendation_outputs.SAVED_OUTPUTS:
                    owned.update(recommendation_outputs.protected_saved(self.conn, owner, names))
                    continue
                if owner in recommendation_outputs.PUBLICATION_TABLES:
                    prefix = publication_files.PREFIXES[recommendation_outputs.PUBLICATION_TABLES[owner]]
                    owned.update(publication_files.protected_parts(self.conn, prefix, names))
                    continue
                owned.update(row[0] for row in self.conn.execute(
                    f'SELECT DISTINCT {column} FROM {owner} WHERE {column} IN ({marks})', names))
        return owned

    @synchronized
    def delete_unowned_output_receipts(self, identities):
        ids = [int(identity) for identity in dict.fromkeys(identities) if type(identity) is int and identity > 0]
        if not ids:
            return 0
        removed = 0
        with self.conn.atomic():
            for batch in chunked(ids):
                marks = in_placeholders(batch)
                removed += self.conn.execute(
                    f"DELETE FROM collection_file_writes WHERE kind='recommendation-output' "
                    f'AND file_address IN ({marks}) AND display_key IS NULL',
                    batch).rowcount
        return removed

