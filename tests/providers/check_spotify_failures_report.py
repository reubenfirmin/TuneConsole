"""Build exhaustive, offline case ledgers from the #1987 original and replay facts."""
from collections import Counter, defaultdict
import json
from pathlib import Path
import re
import unicodedata

from tests.providers.check_spotify_failures_live import _scores
from yt_playlist.controllers import spotify_library as spotify
from yt_playlist.util.matching import identity_key, normalize, recording_title, track_artist


INPUT = Path('/tmp/tuneconsole-1987-exhaustive-inputs/test-0001')
CAPTURES = Path('/tmp/tuneconsole-1987-replay')


def _save(name, data):
    (CAPTURES / name).write_text(json.dumps(data, indent=2) + '\n')


def _load(name):
    return json.loads((INPUT / name).read_text())


def test_build_every_failed_case_ledger():
    originals = _load('spotify-preview-catalog.json')
    catalog = _load('spotify-catalog-inputs.json')
    aliases = _load('spotify-recording-aliases.json')
    recordings = defaultdict(list)
    for row in catalog:
        recordings[row['recording_id']].append(row)
    by_alias = defaultdict(list)
    for row in aliases:
        by_alias[row['alias']].extend(recordings[row['recording_id']])
    first_query, by_source = {}, defaultdict(list)
    for row in originals:
        source = row['source']
        first_query.setdefault(spotify._song_key(source['title'], source['artist']), source)
        if row['preview_status'] != 'matched':
            by_source[source['title'], source['artist']].append(row)
    cases, gates, top_tests = [], Counter(), Counter()
    query_reuse, reproduced, same_name_rejections = [], Counter(), []
    for index, (source_key, occurrences) in enumerate(by_source.items()):
        path = CAPTURES / ('track-' + str(index).zfill(4) + '.json')
        if not path.exists():
            continue
        replay = json.loads(path.read_text())
        source = occurrences[0]['source']
        assert replay['source'] == source, 'Replay must refer to this exact exported source row'
        origin = first_query[spotify._song_key(source['title'], source['artist'])]
        current = replay.get('decision', {}).get('status')
        candidate_tests = replay.get('candidate_tests') or []
        best = sorted(candidate_tests, key=lambda row: (len(row['failed']), -row['combined']))
        candidates = by_alias[identity_key(source['title'], source['artist'])]
        catalog_tests = []
        for row in candidates:
            raw = dict(videoId=row['video_id'], title=row['orig_title'] or row['title'],
                       artists=[{'name': row['orig_artist'] or row['artist']}], available=row['available'])
            catalog_tests.append(dict(recording_id=row['recording_id'], in_library=row['in_library'],
                                      **_scores(source, raw)))
        if origin['title'] != source['title'] or origin['artist'] != source['artist']:
            query_reuse.append(dict(source=source, searched_source=origin,
                different_recording_title=recording_title(source['title']) != recording_title(origin['title'])))
        for result in candidate_tests:
            candidate = result['candidate']
            if recording_title(candidate.get('title')) == recording_title(source['title']):
                if result['failed']:
                    same_name_rejections.append(dict(source=source, test=result,
                        exact_named_performer=any(normalize(credit.get('name')) == normalize(source['artist'])
                                                  for credit in candidate.get('artists') or [])))
        for occurrence in occurrences:
            original = occurrence['preview_status']
            gate = {'ambiguous': 'multiple_qualifying_video_ids_within_0.02',
                    'unmatched': 'zero_candidates_passing_all_acceptance_checks',
                    'lookup_failed': 'provider_lookup_raised'}[original]
            gates[gate] += 1
            reproduced[current or replay.get('error') or 'no_result'] += 1
            if best:
                top_tests['+'.join(best[0]['failed']) or 'accepted'] += 1
            cases.append(dict(playlist=occurrence['playlist'], source=occurrence['source'],
                              original_status=original, exact_original_branch=gate,
                              original_query_source=origin, catalog_state=occurrence['catalog_state'],
                              catalog_key=occurrence['catalog_key'], current_status=current,
                              replay_file=path.name, candidates_tested=len(candidate_tests),
                              strongest_tests=best[:3], existing_catalog_tests=catalog_tests))
    histories = _load('spotify-history-unattributed-my_spotify_data.json')
    history_cases, history_counts = [], Counter()
    for classification, rows in histories.items():
        for row in rows:
            source = dict(title=row['title'], artist=row['artist'])
            alternatives = row['catalog_alternatives']
            title_matches = [c for c in alternatives if recording_title(c['title']) == recording_title(source['title'])]
            artist_matches = [c for c in alternatives if normalize(c['artist']) == normalize(source['artist'])]
            exact = {c['identity_key'] for c in title_matches if c in artist_matches}
            reason = classification
            if classification == 'catalog_alias_but_rejected_version_artist_or_ambiguity':
                reason = ('multiple_exact_canonical_recordings' if len(exact) > 1 else
                          'title_or_version_comparison_rejects' if not title_matches and artist_matches else
                          'flattened_artist_comparison_rejects' if title_matches and not artist_matches else
                          'title_and_artist_comparisons_reject')
            history_counts[reason] += 1
            history_cases.append(dict(**row, exact_rejection=reason, canonical_exact_matches=sorted(exact)))
    _save('playlist-case-ledger.json', cases)
    _save('history-case-ledger.json', history_cases)
    _save('same-recording-title-rejections.json', same_name_rejections)
    _save('query-cache-reuse.json', query_reuse)
    album_cases, album_reasons = [], Counter()
    for row in _load('spotify-album-duplicates.json'):
        resolution = row['resolution']
        if resolution['status'] not in ('unmatched', 'ambiguous', 'lookup_failed'):
            continue
        tests = []
        for candidate in resolution['candidates']:
            failed = []
            if candidate['artist_score'] < .85:
                failed.append('flattened_artist_score')
            if candidate['title_score'] < .92:
                failed.append('title_score')
            if candidate['score'] < .91:
                failed.append('combined_score')
            if not failed and not candidate['confident']:
                failed.append('release_year')
            tests.append(dict(candidate=candidate, failed=failed))
        reason = ('multiple_accepted_release_ids' if resolution['status'] == 'ambiguous' else
                  'no_album_candidates_retained' if not tests else
                  '+'.join(tests[0]['failed']))
        album_reasons[reason] += 1
        album_cases.append(dict(source=row['source'], status=resolution['status'], reason=reason,
                               candidate_tests=tests, saved_same_artist=row['saved_same_artist']))
    _save('album-case-ledger.json', album_cases)
    summary = dict(playlist_cases=len(cases), expected_playlist_cases=706,
                   unique_queries_captured=len({row['replay_file'] for row in cases}),
                   original_branches=dict(gates), replay_statuses_by_occurrence=dict(reproduced),
                   strongest_candidate_failures=dict(top_tests), history_cases=len(history_cases),
                   history_rejections=dict(history_counts),
                   exact_title_rejected_candidate_count=len(same_name_rejections),
                   query_reuse_variants=len(query_reuse),
                   album_cases=len(album_cases), album_rejections=dict(album_reasons))
    credit_rejections = [row for row in same_name_rejections if row['exact_named_performer']]
    _save('exact-title-and-performer-rejected.json', credit_rejections)
    summary['exact_title_and_named_performer_rejected'] = len({
        (row['source']['title'], row['source']['artist']) for row in credit_rejections})
    controls = []
    for index, (key, occurrences) in enumerate(by_source.items()):
        variants = {}
        for variant in ('spelling', 'quoted'):
            path = CAPTURES / f'control-{index:04d}-{variant}.json'
            if path.exists():
                value = json.loads(path.read_text())
                variants[variant] = value.get('decision', {}).get('status') or value.get('error')
        if variants:
            controls.append(dict(index=index, source=occurrences[0]['source'],
                                 occurrences=len(occurrences), variants=variants))
    _save('query-control-summary.json', controls)
    summary['query_controls_captured'] = len(controls)
    summary['control_outcomes'] = {variant:dict(Counter(row['variants'].get(variant) for row in controls))
                                   for variant in ('spelling', 'quoted')}
    _save('case-ledger-summary.json', summary)
    print(json.dumps(summary, indent=2))
    assert len(history_cases) == 24132
    assert len(album_cases) == 36
    assert len(cases) == 706, 'The live query pass must cover every original rejected occurrence'


def test_inspect_rejected_metadata():
    credits = json.loads((CAPTURES / 'exact-title-and-performer-rejected.json').read_text())
    seen = set()
    examples = []
    for row in credits:
        source, result = row['source'], row['test']
        key = source['title'], source['artist']
        if key in seen:
            continue
        seen.add(key)
        examples.append(dict(source=source, candidate=result['candidate'],
                             failed=result['failed'], title=result['title'],
                             artist=result['artist'], combined=result['combined']))
    _save('inspected-credit-examples.json', examples)
    print('EXACT TITLE AND NAMED CREDIT REJECTIONS')
    for row in examples[:25]:
        print(json.dumps(dict(source=[row['source']['title'], row['source']['artist']],
                              candidate=[row['candidate']['title'], track_artist(row['candidate'])],
                              failed=row['failed'], title=round(row['title'], 3),
                              artist=round(row['artist'], 3), combined=round(row['combined'], 3))))
    albums = json.loads((CAPTURES / 'album-case-ledger.json').read_text())
    print('ALL ORIGINAL FAILED ALBUMS')
    for row in albums:
        print(json.dumps(dict(source=[row['source']['title'], row['source']['artist']], reason=row['reason'],
                               candidates=[dict(title=test['candidate']['title'],
                                                artist=test['candidate']['artist'], failed=test['failed'])
                                           for test in row['candidate_tests'][:2]])))


def test_inspect_case_coverage():
    cases = json.loads((CAPTURES / 'playlist-case-ledger.json').read_text())
    credits = json.loads((CAPTURES / 'exact-title-and-performer-rejected.json').read_text())
    credit_keys = {(row['source']['title'], row['source']['artist']) for row in credits}
    controls = json.loads((CAPTURES / 'query-control-summary.json').read_text())
    control_map = {(row['source']['title'], row['source']['artist']): row['variants'] for row in controls}
    reasons, unresolved = Counter(), []
    seen = set()
    for row in cases:
        source = row['source']
        key = source['title'], source['artist']
        outcomes = control_map.get(key, {})
        reason = ('existing_exact_recording_not_consulted' if row['catalog_key'] else
                  'provider_lookup_raised' if row['original_status'] == 'lookup_failed' else
                  'same_query_returns_match_now' if row['current_status'] == 'matched' else
                  'multiple_video_ids_rejected' if row['current_status'] == 'ambiguous' else
                  'exact_title_and_named_performer_rejected' if key in credit_keys else
                  'query_variant_finds_match' if any(status in ('matched', 'ambiguous') for status in outcomes.values()) else
                  'query_candidates_require_inspection')
        reasons[reason] += 1
        if reason == 'query_candidates_require_inspection' and key not in seen:
            seen.add(key)
            best = row['strongest_tests'][:1]
            unresolved.append(dict(source=source, best=best, replay_file=row['replay_file']))
    _save('coverage-inspection.json', dict(reasons=reasons, remaining=unresolved))
    print('EXCLUSIVE COVERAGE', json.dumps(reasons))
    print('REMAINING UNIQUE', len(unresolved))
    for row in unresolved:
        best = row['best'][0] if row['best'] else {}
        print(json.dumps(dict(source=[row['source']['title'], row['source']['artist']],
                              candidate=[best.get('candidate', {}).get('title'),
                                         track_artist(best.get('candidate', {}))], failed=best.get('failed'))))


def test_classify_every_replay():
    """Explain observed code decisions; these labels do not select product matches."""
    cases = json.loads((CAPTURES / 'playlist-case-ledger.json').read_text())

    def title_words(value):
        value = re.sub(r'\b(?:feat|ft|with)\.?\s+[^)\]]*', '', value, flags=re.I)
        value = re.sub(r'\b(?:\d{4}\s+)?remaster(?:ed|d)?(?:\s+\d{4})?\b', '', value, flags=re.I)
        value = re.sub(r'\boriginal(?:\s+(?:album\s+)?(?:mix|version))?\b', '', value, flags=re.I)
        folded = unicodedata.normalize('NFKD', value).casefold()
        return ' '.join(re.sub(r'[^\w\s]', ' ', ''.join(c for c in folded if not unicodedata.combining(c))).split())

    def named_credit(source, candidate):
        return any(normalize(source['artist']) == normalize(artist.get('name'))
                   for artist in candidate.get('artists') or [])

    reasons, ledger = Counter(), []
    for row in cases:
        index = int(Path(row['replay_file']).stem.split('-')[1])
        files = [CAPTURES / row['replay_file']]
        files.extend(path for prefix, variants in (('control', ('spelling', 'quoted')), ('base', ('songs', 'videos')),
                                                   ('version', ('videos',)))
                     for variant in variants if (path := CAPTURES / f'{prefix}-{index:04d}-{variant}.json').exists())
        tests = [(path.name, test) for path in files
                 for test in json.loads(path.read_text()).get('candidate_tests', [])]
        source = row['source']
        evidence = []
        if row['catalog_key']:
            reason = 'existing_exact_catalog_match_never_consulted'
        elif row['original_status'] == 'lookup_failed':
            reason = 'transient_extension_failure'
        elif row['current_status'] == 'matched':
            reason = 'original_query_now_matches_without_code_change'
        elif row['current_status'] == 'ambiguous':
            reason = 'multiple_qualifying_video_ids_without_recording_resolution'
        else:
            exact = [(path, test) for path, test in tests
                     if title_words(source['title']) == title_words(test['candidate'].get('title', ''))
                     and named_credit(source, test['candidate'])]
            if exact:
                reason = 'returned_title_or_credit_format_rejected'
                evidence = [dict(file=path, test=test) for path, test in exact[:3]]
            else:
                reason = 'search_does_not_return_requested_title_artist_and_version'
                evidence = [dict(file=path, test=test) for path, test in tests[:3]]
        reasons[reason] += 1
        ledger.append(dict(**row, diagnostic_reason=reason, search_evidence=[path.name for path in files],
                           diagnostic_candidates=evidence))
    _save('playlist-complete-diagnosis.json', ledger)
    _save('playlist-diagnosis-counts.json', reasons)
    print('EVERY PLAYLIST CASE', json.dumps(reasons))
    for row in ledger:
        if row['diagnostic_reason'] == 'search_does_not_return_requested_title_artist_and_version':
            print(json.dumps(dict(playlist=row['playlist'], source=row['source'], replay=row['replay_file'])))
    album_controls = []
    albums = json.loads((CAPTURES / 'album-case-ledger.json').read_text())
    for index, row in enumerate(albums):
        variants = []
        for name in (f'album-{index:03d}', f'album-control-{index:03d}-0', f'album-control-{index:03d}-1'):
            path = CAPTURES / (name + '.json')
            capture = json.loads(path.read_text())
            candidates = spotify.album_candidates(capture.get('results') or [], row['source'], limit=None)
            variants.append(dict(file=path.name, query=capture['query'], results=len(capture.get('results') or []),
                                 confident=[c for c in candidates if c['confident']],
                                 top_candidates=candidates[:3], error=capture.get('error')))
        album_controls.append(dict(**row, current_searches=variants))
    _save('album-complete-diagnosis.json', album_controls)
    print('ALBUM QUERY OUTCOMES')
    for row in album_controls:
        print(json.dumps(dict(source=row['source'], reason=row['reason'],
                              current=[dict(results=v['results'], accepted=len(v['confident']))
                                       for v in row['current_searches']])))


def test_inspect_search_misses():
    ledger = json.loads((CAPTURES / 'playlist-complete-diagnosis.json').read_text())
    seen = set()
    for row in ledger:
        if row['diagnostic_reason'] != 'search_does_not_return_requested_title_artist_and_version':
            continue
        key = row['source']['title'], row['source']['artist']
        if key in seen:
            continue
        seen.add(key)
        tests = {}
        for name in row['search_evidence']:
            for test in json.loads((CAPTURES / name).read_text()).get('candidate_tests', []):
                candidate = test['candidate']
                if candidate.get('videoId'):
                    tests[candidate['videoId']] = test
        ordered = sorted(tests.values(), key=lambda test: -test['combined'])
        print(json.dumps(dict(source=list(key), file=row['replay_file'],
                              candidates=[[test['candidate'].get('title'), track_artist(test['candidate']),
                                           test['candidate'].get('duration'), test['failed']]
                                          for test in ordered[:3]])))


def test_inspect_spotify_source_versions():
    rows = []
    statuses = Counter()
    for path in sorted(CAPTURES.glob('spotify-*.json')):
        saved = json.loads(path.read_text())
        statuses[str(saved.get('status') or saved.get('error'))] += 1
        entity = saved.get('metadata', {}).get('props', {}).get('pageProps', {}).get('state', {}).get('data', {}).get('entity', {})
        row = dict(file=path.name, exported=saved['source'], current_title=entity.get('title'),
                   current_artists=[a.get('name') for a in entity.get('artists') or []],
                   duration_s=round(entity['duration'] / 1000, 3) if entity.get('duration') else None)
        rows.append(row)
        print(json.dumps(dict(file=path.name, exported=[row['exported']['title'], row['exported']['artist']],
                              current=[row['current_title'], row['current_artists']], duration=row['duration_s'])))
    _save('spotify-current-source-versions.json', rows)
    print('SOURCE RESPONSES', json.dumps(statuses))


def test_source_album_results():
    ledger = json.loads((CAPTURES / 'playlist-complete-diagnosis.json').read_text())
    sources = {row['replay_file']: row for row in ledger
               if row['diagnostic_reason'] == 'search_does_not_return_requested_title_artist_and_version'}
    versions = {row['file']: row for row in json.loads((CAPTURES / 'spotify-current-source-versions.json').read_text())}
    report = []
    for name, row in sources.items():
        index = int(Path(name).stem.split('-')[1])
        captures = [json.loads((CAPTURES / f'release-{index:04d}-{variant}.json').read_text())
                    for variant in (0, 1)]
        albums = []
        for path in sorted(CAPTURES.glob(f'release-tracks-{index:04d}-*.json')):
            saved = json.loads(path.read_text())
            album = saved.get('album') or {}
            tests = [_scores(row['source'], dict(track, artists=track.get('artists') or album.get('artists') or []))
                     for track in album.get('tracks') or []]
            tests.sort(key=lambda test: -test['combined'])
            albums.append(dict(file=path.name, title=album.get('title'), error=saved.get('error'),
                               tracks=len(tests), strongest=tests[:3]))
        version = versions.get(f'spotify-{index:04d}.json', {})
        report.append(dict(source=row['source'], source_duration_s=version.get('duration_s'),
                           replay_file=name, album_queries=[dict(query=c['query'], results=len(c.get('results') or []),
                                                                error=c.get('error')) for c in captures],
                           album_tracklists=albums))
    _save('source-album-tracklist-diagnosis.json', report)
    for row in report:
        print(json.dumps(dict(source=[row['source']['title'], row['source']['artist']], duration=row['source_duration_s'],
                              queries=[q['results'] for q in row['album_queries']],
                              albums=[dict(title=a['title'], tracks=a['tracks'], error=a['error'],
                                           best=[[t['candidate'].get('title'), track_artist(t['candidate']),
                                                  t['candidate'].get('duration'), t['failed']] for t in a['strongest'][:1]])
                                      for a in row['album_tracklists']])))
    assert len(report) == 57
