"""Inspect named version candidates using a managed actual-library snapshot."""
from contextlib import closing
from copy import deepcopy
import json
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from tests.library_image.fixtures import managed_database, report_file
from yt_playlist.core.store import Store
from yt_playlist.providers import artist_identity
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming, catalog_work_grooming
from yt_playlist.repos import catalog_grooming, worker_settings
from yt_playlist.util.version_policy import VersionSelection


PAIRS = ((6774, 6869), (573, 2611), (3911, 5537), (6773, 6868),
         (6801, 6888), (6814, 6895), (3887, 6675), (3910, 6690),
         (6717, 6831), (6817, 6897))
DECEMBER_PAIRS = ((3891, 6678), (3899, 6684), (3929, 6702), (6773, 6868),
                  (6774, 6869), (6791, 6880), (6801, 6888), (6805, 6890),
                  (6814, 6895), (559, 596))
MATCHING_YOUTUBE_CREDITS = {(3891, 6678), (3899, 6684), (3929, 6702),
                           (6791, 6880), (6805, 6890)}


def identity_inputs(conn, pairs=PAIRS):
    recordings = tuple(recording for pair in pairs for recording in pair)
    placeholders = ','.join('?' for _ in recordings)
    sources = [dict(row) for row in conn.execute(f'''
        SELECT id,recording_id,video_id,orig_title,orig_artist,album,artist_browse_id,
               album_browse_id,video_type,metadata_corrected_fields
        FROM track_sources WHERE recording_id IN ({placeholders}) ORDER BY recording_id,id
    ''', recordings)]
    for source in sources:
        source['credits'] = [dict(row) for row in conn.execute('''
            SELECT c.position,c.credit,c.source,a.id artist_id,a.name,a.provisional,a.contextual_credit,
                   a.redirect_artist_id,p.provider,p.provider_id
            FROM entry_artists c JOIN artists a ON a.id=c.artist_id
            LEFT JOIN artist_provider_ids p ON p.artist_id=COALESCE(a.redirect_artist_id,a.id)
            WHERE c.entry_id=? ORDER BY c.position,p.provider,p.provider_id
        ''', (source['id'],))]
        source['observations'] = [dict(row) for row in conn.execute('''
            SELECT o.id,o.source,o.is_selected,o.is_capture_head,o.retired,c.display_credit,c.members_json
            FROM artist_credit_observations o JOIN artist_credits c ON c.id=o.credit_id
            WHERE o.entry_id=? ORDER BY o.id
        ''', (source['id'],))]
    return sources


def test_export_december_version_credit_evidence():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        sources = identity_inputs(store.conn, DECEMBER_PAIRS)
        assert {recording for pair in DECEMBER_PAIRS for recording in pair} <= {
            row['recording_id'] for row in sources}
        report_file('december-version-credit-inputs.json').write_text(json.dumps(sources, indent=2))
        report_file('december-version-credit-summary.json').write_text(json.dumps([
            {**{key: source[key] for key in ('id', 'recording_id', 'orig_title', 'orig_artist', 'album',
                                            'artist_browse_id', 'album_browse_id', 'video_type')},
             'identities': sorted({(member['artist_id'], member['credit'], member['contextual_credit'],
                                    member['provider'], member['provider_id']) for member in source['credits']},
                                  key=str),
             'captures': [{'provider': row['source'], 'selected': row['is_selected'], 'retired': row['retired'],
                           'members': json.loads(row['members_json'])} for row in source['observations']]}
            for source in sources], indent=2))


def test_december_source_credits_reach_supported_version_pairs_after_restart():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        before = identity_inputs(store.conn, DECEMBER_PAIRS)
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
        store.tracks.groom_catalog_batch(10**12)
        checkpoint = catalog_grooming._state(store.conn)

    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert catalog_grooming._state(restarted.conn) == checkpoint
        for _ in range(150):
            restarted.tracks.groom_catalog_batch(10**12)
            if catalog_grooming._state(restarted.conn).get('next_at', 0) > 10**12:
                break
        else:
            pytest.fail('Catalog version sweep did not finish after restart')
        keys = dict(restarted.conn.execute('SELECT id,identity_key FROM recordings'))
        policy = restarted.tracks.version_policy()
        results = []
        for pair in DECEMBER_PAIRS:
            first, second = pair
            groups = set(policy['confirmed_memberships'].get(keys[first], ())) & set(
                policy['confirmed_memberships'].get(keys[second], ()))
            results.append({'pair': pair, 'grouped': bool(groups), 'groups': sorted(groups)})
        assert identity_inputs(restarted.conn, DECEMBER_PAIRS) == before
        report_file('december-version-credit-results.json').write_text(json.dumps({
            'provider_access': 'none; retained evidence only', 'restart_checkpoint': checkpoint,
            'results': results, 'source_and_credit_evidence_unchanged': True}, indent=2))
        for result in results:
            assert result['grouped'] == (tuple(result['pair']) in MATCHING_YOUTUBE_CREDITS), result


def test_named_version_artist_identity_evidence():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        sources = identity_inputs(store.conn)
        assert set(recording for pair in PAIRS for recording in pair) <= {
            row['recording_id'] for row in sources}
        report_file('artist-identity-inputs.json').write_text(json.dumps(sources, indent=2))
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
        now = 10**12
        for batch in range(150):
            if batch == 1:
                restarted = Store(path)
                with closing(restarted.conn), restarted.conn.atomic():
                    batch = catalog_grooming.prepare_batch(restarted.conn, now)
                    catalog_grooming.groom_batch(restarted.conn, now, batch)
            else:
                store.tracks.groom_catalog_batch(now)
            if catalog_grooming._state(store.conn).get('next_at', 0) > now:
                break
        else:
            pytest.fail('Groomer did not finish the bounded sweep')
        keys = dict(store.conn.execute('SELECT id,identity_key FROM recordings'))
        policy = store.tracks.version_policy()
        results = []
        for first, second in PAIRS:
            groups = set(policy['confirmed_memberships'].get(keys[first], ())) & set(
                policy['confirmed_memberships'].get(keys[second], ()))
            results.append({'pair': [first, second], 'grouped': bool(groups)})
            if (first, second) in ((3887, 6675), (3910, 6690), (6717, 6831), (6817, 6897)):
                assert groups
                assert not VersionSelection(policy, existing=[keys[first]]).permits(keys[second])
            else:
                assert not groups, (first, second, groups)
        assert identity_inputs(store.conn) == sources
        report_file('artist-version-results.json').write_text(json.dumps(results, indent=2))


def test_named_artist_provider_links():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        sources = identity_inputs(store.conn)
        references = sorted({(member['provider'], member['provider_id']) for source in sources
                             for member in source['credits']
                             if member['provider'] in ('musicbrainz', 'discogs')})
        results = []
        for provider, identity in references:
            try:
                proof = artist_identity.lookup(provider, identity, store=store)
                results.append({'provider': provider, 'identity': identity, 'proof': proof})
            except Exception as error:
                cause = error.__cause__
                results.append({'provider': provider, 'identity': identity, 'error': type(error).__name__,
                    'cause': type(cause).__name__ if cause is not None else None,
                    'http_status': getattr(cause, 'code', None), 'retry_at': getattr(error, 'retry_at', None)})
            report_file('artist-provider-links.json').write_text(json.dumps(results, indent=2))


def test_export_named_artist_investigation_subjects():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        sources = identity_inputs(store.conn)
        subjects = []
        for first, second in PAIRS[:6]:
            left = {member['artist_id'] for source in sources if source['recording_id'] == first
                    for member in source['credits']}
            right = {member['artist_id'] for source in sources if source['recording_id'] == second
                     for member in source['credits']}
            subject = store.artists.repository._groom_subject(min(left ^ right))
            subjects.append({'pair': [first, second], 'subject': subject})
        report_file('named-artist-subjects.json').write_text(json.dumps(subjects, indent=2))


def test_captured_public_artist_lookups_reach_named_versions_after_restart(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    capture = report_file('live-artist-evidence.json')
    if not capture.exists():
        pytest.skip('Requires the explicit public provider acquisition report')
    transcript = json.loads(capture.read_text())
    replies = {(row['provider'], row['identity']): row for row in transcript['lookups']}
    requests = []
    now = 10**12

    def recorded(provider, identity):
        requests.append([provider, identity])
        assert (provider, identity) in replies, (provider, identity)
        row = replies[provider, identity]
        if 'response' in row:
            return deepcopy(row['response'])
        assert row['error'] == 'IntegrationUnavailable', row
        raise IntegrationUnavailable(provider, row['detail'], now + 60,
                                     outage=row.get('http_status', 500) >= 500)

    monkeypatch.setattr(artist_identity.musicbrainz, 'artist_details',
                        lambda identity, **kwargs: recorded('musicbrainz', identity))
    monkeypatch.setattr(artist_identity.discogs, 'artist_details',
                        lambda identity, **kwargs: recorded('discogs', identity))
    clients = {1: SimpleNamespace(get_artist=lambda identity: recorded('youtube', identity))}
    monkeypatch.setattr(catalog_work_grooming, '_run_work_one', lambda *_args, **_kwargs: False)
    monkeypatch.setattr(catalog_source_grooming, 'run_one', lambda *_args: False)
    checkpoint = None
    subjects = []
    for pairs in (PAIRS[:3], PAIRS[3:6]):
        store = Store(path)
        with closing(store.conn):
            store.init_schema()
            if checkpoint is None:
                original_sources = identity_inputs(store.conn)
            else:
                assert worker_settings.read(store.conn, 'catalog_artist_identity_sweep') == checkpoint
            for first, second in pairs:
                sources = identity_inputs(store.conn, ((first, second),))
                left = {member['artist_id'] for source in sources if source['recording_id'] == first
                        for member in source['credits']}
                right = {member['artist_id'] for source in sources if source['recording_id'] == second
                         for member in source['credits']}
                identity = min(left ^ right)
                with store.conn.atomic():
                    worker_settings.save(store.conn, 'catalog_artist_identity_sweep', json.dumps({
                        'cursor': identity - 1, 'independent_cursor': identity - 1}))
                subject = store.artists.next_groom_subject(now)
                assert subject is not None and subject['artist_id'] == identity
                subjects.append(subject)
                report_file('captured-artist-subjects.json').write_text(json.dumps(subjects, indent=2))
                with closing(store.conn.execute('SELECT id FROM artists ORDER BY id')) as cursor:
                    assert cursor.fetchone() is not None
                    assert catalog_work_grooming.run_one(store, now, clients=lambda: clients)
            checkpoint = worker_settings.read(store.conn, 'catalog_artist_identity_sweep')

    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        assert worker_settings.read(restarted.conn, 'catalog_artist_identity_sweep') == checkpoint
        for _ in range(150):
            restarted.tracks.groom_catalog_batch(now)
            if catalog_grooming._state(restarted.conn).get('next_at', 0) > now:
                break
        else:
            pytest.fail('Version grooming did not finish after captured provider acquisitions')
        sources = identity_inputs(restarted.conn)
        for original, current in zip(original_sources, sources, strict=True):
            assert {k: v for k, v in original.items() if k not in ('credits', 'observations')} == {
                k: v for k, v in current.items() if k not in ('credits', 'observations')}
            retained = {row['id']: row['members_json'] for row in current['observations']}
            assert all(retained[row['id']] == row['members_json'] for row in original['observations'])
        keys = dict(restarted.conn.execute('SELECT id,identity_key FROM recordings'))
        policy = restarted.tracks.version_policy()
        results = []
        expected = {(3911, 5537), (6814, 6895), *PAIRS[6:]}
        for pair in PAIRS:
            groups = set(policy['confirmed_memberships'].get(keys[pair[0]], ())) & set(
                policy['confirmed_memberships'].get(keys[pair[1]], ()))
            results.append({'pair': pair, 'grouped': bool(groups), 'groups': sorted(groups)})
        redirects = [dict(row) for row in restarted.conn.execute('''
            SELECT id,redirect_artist_id,redirect_source FROM artists
            WHERE id IN (2676,3005)
        ''')]
        report_file('captured-artist-results.json').write_text(json.dumps({
            'captured_at': transcript['captured_at'], 'transport': 'recorded public provider responses',
            'restart_checkpoint': json.loads(checkpoint), 'requests': requests,
            'results': results, 'redirects': redirects,
            'source_fields_and_original_credit_captures_preserved': True}, indent=2))
        for result in results:
            assert result['grouped'] == (tuple(result['pair']) in expected), result
        assert {row['id']: row['redirect_artist_id'] for row in redirects} == {2676: 2156, 3005: 1707}
        for row in redirects:
            proof = json.loads(row['redirect_source'])
            assert proof['source'] == 'catalog_artist_identity'
            assert ['discogs', '103095' if row['id'] == 2676 else '1196'] in proof['shared_references']


def test_named_artist_identity_gaps_preserve_retry_cursor_across_restart():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    results = []
    with closing(store.conn):
        store.init_schema()
        sources = identity_inputs(store.conn)
        for first, second in PAIRS[:6]:
            left = {member['artist_id'] for source in sources if source['recording_id'] == first
                    for member in source['credits']}
            right = {member['artist_id'] for source in sources if source['recording_id'] == second
                     for member in source['credits']}
            candidates = left ^ right
            assert candidates, (first, second)
            identity = min(candidates)
            with store.conn.atomic():
                worker_settings.save(store.conn, 'catalog_artist_identity_sweep',
                                     json.dumps({'cursor': identity - 1, 'independent_cursor': identity - 1}))
            subject = store.artists.next_groom_subject(10**12)
            assert subject is not None and subject['artist_id'] == identity, (first, second, subject)
            before = worker_settings.read(store.conn, 'catalog_artist_identity_sweep')
            # The managed container deliberately has no network and no connected
            # YouTube client. Record unresolved evidence, never fabricated links.
            unavailable = None
            progressed = False
            try:
                progressed = catalog_artist_grooming.run_one(store, 10**12, {})
            except IntegrationUnavailable as error:
                unavailable = error
            after = worker_settings.read(store.conn, 'catalog_artist_identity_sweep')
            assert json.loads(after)['cursor'] == json.loads(before)['cursor']
            assert store.artists.next_groom_subject(10**12) == subject
            restarted = Store(path)
            with closing(restarted.conn):
                restarted.init_schema()
                assert worker_settings.read(restarted.conn, 'catalog_artist_identity_sweep') == after
                resumed = restarted.artists.next_groom_subject(10**12)
                assert resumed == subject
                catalog_artist_grooming.run_one(restarted, 10**12, {})
                assert restarted.artists.next_groom_subject(10**12) == subject
            results.append({'pair': [first, second], 'different_credit_identities': sorted(candidates),
                'subject': subject, 'unavailable_provider': unavailable.provider if unavailable else None,
                'independent_scan_progressed': progressed,
                'checkpoint_survived_restart': True, 'cursor': json.loads(after),
                'missing_evidence': 'No connected YouTube lookup; managed container networking is disabled.'})
            report_file('artist-identity-retries.json').write_text(json.dumps(results, indent=2))
        assert identity_inputs(store.conn) == sources


@pytest.mark.parametrize('provider_failure', [None, 'http', 'availability', 'connected_http', 'connected_availability'])
def test_offline_artist_queue_reaches_later_actual_provider_bridge_after_restart(monkeypatch, provider_failure):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    now = 10**12
    mb_id = '8ab9a62f-b8e6-4719-8e0a-0f9ea94b1955'
    visited = []
    failures = []
    youtube_requests = []

    def unavailable_artist(identity):
        youtube_requests.append(identity)
        if provider_failure.endswith('http'):
            raise HTTPError('https://music.youtube.com', 503, 'unavailable', None, None)
        raise IntegrationUnavailable('youtube_music', 'unavailable', now + 60)

    clients = ({1: SimpleNamespace(get_artist=unavailable_artist)}
               if provider_failure and provider_failure.startswith('connected_') else {})

    # Exercise the ordinary recurring wrapper with its other two stages idle,
    # so only the actual artist queue supplies its work/progress result.
    monkeypatch.setattr(catalog_work_grooming, '_run_work_one', lambda *args: False)
    monkeypatch.setattr(catalog_source_grooming, 'run_one', lambda *args: False)

    # Use the existing library identities. Controlled replies exercise queue
    # progress; they do not establish a newly observed live provider result.
    monkeypatch.setattr(artist_identity.musicbrainz, 'artist_details', lambda identity, **kwargs: {
        'id': identity, 'relations': [{'ended': False, 'url': {
            'resource': 'https://www.discogs.com/artist/1196'}}] if identity == mb_id else []})
    monkeypatch.setattr(artist_identity.discogs, 'artist_details',
                        lambda identity, **kwargs: {'id': int(identity), 'urls': []})
    with closing(store.conn):
        store.init_schema()
        with store.conn.atomic():
            worker_settings.save(store.conn, 'catalog_artist_identity_sweep', '{}')
        # Locate an existing YouTube-only investigation before the known CJ
        # Bolland bridge, then start both positions immediately before it.
        for _ in range(200):
            blocked = store.artists.next_groom_subject(now)
            assert blocked is not None and blocked['artist_id'] < 1707
            if not any(provider in ('musicbrainz', 'discogs') for artist in blocked['artists']
                       for provider, _ in artist['providers']):
                break
            store.artists.finish_groom_subject(blocked)
        else:
            pytest.fail('No earlier YouTube-only artist investigation in the baseline')
        with store.conn.atomic():
            worker_settings.save(store.conn, 'catalog_artist_identity_sweep', json.dumps({
                'cursor': blocked['artist_id'] - 1, 'independent_cursor': blocked['artist_id'] - 1}))
        candidate = store.artists.next_groom_subject(now, independent_only=True)
        assert candidate is not None and candidate['artist_id'] > blocked['artist_id']
        failed_reference = next((provider, identity) for artist in candidate['artists']
            for provider, identity in artist['providers'] if provider in ('musicbrainz', 'discogs'))
        lookup = artist_identity.lookup

        def intermittent(provider, identity, **kwargs):
            if provider_failure and (provider, identity) == failed_reference:
                failures.append([provider, identity])
                if provider_failure.endswith('http'):
                    raise HTTPError('https://provider.example', 503, 'unavailable', None, None)
                raise IntegrationUnavailable(provider, 'unavailable', now + 60)
            return lookup(provider, identity, **kwargs)

        monkeypatch.setattr(artist_identity, 'lookup', intermittent)
        visited.append(candidate['artist_id'])
        assert catalog_work_grooming.run_one(store, now, clients=lambda: clients)
        resumed_subject = store.artists.next_groom_subject(now, independent_only=True)
        assert resumed_subject is not None and resumed_subject['artist_id'] > candidate['artist_id']

        restarted = Store(path)
        with closing(restarted.conn):
            restarted.init_schema()
            assert restarted.artists.next_groom_subject(now, independent_only=True) == resumed_subject
            for _ in range(200):
                candidate = restarted.artists.next_groom_subject(now, independent_only=True)
                assert candidate is not None
                visited.append(candidate['artist_id'])
                assert catalog_work_grooming.run_one(restarted, now, clients=lambda: clients)
                if restarted.artists.repository.provider_id('musicbrainz', mb_id) == \
                        restarted.artists.repository.provider_id('discogs', '1196'):
                    break
            else:
                pytest.fail('Independent artist scan did not reach CJ Bolland')
            assert visited == sorted(set(visited))
            assert restarted.artists.next_groom_subject(now) == blocked
            assert bool(failures) == bool(provider_failure)
            report_file('offline-artist-queue-result.json').write_text(json.dumps({
                'pending_youtube_subject': blocked, 'independent_subjects': visited,
                'restarted_at_subject': resumed_subject['artist_id'],
                'cj_bolland_reconciled': True, 'youtube_position_preserved': True,
                'provider_failure': provider_failure, 'failed_reference': failed_reference,
                'deferred_lookups': failures, 'recurring_wrapper_progressed': True,
                'youtube_requests': youtube_requests,
                'provider_responses': 'Controlled public-link response; no connected provider claim.'}, indent=2))


def test_unparseable_youtube_artist_advances_actual_sweep_across_restart(monkeypatch):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    requested = []

    def get_artist(identity):
        requested.append(identity)
        raise KeyError('musicImmersiveHeaderRenderer')

    # Controlled responses isolate the installed cursor's parsing failure.
    # They supply no corroboration and do not claim connected provider results.
    monkeypatch.setattr(artist_identity.musicbrainz, 'artist_details',
        lambda identity, **kwargs: {'id': identity, 'relations': []})
    monkeypatch.setattr(artist_identity.discogs, 'artist_details',
        lambda identity, **kwargs: {'id': identity, 'urls': []})
    clients = {1: SimpleNamespace(get_artist=get_artist)}
    now = 10**12
    with closing(store.conn):
        store.init_schema()
        sources = identity_inputs(store.conn)
        redirects = [tuple(row) for row in store.conn.execute(
            'SELECT id,redirect_artist_id FROM artists ORDER BY id')]
        before = worker_settings.read(store.conn, 'catalog_artist_identity_sweep')
        subject = store.artists.next_groom_subject(now)
        assert subject is not None
        assert catalog_artist_grooming.run_one(store, now, clients)
        assert requested
        first_cursor = json.loads(worker_settings.read(store.conn, 'catalog_artist_identity_sweep'))
        assert first_cursor['cursor'] == subject['artist_id']
        independent_state = {key: value for key, value in json.loads(before or '{}').items()
                             if key.startswith('independent_')}
        assert {key: value for key, value in first_cursor.items()
                if key.startswith('independent_')} == independent_state
        following = store.artists.next_groom_subject(now)
        assert following is not None and following['artist_id'] > subject['artist_id']
        restarted = Store(path)
        with closing(restarted.conn):
            restarted.init_schema()
            assert restarted.artists.next_groom_subject(now) == following
            assert catalog_artist_grooming.run_one(restarted, now, clients)
        second_cursor = json.loads(worker_settings.read(store.conn, 'catalog_artist_identity_sweep'))
        assert second_cursor == {**first_cursor, 'cursor': following['artist_id']}
        assert [tuple(row) for row in store.conn.execute(
            'SELECT id,redirect_artist_id FROM artists ORDER BY id')] == redirects
        assert identity_inputs(store.conn) == sources
        report_file('artist-parse-retry-progress.json').write_text(json.dumps({
            'captured_checkpoint': json.loads(before) if before else None,
            'first_cursor': first_cursor, 'resumed_cursor': second_cursor,
            'youtube_parse_failures': requested, 'identities_unchanged': True,
            'controlled_responses': True}, indent=2))


@pytest.mark.parametrize('provider_failure', ['availability', 'http'])
def test_cj_bolland_public_provider_bridge_reconciles_actual_catalog(monkeypatch, provider_failure):
    """A known cross-provider link must reach the actual version candidates."""
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        now = 10**12
        with store.conn.atomic():
            worker_settings.save(store.conn, 'catalog_artist_identity_sweep',
                                 json.dumps({'cursor': 1706, 'independent_cursor': 1706}))
        subject = store.artists.next_groom_subject(now)
        assert subject is not None and subject['artist_id'] == 1707

        mb_id = '8ab9a62f-b8e6-4719-8e0a-0f9ea94b1955'
        monkeypatch.setattr(artist_identity.musicbrainz, 'artist_details', lambda identity, **kwargs: {
            'id': identity, 'name': 'CJ Bolland', 'relations': [{
                'ended': False, 'url': {'resource': 'https://www.discogs.com/artist/1196'}}]})
        def unavailable_discogs(*args, **kwargs):
            if provider_failure == 'http':
                raise HTTPError('https://www.discogs.com', 503, 'unavailable', None, None)
            raise IntegrationUnavailable('discogs', 'unavailable', now + 60)
        monkeypatch.setattr(artist_identity.discogs, 'artist_details', unavailable_discogs)

        assert catalog_artist_grooming.run_one(store, now, {})
        assert store.artists.repository.provider_id('musicbrainz', mb_id) == \
            store.artists.repository.provider_id('discogs', '1196')

        for _ in range(150):
            store.tracks.groom_catalog_batch(now)
            if catalog_grooming._state(store.conn).get('next_at', 0) > now:
                break
        else:
            pytest.fail('Version groomer did not finish after artist reconciliation')
        keys = dict(store.conn.execute('SELECT id,identity_key FROM recordings'))
        policy = store.tracks.version_policy()
        groups = set(policy['confirmed_memberships'].get(keys[6814], ())) & set(
            policy['confirmed_memberships'].get(keys[6895], ()))
        report_file('cj-bolland-bridge-result.json').write_text(json.dumps({
            'pair': [6814, 6895], 'artist_reconciled': True,
            'version_grouped': bool(groups), 'shared_groups': sorted(groups),
            'independent_provider_failure': provider_failure}, indent=2))
        assert groups
