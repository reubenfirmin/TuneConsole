"""Opt-in actual-library Mix POST with real workers and a controlled player."""
import asyncio
from html.parser import HTMLParser
import hashlib
import json
from pathlib import Path
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest
import uvloop

from tests.conftest import FakeClient, _track
from tests.core.check_startup_background_actual import check
from tests.schema.actual_library import copy_readonly_library
from tests.library_image.fixtures import report_file


class OfferedMixes(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.cards, self.current, self.sections = [], None, 0
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get('class', '').split()
        if tag == 'section':
            if self.current is not None:
                self.sections += 1
            elif 'gen-card' in classes:
                self.current = {'id': attrs['id'], 'tracks': []}
                self.sections = 1
        if self.current is None:
            return
        if 'gen-card-body' in classes:
            self.current.update(name=attrs.get('data-name', ''), recipe=attrs.get('data-recipe', ''))
            if 'data-tracks' in attrs:
                self.current['tracks'] = json.loads(attrs['data-tracks'])
                self.current['encoded_tracks'] = True
        if 'gen-row' in classes and not self.current.get('encoded_tracks'):
            self.current['tracks'].append({key: attrs.get('data-' + attribute, '') for key, attribute in (
                ('key', 'key'), ('video_id', 'vid'), ('title', 'title'), ('artist', 'artist'),
                ('album', 'album'), ('thumbnail', 'thumb'))})

    def handle_endtag(self, tag):
        if tag == 'section' and self.current is not None:
            self.sections -= 1
            if not self.sections:
                self.current.pop('encoded_tracks', None)
                self.cards.append(self.current)
                self.current = None


async def exercise_mix(client, ctx, store, bridge, report):
    from yt_playlist.controllers.playback_observations import account_for_brand
    from yt_playlist.library.sync import sync_identity
    from yt_playlist.rec import choice_attribution, rec_params, recurring_choice_fit

    class Provider(FakeClient):
        def create_playlist(self, title, description):
            time.sleep(1)  # Keep an external create in flight for concurrent probes.
            playlist = 'ISOLATED_MIX'
            self.created.append((title, description, playlist))
            self._tracks[playlist] = []
            return playlist

    provider, frames = Provider(), []
    account = store.accounts.get_master_account()
    ctx.client_provider = lambda: {account.id: provider}

    async def send(frame):
        if frame.get('type') == 'navigate':
            frames.append(frame)
            query = parse_qs(urlparse(frame['url']).query)
            bridge.now_playing = {'playlist_ytm_id': query.get('list', [''])[0],
                'video_id': query['v'][0], 'paused': False, 'output_ready': True,
                'playback_id': frame.get('playbackId'), 'brand_known': True,
                'brand_id': account.brand_account_id or ''}
            bridge.now_playing_seen_at = time.monotonic()
        if frame.get('type') == 'radio-session':
            assert frame['seedPlayback']['playbackId'] == bridge.now_playing['playback_id']
            bridge.now_playing = {**bridge.now_playing, 'playlist_ytm_id': frame['playlist']}
        if 'id' in frame:
            bridge.resolve(frame['id'], 503, '{}')

    bridge.connect(send, asyncio.get_running_loop())
    maintenance_at_offer = bool(getattr(store, '_evidence_maintenance', 0))
    before = time.monotonic()
    response = await client.get('/', params={'panel': 'directions'})
    assert response.status_code == 200
    cards = [card for card in OfferedMixes(response.text).cards if card['tracks']]
    report['mix_offer'] = {'seconds': time.monotonic() - before, 'maintenance_at_offer': maintenance_at_offer,
                          'cards': [{'id': card['id'], 'tracks': len(card['tracks'])} for card in cards]}
    assert cards, 'The actual copied account did not render a playable prepared Mix'
    selected = cards[0]
    recipes = [json.loads(card['recipe']) for card in cards]
    assert all(recipe.get('opportunity_id') for recipe in recipes), {
        'activity_paused': store.activity_paused,
        'evidence_maintenance': getattr(store, '_evidence_maintenance', 0),
        'offered': len(recipes),
    }
    opportunity = recipes[0]['opportunity_id']
    options = [recipe['option_id'] for recipe in recipes]
    assert len(set(options)) == 4
    assert {recipe['opportunity_id'] for recipe in recipes} == {opportunity}
    for option in options:
        exposure = await client.post('/home/listening-response', json={
            'opportunity_id': opportunity, 'option_id': option, 'kind': 'visible'})
        assert exposure.status_code == 204
    for track in selected['tracks']:
        provider._catalog[track['video_id']] = _track(track['video_id'], track['title'], track['artist'])
    report['controls'] += (' Mix launch uses the actual rendered card with controlled provider '
        'create/add/readback, a one-second create delay, browser exposure requests for the '
        'rendered cards, and controlled extension navigation and verified play reports. '
        'A real sync runs on a separate controlled account; no account unlocks or pause flags are reset.')
    sync_account = store.accounts.upsert_account('Isolated Mix sync', 'isolated-mix-sync', False)
    sync_client = FakeClient(playlists=[{'playlistId': 'MIX_SYNC', 'title': 'Sync check', 'count': 2}],
        tracks={'MIX_SYNC': [_track('mix-sync-a', 'Sync A', 'Fixture'), _track('mix-sync-b', 'Sync B', 'Fixture')]})
    sync = asyncio.create_task(asyncio.to_thread(sync_identity, store, sync_account, sync_client, now=time.time()))
    started = time.monotonic()
    seed = (await client.post('/home/generate/seed', json={'tracks': selected['tracks']})).json()
    assert seed['ok'] and seed['entry']['source'] == 'youtube'
    played = (await client.post('/play', json={
        'mixed': True, 'generated': True,
        'url': 'https://music.youtube.com/watch?v=' + seed['entry']['videoId']})).json()
    assert played['ok'] and played['playback_id']
    assert not provider.created
    pending = asyncio.create_task(client.post('/home/generate', data={
        'name': selected['name'], 'recipe': selected['recipe'], 'tracks': json.dumps(selected['tracks']),
        'mix_card': '1', 'seed_playback_id': played['playback_id'],
        'launch_id': 'isolated-actual-mix'}, headers={'HX-Request': 'true'}))
    probes = report['mix_probes'] = []
    while not pending.done():
        for route in ('/bridge/status', '/radio/status'):
            at = time.monotonic()
            probe = await asyncio.wait_for(client.get(route), 3)
            probes.append({'path': route, 'seconds': time.monotonic() - at, 'status': probe.status_code})
            assert probe.status_code == 200
        assert time.monotonic() - started < 60
        await asyncio.sleep(.1)
    response = pending.result()
    report['mix_result'] = {'seconds': time.monotonic() - started, 'status': response.status_code,
                            'body': response.text}
    assert response.status_code == 200 and response.json()['entries']
    local_id = response.json()['entries'][0]['playlistId']
    await asyncio.wait_for(sync, 15)
    deadline = time.monotonic() + 15
    while (not provider.created or not provider._tracks['ISOLATED_MIX'] or
           bridge.now_playing['playlist_ytm_id'] != 'ISOLATED_MIX') and time.monotonic() < deadline:
        await asyncio.sleep(.1)
    assert len(provider.created) == len(frames) == 1
    assert parse_qs(urlparse(frames[0]['url']).query) == {'v': [seed['entry']['videoId']]}
    assert [track['video_id'] for track in selected['tracks']] == [
        track['videoId'] for track in provider._tracks['ISOLATED_MIX']]
    assert bridge.now_playing['playlist_ytm_id'] == 'ISOLATED_MIX' and not bridge.now_playing['paused']
    report['mix_navigation'] = frames
    report['mix_queue'] = [track['videoId'] for track in provider._tracks['ISOLATED_MIX']]

    saved_recipe = store.playlist_recipes.get_recipe(store.playlists.get_playlist(local_id).playlist_scope_id)
    assert (saved_recipe.get('opportunity_id'), saved_recipe.get('option_id')) == (opportunity, options[0])
    assert account_for_brand(store.accounts.get_accounts(), account.brand_account_id) == account.id
    observations = ctx.bridge_observations()
    accepted = report['mix_play_observations'] = []
    first, next_track = selected['tracks'][:2]
    observed_at = time.monotonic()
    for track in (first, next_track):
        received = observations.receive('live', {
            'type': 'play', 'title': track['title'], 'artist': track['artist'], 'videoId': track['video_id'],
            'playlist': 'ISOLATED_MIX', 'brandId': account.brand_account_id or '', 'brandKnown': True,
            'videoVerified': True, 'metadataVerified': True, 'paused': False}, ctx.now_fn())
        accepted.append(await asyncio.wrap_future(received))
    assert accepted == [True, True]
    ledger = store.rec_ledger.evidence()
    playlist = store.collection.playback_source('ISOLATED_MIX')
    assert playlist['kind'] == 'playlist'
    prefix = f"mix:{playlist['id']}"
    deadline = time.monotonic() + 150
    while not ledger.get('response', f"{prefix}:track:{next_track['video_id']}"):
        if time.monotonic() < deadline:
            await asyncio.sleep(.25)
            continue
        pending = store.playback_feedback.pending()
        report['pending_mix_attribution'] = {
            'offer_saved': ledger.get('opportunity', opportunity) is not None,
            'choice_saved': ledger.get('response', f'generate:playlist:{local_id}:choice') is not None,
            'start_saved': ledger.get('response', f'{prefix}:start') is not None,
            'first_experience_saved': ledger.get('response', f"{prefix}:track:{first['video_id']}") is not None,
            'player_observations_accepted': accepted, 'awaiting_playback_replay': store.playback_feedback.pending(),
            'evidence_maintenance': bool(getattr(store, '_evidence_maintenance', 0)),
            'maintenance_phase': getattr(store, '_evidence_phase', None),
            'maintenance_progress': getattr(store, '_evidence_progress', None),
            'capture_pending': pending, 'offer_pending': store.choice_capture.get(opportunity) is not None,
        }
        pytest.fail(f"Mix playback evidence did not settle: {report['pending_mix_attribution']}")
    offer = ledger.get('opportunity', opportunity)
    assert offer['recurring']['decision'] == 'mix_card'
    assert set(offer['recurring']['options']) == set(options)
    assert all(option['label'] and option['artwork'] for option in offer['recurring']['options'].values())
    events = [row for row in ledger.records('response') if row['opportunity_id'] == opportunity]
    events = choice_attribution.observed_responses(events, ctx.now_fn())
    horizon = rec_params.get_param(store, 'choice_attribution_h') * 3600
    visible, _, decisions = choice_attribution.trace(offer, events, horizon)
    assert visible == set(options)
    assert [(row['choice']['id'], row['option']['id'], row['shown']) for row in decisions] == [
        (f'generate:playlist:{local_id}:choice', options[0], True)]
    outcomes = decisions[0]['outcomes']
    assert [row['details']['video_id'] for row in outcomes if row['kind'] == 'start'] == [first['video_id']]
    assert [row['details']['video_id'] for row in outcomes if row['kind'] == 'experience'] == [
        first['video_id'], next_track['video_id']]
    now = ctx.now_fn()
    scope = {'attribution': horizon, 'since': offer['at']}
    autoplay_id = f"{prefix}:track:{next_track['video_id']}"
    learned = recurring_choice_fit.observations([offer], events, now, **scope)
    assert len(learned['mix_card']) == 1
    assert learned['mix_card'][0].corroborated_at is not None
    assert learned['radio_seed'] == learned['radio_switch'] == []
    assert learned == recurring_choice_fit.observations(
        [offer], [row for row in events if row['id'] != autoplay_id], now, **scope)
    report['mix_attribution'] = {'visible_cards': len(visible), 'choices': len(decisions),
                                 'linked_starts': 1, 'autoplay_experiences': 1,
                                 'recurring_observations': {kind: len(rows) for kind, rows in learned.items()},
                                 'saved_after_seconds': time.monotonic() - observed_at}
    return 'ISOLATED_MIX'




@pytest.mark.parametrize('during_selection', [False, True])
def test_actual_library_vibe_rechecks_recording_eligibility(managed_library, monkeypatch, during_selection):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing
    import sqlite3

    from fastapi.testclient import TestClient

    from tests.library_image.fixtures import managed_database
    from yt_playlist.core.store import Store
    from yt_playlist.rec import home_cards, mix_tuning, ordering, taste_analysis
    from yt_playlist.web.app import create_app

    report = {'python': sys.version, 'sqlite': sqlite3.sqlite_version, 'responses': {},
              'during_selection': during_selection}
    managed_database(report=report)
    now = report['managed_library']['created_at']
    store = Store(managed_library)
    try:
        with closing(store.conn):
            store.init_schema()
            report['recordings'] = store.conn.execute('SELECT count(*) FROM recordings').fetchone()[0]
            mix_tuning.reset(store)
            if not store.rec_proposals.library_taste_summary():
                taste_analysis.prepare_library_summary(store, now)
            account = store.accounts.get_master_account().id
            fake = FakeClient()
            monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
            app = create_app(store, lambda: {account: fake}, now_fn=lambda: now, background_work=False)

            def read(name, route=None):
                start = time.monotonic()
                response = (client.get(route) if route else client.post('/home/vibe', data={'vibe': 'relax'}))
                assert response.status_code == 200, response.text[:500]
                cards = {card['id']: card for card in OfferedMixes(response.text).cards if card['tracks']}
                report['responses'][name] = {'seconds': round(time.monotonic() - start, 3),
                    'tracks': {lane: [track['key'] for track in card['tracks']] for lane, card in cards.items()}}
                assert len(cards) == 4, report['responses'][name]
                assert {json.loads(card['recipe'])['vibe'] for card in cards.values()} == {'relax'}
                return cards

            with TestClient(app, base_url='http://127.0.0.1') as client:
                before = read('before')
                targets = {lane: before['gen-' + lane]['tracks'][0] for lane in ('wheelhouse', 'comfort')}
                selected, deliver = threading.Event(), threading.Event()
                original_cards = home_cards.HomeCards.cards

                def pause_after_selection(service, request):
                    result = original_cards(service, request)
                    if not selected.is_set():
                        assert result.vibe == 'relax'
                        for proto in result.protos:
                            if proto['lane'] in targets:
                                track = proto['tracks'][0]
                                targets[proto['lane']] = {key: ordering._field(track, key)
                                                         for key in ('key', 'video_id')}
                        selected.set()
                        assert deliver.wait(10)
                    return result

                def confirm_feedback():
                    disliked, recent = targets['wheelhouse'], targets['comfort']
                    response = client.post('/now-playing/rate', json={
                        'videoId': disliked['video_id'], 'action': 'dislike', 'likeStatus': 'DISLIKE'})
                    assert response.status_code == 200 and response.json()['ok'], response.text
                    assert fake.rated == [(disliked['video_id'], 'DISLIKE')]
                    assert store.tracks.item_rating(account, disliked['video_id'])['status'] == 'DISLIKE'
                    assert store.history.record_play_event(account, recent['key'], recent['video_id'], now,
                                                           source_timezone='UTC')

                if during_selection:
                    with patch.object(home_cards.HomeCards, 'cards', pause_after_selection), ThreadPoolExecutor(1) as pool:
                        pending = pool.submit(read, 'selection')
                        try:
                            assert selected.wait(10)
                            confirm_feedback()
                            assert not pending.done()
                        finally:
                            deliver.set()
                        selection = pending.result(timeout=10)
                else:
                    confirm_feedback()
                    selection = read('selection')

                disliked, recent = targets['wheelhouse'], targets['comfort']
                for name, after in (('selection', selection), ('cards', read('cards', '/home/cards')),
                                    ('feed', read('feed', '/home/feed'))):
                    assert disliked['key'] not in {track['key'] for card in after.values() for track in card['tracks']}
                    if 'gen-comfort' in after:
                        assert recent['key'] not in {track['key'] for track in after['gen-comfort']['tracks']}
                    assert report['responses'][name]['tracks'] == report['responses']['selection']['tracks']
    finally:
        phase = 'in-flight' if during_selection else 'before'
        report_file(f'/tmp/tuneconsole-1493-vibe-eligibility-{phase}.json').write_text(
            json.dumps(report, indent=2) + '\n')


def test_actual_library_mix_launch(request, tmp_path, monkeypatch):
    option = request.config.getoption('--schema-source-db')
    if not option:
        pytest.skip('Supply a read-only source for an isolated actual-library replay')
    source = Path(option).resolve(strict=True)
    destination = tmp_path / 'tuneconsole-mix.db'
    report_path = report_file('/tmp/tuneconsole-634-actual-copy.json')
    report = {'source': str(source), 'source_access': 'SQLite mode=ro; files read only',
              'python': sys.version, 'status': 'copying', 'source_hashes': {}}
    for name in ('web/routes/home_generation.py', 'web/routes/home.py', 'web/static/playlist-generation.js',
                 'web/templates/playlist.html', 'library/generated_playback.py'):
        path = Path(__file__).resolve().parents[2] / 'src/yt_playlist' / name
        report['source_hashes'][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    try:
        destination = copy_readonly_library(source, destination, monkeypatch, report)
        report['status'] = 'running'
        report_path.write_text(json.dumps(report, indent=2) + '\n')
        policy = asyncio.get_event_loop_policy()
        try:
            asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
            uvloop.run(check(destination, report_file('/tmp/tuneconsole-634-actual-launch.json'),
                             launch_mix=exercise_mix, check_ownership=True))
        finally:
            asyncio.set_event_loop_policy(policy)
        report['status'] = 'passed'
    except BaseException as exc:
        report.update(status='failed', error=repr(exc))
        raise
    finally:
        report_path.write_text(json.dumps(report, indent=2) + '\n')


def test_actual_library_ordinary_mix_replaces_an_excluded_lane(managed_library, monkeypatch):
    from contextlib import closing

    from fastapi.testclient import TestClient

    from tests.library_image.fixtures import managed_database
    from yt_playlist.core.store import Store
    from yt_playlist.rec import choice_evidence, mix_tuning, taste_analysis
    from yt_playlist.web.app import create_app

    report = {'responses': {}}
    managed_database(report=report)
    now = report['managed_library']['created_at']
    store = Store(managed_library)
    try:
        with closing(store.conn):
            store.init_schema()
            mix_tuning.reset(store)
            if not store.rec_proposals.library_taste_summary():
                taste_analysis.prepare_library_summary(store, now)
            account = store.accounts.get_master_account().id
            fake = FakeClient()
            monkeypatch.setattr('yt_playlist.core.updatecheck._raw_version', lambda: '0.0.0.dev0')
            app = create_app(store, lambda: {account: fake}, now_fn=lambda: now, background_work=False)
            cards_path = '/home/cards?prepare_attempt=1'

            def read(client, name, path):
                start = time.monotonic()
                response = client.get(path)
                assert response.status_code == 200, response.text[:500]
                cards = {card['id']: card for card in OfferedMixes(response.text).cards if card['tracks']}
                report['responses'][name] = {'seconds': round(time.monotonic() - start, 3),
                    'tracks': {lane: [track['key'] for track in card['tracks']] for lane, card in cards.items()}}
                return cards

            with TestClient(app, base_url='http://127.0.0.1') as client:
                initial = read(client, 'initial', cards_path)
                assert len(initial) == 4 and all(len(card['tracks']) == 12 for card in initial.values())
                control = read(client, 'control', '/home/feed')
                assert control.keys() == initial.keys()
                assert report['responses']['initial']['tracks'] == report['responses']['control']['tracks']
                publication = store.recommendations.head('home')
                removed = initial['gen-wheelhouse']['tracks']
                for track in removed:
                    response = client.post('/now-playing/rate', json={
                        'videoId': track['video_id'], 'action': 'dislike', 'likeStatus': 'DISLIKE'})
                    assert response.status_code == 200 and response.json()['ok'], response.text
                assert fake.rated == [(track['video_id'], 'DISLIKE') for track in removed]
                replacement = read(client, 'replacement', cards_path)
                feed = read(client, 'feed', '/home/feed')
                assert len(replacement) == len(feed) == 4
                assert all(len(card['tracks']) == 12 for card in replacement.values())
                assert report['responses']['replacement']['tracks'] == report['responses']['feed']['tracks']
                assert set(track['key'] for track in removed).isdisjoint(
                    track['key'] for card in replacement.values() for track in card['tracks'])
                assert store.recommendations.head('home') == publication

                old_offer = json.loads(initial['gen-wheelhouse']['recipe'])['opportunity_id']
                recipes = [json.loads(card['recipe']) for card in replacement.values()]
                [new_offer] = set(recipe['opportunity_id'] for recipe in recipes)
                initial_options = [json.loads(card['recipe'])['option_id'] for card in initial.values()]
                replacement_options = [recipe['option_id'] for recipe in recipes]
                # Choice evidence represents visible mix descriptions. Swapping
                # tracks behind the same descriptors keeps the same opportunity.
                assert (new_offer == old_offer) == (replacement_options == initial_options)
                opportunity = choice_evidence.opportunity(store, new_offer)
                assert [option['id'] for option in opportunity['options']] == replacement_options
    finally:
        report_file('/tmp/tuneconsole-1491-ordinary-eligibility.json').write_text(json.dumps(report, indent=2) + '\n')
