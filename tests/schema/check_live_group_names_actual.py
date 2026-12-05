"""Private actual-library replay of current group naming and grooming."""
import json
import time
from collections import Counter
from contextlib import closing

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.rec import group_names, group_similarity, live_group_worker
from yt_playlist.repos import live_group_queries


def test_actual_library_grooming_refreshes_distinct_flat_names(managed_library, monkeypatch):
    report = {}
    managed_database(report=report)
    store = Store(managed_library)
    with closing(store.conn):
        store.init_schema()
        before = live_group_queries.definitions(store.conn)
        assert before
        describe = group_names.refreshed_live
        name_candidates = group_names._name_candidates

        def audited_name(description, keys, **kwargs):
            options = name_candidates(description, keys, **kwargs)
            report.setdefault('name_candidates', []).append({
                'previous': kwargs.get('previous'), 'candidates': options})
            return options

        def audited(evidence, memberships, definitions, **kwargs):
            by_key = {row.sound.key: row.sound for row in evidence}
            metadata = kwargs.get('metadata') or {}
            grouped = {}
            for key, group_id in memberships.items():
                if key in by_key and group_id is not None:
                    grouped.setdefault(group_id, []).append(by_key[key])
            report['evidence'] = {
                'recordings': len(evidence),
                'with_genre': sum(bool(row.sound.genre) for row in evidence),
                'with_family': sum(bool(row.sound.family) for row in evidence),
            }
            report['group_diagnostics'] = [{
                'id': group['id'], 'before': group['name'],
                'size': len(grouped.get(group['id'], ())),
                'genres': Counter(row.genre for row in grouped.get(group['id'], ()) if row.genre).most_common(3),
                'families': Counter(row.family for row in grouped.get(group['id'], ()) if row.family).most_common(3),
                'artists': Counter(metadata.get(row.key, {}).get('artist') for row in grouped.get(group['id'], ())
                                   if metadata.get(row.key, {}).get('artist')).most_common(3),
                'years': Counter(row.year for row in grouped.get(group['id'], ())
                                 if row.year).most_common(3),
                'song_title_label': any(
                    group['name'].endswith(f"({metadata.get(row.key, {}).get('title')})")
                    for row in grouped.get(group['id'], ()) if metadata.get(row.key, {}).get('title')),
                'sound_support': {
                    dimension: sum(row.support[index] >= .3 for row in grouped.get(group['id'], ()))
                    for index, dimension in enumerate(group_similarity.DIMENSIONS)},
            } for group in definitions]
            report['title_named_members'] = [{
                'name': group['name'], 'members': [
                    {**metadata.get(row.key, {}), 'key': row.key, 'genre': row.genre,
                     'family': row.family,
                     'values': dict(zip(group_similarity.DIMENSIONS, row.values, strict=True)),
                     'support': dict(zip(group_similarity.DIMENSIONS, row.support, strict=True))}
                    for row in grouped.get(group['id'], ())]}
                for group, diagnostic in zip(definitions, report['group_diagnostics'], strict=True)
                if diagnostic['song_title_label']]
            descriptions = describe(evidence, memberships, definitions, **kwargs)
            active_definitions = [group for group in definitions if group['id'] in descriptions]
            report['empty_definition_ids'] = [group['id'] for group in definitions
                                              if group['id'] not in descriptions]
            report['unsupported_title_names'] = [
                descriptions[group['id']]['name'] for group in active_definitions
                if any(descriptions[group['id']]['name'].endswith(f"({metadata.get(row.key, {}).get('title')})")
                       and metadata[row.key]['title'] not in {
                           metadata.get(member.key, {}).get('artist') for member in grouped[group['id']]}
                       for row in grouped.get(group['id'], ()) if metadata.get(row.key, {}).get('title'))]
            report['suggestions'] = [{
                'id': group['id'], 'name': descriptions[group['id']]['name'],
                'base': descriptions[group['id']]['base'],
                'traits': descriptions[group['id']]['traits'],
            } for group in active_definitions]
            return descriptions

        monkeypatch.setattr(group_names, 'refreshed_live', audited)
        monkeypatch.setattr(group_names, '_name_candidates', audited_name)
        now = max(time.time(), report['managed_library']['created_at']) + 3600
        assert live_group_worker.groom_batch(store, now)
        after = live_group_queries.definitions(store.conn)
        names = [group['name'] for group in after]
        assert len(names) == len({name.casefold() for name in names})
        assert all(group['display'] for group in after)
        earlier = {group['id']: group['name'] for group in before}
        assert not any(not earlier.get(group['id'], '').casefold().startswith('mixed styles')
                       and group['name'].casefold().startswith('mixed styles') for group in after)
        report.update(groups_before=len(before), groups_after=len(after),
                      renamed=sum(earlier.get(group['id']) != group['name'] for group in after),
                      generic_names=sum(group['name'].casefold().startswith('mixed styles') for group in after),
                      retained_song_title_labels=sum(
                          earlier.get(group['id']) == group['name'] and diagnostic['song_title_label']
                          for group, diagnostic in zip(after, report['group_diagnostics'], strict=True)),
                      group_names=names,
                      renamed_examples=[{'before': earlier.get(group['id']), 'after': group['name']}
                                        for group in after if earlier.get(group['id']) != group['name']][:30])
    report_file('live-group-names-actual.json').write_text(json.dumps(report, indent=2) + '\n')
    assert not report['unsupported_title_names']
