"""Explicit offline simulation for #1987; no production matching or imports."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import json
from pathlib import Path
import re
import unicodedata

import requests


INPUT = Path('/tmp/tuneconsole-1987-playlist-simulation-capture/test-0001/spotify-playlist-simulation-inputs.json')
OLD = Path('/tmp/tuneconsole-1987-exhaustive-inputs/test-0001/spotify-playlist-duplicates.json')
OUTPUT = Path('/tmp/tuneconsole-1987-playlist-simulation')

# Simulation adjudications, not production aliases. Each joins one described recording,
# never every recording by two artists. Retain the evidence for the proposed controller.
CORROBORATED_RECORDINGS = {
    ('spotify:track:0zM9XtkTDOH1EHZBDRkL18', 'gb7YSUou88s'):
        'DMT / Digital Mystery Tour: exact rare title, 444.36s versus 444s current YouTube metadata; '
        'Spotify credits Michio Baba; creator credits the same recording to Holweck and Baba: '
        'https://totaleclipse.bandcamp.com/album/dmt-express',
    ('spotify:track:4ZszfhKYSsexZm5vcAjjgd', 'NTcGDQrD_OQ'):
        'Misattributed YouTube artist: exact named remix and release, 416.266s versus 414s; '
        'creator lists the Nicola Conte remix at 414s: '
        'https://truebytrio.bandcamp.com/album/high-jazz-remixes-part-1; '
        'label confirms Truby Trio: https://www.youtube.com/watch?v=_AsowTJOXsA',
    ('spotify:track:72c1iKsEgEcfJvsNkv02xF', '9KKN5ZJlubQ'):
        'Simulation treats the original and remastered Sol as the same recording, not different remixes. '
        'Same artist/title/album; Spotify 511.011s, YouTube 504s; creator identifies the remaster: '
        'https://solarfields.bandcamp.com/album/movements-remastered',
    ('spotify:track:35ON1xFiywJOT66gLbPtI3', 'jvVXFxcCEIQ'):
        'Same artist/title/album; 261.426s versus 258s. Simulation accepts the near-identical duration '
        'without assuming that a 3.426-second difference proves a different edit.',
    ('spotify:track:08DwW7rnVag6JbXzCLk6jh', 'wPHawrEpr2E'):
        'Same explicitly live recording on Rock n Roll Animal; 778.188s versus 783s. '
        'Simulation accepts this small difference within a 13-minute performance.',
    ('spotify:track:4d6eqRtpDX7tydHJGDZUBQ', 'SLDpl3XSOpM'):
        'Same title/artist/album; 215.773s versus 219s. Simulation accepts this small duration difference.',
    ('spotify:track:1tKy2SAfFAUysXgPKpyYLE', 'iF-QzDD64wE'):
        'Sacred Cycles: same unqualified original, 659.573s versus 668s; compilation appearance '
        'alone does not make a different recording. Simulation treats these as equivalent.',
    ('spotify:track:6fs4FmJFPisknFKnmSwTrn', 'ADbF5yzjoak'):
        'Same artist/title/album Future Classics; 475.652s versus 468s. Simulation treats these '
        'as the same recording, with no named remix/edit conflict.',
    ('spotify:track:6NLilvLw53rJp9M8Vj6oFj', '1Nhdru3Qgs0'):
        'Simulation treats original and remastered Supersede as the same recording. Spotify 499.2s, '
        'YouTube 485s; creator identifies the 2015 stem remaster of the 2010 album at 8:19: '
        'https://carbonbasedlifeforms.bandcamp.com/album/interloper',
}


def save(name, value):
    OUTPUT.mkdir(exist_ok=True)
    (OUTPUT / name).write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n')


@lru_cache(maxsize=None)
def words(value):
    value = unicodedata.normalize('NFKD', value or '').casefold()
    value = ''.join(char for char in value if not unicodedata.combining(char))
    value = value.translate(str.maketrans({'ø': 'o', 'ł': 'l', 'đ': 'd', 'ð': 'd', 'æ': 'ae', 'œ': 'oe'}))
    value = re.sub(r"\b(\w+)[’']s\b", r'\1', value)
    value = re.sub(r"[’'‘]", '', value)
    return ' '.join(re.findall(r'[^\W_]+', value))


@lru_cache(maxsize=None)
def artist(value):
    value = re.sub(r'^the\s+', '', words(value))
    aliases = {'μ ziq': 'u ziq', 'm a r r s': 'marrs',
               'jimi hendrix experience': 'jimi hendrix'}
    return aliases.get(value, value)


@lru_cache(maxsize=None)
def title(value):
    value = re.sub(r'\s*[\[(]?\s*\b(?:feat|ft|featuring)\.?\s+[^)\]]*[)\]]?', '', value or '', flags=re.I)
    value = re.sub(r'\b(?:\d{4}\s*[-–]?\s*)?remaster(?:ed|d)?(?:\s+\d{4})?\b', '', value, flags=re.I)
    value = re.sub(r'\boriginal(?:\s+(?:album\s+)?(?:mix|version))?\b', '', value, flags=re.I)
    value = words(value).replace(' vs ', ' versus ')
    value = re.sub(r'\b(vocal|instrumental) mix\b', r'\1', value)
    return value.replace(' and ', ' ')


@lru_cache(maxsize=1)
def source_metadata():
    return json.loads((OUTPUT / 'source-metadata.json').read_text())


def credits_for(target):
    values = {target.get('artist') or '', target.get('orig_artist') or ''}
    values.update(member.get('credit') or '' for member in target.get('credits', ()))
    return {artist(part) for value in values for part in
            [value, *re.split(r',\s*|\s+(?:&|and|vs\.?|with)\s+', value, flags=re.I)]} - {''}


def plain_version(value):
    return re.sub(r'\b(?:radio edit|single mix|extended mix|original 12 mix)\b', '', value).strip()


def describe(source, target):
    names = {title(target.get('title')), title(target.get('orig_title'))} - {''}
    credits = credits_for(target)
    source_name = title(source['title'])
    metadata = source_metadata().get(source.get('uri'), {})
    source_duration, target_duration = metadata.get('duration_s'), target.get('duration_s')
    duration_delta = abs(source_duration - target_duration) if source_duration and target_duration else None
    # Whole-second provider rounding and short fades support otherwise consistent identity.
    duration_support = duration_delta is not None and duration_delta <= 3
    title_agrees = bool(source_name in names)
    if duration_support:
        title_agrees |= any(plain_version(source_name) == plain_version(name) for name in names)
        for candidate in (target.get('title') or '', target.get('orig_title') or ''):
            prefix, separator, rest = candidate.partition(' - ')
            if separator and artist(prefix) in credits:
                title_agrees |= source_name == title(rest)
        for parenthetical in re.findall(r'\(([^)]+)\)', source['title']):
            participants = re.split(r'\s+(?:&|vs\.?)\s+', parenthetical, flags=re.I)
            if participants and all(artist(part) in credits for part in participants):
                title_agrees |= title(source['title'].replace('(' + parenthetical + ')', '')) in names
    credit_agrees = bool(artist(source['artist']) and artist(source['artist']) in credits)
    corroboration = CORROBORATED_RECORDINGS.get((source.get('uri'), target.get('video_id')))
    return dict(title_agrees=title_agrees, artist_agrees=credit_agrees,
                duration_delta=duration_delta,
                corroboration=corroboration,
                accepted=bool(corroboration) or title_agrees and credit_agrees and (duration_delta is None or duration_delta <= 3))


def assignment(sources, targets):
    edges = {i: [j for j, target in enumerate(targets) if describe(source, target)['accepted']]
             for i, source in enumerate(sources)}
    assigned = {}

    def visit(index, seen):
        for target in edges[index]:
            if target in seen:
                continue
            seen.add(target)
            if target not in assigned or visit(assigned[target], seen):
                assigned[target] = index
                return True
        return False

    for index in sorted(edges, key=lambda index: len(edges[index])):
        visit(index, set())
    return assigned


def test_simulate_normalization_credit_and_catalog_reuse():
    data = json.loads(INPUT.read_text())
    old = {row['name']: row for row in json.loads(OLD.read_text())}
    report = []
    for playlist in data['prepared']['playlists']:
        sources = playlist['tracks']
        same_name = [p for p in data['playlists'] if words(p['name']) == words(playlist['name'])]
        candidates = []
        for existing in same_name:
            targets = existing['tracks']
            matched = assignment(sources, targets)
            used_sources = set(matched.values())
            source_only = [source for index, source in enumerate(sources) if index not in used_sources]
            target_only = [target for index, target in enumerate(targets) if index not in matched]
            candidates.append(dict(id=existing['id'], count=len(targets), matches=len(matched),
                identical=len(matched) == len(sources) == len(targets),
                source_only=source_only, target_only=target_only,
                pairs=[dict(source=sources[source], target=targets[target])
                       for target, source in matched.items()]))
        best = max(candidates, key=lambda row: (row['identical'], row['matches']), default=None)
        prior = old[playlist['name']]
        assert len(sources) == prior['source_count']
        old_same = {row['id']: row for row in prior['same_name']}
        for candidate in candidates:
            assert candidate['count'] == old_same[candidate['id']]['count'], 'Collection changed since the first capture'
        report.append(dict(name=playlist['name'], source_count=len(sources),
            previously_identical=any(row['exact'] for row in prior['same_name']),
            status='identical' if best and best['identical'] else 'different' if best else 'new',
            comparison=best))
    save('normalization-simulation.json', report)
    counts = Counter(row['status'] for row in report)
    print('SIMULATION COUNTS', json.dumps(counts))
    for row in report:
        c = row['comparison']
        print(row['status'], row['name'], row['source_count'], c['count'] if c else None,
              'matches', c['matches'] if c else 0)
    assert len(report) == 69
    assert sum(row['source_count'] for row in report) == 1247


def test_inspect_playlist_simulation():
    report = json.loads((OUTPUT / 'normalization-simulation.json').read_text())
    for row in report:
        c = row['comparison']
        print(row['status'], row['name'], row['source_count'], c['count'] if c else None)
        if c and c['count'] == row['source_count'] and not c['identical']:
            print('SOURCE', [(t['title'], t['artist'], t.get('album'), t.get('uri')) for t in c['source_only']])
            print('TARGET', [(t['title'],t['artist'],t['album'],t['duration_s'],t['video_id'], t.get('credits')) for t in c['target_only']])


def test_inspect_duration_conflicts():
    report = json.loads((OUTPUT / 'normalization-simulation.json').read_text())
    for row in report:
        c = row['comparison']
        if c and c['count'] == row['source_count']:
            for source in c['source_only']:
                for target in c['target_only']:
                    decision = describe(source, target)
                    if decision['title_agrees'] and decision['artist_agrees']:
                        print(row['name'], source, target, decision)


def test_capture_remaining_source_metadata():
    report = json.loads((OUTPUT / 'normalization-simulation.json').read_text())
    known = json.loads(Path('/tmp/tuneconsole-1987-replay/spotify-current-source-versions.json').read_text())
    metadata = {row['exported']['uri']: row for row in known}
    sources = {t['uri']: t for row in report if row['comparison'] and
               row['source_count'] == row['comparison']['count'] and row['status'] != 'identical'
               for t in row['comparison']['source_only']}
    metadata = capture_sources(sources, metadata)
    for uri, source in sources.items():
        row = metadata[uri]
        print(source['title'], '|', source['artist'], '|', row['duration_s'], '|', row['current_title'], '|', row['current_artists'])
    assert all(metadata[uri]['duration_s'] for uri in sources)


def capture_sources(sources, metadata):
    existing = OUTPUT / 'source-metadata.json'
    if existing.exists():
        metadata.update(json.loads(existing.read_text()))

    def collect(source):
        uri = source['uri']
        path = OUTPUT / ('source-' + uri.rsplit(':', 1)[-1] + '.json')
        if not path.exists():
            saved = dict(exported=source)
            try:
                with requests.Session() as session:
                    response = session.get('https://open.spotify.com/embed/track/' + uri.rsplit(':', 1)[-1], timeout=(5, 15))
                saved['status'] = response.status_code
                match = re.search(r'<script[^>]+id="__NEXT_DATA__"[^>]*>(.*?)</script>', response.text, re.S)
                if match:
                    saved['metadata'] = json.loads(match.group(1))
            except requests.RequestException as error:
                saved['error'] = type(error).__name__
            save(path.name, saved)
        saved = json.loads(path.read_text())
        entity = saved.get('metadata', {}).get('props', {}).get('pageProps', {}).get('state', {}).get('data', {}).get('entity', {})
        return uri, dict(exported=source, current_title=entity.get('name'),
                        current_artists=[a['name'] for a in entity.get('artists', [])],
                        duration_s=entity.get('duration', 0) / 1000, capture=path.name)

    with ThreadPoolExecutor(max_workers=2) as workers:
        metadata.update(workers.map(collect, [source for uri, source in sources.items() if uri not in metadata]))
    save('source-metadata.json', metadata)
    return metadata


def test_capture_duplicate_candidate_metadata():
    report = json.loads((OUTPUT / 'normalization-simulation.json').read_text())
    sources = {p['source']['uri']: p['source'] for row in report if row['status'] == 'identical'
               for p in row['comparison']['pairs']}
    metadata = capture_sources(sources, {})
    missing = [source for uri, source in sources.items() if not metadata[uri]['duration_s']]
    print('Checked official source metadata for', len(sources), 'unique tracks across',
          sum(row['status'] == 'identical' for row in report), 'candidate identical playlists;', len(missing), 'unavailable')
    save('source-metadata-missing.json', missing)


def test_capture_metadata_for_credit_and_version_checks():
    from ytmusicapi import YTMusic

    with requests.Session() as session:
        client = YTMusic(requests_session=session)
        for video in ('gb7YSUou88s', 'NTcGDQrD_OQ', 'xcLvG2fICK8', 'B9D7GByX7gU'):
            path = OUTPUT / ('youtube-' + video + '.json')
            if not path.exists():
                save(path.name, client.get_song(video))
            result = json.loads(path.read_text())
            print(video, json.dumps(result.get('videoDetails'), ensure_ascii=False))


def test_inspect_release_evidence():
    root = Path('/tmp/tuneconsole-1987-replay')
    for index in (170, 526):
        for path in sorted(root.glob(f'release-tracks-{index:04d}-*.json')):
            row = json.loads(path.read_text())
            print(path.name, list(row), json.dumps(row, ensure_ascii=False)[:1800])
        for kind in ('base', 'version'):
            path = root / f'{kind}-{index:04d}-videos.json'
            if path.exists():
                row = json.loads(path.read_text())
                print(path.name, [(t.get('title'), t.get('artists'), t.get('duration'), t.get('videoId')) for t in row.get('results', [])][:8])


def test_capture_same_title_duration_discrepancies():
    from ytmusicapi import YTMusic

    report = json.loads((OUTPUT / 'normalization-simulation.json').read_text())
    cases = {}
    for row in report:
        c = row['comparison']
        if c and c['count'] == row['source_count']:
            for source in c['source_only']:
                for target in c['target_only']:
                    decision = describe(source, target)
                    if decision['title_agrees'] and decision['artist_agrees']:
                        cases[source['uri'], target['video_id']] = source, target
    with requests.Session() as session:
        client = YTMusic(requests_session=session)
        for source, target in cases.values():
            video = target['video_id']
            path = OUTPUT / ('youtube-' + video + '.json')
            if not path.exists():
                save(path.name, client.get_song(video))
            details = json.loads(path.read_text()).get('videoDetails', {})
            print(source['title'], source_metadata()[source['uri']]['duration_s'], '| stored', target['duration_s'],
                  '| actual', details.get('lengthSeconds'), '| actual title', details.get('title'), '|', details.get('author'))
