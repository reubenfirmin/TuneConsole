"""Background sampling, completed-song cards and durable click-to-label judgments."""
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from threading import Thread
from uuid import uuid4

from playwright.sync_api import expect
import pytest

from tests.audio_model_support import save_measured_vibe
from tests.test_audio_vibes import sample
from yt_playlist.rec import home_vibe

EXT = Path(__file__).resolve().parents[2] / 'extension'

DESCRIPTIONS = {key: preset['attributes'] for key, preset in home_vibe.PRESETS.items()}
RUN = 'tuneconsole.audio-vibes.run.1'
VIEW = 'tuneconsole.audio-vibes.view.1'
CARDS = 'tuneconsole.audio-vibes.cards.1'


@pytest.fixture
def vibes_enabled(monkeypatch):
    monkeypatch.setenv('YT_PLAYLIST_AUDIO_VIBES', '1')


@pytest.fixture
def sampled_energize_range(store):
    for name, score in (('low', .1), ('high', .2)):
        video = 'energize-reference-' + name
        entry = store.tracks.upsert_track(video, name, 'Reference artist', library=True)
        recording = store.tracks.catalog_subject(entry)['recording_id']
        with store.conn as conn:
            save_measured_vibe(conn, recording, 'energize', score)


def playback_route(route, state):
    route.fulfill(json={'connected': True, 'now_playing': {
        'video_id': 'vibe_song', 'title': 'Song for a vibe check', 'artist': 'Observed artist',
        'metadata_verified': False, 'paused': False, 'snapshot_age': 0, **state}})


def fake_result():
    from tests.test_audio_vibe_cruise import samples

    value = sample(electronic=.95, House=.9, dance=.8)
    compatible = samples()[0]
    return {'analysis_location': 'youtube_tab', 'audio_transferred_to_app': False,
        'audio_attributes': value['audio_attributes'], 'source_position_at_start': 30,
        'song_position_at_start': 30,
        'raw_audio_retained': False,
        'prediction': {'scores': value['tags'], 'analysed_seconds': 8.992,
            'model': compatible['model'], 'model_version': compatible['model_version'],
            'embedding': compatible['embedding'],
            'bundle': {'files': [{'path': path, 'sha256': digest}
                                 for path, digest in compatible['artifact_hashes'].items()]}}}


def fake_extension(page, fail_capture=False, result=None, initially_stale=False):
    # Controlled source/transport for card tests. Sample replies are synthetic;
    # the real collection worker, storage, delivery and card UI remain active.
    owner_source = (EXT / 'worker/audio_sampler.js').read_text() + '\n' + (
        EXT / 'worker/audio_collection.js').read_text().replace('5000 * 2', '200 * 2')
    page.route('**/static/audio-vibe-collection.js*', lambda route: (
        lambda resp: route.fulfill(
            response=resp,
            body=resp.body().replace(b'setInterval(tick, 2000)', b'setInterval(tick, 200)'),
        )
    )(route.fetch()))
    page.add_init_script('(() => {\n' + owner_source + '\n' + '''
      window.vibeCaptures=[];
      window.vibeCollectionMessages=[];
      window.vibeExtensionReady=!INITIALLY_STALE;
      window.Worker=class {constructor(){throw Error('No app-side inference');}};
      window.AudioContext=class {constructor(){throw Error('No audio output');}};
      navigator.mediaDevices.getDisplayMedia=()=>{throw Error('No sharing dialog');};
      navigator.mediaDevices.getUserMedia=()=>{throw Error('No microphone');};
      window.chrome ||= {};
      chrome.runtime={connect() {
        const listeners=[],disconnects=[];
        const port={onMessage:{addListener(fn){listeners.push(fn)}},
          onDisconnect:{addListener(fn){disconnects.push(fn)}},
          disconnect(){disconnects.forEach(fn=>fn())},postMessage(message) {
            if(message.type!=='capture') return;
            if (message.not_before && (playbackStatus.audioSnapshot?.now_playing?.position ??
                playbackStatus.snapshot?.now_playing?.position ?? 0) < message.not_before) {
              const waiting = setInterval(() => {
                if ((playbackStatus.audioSnapshot?.now_playing?.position ??
                    playbackStatus.snapshot?.now_playing?.position ?? 0) >= message.not_before) {
                  clearInterval(waiting); this.postMessage({...message, not_before:null});
                }
              }, 50);
              return;
            }
            vibeCaptures.push(message);
            if (!FAIL_CAPTURE || vibeCaptures.length > 1)
              setTimeout(()=>listeners.forEach(fn=>fn({id:message.id,type:'analysing'})),10);
            const result=FAIL_CAPTURE && vibeCaptures.length===1
              ? {id:message.id,error:'The excerpt could not be decoded.'}
              : {id:message.id,type:'result',result:{...RESULT,
                song_position_at_start: playbackStatus.audioSnapshot?.now_playing?.position ??
                  playbackStatus.snapshot?.now_playing?.position ?? 30,
                source_position_at_start: playbackStatus.audioSnapshot?.now_playing?.position ??
                  playbackStatus.snapshot?.now_playing?.position ?? 30}};
            setTimeout(()=>listeners.forEach(fn=>fn(result)),10);
          }};
        setTimeout(()=>window.vibeExtensionReady
          ? listeners.forEach(fn=>fn({type:'ready'})) : port.disconnect(),0);
        return port;
      }};
      const sourceConnect=chrome.runtime.connect;
      let observerConnected=false;
      const storageKey='fixture.extension.audio-storage';
      const capture={allowed:()=>true,
        openCollection(receive){const source=sourceConnect();source.onMessage.addListener(receive);
          queueMicrotask(()=>receive({type:'ready'}));return source;}};
      const storage={get:async()=>JSON.parse(localStorage.getItem(storageKey)||'{}'),
        set:async value=>localStorage.setItem(storageKey,JSON.stringify(value))};
      const worker=createAudioCollection({appOrigin:location.origin,capture,storage});
      function observe() {
        if(!window.vibeExtensionReady || !observerConnected) return;
        const snapshot=window.playbackStatus?.audioSnapshot ?? window.playbackStatus?.snapshot;
        const playing=snapshot?.connected && snapshot.now_playing;
        if(playing) worker.observe({type:'now-heartbeat',videoId:playing.video_id,
          title:playing.title,artist:playing.artist,metadataVerified:playing.metadata_verified,
          paused:playing.paused,position:playing.position,duration:playing.duration,
          muted:playing.muted,tabMuted:playing.tab_muted,volume:playing.volume});
      }
      window.addEventListener('bridge-status',observe);
      setInterval(observe,100);
      chrome.runtime.connect=(_id,options)=>{
        if(options.name!=='tc-audio-collection') return sourceConnect();
        const listeners=[],commands=[],disconnects=[];
        const external={name:'tc-audio-collection',sender:{},postMessage:data=>{
          // Exercise an older compatible owner's actual diagnostic payload at
          // the app boundary while keeping real capture, outbox and delivery.
          if (sessionStorage.getItem('fixture.legacy-collection-status') === '1' &&
              data.type==='collection' && data.status?.phase==='unavailable')
            data={...data,status:{...data.status,message:'TuneConsole rejected an audio check (HTTP 422). Captured checks remain in the extension; update TuneConsole before retrying.'}};
          vibeCollectionMessages.push(structuredClone(data));
          listeners.forEach(fn=>fn(data));},
          onMessage:{addListener:fn=>commands.push(fn)},onDisconnect:{addListener:fn=>disconnects.push(fn)}};
        const port={postMessage:data=>commands.forEach(fn=>fn(data)),
          onMessage:{addListener:fn=>listeners.push(fn)},onDisconnect:{addListener:fn=>disconnects.push(fn)},
          disconnect(){disconnects.forEach(fn=>fn())}};
        setTimeout(()=>{
          if(window.vibeExtensionReady) {observerConnected=true;worker.connect(external);}
          else port.disconnect();
        },0);
        return port;
      };
    })();
    '''.replace('INITIALLY_STALE', json.dumps(initially_stale))
        .replace('FAIL_CAPTURE', json.dumps(fail_capture)).replace('RESULT', json.dumps(result or fake_result())))


def wait_samples(page, count, timeout=15000):
    page.wait_for_function('''count => JSON.parse(localStorage.getItem(
      'tuneconsole.audio-vibes.view.1'))?.samples.length === count''', arg=count, timeout=timeout)








def seed_samples(store, count=3, *, run_id=None, **changes):
    values = []
    run_id = run_id or str(uuid4())
    for index, point in enumerate(('thirty', 'middle', 'two_thirds')[:count]):
        value = {**sample(run_id=run_id, point=point), **changes}
        store.audio_vibes.save_sample(value, index + 1)
        values.append(value)
    return values


def saved_banner(page, live_app, store, count=3, **changes):
    values = seed_samples(store, count, **changes)
    first = values[0]
    cached = {'id': first['run_id'], 'video_id': first['video_id'], 'title': first['title'],
             'artist': first['artist'], 'duration': 240, 'last_position': 35,
             'points': {value['point']: 'saved' for value in values},
             'attempts': {}, 'retry_after': {}, 'dismissed': False}
    page.add_init_script('if (!localStorage.getItem(' + json.dumps(RUN) + ')) localStorage.setItem(' + json.dumps(RUN) + ', JSON.stringify('
                         + json.dumps(cached)[:-1] + ',"updated_at":Date.now()}));')
    state = {'position': 35, 'duration': 240, 'video_id': first['video_id'], 'title': first['title']}
    page.route('**/bridge/status', lambda route: playback_route(route, state))
    return values, state


def publish_run_view(page, run_id):
    page.evaluate('''async ([id, key]) => {
      const value = await (await fetch('/audio-vibes/runs/' + id)).json();
      localStorage.setItem(key, JSON.stringify(value));
      window.dispatchEvent(new StorageEvent('storage', {key}));
    }''', [run_id, VIEW])


def play_sampled_run(page, store, state, *, video_id, title, artist='Observed artist', count=3):
    # Let the bridge observer admit the occurrence before attaching samples.
    state.update(video_id=video_id, title=title, artist=artist)
    page.evaluate('playbackStatus.refresh()')
    run_id = page.wait_for_function('''([runKey, cardsKey, video]) => {
      const run = JSON.parse(localStorage.getItem(runKey));
      const cards = JSON.parse(localStorage.getItem(cardsKey)) || [];
      return run?.video_id === video && cards.some(row => row.id === run.id) && run.id;
    }''', arg=[RUN, CARDS, video_id]).json_value()
    seed_samples(store, count, run_id=run_id, video_id=video_id, title=title, artist=artist)
    publish_run_view(page, run_id)
    return run_id


def reload_current_play(page, state):
    page.reload()
    page.wait_for_function('video => playbackStatus.audioSnapshot?.now_playing?.video_id === video',
                           arg=state['video_id'])


def visible_card(page):
    return page.locator('[data-vibe-card]:visible')


def dismiss_welcome(page):
    welcome = page.get_by_role('dialog', name='A better way to listen to music.', exact=True)
    expect(welcome).to_be_visible()
    with page.expect_response(lambda response: response.url.endswith('/onboard/welcome/dismiss')
                              and response.request.method == 'POST') as acknowledgment:
        welcome.get_by_role('button', name='Explore my festival', exact=True).click()
    assert acknowledgment.value.ok
    expect(welcome).to_be_hidden()


def assert_quiet_audio_card(page):
    expect(visible_card(page)).not_to_contain_text(re.compile(
        r'\bHTTP\s*\d{3}\b|server rejected|restore those checks|reconnect|restart|browser storage|'
        r'Controlled metadata delivery refusal|Connection lost|Invalid audio evidence', re.I))
    expect(page.get_by_role('alert')).to_have_count(0)
    expect(page.get_by_role('alertdialog')).to_have_count(0)


def test_normal_app_collects_then_shows_one_compact_card_and_autosaves(
        vibes_enabled, live_app, page, store, monkeypatch, request, sampled_energize_range):
    from tests.audio_model_support import enable_models

    enable_models(monkeypatch)
    state = {'position': 0, 'duration': 240}
    page.set_viewport_size({'width': 1400, 'height': 900})
    page.route('**/bridge/status', lambda route: playback_route(route, state))
    fake_extension(page)
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(live_app + '/#directions')
    dismiss_welcome(page)
    banner = page.locator('[data-audio-vibe-banner]')
    expect(banner).to_be_visible()
    expect(visible_card(page).locator('[data-vibe-checks] [data-complete="true"]')).to_have_count(0)
    assert page.evaluate('vibeCaptures.length') == 0
    for index, position in enumerate((30, 120, 160), start=1):
        state['position'] = position
        page.evaluate('playbackStatus.refresh()')
        wait_samples(page, index)
        if index < 3:
            expect(banner).to_be_visible()
            expect(visible_card(page).locator('[data-vibe-checks] [data-complete="true"]')).to_have_count(index)
            expect(visible_card(page).locator('[data-vibe-prediction]')).to_have_text('Prediction so far: Energize')
    card = visible_card(page)
    expect(card.locator('[data-vibe-prediction]')).to_have_text('Prediction: Energize')
    expect(card.locator('[data-vibe-specialist]')).to_have_count(6)
    assert all(re.fullmatch(r'\d\.\d{2}', text)
               for text in card.locator('[data-vibe-specialist] output').all_text_contents())
    expect(card.locator('[data-vibe-choice]')).to_have_count(6)
    assert banner.get_by_role('button', name='Save labels', exact=True).count() == 0
    assert banner.locator('[data-vibe-held-status], progress').count() == 0
    for width, height in ((1400, 900), (800, 450)):
        page.set_viewport_size({'width': width, 'height': height})
        for description in DESCRIPTIONS.values():
            expect(card.get_by_role('button', name=description, exact=True)).to_be_in_viewport(ratio=1)
        assert banner.evaluate('(node) => node.scrollHeight <= node.clientHeight')
        box = banner.bounding_box()
        assert box['x'] >= 0 and box['y'] >= 0 and box['y'] + box['height'] <= height
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        banner.evaluate('node => Promise.all(node.getAnimations().map(animation => animation.finished))')
    assert page.evaluate('vibeCaptures.length') == 3
    run_id = page.evaluate('JSON.parse(localStorage.getItem(' + json.dumps(RUN) + ')).id')
    saved = store.audio_vibes.samples(run_id)
    assert len(saved) == 3
    assert all('traits' not in value and 'mood_versions' not in value and value['embedding'] for value in saved)
    card.get_by_role('button', name=DESCRIPTIONS['release'], exact=True).click()
    card.get_by_role('button', name=DESCRIPTIONS['energize'], exact=True).click()
    expect(card.locator('[data-vibe-feedback-status]')).to_have_text('Saved')
    expect(card.locator('[data-vibe-prediction]')).to_have_text('Prediction: Energize')
    assert set(store.audio_vibes.feedback(run_id)['vibes']) == {'release', 'energize'}
    assert len(store.audio_vibes.feedback(run_id)['sample_ids']) == 3
    card.get_by_role('button', name='Audio details', exact=True).click()
    dialog = page.get_by_role('dialog', name='Song audio details')
    expect(dialog.get_by_role('table').first.locator('thead th')).to_have_count(5)
    expect(dialog.locator('[data-vibe-score]')).to_have_count(6)
    expect(dialog.locator('[data-vibe-score="release"]')).to_contain_text('Highest excerpt score')
    expect(dialog.locator('[data-vibe-score="relax"]')).to_contain_text('Lowest excerpt score')
    expect(dialog.locator('[data-vibe-score="energize"]')).to_contain_text('first-to-last drop')
    prediction = store.audio_vibes.feedback(run_id)['prediction']
    assert prediction['vibes'] == ['energize']
    for key, model in prediction['individual_models'].items():
        scores = dialog.locator(f'[data-vibe-score="{key}"] td').all_text_contents()
        assert [float(value) for value in scores] == pytest.approx(
            [model['score'], *(item['score'] for item in model['excerpts'])], abs=.0001)
    expect(dialog.get_by_text('Mood model outputs')).to_have_count(0)
    for width, height in ((800, 450), (1400, 900)):
        page.set_viewport_size({'width': width, 'height': height})
        cells = dialog.locator('[data-vibe-score] td')
        assert cells.evaluate_all('cells => cells.every(cell => getComputedStyle(cell).whiteSpace === "nowrap")')
        assert dialog.evaluate('node => node.scrollWidth <= node.clientWidth')
        page.screenshot(path=Path(request.config.getoption('output')) / f'audio-details-{width}.png')
    dialog.get_by_role('button', name='Close audio details').click()
    assert store.settings.get_setting(home_vibe.SETTING) is None
    page.reload()
    card = visible_card(page)
    expect(card.get_by_role('button', name=DESCRIPTIONS['release'], exact=True)).to_have_attribute('aria-pressed', 'true')
    assert page.evaluate('vibeCaptures.length') == 0
    card.get_by_role('button', name=DESCRIPTIONS['release'], exact=True).click()
    card.get_by_role('button', name=DESCRIPTIONS['energize'], exact=True).click()
    expect(card.locator('[data-vibe-feedback-status]')).to_have_text('Saved')
    assert store.audio_vibes.feedback(run_id)['vibes'] == []
    empty_answer = store.audio_vibes.feedback(run_id)
    posts = []
    page.on('request', lambda request: posts.append(request)
            if request.url.endswith('/audio-vibes/feedback') else None)
    page.reload()
    card = visible_card(page)
    expect(card.locator('[data-vibe-feedback-status]')).to_have_text('Saved')
    for description in DESCRIPTIONS.values():
        expect(card.get_by_role('button', name=description, exact=True)).to_have_attribute('aria-pressed', 'false')
    assert store.audio_vibes.feedback(run_id) == empty_answer
    assert posts == []
    assert page.evaluate('vibeCaptures.length') == 0
    card.get_by_role('button', name='Dismiss vibe check for this song').click()
    expect(banner).to_be_hidden()
    page.reload()
    expect(banner).to_be_hidden()
    state.update(video_id='another_song', position=0)
    page.evaluate('playbackStatus.refresh()')
    expect(banner).to_be_visible()
    assert errors == []


def test_sampling_finalizes_the_prediction_when_the_last_eligible_check_is_missed(
        vibes_enabled, live_app, page, monkeypatch, request, sampled_energize_range):
    from tests.audio_model_support import enable_models

    enable_models(monkeypatch)
    state = {'position': 0, 'duration': 240}
    page.set_viewport_size({'width': 1400, 'height': 900})
    page.route('**/bridge/status', lambda route: playback_route(route, state))
    fake_extension(page)
    page.goto(live_app + '/#directions')
    dismiss_welcome(page)
    for index, position in enumerate((30, 120), start=1):
        state['position'] = position
        page.evaluate('playbackStatus.refresh()')
        wait_samples(page, index)
    card = visible_card(page)
    expect(card.locator('[data-vibe-prediction]')).to_have_text('Prediction so far: Energize')
    state['position'] = 190
    page.evaluate('playbackStatus.refresh()')
    expect(card.get_by_role('img', name='Two-thirds: skipped')).to_be_visible()
    expect(card.locator('[data-vibe-prediction]')).to_have_text('Prediction: Energize')
    expect(card.locator('[data-vibe-checks] [data-complete="true"]')).to_have_count(2)
    expect(card.locator('[data-vibe-specialist]')).to_have_count(6)
    expect(card.locator('[data-vibe-choice][aria-pressed="true"]')).to_have_count(0)
    page.screenshot(path=Path(request.config.getoption('output')) / 'prediction-after-skipped-check.png')


def test_previous_song_prediction_waits_for_captured_check_delivery(
        vibes_enabled, live_app, page, monkeypatch, request, sampled_energize_range):
    from tests.audio_model_support import enable_models

    enable_models(monkeypatch)
    state = {'position': 0, 'duration': 240}
    blocked = True

    def deliver(route):
        sample = route.request.post_data_json
        if blocked and sample['video_id'] == 'vibe_song' and sample['point'] == 'two_thirds':
            route.fulfill(status=503, json={})
        else:
            route.continue_()

    page.set_viewport_size({'width': 1440, 'height': 900})
    page.route('**/bridge/status', lambda route: playback_route(route, state))
    page.route('**/audio-vibes/samples', deliver)
    fake_extension(page)
    page.goto(live_app + '/#directions')
    dismiss_welcome(page)
    for index, position in enumerate((30, 120), start=1):
        state['position'] = position
        page.evaluate('playbackStatus.refresh()')
        wait_samples(page, index)
    card = visible_card(page)
    choice = card.get_by_role('button', name=DESCRIPTIONS['release'], exact=True)
    choice.click()
    expect(card.locator('[data-vibe-feedback-status]')).to_have_text('Saved')
    state['position'] = 160
    with page.expect_response(lambda res: res.url.endswith('/audio-vibes/samples') and res.status == 503):
        page.evaluate('playbackStatus.refresh()')
    state.update(video_id='next_song', title='Next playback', position=0)
    page.evaluate('playbackStatus.refresh()')
    page.wait_for_function('''key => JSON.parse(localStorage.getItem(key))?.video_id === 'next_song' ''', arg=RUN)

    def check_pending():
        expect(card.locator('[data-vibe-track]')).to_have_text('Song for a vibe check')
        expect(card.locator('[data-vibe-prediction]')).to_have_text('Prediction so far: Energize')
        expect(card.get_by_role('img', name='Two-thirds: pending')).to_be_visible()
        expect(card.locator('[data-vibe-specialist] output')).to_have_count(6)
        expect(choice).to_have_attribute('aria-pressed', 'true')

    check_pending()
    output = Path(request.config.getoption('output'))
    page.screenshot(path=output / 'prediction-before-delivery.png')
    page.reload()
    check_pending()
    blocked = False
    expect(card.get_by_role('img', name='Two-thirds: complete')).to_be_visible(timeout=25000)
    expect(card.locator('[data-vibe-prediction]')).to_have_text('Prediction: Energize')
    expect(choice).to_have_attribute('aria-pressed', 'true')
    expect(card.locator('[data-vibe-specialist] output')).to_have_count(6)
    page.screenshot(path=output / 'prediction-after-delivery.png')


def test_prepared_audio_worker_supplies_production_specialist_inputs(page, tmp_path, monkeypatch):
    from scripts.audio_model.bundle import prepare
    from tests.audio_model_support import enable_models
    from yt_playlist.rec import audio_vibe_prediction
    from yt_playlist.rec.audio_vibe_specialists import SPECIALISTS
    from yt_playlist.web.routes.audio_vibes import Sample

    if not (EXT / 'audio_model/vendor/bundle.json').is_file():
        pytest.skip('Prepare the optional local audio model assets to exercise the real worker')
    stage = tmp_path / 'model'
    prepare(destination=stage)
    with ThreadingHTTPServer(('127.0.0.1', 0), partial(SimpleHTTPRequestHandler, directory=stage)) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            page.goto(f'http://127.0.0.1:{server.server_port}/')
            result = page.evaluate('''async () => {
              const worker = new Worker('/model_worker.js');
              const signal = rate => Float32Array.from({length: rate * 10}, (_, i) =>
                .2 * Math.sin(2 * Math.PI * 220 * i / rate) * (.5 + .5 * Math.sin(2 * Math.PI * 2 * i / rate))
                + .1 * Math.sin(2 * Math.PI * 440 * i / rate));
              try {
                return await new Promise((resolve, reject) => {
                  const timer = setTimeout(() => reject(new Error('Audio worker timed out')), 30000);
                  worker.onmessage = ({data}) => {clearTimeout(timer); resolve(data);};
                  worker.onerror = error => {clearTimeout(timer); reject(new Error(error.message));};
                  worker.postMessage({id: 'prepared-worker', rate: 16000, samples: signal(16000),
                    measurement_left: signal(44100), measurement_rate: 44100});
                });
              } finally { worker.terminate(); }
            }''')
        finally:
            server.shutdown()
            thread.join()

    assert 'error' not in result, result
    inference = result['prediction']
    assert inference['status'] == 'native_tags_only'
    assert 'moods' not in inference and 'mood_heads' not in inference['bundle']
    excerpt = sample()
    excerpt.update(tags=inference['scores'], embedding=inference['embedding'], model=inference['model'],
                   model_version=inference['model_version'], analysed_seconds=inference['analysed_seconds'],
                   audio_attributes=result['audio_attributes'], artifact_hashes={
                       row['path']: row['sha256'] for row in inference['bundle']['files']})
    assert excerpt['audio_attributes']['values']['integrated_lufs'] is not None
    saved = Sample.model_validate_json(json.dumps(excerpt)).model_dump(mode='json', exclude_none=True)
    enable_models(monkeypatch)
    prediction = audio_vibe_prediction.predict([saved], require_complete=False)
    assert set(prediction['suitability']) == {vibe for vibe, _ in SPECIALISTS}
    assert all(model['excerpts'][0]['sample_id'] == saved['id']
               for model in prediction['individual_models'].values())


def test_popup_shows_independent_scores_and_isolates_a_disabled_specialist(
        vibes_enabled, live_app, page, store, monkeypatch):
    from tests.audio_model_support import enable_models
    from tests.test_audio_vibe_cruise import samples
    from yt_playlist.rec import audio_vibe_prediction, audio_vibe_release

    enable_models(monkeypatch)
    compatible = samples()[0]
    values, _state = saved_banner(page, live_app, store,
        embedding=compatible['embedding'], artifact_hashes=compatible['artifact_hashes'],
        model_version=compatible['model_version'])
    expected = audio_vibe_prediction.predict(values)
    assert len(expected['suitability']) == 6
    page.set_viewport_size({'width': 1400, 'height': 900})
    page.goto(live_app)
    dismiss_welcome(page)
    card = visible_card(page)
    expect(card.locator('[data-vibe-prediction]')).to_have_text('Prediction: Not enough sampled songs to compare')
    for vibe, score in expected['suitability'].items():
        expect(card.locator(f'[data-vibe-specialist="{vibe}"] output')).to_have_text(f'{score:.2f}')
    expect(page.locator('[data-audio-vibe-banner]')).to_have_css('opacity', '1')
    monkeypatch.setenv(audio_vibe_release.MODE_KEY, 'off')
    page.reload()
    expect(visible_card(page).locator('[data-vibe-specialist="release"] output')).to_have_text('—')
    for vibe, score in expected['suitability'].items():
        if vibe != 'release':
            expect(visible_card(page).locator(f'[data-vibe-specialist="{vibe}"] output')).to_have_text(f'{score:.2f}')


def test_cards_keep_the_close_button_in_place_across_the_stack(vibes_enabled, live_app, page, store):
    _, state = saved_banner(page, live_app, store)
    page.set_viewport_size({'width': 1400, 'height': 900})
    page.goto(live_app)
    dismiss_welcome(page)
    play_sampled_run(page, store, state, count=1, video_id='partial', title='A much longer song title ' * 8)
    play_sampled_run(page, store, state, count=2, video_id='middle', title='Observed title',
                     artist='A long artist credit ' * 8)
    banner = page.locator('[data-audio-vibe-banner]')
    expect(page.locator('[data-vibe-card]')).to_have_count(3)
    banner.evaluate('node => Promise.all(node.getAnimations().map(animation => animation.finished))')
    original = banner.bounding_box()
    close = visible_card(page).locator('[data-vibe-dismiss]').bounding_box()
    for remaining in (3, 2, 1):
        expect(page.locator('[data-vibe-card]')).to_have_count(remaining)
        assert banner.bounding_box() == original
        assert visible_card(page).locator('[data-vibe-dismiss]').bounding_box() == close
        if remaining > 1:
            expect(visible_card(page).get_by_role('button', name='Close all', exact=True)).to_be_visible()
        else:
            expect(visible_card(page).get_by_role('button', name='Close all', exact=True)).to_be_hidden()
        page.screenshot(path=f'build/test-reports/1244-stack-{remaining}.png')
        # Repeated clicks at the same coordinates clear all three cards.
        page.mouse.click(close['x'] + close['width'] / 2, close['y'] + close['height'] / 2)
    expect(banner).to_be_hidden()


def test_close_all_preserves_pending_labels_and_allows_later_plays(vibes_enabled, live_app, page, store):
    first, state = saved_banner(page, live_app, store)
    page.route('**/static/audio-vibe-cards.js*', lambda route: (
        lambda resp: route.fulfill(
            response=resp,
            body=resp.body().replace(b'5000 * 2', b'200 * 2').replace(b'2000 * 2', b'200 * 2'),
        )
    )(route.fetch()))
    page.route('**/audio-vibes/feedback', lambda route: route.fulfill(status=503, json={}))
    page.goto(live_app)
    dismiss_welcome(page)
    second_id = play_sampled_run(page, store, state, video_id='second', title='Second song')
    card = visible_card(page)
    card.get_by_role('button', name=DESCRIPTIONS['release'], exact=True).click()
    expect(card.locator('[data-vibe-feedback-status]')).to_have_text('Saved here · retrying sync…')
    card.get_by_role('button', name='Close all', exact=True).click()
    banner = page.locator('[data-audio-vibe-banner]')
    expect(banner).to_be_hidden()
    records = page.evaluate('JSON.parse(localStorage.getItem(' + json.dumps(CARDS) + '))')
    pending = next(row for row in records if row['id'] == first[0]['run_id'])
    assert pending['dismissed'] and pending['dirty'] and pending['draft'] == ['release']
    assert all(row['dismissed'] for row in records)
    reload_current_play(page, state)
    expect(banner).to_be_hidden()
    publish_run_view(page, second_id)  # Late results cannot reopen the old stack.
    expect(banner).to_be_hidden()
    page.unroute('**/audio-vibes/feedback')
    later_id = play_sampled_run(page, store, state, video_id='later', title='A later play')
    assert later_id not in {first[0]['run_id'], second_id}
    expect(visible_card(page).locator('[data-vibe-track]')).to_have_text('A later play')
    expect(visible_card(page).get_by_role('button', name='Close all', exact=True)).to_be_hidden()
    page.wait_for_function('''id => !JSON.parse(localStorage.getItem(
      'tuneconsole.audio-vibes.cards.1')).find(row => row.id === id).dirty''', arg=first[0]['run_id'])
    assert store.audio_vibes.feedback(first[0]['run_id'])['vibes'] == ['release']
    assert store.audio_vibes.feedback(second_id) is None


@pytest.mark.parametrize('close', ['all', 'each'])
def test_dismissal_suppresses_rejected_answers_without_an_empty_popup(
        vibes_enabled, live_app, page, store, close):
    first, state = saved_banner(page, live_app, store)
    page.set_viewport_size({'width': 1400, 'height': 900})
    page.route('**/audio-vibes/feedback', lambda route: route.fulfill(status=422, json={}))
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(live_app)
    dismiss_welcome(page)
    second_id = play_sampled_run(page, store, state, video_id='second', title='Second song')
    run_ids = {first[0]['run_id'], second_id}
    banner = page.locator('[data-audio-vibe-banner]')
    expect(page.locator('[data-vibe-card]')).to_have_count(2)
    for _ in run_ids:
        card = visible_card(page)
        card.get_by_role('button', name=DESCRIPTIONS['release'], exact=True).click()
        expect(card.locator('[data-vibe-feedback-status]')).to_have_text('Saved here · needs attention')
        banner.get_by_role('button', name='Next song', exact=False).click()
    if close == 'all':
        visible_card(page).get_by_role('button', name='Close all', exact=True).click()
    else:
        for _ in run_ids:
            visible_card(page).get_by_role('button', name='Dismiss vibe check for this song').click()
    expect(banner).to_be_hidden()
    expect(page.locator('[data-vibe-card]')).to_have_count(0)
    records = page.evaluate('JSON.parse(localStorage.getItem(' + json.dumps(CARDS) + '))')
    assert len(records) == 2 and {row['id'] for row in records} == run_ids
    assert all(row['dismissed'] and row['dirty'] and row['sync_error']['rejected']
               and row['draft'] == ['release'] for row in records)
    reload_current_play(page, state)
    expect(banner).to_be_hidden()
    publish_run_view(page, second_id)
    expect(banner).to_be_hidden()
    assert page.evaluate('JSON.parse(localStorage.getItem(' + json.dumps(CARDS) + '))') == records
    later_id = play_sampled_run(page, store, state, video_id='later', title='A later play')
    assert later_id not in run_ids
    expect(visible_card(page).locator('[data-vibe-track]')).to_have_text('A later play')
    expect(banner).not_to_contain_text('saved answers need attention')
    expect(page.get_by_role('alert')).to_have_count(0)
    assert all(store.audio_vibes.feedback(run_id) is None for run_id in run_ids)
    assert not errors
