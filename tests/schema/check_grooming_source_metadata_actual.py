"""Exercise named source repairs in a private managed actual-library snapshot."""
from contextlib import closing
import json
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from tests.library_image.fixtures import managed_database, report_file
from tests.test_catalog_source_grooming import missing_album_contents, missing_watch_contents
from yt_playlist.core.store import Store
from yt_playlist.integrations.base import IntegrationUnavailable
from yt_playlist.rec import catalog_artist_grooming, catalog_source_grooming, catalog_work_grooming
from yt_playlist.repos import catalog_grooming, worker_settings
from yt_playlist.repos.catalog_query import enrichment_recordings_sql
from yt_playlist.repos import catalog_source_grooming as source_repo


PAIRS = ((6284, 16191), (6294, 16201), (6292, 16202), (6290, 16204), (3911, 5537))
RECORDINGS = sorted({recording for pair in PAIRS for recording in pair} | {13265})


@pytest.fixture(autouse=True)
def single_source_turns(monkeypatch):
    """Step one source at a time to observe resume points between sources."""
    monkeypatch.setattr(catalog_source_grooming, 'TURN_SECONDS', 0)


def position(store, cursor, *, retained=False):
    """Place this runtime's source scan immediately before a named row."""
    scan = store.tracks._catalog_source_scan(retained, False)
    scan.cursor, scan.next_at = cursor, 0


def admit_fernwake(store):
    """Save Fernwake's release when this capture no longer owns it; report whether it did."""
    source = store.tracks.catalog_source_subject(16191)
    if store.conn.execute(f'SELECT 1 FROM ({enrichment_recordings_sql()}) WHERE recording_id=?',
                          (source['recording_id'],)).fetchone() is not None:
        return False
    store.collection.add_saved_album({'browse': source['album_browse_id'],
                                      'title': source['album'], 'artist': source['orig_artist']})
    return True


def inputs(store):
    placeholders = ','.join('?' for _ in RECORDINGS)
    return [store.tracks.repository.catalog_source_subject(row[0]) for row in store.conn.execute(
        f'SELECT id FROM track_sources WHERE recording_id IN ({placeholders}) ORDER BY id', RECORDINGS)]


def test_named_source_repairs_without_fabricated_provider_evidence():
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        saved_for_scope = admit_fernwake(store)
        before = inputs(store)
        assert set(RECORDINGS) <= {source['recording_id'] for source in before}
        # Resume the real worker immediately before each named source. The
        # provider is disconnected in this isolated snapshot; do not fabricate
        # official-track evidence to make the missing links pass.
        for source in before:
            position(store, source['id'] - 1, retained=True)
            candidate = store.tracks.next_catalog_source_subject(10**12, retained_only=True)
            if candidate and candidate['id'] == source['id']:
                catalog_source_grooming.run_one(store, 10**12, {})
        with store.conn.atomic():
            worker_settings.save(store.conn, catalog_grooming.STATE, '{}')
        for _ in range(store.conn.execute('SELECT count(*) FROM recordings').fetchone()[0] // 200 + 2):
            store.tracks.groom_catalog_batch(10**12)
            if not store.tracks.catalog_groom_due(10**12):
                break
        else:
            pytest.fail('Bounded catalog sweep did not finish')
        after = inputs(store)
        previous = {source['id']: source for source in before}
        changes = []
        for source in after:
            changed = {field: [previous[source['id']][field], source[field]] for field in source_repo.FIELDS
                       if previous[source['id']][field] != source[field]}
            changes.append({'recording_id': source['recording_id'], 'source_id': source['id'],
                            'changes': changed, 'missing': [field for field in source_repo.FIELDS
                                                          if source[field] in (None, '')]})
            assert source['recording_id'] == previous[source['id']]['recording_id']
            assert source['video_id'] == previous[source['id']]['video_id']
            if previous[source['id']]['video_type'] is None and 'video_type' not in previous[source['id']]['retained']:
                assert source['video_type'] is None
        fernwake = next(source for source in after if source['recording_id'] == 16191)
        assert fernwake['artist_browse_id'] == 'UCcgCr-JIQTaasUxUewAjheQ'
        keys = dict(store.conn.execute('SELECT id,identity_key FROM recordings'))
        memberships = store.tracks.version_policy()['confirmed_memberships']
        links = [{'recordings': pair, 'linked': bool(set(memberships.get(keys[pair[0]], ())) &
                                                    set(memberships.get(keys[pair[1]], ())))} for pair in PAIRS]
        report_file('source-metadata-repair.json').write_text(json.dumps({
            'provider_access': 'disconnected; retained evidence only', 'controlled_cursor_resumptions': True,
            'controlled_collection_save': saved_for_scope,
            'before': before, 'after': after, 'changes': changes, 'links': links}, indent=2))


@pytest.mark.parametrize('provider_failure', [None, 'http', 'availability'])
def test_later_retained_credit_progresses_past_provider_dependent_source_after_restart(monkeypatch, provider_failure):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    # Exercise the worker-facing wrapper while keeping unrelated catalog and
    # artist stages from obscuring source-scan progress in this check.
    monkeypatch.setattr(catalog_work_grooming, '_run_work_one', lambda *_args, **_kwargs: False)
    monkeypatch.setattr(catalog_artist_grooming, 'run_one', lambda *_args: False)
    requested = []

    def unavailable(videoId, **kwargs):
        requested.append(videoId)
        if provider_failure == 'http':
            raise HTTPError('https://music.youtube.com', 503, 'unavailable', None, None)
        raise IntegrationUnavailable('youtube_music', 'unavailable', 10**12 + 60)

    clients = ({1: SimpleNamespace(get_watch_playlist=unavailable)} if provider_failure else {})
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        saved_for_scope = admit_fernwake(store)
        later = store.tracks.catalog_source_subject(16191)
        assert later['artist_browse_id'] is None
        assert later['retained']['artist_browse_id'][0] == 'UCcgCr-JIQTaasUxUewAjheQ'
        # Choose the nearest earlier eligible video needing unavailable watch
        # proof. These are original library rows, not inserted synthetic songs.
        earlier = None
        for row in store.conn.execute(f'''WITH scope AS ({enrichment_recordings_sql()})
                SELECT s.id FROM track_sources s JOIN scope ON scope.recording_id=s.recording_id
                WHERE s.id<? AND s.source_type='youtube' AND s.effective_available IS NOT 0
                  AND s.video_type IS NULL AND COALESCE(s.metadata_corrected_fields->>'video_type',0)=0
                ORDER BY s.id DESC''', (later['id'],)):
            candidate = store.tracks.catalog_source_subject(row[0])
            if 'video_type' not in candidate['retained']:
                earlier = candidate
                break
        assert earlier is not None
        position(store, earlier['id'] - 1)
        position(store, earlier['id'] - 1, retained=True)
        assert catalog_work_grooming.run_one(store, 10**12, clients=lambda: clients)
        assert store.tracks.catalog_source_subject(earlier['id'])['video_type'] is None

    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        # Restart begins new passes; resume them at the named neighbourhood.
        position(restarted, earlier['id'] - 1)
        position(restarted, earlier['id'] - 1, retained=True)
        examined = []
        while restarted.tracks.catalog_source_subject(later['id'])['artist_browse_id'] is None:
            candidate = restarted.tracks.next_catalog_source_subject(10**12, retained_only=True)
            assert candidate is not None and candidate['id'] <= later['id']
            assert candidate['id'] > (examined[-1] if examined else earlier['id'] - 1)
            examined.append(candidate['id'])
            assert catalog_work_grooming.run_one(restarted, 10**12, clients=lambda: clients)
        repaired = restarted.tracks.catalog_source_subject(later['id'])
        assert repaired['video_id'] == later['video_id'] and repaired['recording_id'] == later['recording_id']
        assert repaired['video_type'] is None
        pending = restarted.tracks.next_catalog_source_subject(10**12)
        assert pending['id'] == earlier['id']
        assert bool(requested) == bool(provider_failure)
        assert not requested or set(requested) == {earlier['video_id']}
        report_file('retained-source-queue-progress.json').write_text(json.dumps({
            'provider_access': provider_failure or 'disconnected', 'provider_requests': requested,
            'controlled_collection_save': saved_for_scope,
            'controlled_cursor_start': earlier['id'] - 1, 'restarted_after_first_pass': True,
            'earlier_provider_dependent_source': earlier['id'], 'provider_retry_source': pending['id'],
            'later_repaired_source': repaired['id'], 'artist_browse_id': repaired['artist_browse_id'],
            'examined_after_restart': examined, 'later_official_type': repaired['video_type']}, indent=2))


def test_fernwake_exact_watch_evidence_reaches_actual_version_pair():
    """An exact official-video answer must repair the named missing field and link."""
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        source = store.tracks.repository.catalog_source_subject(16191)
        assert source['recording_id'] == 16191 and source['video_type'] is None
        position(store, source['id'] - 1)
        selected = store.tracks.next_catalog_source_subject(10**12)
        report_file('fernwake-watch-bridge-inputs.json').write_text(json.dumps({
            'source': source, 'selected_source': selected,
            'recordings': [dict(row) for row in store.conn.execute('''
                SELECT id,identity_key,redirect_recording_id,has_saved_source,
                       has_eligible_listen,in_collection_album,discovery_entry_id
                FROM recordings WHERE id IN (6284,16191)
            ''')],
            'source_availability': dict(store.conn.execute('''
                SELECT id,available,effective_available,library_origin
                FROM track_sources WHERE id=16191
            ''').fetchone()),
        }, indent=2))
        baseline_in_scope = store.conn.execute(
            f'SELECT 1 FROM ({enrichment_recordings_sql()}) WHERE recording_id=?',
            (source['recording_id'],)).fetchone() is not None
        if not baseline_in_scope:
            # This capture no longer owns Insight Out. Catalog-only recordings
            # must stay outside the repair queue; admit its existing tracklist
            # through the ordinary Collection action in this private fixture.
            assert selected is None or selected['id'] != source['id']
            store.collection.add_saved_album({'browse': source['album_browse_id'],
                                              'title': source['album'], 'artist': source['orig_artist']})
            selected = store.tracks.next_catalog_source_subject(10**12)
        assert selected is not None and selected['id'] == source['id']
        video = source['video_id']
        answer = {'videoId': video, 'title': 'Fernwake', 'artists': [
            {'name': 'PRAANA', 'id': 'UCcgCr-JIQTaasUxUewAjheQ'}],
            'album': {'name': 'Insight Out', 'id': source['album_browse_id']},
            'videoType': 'MUSIC_VIDEO_TYPE_ATV', 'isAvailable': True}
        clients = {1: SimpleNamespace(get_watch_playlist=lambda **kwargs: {'tracks': [answer]})}
        assert catalog_source_grooming.run_one(store, 10**12, clients)
        repaired = store.tracks.repository.catalog_source_subject(source['id'])
        assert repaired['video_type'] == 'MUSIC_VIDEO_TYPE_ATV'
        assert repaired['artist_browse_id'] == 'UCcgCr-JIQTaasUxUewAjheQ'

        for _ in range(150):
            store.tracks.groom_catalog_batch(10**12)
            if catalog_grooming._state(store.conn).get('next_at', 0) > 10**12:
                break
        else:
            pytest.fail('Version groomer did not finish after exact source repair')
        keys = dict(store.conn.execute('SELECT id,identity_key FROM recordings'))
        policy = store.tracks.version_policy()
        groups = set(policy['confirmed_memberships'].get(keys[6284], ())) & set(
            policy['confirmed_memberships'].get(keys[16191], ()))
        report_file('fernwake-watch-bridge-result.json').write_text(json.dumps({
            'pair': [6284, 16191], 'video_type': repaired['video_type'],
            'baseline_in_library_or_discovery': baseline_in_scope,
            'controlled_collection_save': not baseline_in_scope,
            'version_grouped': bool(groups), 'shared_groups': sorted(groups)}, indent=2))
        assert groups


@pytest.mark.parametrize('broken_endpoint,source_id,video_id', [
    ('album', 5303, 'uTIffNyFN-U'), ('watch', 13079, 'z1C08TneQmI')], ids=['malformed-album', 'empty-watch'])
def test_unreadable_reported_source_allows_later_source_and_artist_progress_after_restart(
        monkeypatch, broken_endpoint, source_id, video_id):
    path = managed_database()
    if path is None:
        pytest.skip('Requires a private managed library snapshot')
    # Real catalog rows and transactions; provider payloads are controlled and
    # network access is disabled. This check does not claim new artist links.
    monkeypatch.setattr(catalog_work_grooming, '_run_work_one', lambda *_args, **_kwargs: False)
    artist_lookups = []

    def no_identity_proof(provider, identity, **kwargs):
        artist_lookups.append((provider, identity))

    monkeypatch.setattr(catalog_artist_grooming.artist_identity, 'lookup', no_identity_proof)
    requests = []
    replies = {}
    albums = {}

    def watch(videoId, **kwargs):
        requests.append(('watch', videoId))
        if broken_endpoint == 'watch' and videoId == broken['video_id']:
            return missing_watch_contents(videoId, **kwargs)
        return {'tracks': [replies[videoId]]}

    def album(browse_id):
        requests.append(('album', browse_id))
        if broken_endpoint == 'album' and browse_id == 'MPREb_mnDTS4op2C6':
            return missing_album_contents(browse_id)
        return albums[browse_id]

    client = SimpleNamespace(get_watch_playlist=watch, get_album=album)
    store = Store(path)
    with closing(store.conn):
        store.init_schema()
        broken = store.tracks.catalog_source_subject(source_id)
        assert broken['video_id'] == video_id
        if broken_endpoint == 'album':
            assert broken['album_browse_id'] == 'MPREb_mnDTS4op2C6'
        assert broken['album'] in (None, '')
        replies[broken['video_id']] = {
            'videoId': broken['video_id'], 'title': broken['orig_title'],
            'artists': [{'name': broken['orig_artist'], 'id': broken['artist_browse_id']}],
            'videoType': 'MUSIC_VIDEO_TYPE_ATV', 'duration_seconds': broken['duration_s'],
        }
        position(store, broken['id'] - 1)
        with store.conn.atomic():
            worker_settings.save(store.conn, 'catalog_artist_identity_sweep', '{}')
        assert store.tracks.next_catalog_source_subject(10**12)['id'] == broken['id']
        with closing(store.conn.execute('SELECT id FROM track_sources ORDER BY id')) as cursor:
            assert cursor.fetchone() is not None
            assert catalog_work_grooming.run_one(store, 10**12, clients=lambda: {1: client})
        failed_request = ('album', broken['album_browse_id']) if broken_endpoint == 'album' else ('watch', video_id)
        assert failed_request in requests
        first_source_cursor = store.tracks._catalog_source_scan(False, False).cursor
        first_artist_state = json.loads(worker_settings.read(store.conn, 'catalog_artist_identity_sweep'))
        assert first_source_cursor == broken['id']
        assert first_artist_state['cursor'] > 0 and artist_lookups
        after_broken = store.tracks.catalog_source_subject(broken['id'])
        assert after_broken['album'] in (None, '')
        later = store.tracks.next_catalog_source_subject(10**12)
        assert later is not None and later['id'] > broken['id']
        replies[later['video_id']] = {
            'videoId': later['video_id'], 'title': later['orig_title'],
            'artists': [{'name': later['orig_artist'],
                         'id': later['artist_browse_id'] or 'UC' + 'Z' * 22}],
            'album': {'id': later['album_browse_id'] or 'MPREcontrolled',
                      'name': later['album'] or 'Controlled exact-video album'},
            'videoType': 'MUSIC_VIDEO_TYPE_ATV', 'duration_seconds': later['duration_s'] or 200,
            'isAvailable': True,
        }
        albums[replies[later['video_id']]['album']['id']] = {
            'title': replies[later['video_id']]['album']['name'], 'tracks': [{'videoId': later['video_id']}]}

    restarted = Store(path)
    with closing(restarted.conn):
        restarted.init_schema()
        # Source positions are runtime-only; resume just past the unreadable row.
        position(restarted, broken['id'])
        assert json.loads(worker_settings.read(restarted.conn, 'catalog_artist_identity_sweep')) == first_artist_state
        assert restarted.tracks.catalog_source_subject(broken['id']) == after_broken
        with closing(restarted.conn.execute('SELECT id FROM artists ORDER BY id')) as cursor:
            assert cursor.fetchone() is not None
            assert catalog_work_grooming.run_one(restarted, 10**12 + 1, clients=lambda: {1: client})
        repaired = restarted.tracks.catalog_source_subject(later['id'])
        changes = {field: [later[field], repaired[field]] for field in source_repo.FIELDS
                   if later[field] != repaired[field]}
        assert changes
        final_source_cursor = restarted.tracks._catalog_source_scan(False, False).cursor
        final_artist_state = json.loads(worker_settings.read(restarted.conn, 'catalog_artist_identity_sweep'))
        assert final_source_cursor == later['id']
        assert final_artist_state['cursor'] > first_artist_state['cursor']
        assert requests.count(failed_request) == 1
        assert repaired['recording_id'] == later['recording_id'] and repaired['video_id'] == later['video_id']
        filename = 'malformed-source-progress.json' if broken_endpoint == 'album' else 'empty-watch-source-progress.json'
        report_file(filename).write_text(json.dumps({
            'provider_access': 'controlled exact-video replies and actual SDK malformed-response parser',
            'broken_endpoint': broken_endpoint,
            'controlled_source_cursor_start': broken['id'] - 1, 'controlled_artist_cursor_start': 0,
            'active_shared_reader_during_each_worker_pass': True,
            'restarted_after_first_pass': True, 'broken_source': broken['id'],
            'broken_album': broken['album_browse_id'], 'requests': requests,
            'broken_after_first_pass': after_broken, 'later_source': later['id'], 'later_changes': changes,
            'source_cursors': [first_source_cursor, final_source_cursor],
            'artist_states': [first_artist_state, final_artist_state], 'artist_lookups': artist_lookups,
            'new_artist_identity_proof': False}, indent=2))
