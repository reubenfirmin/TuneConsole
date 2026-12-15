"""Opt-in upgrade and normal preference commands on a managed library snapshot."""
from contextlib import closing
import json
from yt_playlist.core import sqlite as sqlite3

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.composition.store import Store
from yt_playlist.providers import enrichment
from yt_playlist.providers.enrichment_configuration import EnrichmentConfiguration
from yt_playlist.util import genre_catalog


def test_installed_preference_upgrade_and_restart():
    report = {}
    path = managed_database(report=report)
    if path is None:
        pytest.skip('Run through scripts/test-library.py')
    keys = ('enrichment_order', 'genres_seeded', 'genre_catalog_revision', 'genre_defaults',
            'playlist_merge_dismissals')
    with closing(sqlite3.connect(path)) as conn:
        saved = dict(conn.execute('SELECT key,value FROM settings WHERE key IN (?,?,?,?,?)', keys))
        history = conn.execute('SELECT * FROM schema_changes ORDER BY version').fetchall()
        counts = {table: conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                  for table in ('recordings', 'track_sources', 'playlists', 'playlist_scopes')}
    names = [item['name'] for item in enrichment.PROVIDERS]
    old_providers = json.loads(saved.get('enrichment_order', '[]'))
    known = {}
    for item in old_providers:
        if item['name'] in names:
            known.setdefault(item['name'], bool(item.get('enabled', True)))
    old_order = enrichment._repair_order([*known, *(name for name in names if name not in known)])
    old_baseline = json.loads(saved['genre_defaults']) if 'genre_defaults' in saved else None
    old_groups = json.loads(saved.get('playlist_merge_dismissals', '{}'))

    store = Store(path)
    try:
        store.init_schema()
        assert [tuple(row) for row in store.conn.execute(
            'SELECT * FROM schema_changes ORDER BY version')][:len(history)] == history
        assert not store.conn.execute('SELECT key FROM settings WHERE key IN (?,?,?,?,?)', keys).fetchall()
        assert store.genres.repository.catalog_state() == {
            'initialized': bool(saved.get('genres_seeded')),
            'revision': saved.get('genre_catalog_revision'),
            'defaults': sorted(set(old_baseline)) if old_baseline is not None else None}
        config = enrichment.load_config(store)
        assert [item['name'] for item in config] == old_order
        assert {item['name']: item['enabled'] for item in config} == {
            name: known.get(name, True) for name in names}
        assert dict(store.conn.execute('SELECT signature,created_at FROM playlist_merge_dismissals')) == {
            signature: group.get('created_at') for signature, group in old_groups.items()}
        assert {group['signature']: group['members'] for group in store.overlaps.get_ignored_merges()} == {
            signature: sorted(set(group['members'])) for signature, group in old_groups.items()}
        assert {table: store.conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                for table in counts} == counts

        # Exercise the existing Setup command, including worker wakeup after commit.
        changed = [{'name': item['name'], 'enabled': item['enabled']} for item in config]
        changed[0]['enabled'] = not changed[0]['enabled']
        wakes = []
        EnrichmentConfiguration(store.settings, store.genres,
                                wake=lambda: wakes.append(enrichment.load_config(store))).save(changed)
        assert len(wakes) == 1 and wakes[0][0]['enabled'] == changed[0]['enabled']
        # Catalog refresh must keep a user's removal and custom addition.
        store.genres.configure_catalog()
        current = store.genres.get_genre_whitelist()
        assert current
        removed = current[0]
        store.genres.remove_genre(removed)
        store.genres.add_genre('Preference migration custom genre')
        store.genres.configure_catalog()
        expected_genres = store.genres.get_genre_whitelist()
        assert removed not in expected_genres
        assert 'Preference migration custom genre' in expected_genres
        expected_groups = store.overlaps.get_ignored_merge_sigs()
        if expected_groups:
            restored = sorted(expected_groups)[0]
            store.overlaps.unignore_merge(restored)
            expected_groups.remove(restored)
        members = ['preference-check-a', 'preference-check-b']
        store.overlaps.ignore_merge('unused', members, 123.)
        expected_groups.add('|'.join(members))
        assert not store.conn.execute('PRAGMA foreign_key_check').fetchall()
    finally:
        store.conn.close()

    reopened = Store(path)
    try:
        reopened.init_schema()
        assert [{'name': item['name'], 'enabled': item['enabled']}
                for item in enrichment.load_config(reopened)] == changed
        assert reopened.genres.get_genre_whitelist() == expected_genres
        assert reopened.genres.repository.catalog_state()['revision'] == genre_catalog.REVISION
        assert reopened.overlaps.get_ignored_merge_sigs() == expected_groups
        report.update(upgrade='passed', restart='passed', preserved_counts=counts,
                      provider_count=len(config), historical_baseline_count=len(old_baseline or []),
                      preserved_dismissal_count=len(old_groups),
                      target_schema=reopened.conn.execute('SELECT max(version) FROM schema_changes').fetchone()[0])
        report_file('/tmp/preference-storage-actual.json').write_text(json.dumps(report, indent=2))
        print(json.dumps(report, indent=2))
    finally:
        reopened.conn.close()
