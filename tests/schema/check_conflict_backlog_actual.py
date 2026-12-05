"""Read-only conflict inventory for owner discussion; never applies decisions."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from itertools import combinations
import json
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.controllers.enrichment_genres import ranked_labels
from yt_playlist.controllers.genres import Genres
from yt_playlist.core import metadata_runtime_files
from yt_playlist.core.enrichment_selection_policy import scoped_fields, selected_genre
from yt_playlist.providers import genres
from yt_playlist.providers.base import FIELD_SPECS
from yt_playlist.repos import catalog_query, metadata_runtime
from yt_playlist.repos.enrichment_reports import EnrichmentReportsRepo
from yt_playlist.repos.genres import GenreRepo
from yt_playlist.util import genre_catalog


def test_inventory_retained_conflicts():
    report = {'at': datetime.now(timezone.utc).isoformat(), 'read_only': True}
    database = managed_database(report=report)
    if database is None:
        pytest.skip('Requires a private managed actual-library snapshot')
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        db = SimpleNamespace(conn=conn, _lock=threading.RLock(), _read_only=True)
        report['displayed'] = EnrichmentReportsRepo(db).outstanding_conflicts()
        displayed = [dict(row) for row in conn.execute(
            "SELECT * FROM enrichment_conflict WHERE resolved=0 AND field<>'energy'")]
        report['distinct_displayed'] = len({row['id'] for row in displayed})
        report['displayed_by_field'] = dict(Counter(row['field'] for row in displayed))
        report['duplicate_source_rows'] = len(displayed) - report['distinct_displayed']
        report['stored_statuses'] = dict(conn.execute(
            'SELECT status,count(*) FROM metadata_conflicts GROUP BY status'))
        library = {row[0] for row in conn.execute(catalog_query.LIBRARY_RECORDINGS_SQL)}
        enrichment = {row[0] for row in conn.execute(catalog_query.ENRICHMENT_RECORDINGS_SQL)}
        report['library_recordings'] = len(library)
        tracks = {row['id']: dict(row) for row in conn.execute(
            'SELECT t.id,t.recording_id,t.video_id,t.title,t.artist,t.genre,t.mb_year,t.bpm,'
            'r.metadata_corrections,e.runtime_metadata_choices FROM catalog_tracks t '
            'JOIN track_sources e ON e.id=t.id JOIN recordings r ON r.id=t.recording_id')}
        by_recording = defaultdict(list)
        for track in tracks.values():
            by_recording[track['recording_id']].append(track)
        states = {(row['recording_id'], row['provider']): dict(row) for row in conn.execute(
            'SELECT s.*,p.metadata_provider_id FROM enrichment_provider_state s '
            'JOIN enrichment_provider_config p USING(provider)')}
        provider_order = list(dict.fromkeys(row[0] for row in conn.execute(
            'SELECT provider FROM enrichment_provider_config ORDER BY metadata_provider_id')))
        matcher = genres.snapshot(SimpleNamespace(genres=Genres(GenreRepo(db))))
        documents, answer_cache = {}, {}
        for row in conn.execute("SELECT runtime_id id,recording_id,entry_id,field,runtime_revision revision "
                                "FROM metadata_conflicts WHERE status='unresolved' AND field<>'energy'"):
            document = metadata_runtime_files.read(conn, 'conflicts', (row['id'],), row['revision'])
            documents[row['id']] = (dict(row), document)

        def answer(recording, provider):
            key = recording, provider
            if key not in answer_cache:
                state = states.get(key)
                answer_cache[key] = (metadata_runtime_files.read(conn, 'alternatives',
                    (recording, state['metadata_provider_id']), float(state['at']), missing=True)
                    if state and state['metadata_provider_id'] is not None else None)
            return answer_cache[key]

        totals, fields, examples, pairs = Counter(), defaultdict(Counter), defaultdict(list), Counter()
        details = []
        for identity, (row, document) in documents.items():
            field = 'year' if row['field'] == 'mb_year' else row['field']
            spec = FIELD_SPECS.get(field)
            entries = ([tracks[row['entry_id']]] if row['entry_id'] in tracks else
                       by_recording.get(row['recording_id'], []))
            recording = entries[0]['recording_id'] if entries else row['recording_id']
            candidates = [candidate for candidate in document.get('candidates', [])
                          if candidate.get('value') not in (None, '')]
            compatible = bool(spec and len(candidates) >= 2 and all(
                spec.agree(first['value'], second['value']) for first, second in combinations(candidates, 2)))
            category = ('fewer_than_two_retained_offers' if len(candidates) < 2 else
                        'compatible_retained_offers' if compatible else 'incompatible_retained_offers')
            item = {'id': identity, 'field': field, 'recording_id': recording, 'category': category,
                    'title': entries[0]['title'] if entries else None,
                    'artist': entries[0]['artist'] if entries else None,
                    'candidates': candidates, 'candidate_history': document.get('history', []),
                    'selected': entries[0].get(row['field']) if entries else None,
                    'provider_states': {}, 'latest_fields': {}, 'ranked_genres': {},
                    'explicit_choices': []}
            flags = [category]
            if len(candidates) < 2:
                flags.append(f'retained_offer_count_{len(candidates)}')
                if document.get('history'):
                    flags.append('sparse_with_candidate_history')
            flags.append('library' if recording in library else
                         'discovery_only' if recording in enrichment else 'outside_enrichment')
            if not entries:
                flags.append('no_catalog_track')
            manual = False
            for entry in entries:
                corrections = [event for event in json.loads(entry['metadata_corrections'])
                               if event[2] in (field, row['field'])]
                choices = json.loads(entry['runtime_metadata_choices'])
                choice = choices.get(str(metadata_runtime.CODES[row['field']]))
                manual |= bool((corrections and corrections[-1][4] != 'reset') or
                               (choice and choice[3] != 0))
                if (corrections and corrections[-1][4] != 'reset') or (choice and choice[3] != 0):
                    item['explicit_choices'].append({'entry_id': entry['id'],
                        'correction': corrections[-1] if corrections else None,
                        'choice': (metadata_runtime_files.read(conn, 'choices', (choice[0],), choice[2])
                                   if choice and choice[3] != 0 else None)})
            if manual:
                flags.append('explicit_choice_present')
            latest, options, exact_ranked = {}, {}, True
            subject = ({'entry_id': entries[0]['id'], 'recording_id': recording,
                        'video_id': entries[0]['video_id']} if entries else None)
            for candidate in candidates:
                provider = candidate['provider']
                state = states.get((recording, provider), {})
                item['provider_states'][provider] = {key: state.get(key) for key in ('status', 'at', 'cycle')}
                data = answer(recording, provider)
                current = scoped_fields(subject, data) if subject and data else {}
                value = current.get(row['field'], current.get(field))
                item['latest_fields'][provider] = value
                if value not in (None, ''):
                    latest[provider] = value
                if field == 'genre':
                    labels = ranked_labels(data.get('genre_tags', ()), matcher) if data else []
                    # Only the answer behind the retained offer may supply extra tags.
                    same_offer = bool(data and data.get('at') == candidate.get('at'))
                    options[provider] = labels if labels and same_offer else [candidate['value']]
                    item['ranked_genres'][provider] = options[provider]
                    exact_ranked &= same_offer
            if any(state['status'] in ('queued', 'retry') for state in item['provider_states'].values()):
                flags.append('has_pending_candidate_provider')
            if spec and len(latest) >= 2 and set(latest) == {c['provider'] for c in candidates} and all(
                    spec.agree(first, second) for first, second in combinations(latest.values(), 2)):
                flags.append('latest_explicit_answers_compatible')
            if field == 'genre' and category == 'incompatible_retained_offers':
                order = list(dict.fromkeys([*provider_order, *options]))
                choice = selected_genre(options, order)
                if choice and all(any(label == choice[0] or genre_catalog.is_subgenre(label, choice[0])
                                     for label in values) for values in options.values()):
                    flags.append('common_ranked_genre_from_retained_offers')
                    item['common_genre'] = choice[0]
                    item['all_ranked_answers_exact'] = exact_ranked
                for first, second in combinations(candidates, 2):
                    if not spec.agree(first['value'], second['value']):
                        pairs[tuple(sorted((first['provider'] + ': ' + str(first['value']),
                                            second['provider'] + ': ' + str(second['value']))))] += 1
            if field == 'bpm' and category == 'incompatible_retained_offers':
                values = [float(candidate['value']) for candidate in candidates]
                low = min(values)
                if low > 0 and all(spec.agree(value, low) or spec.agree(value, 2 * low) for value in values):
                    flags.append('half_double_tempo')
            if field == 'year' and category == 'incompatible_retained_offers':
                years = [int(candidate['value']) for candidate in candidates if str(candidate['value']).isdigit()]
                if len(years) == len(candidates):
                    item['year_spread'] = max(years) - min(years)
                    if item['year_spread'] == 1:
                        flags.append('one_year_difference')
            item['flags'] = flags
            details.append(item)
            for flag in flags:
                totals[flag] += 1
                fields[field][flag] += 1
                if len(examples[flag]) < 6:
                    examples[flag].append(item)
        report.update(distinct_open=len(documents), categories=dict(totals),
                      by_field={field: dict(counts) for field, counts in fields.items()},
                      most_common_genre_disagreements=[{'pair': list(pair), 'count': count}
                                                      for pair, count in pairs.most_common(25)],
                      examples=dict(examples), conflicts=details)
        report_file('conflict-backlog.json').write_text(json.dumps(report, indent=2))
        summary = {key: value for key, value in report.items()
                   if key not in ('conflicts', 'examples', 'managed_library')}
        summary['library_examples'] = {flag: [item for item in details if flag in item['flags']
                                             and 'library' in item['flags']][:3]
                                      for flag in ('incompatible_retained_offers',
                                          'fewer_than_two_retained_offers',
                                          'common_ranked_genre_from_retained_offers',
                                          'explicit_choice_present', 'half_double_tempo',
                                          'one_year_difference')}
        report_file('conflict-backlog-summary.json').write_text(json.dumps(summary, indent=2))
        print(json.dumps({key: value for key, value in summary.items()
                          if key != 'library_examples'}, indent=2), flush=True)
        assert report['displayed'] == len(displayed)
        assert {row['id'] for row in displayed} <= documents.keys()
        assert sum(fields[field].get(category, 0) for field in fields for category in (
            'fewer_than_two_retained_offers', 'compatible_retained_offers',
            'incompatible_retained_offers')) == len(documents)
