"""Radio artwork motion, restored shape and playback history geometry."""
from pathlib import Path
from functools import wraps
import time

import pytest
from tests.template_support import web_templates
from tests.visual_support import capture
from playwright.sync_api import expect
from tests.browser.radio_ui_support import radio_ui
from tests.browser.quiet_action_support import action_evidence


@pytest.fixture
def observed_radio_ui(action_evidence, radio_ui):
    """Start source capture before the Radio fixture loads the page."""
    return radio_ui


_JUNCTION_SNAPSHOT = '''session => {
      const control = session.querySelector('.radio-tune').getBoundingClientRect();
      const cx = control.x + control.width / 2, cy = control.y + control.height / 2;
      const model = Alpine.$data(session.closest('.radio-home'));
      const {x, activeX, top, height, slot, active} = model.streamHelix();
      const gap = session.querySelector('.radio-junction-space').getBoundingClientRect();
      return {control: [cx, cy, control.width],
        topError: Math.abs(top-gap.top), bottomError: Math.abs(top+height-gap.bottom),
        stemX: x, ghostX: activeX, slot, active};
    }'''


def _junction_snapshot(session):
    """Measure the rendered routes, independently of their animation mechanism."""
    return session.evaluate(_JUNCTION_SNAPSHOT)


def _junction_frames(page, session, *, count, step):
    # Keep every rendered observation while avoiding two driver round trips
    # per sample. The real clock still runs every timer/animation frame.
    session.evaluate('''(session, config) => {
      const sample = (''' + _JUNCTION_SNAPSHOT + ''');
      const frames = [];
      const timer = setInterval(() => {
        frames.push(sample(session));
        if (frames.length === config.count) clearInterval(timer);
      }, config.step);
      session.__testJunctionFrames = {frames, timer};
    }''', {'count': count, 'step': step})
    try:
        page.clock.run_for(count * step)
    finally:
        frames = session.evaluate('''session => {
          const state = session.__testJunctionFrames;
          clearInterval(state.timer);
          delete session.__testJunctionFrames;
          return state.frames;
        }''')
    assert len(frames) == count
    return frames


@pytest.fixture
def motion_costs(monkeypatch, record_property, request, page):
    totals = {}

    def timed(name, operation):
        @wraps(operation)
        def call(*args, **kwargs):
            started = time.perf_counter()
            try:
                return operation(*args, **kwargs)
            finally:
                values = totals.setdefault(name, [0, 0.0])
                values[0] += 1
                values[1] += time.perf_counter() - started
        return call

    for name in ('_junction_snapshot', '_junction_frames', '_assert_junction_motion',
                 '_assert_accepted_junction_shape', 'capture'):
        monkeypatch.setattr(request.module, name, timed(name, getattr(request.module, name)))
    monkeypatch.setattr(type(page.clock), 'run_for', timed('clock_run_for', type(page.clock).run_for))
    yield
    for name, (calls, seconds) in totals.items():
        record_property(name + '_calls', calls)
        record_property(name + '_wall_s', seconds)


def _assert_accepted_junction_shape(session):
    """The ribbon crossings alternate sides, leaving illuminated gaps down the axis."""
    samples = session.evaluate('''session => {
      const model = Alpine.$data(session.closest('.radio-home'));
      const canvas = document.querySelector('canvas.radio-wave-landscape');
      const gl = canvas.getContext('webgl2');
      model.drawWaves();
      const card = session.querySelector('.radio-direction[data-slot="' + model.artworkView.connectedSlot + '"]')
        .getBoundingClientRect();
      const top = session.querySelector('.radio-playlist').getBoundingClientRect().bottom;
      const center = card.left + card.width/2;
      const scale = canvas.width/model.waveFrame.width;
      const height = Math.round((card.top-top)*scale);
      const width = 2*Math.ceil(height*.065);
      const x0 = Math.floor(center*scale) - width/2;
      const y0 = canvas.height - Math.round(card.top*scale);
      const rgba = new Uint8Array(width*height*4);
      gl.readPixels(x0, y0, width, height, gl.RGBA, gl.UNSIGNED_BYTE, rgba);
      const pixel = (x, t) => {
        const row = Math.floor((1-t)*height);
        return 4*(row*width+Math.floor(center*scale+x*height)-x0);
      };
      const alpha = (x,t) => rgba[pixel(x,t)+3];
      // Sample the axial light in the open spaces between crossings,
      // tracking the Y-axis rotation of the helix.
      const shift = model.artworkPhase * 60 / Math.PI;
      const k0 = Math.ceil(shift + 1);
      const ks = Array.from({length: 9}, (_, i) => k0 + i);
      const turns = ks.map(k => (k - shift) / 12);
      const flare = Math.max(...[-.02, -.01, 0, .01, .02].map(x => {
        const p = pixel(x, .94);
        return Math.max(rgba[p], rgba[p+1], rgba[p+2]) * rgba[p+3] / 255;
      }));
      const upperCenter = (() => {
        const p = pixel(0, .2);
        return Math.max(rgba[p], rgba[p+1], rgba[p+2]) * rgba[p+3] / 255;
      })();
      const ribbons = turns.flatMap(t => [-1,1].map(side =>
        Math.max(...Array.from({length:Math.ceil(.024*height)}, (_, i) => alpha(side*(.028+i/height),t)))));
      // At a crossing both ribbons lie on the same side of the axis.
      const crossings = ks.map((k, i) => {
        const side = k % 2 ? 1 : -1;
        return Math.max(...[.01,.015,.02,.025].map(x => alpha(side*x, turns[i]+1/24)));
      });
      const ribbonLuma = [];
      for (const t of turns) {
        for (let i = 0; i < Math.ceil(.024*height); i++) {
          for (const side of [-1, 1]) {
            const p = pixel(side*(.028 + i/height), t);
            if (rgba[p+3] === 255) ribbonLuma.push(Math.max(rgba[p], rgba[p+1], rgba[p+2]));
          }
        }
      }
      const hub = model.recordHub, gapHeight = card.top - top;
      const glass = turns.flatMap(t => [-.019, .019].flatMap(x => {
        const px = center + x * gapHeight, py = top + t * gapHeight;
        return Math.hypot(px - hub.x, py - hub.y) > hub.radius + 4 ? [alpha(x, t)] : [];
      }));
      const spill = new Uint8Array(4);
      gl.readPixels(Math.floor(center*scale), y0+height+1, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, spill);
      return {ribbons, crossings, flare, upperCenter, spill:[...spill], glass,
        fittings: [.02,.98].map(t => alpha(0,t)),
        ribbonMin: Math.min(...ribbonLuma), ribbonMax: Math.max(...ribbonLuma)};
    }''')
    assert min(samples['ribbons'] + samples['crossings']) == 255, samples
    assert min(samples['fittings']) >= 235, samples
    assert samples['flare'] > samples['upperCenter'] and samples['flare'] > 85, samples
    assert max(samples['spill'][:3]) > 125 and samples['spill'][3] > 155, samples['spill']
    if samples['glass']:
        assert any(0 < a < 180 for a in samples['glass']), samples['glass']
    assert samples['ribbonMin'] < 80 and samples['ribbonMax'] > 150, samples
    return samples


def _settle_junction(page, session):
    settled = 'el => Alpine.$data(el.closest(".radio-home")).junctionFrame === null'
    # Run the real spring frames until render updates stop. The bound still
    # catches a route that oscillates or never arrives at the target.
    for _ in range(6):
        if session.evaluate(settled):
            return
        page.clock.run_for(256)
    assert session.evaluate(settled)


def _assert_junction_motion(page, session, initial, target_x, *, dense=False):
    frames = [initial, *_junction_frames(page, session, count=10 if dense else 5,
                                        step=48 if dense else 64)]
    _settle_junction(page, session)
    final = _junction_snapshot(session)
    if dense:
        assert len({round(frame['stemX'], 2) for frame in frames}) > 6
    for frame in [*frames, final]:
        assert frame['control'] == initial['control'], 'The tuning control must stay fixed'
        assert frame['topError'] < 1 and frame['bottomError'] < 1
    start, end = initial['stemX'], final['stemX']
    assert abs(end - target_x) < 2
    assert abs(end - start) > 20
    low, high = sorted((start, end))
    intermediate = {round(f['stemX'], 1) for f in frames if low + 2 < f['stemX'] < high - 2}
    assert len(intermediate) >= 3


@pytest.mark.parametrize('width', [1440])
def test_restored_junction_preserves_all_four_stream_shapes_without_loader_art(page, radio_ui, width):
    api = radio_ui
    page.set_viewport_size({'width': width, 'height': 1000})
    api.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
        session=api.ready, tracks=api.tracks)
    api.state = api.ready
    session = page.locator('.radio-session')
    expect(session).to_be_visible(timeout=10000)
    page.wait_for_function("Alpine.$data(document.querySelector('.radio-home')).waveLabel")
    # Reproduce measuring the fixed WebGL canvas while Home slides into view.
    offset = session.evaluate('''async session => {
      const panel = session.closest('.dash-radio');
      const model = Alpine.$data(session.closest('.radio-home'));
      const slide = panel.getAnimations().find(a => a.animationName === 'dash-in');
      slide.currentTime = 0;
      slide.play();
      model.measureQueues();
      await slide.finished;
      await new Promise(requestAnimationFrame);
      const button = session.querySelector('.radio-tune').getBoundingClientRect();
      return [model.recordHub.x - button.left - button.width/2,
              model.recordHub.y - button.top - button.height/2];
    }''')
    assert offset == pytest.approx([0, 0], abs=.5)
    page.clock.install()
    try:
        for slot in range(4):
            queue = session.locator(f'.radio-direction[data-slot="{slot}"]')
            queue.scroll_into_view_if_needed()
            queue.hover(force=True)
            _settle_junction(page, session)
            samples = _assert_accepted_junction_shape(session)
            if slot in (0, 3):
                assert samples['glass']
            if slot == 0:
                changed = session.evaluate('''session => {
                  const model = Alpine.$data(session.closest('.radio-home'));
                  const canvas = document.querySelector('canvas.radio-wave-landscape');
                  const gl = canvas.getContext('webgl2');
                  const card = session.querySelector('.radio-direction[data-slot="0"]').getBoundingClientRect();
                  const top = session.querySelector('.radio-playlist').getBoundingClientRect().bottom;
                  const scale = canvas.width/model.waveFrame.width;
                  const height = Math.round((card.top-top)*scale);
                  const width = 2*Math.ceil(height*.065);
                  const x0 = Math.floor((card.left+card.width/2)*scale) - width/2;
                  const y0 = canvas.height - Math.round(card.top*scale);
                  const read = () => {
                    model.drawWaves();
                    const buf = new Uint8Array(width*height*4);
                    gl.readPixels(x0, y0, width, height, gl.RGBA, gl.UNSIGNED_BYTE, buf);
                    return buf;
                  };
                  const before = read();
                  const saved = model.artworkPhase;
                  model.artworkPhase = saved + 3 * 2 * Math.PI / 720;
                  const after = read();
                  let diff = 0;
                  for (let i = 0; i < before.length; i += 4)
                    if (Math.abs(before[i] - after[i]) + Math.abs(before[i+1] - after[i+1]) + Math.abs(before[i+2] - after[i+2]) > 30) diff++;
                  return {diff, saved};
                }''')
                assert changed['diff'] > 50, changed
                _assert_accepted_junction_shape(session)
                session.evaluate('(_, p) => { Alpine.$data(document.querySelector(".radio-home")).artworkPhase = p; }', changed['saved'])
            state = _junction_snapshot(session)
            assert state['topError'] < 1 and state['bottomError'] < 1
            assert (state['slot'], state['active']) == (slot, 0)
            assert (state['ghostX'] is None) == (slot == 0)
            if slot:
                assert abs(state['ghostX'] - playing) < 1
            else:
                playing = state['stemX']
            expect(page.locator('.radio-launch .gen-loader')).to_have_count(0)
            capture(page, path=f'/tmp/tuneconsole-411-final-{width}-stream-{slot + 1}.png')
        expect(session.locator('.radio-direction.is-active')).to_have_attribute('data-slot', '0')

        def attach(route):
            proposal = route.request.post_data_json['proposal_id']
            api.state = {**api.state, 'directions': [
                {**branch, 'active': branch['id'] == proposal} for branch in api.state['directions']]}
            route.fulfill(json={'ok': True, **api.state, 'entries': []})

        page.route('**/radio/select', attach)
        for slot in (3, 1, 2):
            queue = session.locator(f'.radio-direction[data-slot="{slot}"]')
            queue.locator('.radio-direction-heading').click()
            expect(session.locator('.radio-direction.is-active')).to_have_attribute('data-slot', str(slot))
            page.mouse.move(0, 0)
            page.locator('.radio-menu > summary').focus()
            _settle_junction(page, session)
            state = _junction_snapshot(session)
            box = queue.bounding_box()
            assert state['ghostX'] is None and state['active'] == slot
            assert abs(state['stemX'] - box['x'] - box['width']/2) < 1
            _assert_accepted_junction_shape(session)
    finally:
        page.clock.resume()


def test_artwork_evolves_slowly_and_keeps_playback_time_when_hidden(page, radio_ui):
    api = radio_ui
    page.clock.install()
    page.emulate_media(reduced_motion='reduce')
    page.evaluate('''sessionStorage.setItem('radio-artwork', JSON.stringify({
      playlistId: 'PLRADIO', phase: 0, seed: 284,
    }))''')
    templates = web_templates()
    api.playlist = templates.get_template('_partials/radio_playlist.html').render(session=api.ready, tracks=api.tracks)
    api.state = api.ready
    expect(page.locator('.radio-session')).to_be_visible(timeout=6000)
    expect(page.locator('canvas.radio-wave-landscape')).to_be_visible()
    page.wait_for_function('Alpine.$data(document.querySelector(".radio-home")).artworkRunning')
    running = 'Alpine.$data(document.querySelector(".radio-home")).artworkRunning'
    canvas = page.locator('canvas.radio-wave-landscape')
    expect(canvas).to_have_css('transition-duration', '0s')
    sample = 'Array.from(Alpine.$data(document.querySelector(".radio-home")).waveLine(0).points)'
    initial = page.evaluate(sample)
    page.clock.pause_at(page.evaluate('Date.now()') + 500)
    page.clock.run_for(16)
    phase = page.evaluate('Alpine.$data(document.querySelector(".radio-home")).artworkPhase')
    page.clock.run_for(500)
    elapsed = page.evaluate('Alpine.$data(document.querySelector(".radio-home")).artworkPhase') - phase
    page.clock.resume()
    assert .0041 < elapsed < .0046  # The fastest fold takes twelve minutes.
    assert page.evaluate(sample) != initial

    bounds = page.evaluate('''() => {
      const model = Alpine.$data(document.querySelector('.radio-home'));
      const original = model.artworkPhase;
      const boxes = [], shapes = new Map();
      for (const minute of [0, 1, 3, 6, 12, 30, 60, 180, 360, 720, 11.999, 12.001]) {
        model.artworkPhase = minute * Math.PI * 2 / 12;
        const samples = [];
        const xs = [], ys = [];
        for (let line = 0; line < 14; line++) {
          const p = model.waveLine(line).points;
          const x = p.filter((_,i) => !(i%2)), y = p.filter((_,i) => i%2);
          xs.push(...x);
          ys.push(...y);
          for (const fraction of [.2, .4, .6, .8]) {
            const i = Math.floor(x.length * fraction);
            samples.push([x[i], y[i]]);
          }
        }
        boxes.push({x: Math.min(...xs), y: Math.min(...ys),
          width: Math.max(...xs)-Math.min(...xs), height: Math.max(...ys)-Math.min(...ys)});
        shapes.set(minute, samples);
      }
      const displacement = (a, b) => shapes.get(a).reduce((sum, point, i) =>
        sum + Math.hypot(point[0] - shapes.get(b)[i][0], point[1] - shapes.get(b)[i][1]), 0) / shapes.get(a).length;
      model.artworkPhase = original;
      // A session's seeded motion may return near its starting shape at one
      // particular instant. Require substantial evolution over the sampled
      // listening period rather than a specific old thirty-minute trajectory.
      const maximumChange = Math.max(...[1, 3, 6, 12, 30, 60, 180, 360, 720]
        .map(minute => displacement(0, minute)));
      return {boxes, maximumChange, boundaryStep: displacement(11.999, 12.001),
        width: model.waveFrame.width, height: model.waveFrame.height};
    }''')
    assert bounds['maximumChange'] > bounds['width'] * .08
    assert bounds['boundaryStep'] < bounds['width'] * .001
    for box in bounds['boxes']:
        assert box['x'] < bounds['width'] and box['x'] + box['width'] > 0
        assert box['y'] < bounds['height'] and box['y'] + box['height'] > 0
        assert box['width'] > bounds['width'] * .9 and box['height'] > 20

    phase = page.evaluate('Alpine.$data(document.querySelector(".radio-home")).artworkPhase')
    for minute in (0, 30):
        page.evaluate('minute => { Alpine.$data(document.querySelector(".radio-home")).artworkPhase = minute * Math.PI * 2 / 12; }', minute)
        capture(page, path=f'/tmp/tuneconsole-radio-evolution-{minute}.png')
    page.evaluate('phase => { Alpine.$data(document.querySelector(".radio-home")).artworkPhase = phase; }', phase)

    page.wait_for_function("Alpine.$data(document.querySelector('.radio-home')).waveLabel")
    canvas.evaluate("""canvas => {
      const gl = canvas.getContext('webgl2');
      const compile = gl.createProgram.bind(gl);
      window.newRadioPrograms = 0;
      gl.createProgram = () => { window.newRadioPrograms++; return compile(); };
    }""")
    page.get_by_role('tab').first.click()
    expect(page.locator('.radio-space-field')).to_be_hidden()
    assert not page.evaluate(running)
    phase = page.evaluate('Alpine.$data(document.querySelector(".radio-home")).artworkPhase')
    hidden_shape = page.evaluate(sample)
    page.clock.fast_forward(30_000)
    assert not page.evaluate(running)
    page.get_by_role('tab', name='On air', exact=True).click()
    expect(page.locator('.radio-space-field')).to_be_visible()
    page.wait_for_function("Alpine.$data(document.querySelector('.radio-home')).waveLabel")
    assert page.evaluate('window.newRadioPrograms') == 0
    resumed = page.evaluate('Alpine.$data(document.querySelector(".radio-home")).artworkPhase')
    assert .26 <= resumed - phase < .3
    assert page.evaluate(sample) != hidden_shape
    assert page.evaluate(running)
    page.clock.run_for(300)
    assert page.evaluate('Alpine.$data(document.querySelector(".radio-home")).artworkPhase') > phase
    page.emulate_media(reduced_motion='no-preference')
    page.wait_for_function('Alpine.$data(document.querySelector(".radio-home")).artworkRunning')
    phase = page.evaluate('Alpine.$data(document.querySelector(".radio-home")).artworkPhase')
    page.clock.run_for(250)
    assert page.evaluate('Alpine.$data(document.querySelector(".radio-home")).artworkPhase') > phase

    page.evaluate('''() => {
      Object.defineProperty(document, 'hidden', {configurable: true, value: true});
      document.dispatchEvent(new Event('visibilitychange'));
    }''')
    assert not page.evaluate(running)
    phase = page.evaluate('Alpine.$data(document.querySelector(".radio-home")).artworkPhase')
    page.clock.fast_forward(30 * 60_000)
    assert not page.evaluate(running)
    # Isolate the short resumed-frame measurement from browser round trips.
    # Tab transitions above retain their normal asynchronous browser clock.
    page.clock.pause_at(page.evaluate('Date.now() / 1000') + .1)
    resumed = page.evaluate('''() => {
      delete document.hidden;
      document.dispatchEvent(new Event('visibilitychange'));
      return Alpine.$data(document.querySelector('.radio-home')).artworkPhase;
    }''')
    assert 15.70 < resumed - phase < 15.75
    assert page.evaluate(running)
    page.clock.run_for(250)
    change = page.evaluate('Alpine.$data(document.querySelector(".radio-home")).artworkPhase') - resumed
    assert 0 < change < .003
    # A stalled visible frame also drops elapsed time instead of racing through it.
    phase = resumed + change
    page.clock.fast_forward(30 * 60_000)
    change = page.evaluate('Alpine.$data(document.querySelector(".radio-home")).artworkPhase') - phase
    assert 0 <= change < .003


def test_artwork_resumes_its_saved_shape_after_visiting_another_page(page, radio_ui):
    api = radio_ui
    templates = web_templates()
    api.playlist = templates.get_template('_partials/radio_playlist.html').render(session=api.ready, tracks=api.tracks)
    api.state = api.ready
    expect(page.locator('.radio-session')).to_be_visible(timeout=6000)
    drawing = page.evaluate('''() => {
      const model = Alpine.$data(document.querySelector('.radio-home'));
      model.artworkPhase = 15;
      // The drawing can keep moving while the destination loads. Read its
      // phase at the last synchronous boundary before the old page is disposed.
      window.addEventListener('app-page-leaving', () => {
        window.leavingPhase = model.artworkPhase;
        const {width, height} = model.waveFrame;
        window.leavingShape = Array.from(model.waveLine(4).points, (v,i) => v / (i % 2 ? height : width));
      }, {once: true});
      return {playlistId: model.artworkPlaylistId, seed: model.artworkSeed};
    }''')
    assert drawing['playlistId'] == api.ready['playlist_id']
    page.get_by_role('link', name='Playlists', exact=True).click()
    # Navigation replaces the page after fetching it; click completion alone
    # does not establish that the old component has saved and disposed itself.
    expect(page.get_by_role('heading', name='Playlists', exact=True)).to_be_visible()
    saved = page.evaluate('JSON.parse(sessionStorage.getItem("radio-artwork"))')
    assert saved['playlistId'] == drawing['playlistId'] and saved['seed'] == drawing['seed']
    assert saved['phase'] == page.evaluate('window.leavingPhase')
    assert saved['phase'] >= 15
    shape = page.evaluate('window.leavingShape')

    # Home can finish mounting before the deferred Radio panel exists. Hold
    # the returning panel's status until its artwork can be observed.
    api.hold_radio = True
    page.get_by_role('link', name='Home', exact=True).click()
    page.get_by_role('tab', name='On air', exact=True).click()
    page.locator('.radio-home').evaluate('''root => {
      const model = Alpine.$data(root);
      // Capture the first restored drawing before a motion frame can advance it.
      const effect = Alpine.effect(() => {
        if (!model.artworkPlaylistId) return;
        window.resumedArtwork = {playlistId: model.artworkPlaylistId,
          phase: model.artworkPhase, seed: model.artworkSeed};
        // The session may resume before the first viewport measurement.
        const {width, height} = model.waveFrame;
        window.resumedShape = Array.from(model.waveLine(4).points, (v,i) => v / (i % 2 ? height : width));
        queueMicrotask(() => Alpine.release(effect));
      });
    }''')
    api.hold_radio = False
    api.push_live('radio')
    expect(page.locator('.radio-session')).to_be_visible(timeout=6000)
    assert page.evaluate('window.resumedArtwork') == {key: saved[key] for key in ('playlistId', 'phase', 'seed')}
    assert page.evaluate('window.resumedShape') == pytest.approx(shape, abs=1e-6)
    expect(page.locator('canvas.radio-wave-landscape')).to_have_css('transition-duration', '0s')


def test_record_cover_changes_immediately_when_replaying_history(page, observed_radio_ui, request):
    from tests.browser.test_mixed_playback_browser import audio_fixture

    api = observed_radio_ui
    api.state = {**api.ready, 'playlist_id': 1, 'position': 2, 'history_count': 3}
    templates = web_templates()
    api.playlist = templates.get_template('_partials/radio_playlist.html').render(
        session=api.state, tracks=api.tracks)
    expect(page.locator('.radio-session')).to_be_visible(timeout=6000)
    api.observe(api.tracks[2])
    cover = page.locator('.radio-record-cover')
    expect(cover).to_have_attribute('href', api.tracks[2]['thumbnail'])
    assert page.evaluate('''async url => {
      const image = new Image(); image.src = url; await image.decode();
      return image.naturalWidth === 300;
    }''', api.tracks[2]['thumbnail'])
    requests = []
    pending_audio = []
    entries = [{
        'source': 'local', 'localId': f'radio-{i}', 'mediaUrl': f'/local-audio/radio-{i}',
        'recordingId': track['recording_id'], 'recordingKey': track['key'],
        'title': track['title'], 'artist': track['artist'], 'thumbnail': track['thumbnail'],
        'playlistId': 1, 'occurrenceId': i + 1, 'duration': 30,
        'radio': {'episode_id': api.state['episode_id']},
    } for i, track in enumerate(api.tracks[:2])]
    page.route('**/radio/resume', lambda route: requests.append(route))
    page.route('**/radio/continue', lambda route: route.fulfill(json={'ok': True, 'entries': entries[1:]}))
    page.route('**/playback/playlist/1/*', lambda route: route.fulfill(json={
        'entry': entries[int(route.request.url.split('?')[0].rsplit('/', 1)[1]) - 1]}))
    page.route('**/local-audio/radio-0', lambda route: pending_audio.append(route))
    audio = audio_fixture(30)
    page.route('**/local-audio/radio-1', lambda route: route.fulfill(content_type='audio/wav', body=audio))
    rows = page.locator('.radio-history tr')
    expect(rows.nth(2)).to_have_attribute('aria-current', 'true')
    with page.expect_request('**/radio/resume'):
        rows.first.get_by_role('button', name='Play Night frequency 1', exact=True).click()
    assert requests[0].request.post_data_json == {
        'playlist_id': 1, 'episode_id': api.state['episode_id'], 'position': 0}
    expect(cover).to_have_attribute('href', api.tracks[2]['thumbnail'])
    with page.expect_request('**/local-audio/radio-0'):
        requests[0].fulfill(json={'ok': True, 'entries': entries})
    # Selection updates the cover and current row while audio is still starting.
    expect(cover).to_have_attribute('href', api.tracks[0]['thumbnail'])
    expect(rows.first).to_have_attribute('aria-current', 'true')
    expect(rows.nth(2)).not_to_have_attribute('aria-current', 'true')
    assert page.evaluate('window.playbackController.state().starting')
    assert len(requests) == 1
    page.screenshot(path=Path(request.config.getoption('output')) / 'radio-history-replay-starting.png')
    pending_audio[0].fulfill(content_type='audio/wav', body=audio)
    page.wait_for_function('''() => !window.playbackController.state().starting &&
        !document.querySelector('audio').paused && document.querySelector('audio').currentTime > 0''')
    expect(cover).to_have_attribute('href', api.tracks[0]['thumbnail'])
    # Continuing the shared queue changes the selected recording, not its history.
    with page.expect_request('**/radio/continue') as continuation:
        page.locator('.global-now-playing').get_by_role('button', name='Next / skip', exact=True).click()
    assert continuation.value.post_data_json == {
        'episode_id': api.state['episode_id'], 'occurrence_id': 1, 'exit': {'reason': 'skip'}}
    expect(cover).to_have_attribute('href', api.tracks[1]['thumbnail'])
    expect(rows.nth(1)).to_have_attribute('aria-current', 'true')
    expect(rows).to_have_count(3)
    assert rows.evaluate_all('rows => rows.map(row => row.dataset.recordingKey)') == [
        track['key'] for track in api.tracks[:3]]
    page.screenshot(path=Path(request.config.getoption('output')) / 'radio-history-replay.png')


@pytest.mark.parametrize('width,height,motion', [
    pytest.param(1440, 1000, True, id='desktop-motion'),
])
def test_session_history_rises_from_junction_and_queues_preview_without_switching(
        page, observed_radio_ui, width, height, motion, motion_costs, request):
    api = observed_radio_ui
    page.set_viewport_size({'width': width, 'height': height})
    # Keep the page entrance from moving the viewport coordinates while the
    # test drives the Radio animation with the Playwright clock.
    page.add_style_tag(content='main { animation-name: none; }')
    api.ready = {**api.ready, 'directions': [
        {**branch, 'tracks': api.tracks[branch['slot'] + 1:branch['slot'] + 7]}
        for branch in api.ready['directions']]}
    templates = web_templates()
    template = templates.get_template('_partials/radio_playlist.html')

    def playing(count):
        tracks = [{**track, 'album': 'Night album', 'album_browse': None,
                   'year': '2001', 'genre': 'ambient', 'duration': 230, 'liked': False}
                  for track in api.tracks]
        api.state = {**api.ready, 'tracks': tracks, 'history_count': count, 'position': count - 1}
        api.playlist = template.render(session=api.state, tracks=tracks)
        api.observe(tracks[count - 1])

    playing(1)
    session = page.locator('.radio-session')
    expect(session).to_be_visible(timeout=6000)
    rows = session.locator('.radio-history tr')
    expect(rows).to_have_count(1)
    expect(rows.last).to_have_attribute('aria-current', 'true')
    expect(session.get_by_role('columnheader', name='Year', exact=True)).to_have_count(1)
    expect(session.get_by_role('columnheader', name='Genre', exact=True)).to_have_count(1)
    expect(rows.last).to_contain_text('2001')
    expect(rows.last).to_contain_text('ambient')
    blanks = session.locator('.radio-empty-row')
    initial_blanks = blanks.count()
    assert initial_blanks >= 2
    expect(session.locator('.radio-history-space')).to_have_attribute('aria-hidden', 'true')
    assert blanks.evaluate_all("""rows => rows.every(row => !row.textContent.trim()
        && !row.querySelector('a, button, img, svg') && getComputedStyle(row).pointerEvents === 'none'
        && getComputedStyle(row.cells[0]).borderBottomStyle === 'solid')""")
    assert abs(blanks.last.bounding_box()['height'] - rows.first.bounding_box()['height']) < 1
    last_blank = blanks.last.bounding_box()
    assert abs(last_blank['y'] + last_blank['height'] - rows.first.bounding_box()['y']) < 1
    scroller = session.locator('.radio-track-scroll')
    pane = session.locator('.radio-playlist')
    expect(pane).to_have_css('padding', '6px 9px')
    assert '0.54' in pane.evaluate('el => getComputedStyle(el).backgroundColor')
    bottom = height / 2 - 16 - 6
    assert abs(rows.last.bounding_box()['y'] + rows.last.bounding_box()['height'] - bottom) < 3
    expect(scroller).to_have_css('border-bottom-width', '0px')
    expect(session.locator('.radio-direction-label')).to_have_count(0)
    expect(session.locator('.radio-queue-art img')).to_have_count(12)
    drawing = session.locator('.radio-history-art')
    expect(drawing).to_be_visible()
    field = page.locator('body > .radio-space-field')
    expect(field).to_be_visible()
    assert field.bounding_box() == {'x': 0, 'y': 0, 'width': width, 'height': height}
    expect(field).to_have_css('pointer-events', 'none')
    assert drawing.bounding_box()['height'] > 80
    junction_box = session.locator('.radio-junction-space').bounding_box()
    assert abs(drawing.bounding_box()['y'] + drawing.bounding_box()['height'] - (junction_box['y'] + junction_box['height'])) < 3
    expect(session.locator('.track-table')).to_have_css('opacity', '1')
    assert '.85' in rows.first.evaluate('el => getComputedStyle(el).backgroundColor')
    expect(drawing.locator('.radio-record-cover')).to_have_attribute('href', api.tracks[0]['thumbnail'])
    assert page.evaluate('''async url => {
      const image = new Image(); image.src = url; await image.decode();
      return image.naturalWidth === 300;
    }''', api.tracks[0]['thumbnail'])
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    capture(page, path=f'/tmp/tuneconsole-radio-drawing-{width}.png')

    if motion:
        _exercise_preview_motion(page, session, width)
    page.screenshot(path=Path(request.config.getoption('output')) / 'radio-history-preview.png')

    playing(3)
    expect(rows).to_have_count(3, timeout=6000)
    expect(rows.last).to_have_attribute('aria-current', 'true')
    assert abs(rows.last.bounding_box()['y'] + rows.last.bounding_box()['height'] - bottom) < 3
    expect(drawing.locator('.radio-record-cover')).to_have_attribute('href', api.tracks[2]['thumbnail'])
    expect(blanks).to_have_count(initial_blanks - 2)
    playing(12)
    expect(rows).to_have_count(12, timeout=6000)
    expect(rows.last).to_have_attribute('aria-current', 'true')
    expect(blanks).to_have_count(0)
    expect(drawing).to_be_visible()
    assert drawing.bounding_box()['height'] > 80
    page.wait_for_function("""() => {
        const list = document.querySelector('.radio-track-scroll');
        return list.scrollTop > 0 && list.scrollHeight - list.clientHeight - list.scrollTop < 1;
    }""", timeout=3000)
    frame = scroller.evaluate("""list => {
        const rim = getComputedStyle(list.closest('.radio-playlist'), '::after');
        const track = getComputedStyle(list, '::-webkit-scrollbar-track');
        return {gradient: rim.backgroundImage, pointer: rim.pointerEvents,
                track: track.backgroundColor, radius: parseFloat(getComputedStyle(list).borderRadius)};
    }""")
    assert 'linear-gradient' in frame['gradient'] and frame['pointer'] == 'none'
    assert frame['radius'] > 0 and '0.78' in frame['track'], frame
    assert abs(rows.last.bounding_box()['y'] + rows.last.bounding_box()['height'] - bottom) < 3
    page.screenshot(path=Path(request.config.getoption('output')) / 'radio-history-expanded-current.png')
    # Live status refreshes must leave the user free to scroll back through earlier tracks.
    scroller.evaluate('el => el.scrollTop = 0')
    playing(13)
    expect(rows).to_have_count(13)
    page.evaluate('() => new Promise(requestAnimationFrame)')
    assert scroller.evaluate('el => el.scrollTop') == 0
    page.screenshot(path=Path(request.config.getoption('output')) / 'radio-history-expanded.png')


def _exercise_preview_motion(page, session, width):
    """Desktop retains the full pointer, focus, reduced-motion and reversal journey."""
    other = session.locator('.radio-direction').nth(1)
    # Scroll the queue into view before measuring either endpoint.
    other.scroll_into_view_if_needed()
    page.mouse.move(0, 0)
    page.wait_for_function("Alpine.$data(document.querySelector('.radio-home')).waveLabel")
    page.clock.install()
    page.clock.pause_at(page.evaluate('Date.now() / 1000') + 1)
    _settle_junction(page, session)
    selections = []

    def record_selection(route):
        selections.append(route.request.post_data)
        route.fulfill(json={'ok': False})

    page.route('**/radio/select', record_selection)
    active = session.locator('.radio-direction.is-active')
    initial = _junction_snapshot(session)
    other.hover(force=True)
    expect(other).to_have_class('radio-direction is-preview')
    box = other.bounding_box()
    _assert_junction_motion(page, session, initial, box['x'] + box['width'] / 2)
    expect(active).to_have_attribute('data-slot', '0')
    expect(active.locator('.radio-direction-heading')).to_have_attribute('aria-pressed', 'true')
    expect(other.locator('.radio-direction-heading')).to_have_attribute('aria-pressed', 'false')
    assert active.evaluate('el => getComputedStyle(el).borderColor') != other.evaluate('el => getComputedStyle(el).borderColor')
    assert selections == [], 'Hover and focus must not switch the playing stream'
    preview = _junction_snapshot(session)
    page.mouse.move(0, 0)
    page.locator('.radio-menu > summary').focus()
    expect(other).not_to_have_class('radio-direction is-preview')
    box = active.bounding_box()
    _assert_junction_motion(page, session, preview, box['x'] + box['width'] / 2)
    expect(active).to_have_attribute('data-slot', '0')
    other.locator('.radio-direction-heading').focus()
    expect(other).to_have_class('radio-direction is-preview')
    page.locator('.radio-menu > summary').focus()
    expect(other).not_to_have_class('radio-direction is-preview')
    assert selections == []

    # Reverse the slide between the two middle streams before it settles.
    other.hover(force=True)
    _settle_junction(page, session)
    _assert_accepted_junction_shape(session)
    third = session.locator('.radio-direction').nth(2)
    initial = _junction_snapshot(session)
    third.hover(force=True)
    page.clock.run_for(128)
    moving = _junction_snapshot(session)
    assert moving['topError'] < 1 and moving['bottomError'] < 1
    box = third.bounding_box()
    _assert_junction_motion(page, session, initial, box['x'] + box['width'] / 2, dense=width == 1440)
    _assert_accepted_junction_shape(session)
    other.hover(force=True)
    page.clock.run_for(128)
    turning = _junction_snapshot(session)
    third.hover(force=True)
    immediate = _junction_snapshot(session)
    assert abs(immediate['stemX'] - turning['stemX']) < 1
    box = third.bounding_box()
    _assert_junction_motion(page, session, turning, box['x'] + box['width'] / 2)
    _assert_accepted_junction_shape(session)
    assert selections == []
    page.clock.resume()


def test_radio_track_list_collapses_to_single_track_and_expands(page, radio_ui):
    api = radio_ui
    page.set_viewport_size({'width': 1440, 'height': 1000})
    page.add_style_tag(content='main { animation-name: none; }')
    templates = web_templates()
    tracks = [{**track, 'album': 'Night album', 'album_browse': None,
               'year': '2001', 'genre': 'ambient', 'duration': 230, 'liked': False}
              for track in api.tracks]
    state = {**api.ready, 'tracks': tracks, 'position': 3, 'history_count': 4}
    api.playlist = templates.get_template('_partials/radio_playlist.html').render(
        session=state, tracks=tracks)
    api.state = state
    api.observe(tracks[3])
    session = page.locator('.radio-session')
    expect(session).to_be_visible(timeout=6000)
    page.wait_for_function("Alpine.$data(document.querySelector('.radio-home')).waveLabel")

    toggle = session.locator('.radio-collapse-toggle')
    menu = session.locator('.radio-menu')
    expect(toggle).to_be_visible()
    expect(toggle).to_have_attribute('aria-expanded', 'true')
    tbox, mbox = toggle.bounding_box(), menu.bounding_box()
    assert tbox['x'] + tbox['width'] <= mbox['x'] + 2 and abs(tbox['y'] - mbox['y']) < 6, (tbox, mbox)

    pane = session.locator('.radio-playlist')
    expanded_box = pane.bounding_box()
    expanded_directions_y = session.locator('.radio-directions').bounding_box()['y']
    expanded_junction_box = session.locator('.radio-junction-space').bounding_box()
    expanded_toggle_y = toggle.bounding_box()['y']
    rows = session.locator('.radio-history > tr')
    expect(rows).to_have_count(4)
    assert rows.evaluate_all('els => els.filter(e => getComputedStyle(e).display !== "none").length') == 4

    toggle.click()
    expect(session).to_have_class('radio-session is-history-collapsed')
    expect(toggle).to_have_attribute('aria-expanded', 'false')
    collapsed_box = pane.bounding_box()
    collapsed_directions_y = session.locator('.radio-directions').bounding_box()['y']
    collapsed_junction_y = session.locator('.radio-junction-space').bounding_box()['y']
    collapsed_toggle_y = toggle.bounding_box()['y']
    assert abs(collapsed_directions_y - expanded_directions_y) < 1
    assert abs(collapsed_junction_y - expanded_junction_box['y']) < 1
    assert abs(collapsed_box['y'] - expanded_box['y']) < 1
    assert abs(collapsed_toggle_y - expanded_toggle_y) < 1
    assert collapsed_box['y'] + collapsed_box['height'] < expanded_box['y'] + expanded_box['height'] - 80
    assert collapsed_box['height'] < expanded_box['height'] - 80
    visible_rows = rows.evaluate_all(
        'els => els.filter(e => getComputedStyle(e).display !== "none").map(e => e.dataset.recordingKey)')
    assert visible_rows == [str(api.tracks[3]['key'])]
    helix = session.evaluate('s => Alpine.$data(s.closest(".radio-home")).streamHelix()')
    assert abs(helix['top'] - (collapsed_box['y'] + collapsed_box['height'])) < 2, (helix, collapsed_box)
    assert abs((helix['top'] + helix['height']) - (expanded_junction_box['y'] + expanded_junction_box['height'])) < 2, helix

    toggle.click()
    expect(session).not_to_have_class('radio-session is-history-collapsed')
    expect(toggle).to_have_attribute('aria-expanded', 'true')
    assert rows.evaluate_all('els => els.filter(e => getComputedStyle(e).display !== "none").length') == 4
    restored_box = pane.bounding_box()
    assert restored_box['y'] == pytest.approx(expanded_box['y'], abs=2)
    assert restored_box['height'] == pytest.approx(expanded_box['height'], abs=2)
