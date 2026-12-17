"""On Air artwork, seeded folds and audio response at desktop sizes."""
from io import BytesIO
from pathlib import Path
from time import monotonic

import pytest
from PIL import Image, ImageChops
from tests.template_support import web_templates
from playwright.sync_api import expect

from tests.browser.radio_ui_support import radio_ui, radio_ui_routes  # noqa: F401


def test_home_and_session_open_while_renderer_is_unavailable(page, radio_ui_routes, live_app):
    pending = []
    page.route('**/static/vendor/three.core.js', lambda route: pending.append(route))
    page.goto(f'{live_app}/?panel=directions')
    mix = page.get_by_role('tab', name='Mix tapes', exact=True)
    on_air = page.get_by_role('tab', name='On air', exact=True)
    expect(mix).to_have_attribute('aria-selected', 'true')
    on_air.click()
    expect(page.locator('.radio-seed').first).to_be_visible()
    assert not pending
    api = radio_ui_routes
    api.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
        session=api.ready, tracks=api.tracks)
    with page.expect_request('**/static/vendor/three.core.js'):
        api.state = api.ready
    expect(page.locator('.radio-session')).to_be_visible()
    expect(page.locator('.radio-tune')).to_be_enabled()
    mix.click()
    expect(mix).to_have_attribute('aria-selected', 'true')
    assert len(pending) == 1
    pending.pop().continue_()
    page.evaluate("""async () => {
      await import(document.querySelector('.radio-wave-landscape').dataset.module);
    }""")
    assert page.evaluate("""() => {
      const m = Alpine.$data(document.querySelector('.radio-home'));
      return !m.artworkRunning && !m.waveLabel;
    }""")
    on_air.click()
    page.wait_for_function("Alpine.$data(document.querySelector('.radio-home')).waveLabel")
    assert not pending


def _assert_loaded_record_pixels(page, url, color):
    cover = page.locator('.radio-record-cover')
    # This attribute is set by the native SVG load event, not the preloader.
    expect(cover).to_have_attribute('data-loaded', url)
    expect(cover).to_be_visible()

    def painted(pixel):
        red, green, blue = pixel
        if color == 'pink':
            return red > green + 10 and blue > green + 10
        return green > red + 10 and green > blue + 10

    # SVG load can precede a painted frame, including during Home's entrance.
    # Read fresh geometry on every capture because the record echoes keep moving.
    deadline = monotonic() + 5
    while True:
        points = page.evaluate('''url => {
          const cover = document.querySelector('.radio-record-cover');
          if (cover?.dataset.loaded !== url) return [];
          const point = (el, fraction) => {
            const r = el.getBoundingClientRect();
            return [Math.round(r.x + r.width * fraction), Math.round(r.y + r.height / 2)];
          };
          const model = Alpine.$data(document.querySelector('.radio-home'));
          const table = document.querySelector('.radio-playlist').getBoundingClientRect();
          const samples = [];
          for (const {x,y,r,opacity} of model.recordEchoes) {
            const cx = x, cy = Math.round(y);
            if (opacity < .15 || r < 12 || (cx > table.left && cx < table.right)) continue;
            for (const side of [-1,1])
              samples.push([Math.round(cx+side*r*.29), cy], [Math.round(cx+side*r*.78), cy]);
          }
          return [point(cover, .86), ...samples];
        }''', url)
        screenshot = Image.open(BytesIO(page.screenshot(scale='css'))).convert('RGB')
        pixels = [screenshot.getpixel((x, y)) if 0 <= x < screenshot.width and 0 <= y < screenshot.height
                  else (0, 0, 0) for x, y in points]
        main_painted = bool(pixels and painted(pixels[0]))
        # Check label tint against the adjacent vinyl outside the table.
        tints = [tuple(a - b for a, b in zip(label, vinyl))
                 for label, vinyl in zip(pixels[1::2], pixels[2::2])]
        if color == 'pink':
            echoes_painted = any(r > g + 6 and b > g + 4 for r, g, b in tints)
        else:
            echoes_painted = any(g > r + 4 and g > b + 6 for r, g, b in tints)
        if (main_painted and echoes_painted) or monotonic() >= deadline:
            break

    assert main_painted, ('main label is not painted', points[:1], pixels[:1])
    assert echoes_painted, ('satellites are not painted outside the table', points[1::2], tints)


@pytest.mark.parametrize('width', [1440])
@pytest.mark.parametrize('failure', ['timeout'])
def test_record_uses_loaded_original_when_google_enlargement_fails(page, radio_ui, width, failure):
    page.set_viewport_size({'width': width, 'height': 1000})
    page.emulate_media(reduced_motion='reduce')
    page.evaluate('''sessionStorage.setItem('radio-artwork', JSON.stringify({
      playlistId: 'PLRADIO', phase: 0, seed: 284,
    }))''')
    tracks = radio_ui.tracks
    for index, track in enumerate(tracks[:3]):
        track['thumbnail'] = f'https://lh3.googleusercontent.com/radio-{index}=w120-h120-l90-rj'
    requests, held = [], []

    def artwork(route):
        url = route.request.url
        requests.append(url)
        if '/radio-2=' in url:
            route.fulfill(status=404)
        elif '/radio-0=' in url and '=w544-h544' in url:
            if failure == 'timeout':
                held.append(route)
            else:
                route.fulfill(status=403)
        else:
            fill = '#e83296' if '/radio-0=' in url else '#5fda23'
            route.fulfill(headers={'Access-Control-Allow-Origin': '*'}, content_type='image/svg+xml', body=f'''<svg xmlns="http://www.w3.org/2000/svg"
              width="120" height="120"><path fill="{fill}" d="M0 0h120v120H0z"/></svg>''')

    page.route('https://lh3.googleusercontent.com/**', artwork)
    if failure == 'timeout':
        page.clock.install()
    templates = web_templates()
    template = templates.get_template('_partials/radio_playlist.html')
    radio_ui.state = {**radio_ui.ready, 'position': 0, 'history_count': 1}
    radio_ui.playlist = template.render(session=radio_ui.state, tracks=tracks)
    if failure == 'timeout':
        with page.expect_request('https://lh3.googleusercontent.com/radio-0=w544-h544-l90-rj'):
            page.clock.fast_forward(2100)
        page.wait_for_function('''() => Alpine.$data(document.querySelector('.radio-home'))
          .state.active && document.querySelector('.radio-record-cover')''')
        assert held
        page.clock.fast_forward(8100)
        page.clock.resume()
    cover = page.locator('.radio-record-cover')
    _assert_loaded_record_pixels(page, tracks[0]['thumbnail'], 'pink')
    page.wait_for_function("Alpine.$data(document.querySelector('.radio-home')).waveLabel")
    control = page.locator('.radio-tune').bounding_box()
    label = cover.bounding_box()
    for axis, size in [('x', 'width'), ('y', 'height')]:
        assert label[axis] + label[size] / 2 == pytest.approx(control[axis] + control[size] / 2, abs=1)

    def slice_colors():
        # Inspect the painted texture before the translucent ribbons are
        # composited onto the navy background.
        return set(page.locator('canvas.radio-wave-landscape').evaluate('''canvas => {
          const gl = canvas.getContext('webgl2');
          Alpine.$data(document.querySelector('.radio-home')).drawWaves();
          const width = Math.floor(canvas.width / 6);
          const pixels = new Uint8Array(width * canvas.height * 4);
          gl.readPixels(canvas.width - width, 0, width, canvas.height, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
          const colors = new Set();
          for (let i = 0; i < pixels.length; i += 4) {
            if (pixels[i+3] < 12) continue;
            const r = pixels[i], g = pixels[i+1], b = pixels[i+2];
            if (r > g + 45 && b > g + 30) colors.add('pink');
            if (g > r + 35 && g > b + 30) colors.add('green');
          }
          return [...colors];
        }'''))

    assert slice_colors() == {'pink'}
    row = page.locator('.radio-history .pl-thumb').first
    assert row.evaluate('el => el.complete && el.naturalWidth === 120')
    # Even a late successful enlargement cannot undo the chosen original.
    for route in held:
        route.fulfill(content_type='image/svg+xml', body='''<svg xmlns="http://www.w3.org/2000/svg"
          width="544" height="544"><path fill="white" d="M0 0h544v544H0z"/></svg>''')
    initial_enlargements = sum('/radio-0=' in url and '=w544-h544' in url for url in requests)
    # A real playlist replacement and native track change exercise the SVG
    # lifecycle; ordinary polls retain the loaded fallback without retry loops.
    radio_ui.state = {**radio_ui.state, 'metadata_revision': 1}
    with page.expect_response('**/radio/playlist', timeout=8000):
        pass
    _assert_loaded_record_pixels(page, tracks[0]['thumbnail'], 'pink')
    assert sum('/radio-0=' in url and '=w544-h544' in url for url in requests) == initial_enlargements == 1
    page.evaluate('''() => {
      window.labelColor = () => {
        const model = Alpine.$data(document.querySelector('.radio-home'));
        const canvas = document.querySelector('canvas.radio-wave-landscape');
        const gl = canvas.getContext('webgl2'), pixel = new Uint8Array(4);
        const {x, y, hole} = model.recordHub;
        model.drawWaves();
        gl.readPixels(Math.round((x + hole + 7) * devicePixelRatio),
          canvas.height - 1 - Math.round(y * devicePixelRatio), 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, pixel);
        return Array.from(pixel);
      };
    }''')
    pink = page.evaluate('labelColor()')
    assert pink[0] > pink[1] + 100
    radio_ui.observe(tracks[1])
    green = tracks[1]['thumbnail'].replace('w120-h120', 'w544-h544')
    expect(cover).to_have_attribute('data-loaded', green)
    # Both colors must be visible in the label during the dissolve. An
    # abrupt swap or passing through a blank disc cannot satisfy this.
    page.wait_for_function('''() => {
      const [r, g] = labelColor();
      return r > 120 && g > 100 && Math.abs(r - g) < 35;
    }''', timeout=6000)
    page.wait_for_function('''() => {
      const [r, g] = labelColor();
      return g > r + 105;
    }''', timeout=6000)
    _assert_loaded_record_pixels(page, green, 'green')
    assert slice_colors() == {'green'}
    with page.expect_response(lambda response: response.url == tracks[2]['thumbnail']):
        radio_ui.observe(tracks[2])
    expect(cover).to_be_hidden()
    expect(page.locator('canvas.radio-wave-landscape')).to_be_visible()
    expect(cover).not_to_have_attribute('data-loaded', green)
    page.wait_for_function("!Alpine.$data(document.querySelector('.radio-home')).waveLabel", timeout=6000)
    assert not slice_colors()
    # Missing artwork on one song must not poison another song in the session.
    radio_ui.observe(tracks[1])
    _assert_loaded_record_pixels(page, green, 'green')
    assert slice_colors() == {'green'}


def test_strands_carry_small_color_accents_from_a_pale_cover(page, radio_ui):
    page.set_viewport_size({'width': 1920, 'height': 1000})
    page.route('**/radio-art/0.svg', lambda route: route.fulfill(content_type='image/svg+xml', body="""
      <svg xmlns="http://www.w3.org/2000/svg" width="400" height="400">
        <rect width="400" height="400" fill="white"/>
        <circle cx="300" cy="350" r="15" fill="red"/>
        <circle cx="340" cy="350" r="12" fill="lime"/>
        <circle cx="380" cy="350" r="10" fill="blue"/>
      </svg>"""))
    page.evaluate('''sessionStorage.setItem('radio-artwork', JSON.stringify({
      playlistId: 'PLRADIO', phase: 0, seed: 2,
    }))''')
    radio_ui.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
        session=radio_ui.ready, tracks=radio_ui.tracks)
    radio_ui.state = radio_ui.ready
    page.wait_for_function("Alpine.$data(document.querySelector('.radio-home')).waveLabel")
    # All three marks share a tiny part of a single slice. They should
    # color substantial stretches of the drawing on both sides.
    counts = page.locator('canvas.radio-wave-landscape').evaluate('''canvas => {
      const model = Alpine.$data(document.querySelector('.radio-home'));
      model.pauseArtworkMotion();
      model.drawWaves();
      const gl = canvas.getContext('webgl2'), w = Math.floor(canvas.width/5);
      const pixels = new Uint8Array(w * canvas.height * 4);
      return [0, canvas.width-w].map(x => {
        gl.readPixels(x, 0, w, canvas.height, gl.RGBA, gl.UNSIGNED_BYTE, pixels);
        const counts = [0,0,0];
        for (let i = 0; i < pixels.length; i += 4) {
          if (pixels[i+3] < 30) continue;
          for (let c = 0; c < 3; ++c)
            if (pixels[i+c] > Math.max(pixels[i+(c+1)%3], pixels[i+(c+2)%3]) + 90) counts[c]++;
        }
        return counts;
      });
    }''')
    assert all(min(side) > 1000 for side in counts), counts


def test_cover_center_surrounds_button_and_four_strips_reach_waves(page, radio_ui):
    page.set_viewport_size({'width': 1920, 'height': 985})
    page.evaluate('''sessionStorage.setItem('radio-artwork', JSON.stringify({
      playlistId: 'PLRADIO', phase: 0, seed: 284,
    }))''')
    page.route('**/radio-art/0.svg', lambda route: route.fulfill(content_type='image/svg+xml', body="""
      <svg xmlns="http://www.w3.org/2000/svg" width="400" height="400">
        <path fill="red" d="M0 0h400v100H0z"/>
        <path fill="lime" d="M0 100h400v100H0z"/>
        <path fill="blue" d="M0 200h400v100H0z"/>
        <path fill="yellow" d="M0 300h400v100H0z"/>
        <circle cx="200" cy="200" r="36" fill="white"/>
      </svg>"""))
    radio_ui.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
        session=radio_ui.ready, tracks=radio_ui.tracks)
    radio_ui.state = radio_ui.ready
    page.wait_for_function("Alpine.$data(document.querySelector('.radio-home')).waveLabel")
    result = page.locator('canvas.radio-wave-landscape').evaluate('''canvas => {
      const model = Alpine.$data(document.querySelector('.radio-home'));
      const {x,y,hole} = model.recordHub, gl = canvas.getContext('webgl2');
      model.drawWaves();
      const {width, height} = canvas, rgba = new Uint8Array(width * height * 4);
      gl.readPixels(0, 0, width, height, gl.RGBA, gl.UNSIGNED_BYTE, rgba);
      const ring = [-1,1].map(side => {
        const row = height - 1 - Math.round(y * devicePixelRatio);
        const i = 4 * (row * width + Math.round((x + side * (hole + 6)) * devicePixelRatio));
        return Math.min(rgba[i], rgba[i+1], rgba[i+2]);
      });
      const strips = [0,0,0,0];
      for (let i = 0; i < rgba.length; i += 4) {
        if (rgba[i+3] < 32 || Math.abs((i/4 % width) / devicePixelRatio - x) < 320) continue;
        const r = rgba[i], g = rgba[i+1], b = rgba[i+2];
        if (r > Math.max(g,b) + 115) strips[0]++;
        if (g > Math.max(r,b) + 115) strips[1]++;
        if (b > Math.max(r,g) + 115) strips[2]++;
        if (Math.min(r,g) > b + 115) strips[3]++;
      }
      return {ring, strips};
    }''')
    assert min(result['ring']) > 210, result
    assert min(result['strips']) > 100, result


def test_radio_waves_follow_the_playing_recording(page, radio_ui, request):
    page.set_viewport_size({'width': 1920, 'height': 1000})
    page.evaluate('''sessionStorage.setItem('radio-artwork', JSON.stringify({
      playlistId: 'PLRADIO', phase: 0, seed: 141748124,
    }))''')
    radio_ui.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
        session=radio_ui.ready, tracks=radio_ui.tracks)
    radio_ui.state = radio_ui.ready
    expect(page.locator('.radio-session')).to_be_visible(timeout=6000)
    radio_ui.observe(radio_ui.tracks[0])
    page.wait_for_function("""() => {
        const radio = Alpine.$data(document.querySelector('.radio-home'));
        return radio.artworkRunning && radio.currentEntry?.recordingId === 1;
    }""")
    page.evaluate("""() => {
        window.waves = () => {
            const model = Alpine.$data(document.querySelector('.radio-home'));
            const paths = Array.from({length: 14}, (_, i) => model.waveLine(i));
            const p = paths[7].points, ys = p.filter((_, i) => i % 2);
            let length = 0;
            for (let i = 2; i < p.length; i += 2) length += Math.hypot(p[i]-p[i-2], p[i+1]-p[i-1]);
            return {color: model.waveInk.hue, strength: .6 * model.waveInk.strength,
                length, count: paths.filter(p => p.opacity > .15).length,
                height: Math.max(...ys) - Math.min(...ys)};
        };
        window.hear = (id, values) => dispatchEvent(new CustomEvent('playback-levels', {detail: [{
            recording_id: id, play_id: 'first', bucket_count: 100,
            levels: values.map((rms, i) => [i, rms, Math.min(254, rms + 30)])
        }]}));
        // Advance only the artwork clock. Let Alpine paint the resulting
        // frame without waiting for a minute of playback.
        window.advanceWaves = ms => {
            const model = Alpine.$data(document.querySelector('.radio-home'));
            const raf = window.requestAnimationFrame;
            const draw = model.drawWaves;
            model.pauseArtworkMotion();
            let next;
            try {
                model.drawWaves = () => {};
                window.requestAnimationFrame = callback => { next = callback; return -1; };
                model.syncArtworkMotion();
                const start = performance.now();
                for (let t = 20; t <= ms; t += 20) next(start + t);
            } finally {
                model.pauseArtworkMotion();
                window.requestAnimationFrame = raf;
                model.drawWaves = draw;
                model.drawWaves();
                model.syncArtworkMotion();
            }
        };
    }""")
    output = Path(request.config.getoption('output'))
    original = page.evaluate('waves()')
    assert original['count'] == 14
    page.evaluate('hear(1, Array(10).fill(65))')
    page.evaluate('advanceWaves(20000)')
    page.wait_for_function('waves().count <= 10 && waves().strength < .55')
    quiet = page.evaluate('waves()')
    page.screenshot(path=output / 'radio-waves-quiet.png')
    # Compare dynamics within the same figure. A recording change also
    # picks a new topology whose natural bounds and fold count can differ.
    page.evaluate('hear(1, [205, 223, 199, 148, 171, 229, 208, 238, 173, 225])')
    page.evaluate('advanceWaves(42000)')
    page.wait_for_function('waves().count >= 12 && waves().strength > .64')
    loud = page.evaluate('waves()')
    assert loud['color'] != quiet['color']
    page.wait_for_function('waves().length > 2 * document.querySelector(".radio-engraving").clientWidth')
    # Inspect actual rendered geometry. A wave whose height alone changes
    # can still be a single gentle pass from left to right.
    turns = page.evaluate("""() => {
        const model = Alpine.$data(document.querySelector('.radio-home'));
        const points = model.waveLine(7).points;
        const turns = [];
        for (let i = 2; i < points.length - 2; i += 2) {
            if ((points[i] - points[i-2]) * (points[i+2] - points[i]) < 0)
                turns.push(points[i]);
        }
        return turns;
    }""")
    assert len(turns) >= 16
    assert loud['height'] > quiet['height']
    page.screenshot(path=output / 'radio-waves-loud.png')
    # The mesh spans the window and remains visible through the sidebar.
    field = page.locator('.radio-space-field canvas')
    expect(field).to_be_visible()
    edges = field.bounding_box()
    sidebar = page.locator('.topbar').bounding_box()['width']
    assert edges == pytest.approx(dict(x=0, y=0, width=1920, height=1000), abs=1)
    assert page.evaluate("""() => getComputedStyle(document.querySelector('.topbar')).backgroundColor ===
        getComputedStyle(document.querySelector('.radio-playlist')).backgroundColor""")
    table = page.locator('.radio-playlist').bounding_box()
    # Read the actual WebGL framebuffer independently of the CSS halo.
    painted = field.evaluate("""canvas => {
        const model = Alpine.$data(document.querySelector('.radio-home'));
        const gl = canvas.getContext('webgl2');
        model.drawWaves();
        const {width, height} = canvas;
        const rgba = new Uint8Array(4 * width * height);
        gl.readPixels(0, 0, width, height, gl.RGBA, gl.UNSIGNED_BYTE, rgba);
        const hub = model.recordHub;
        const counts = {left:0, right:0, vinyl:0};
        for (let i = 0; i < width * height; i++) {
            const alpha = rgba[4*i+3];
            if (alpha < 12) continue;
            const x = (i % width) / devicePixelRatio;
            const y = (height - 1 - Math.floor(i / width)) / devicePixelRatio;
            const radius = Math.hypot(x - hub.x, y - hub.y) / hub.radius;
            if (radius < 1 && alpha === 255) counts.vinyl++;
            // Look for illuminated faces above the unlit coverage of the
            // broadest strip, well away from the disc and its halo.
            if (alpha > 98 && x < model.waveFrame.width * .2) counts.left++;
            if (alpha > 98 && x > model.waveFrame.width * .8) counts.right++;
        }
        return {...counts, depth: gl.getContextAttributes().depth, error: gl.getError()};
    }""")
    assert painted['depth'] and painted['error'] == 0
    assert all(painted[part] > 100 for part in ('left', 'right', 'vinyl')), painted
    shown = Image.open(BytesIO(page.screenshot(scale='css')))
    field.evaluate("copy => copy.style.visibility = 'hidden'")
    hidden = Image.open(BytesIO(page.screenshot(scale='css')))
    field.evaluate("copy => copy.style.visibility = ''")
    changed = ImageChops.difference(shown, hidden)
    for left, right in [(0, sidebar), (sidebar, table['x']), (table['x'] + table['width'], 1920)]:
        assert changed.crop((left + 20, 0, right - 20, 1000)).getbbox()

    radio_ui.observe(radio_ui.tracks[1])
    page.wait_for_function("Alpine.$data(document.querySelector('.radio-home')).currentEntry?.recordingId === 2")
    page.evaluate('hear(2, Array(10).fill(65))')
    page.evaluate('advanceWaves(20000)')
    page.wait_for_function('waves().count <= 10 && waves().strength < .55')
    assert page.evaluate("""() => {
      const m = Alpine.$data(document.querySelector('.radio-home'));
      m.pauseArtworkMotion();
      const saved = JSON.parse(sessionStorage.getItem('radio-artwork'));
      return saved.figureTrack === 2 && saved.figureSeed % saved.families !== saved.seed % saved.families;
    }""")


def test_background_rings_open_into_independent_arcs(page, radio_ui):
    page.set_viewport_size({'width': 1920, 'height': 1000})
    page.evaluate('''sessionStorage.setItem('radio-artwork', JSON.stringify({
      playlistId: 'PLRADIO', phase: 0, seed: 144,
    }))''')
    radio_ui.playlist = web_templates().get_template('_partials/radio_playlist.html').render(
        session=radio_ui.ready, tracks=radio_ui.tracks)
    radio_ui.state = radio_ui.ready
    page.wait_for_function("Alpine.$data(document.querySelector('.radio-home')).waveLabel")
    views = []
    for elapsed in (0, 60, 162):
        spread = page.evaluate('''elapsed => {
          const m = Alpine.$data(document.querySelector('.radio-home'));
          m.pauseArtworkMotion();
          if (elapsed === 0) {
            m.artworkPhase = 0;
            for(let i = 0; i < 14; i++) m.waveLine(i);
          }
          for (let t = Math.floor(m.artworkPhase*360/Math.PI)+1; t <= elapsed; t++) {
            m.artworkPhase = t*Math.PI/360;
            for(let i = 0; i < 14; i++) m.waveLine(i);
            void m.recordEchoes;
          }
          m.drawWaves();
          const {width,height} = m.waveFrame;
          const p = m.waveLine(11).points;
          const radii = Array.from({length:512}, (_,k) => Math.hypot(p[2*k]-width/2,p[2*k+1]-height/2));
          return Math.max(...radii)-Math.min(...radii);
        }''', elapsed)
        if elapsed == 0:
            assert spread < .01
        else:
            assert spread > 50
        view = Image.open(BytesIO(page.screenshot(scale='css'))).convert('RGB')
        views.append(view)
    table = page.locator('.radio-playlist').bounding_box()
    edge = (int(table['x'] + table['width']), 100, 1920, 950)
    for before, after in zip(views, views[1:]):
        diff = ImageChops.difference(before.crop(edge), after.crop(edge)).convert('L')
        assert sum(diff.histogram()[10:]) > 5000


def test_two_minute_landscapes_render_different_folds(page, radio_ui, tmp_path):
    templates = web_templates()
    radio_ui.playlist = templates.get_template('_partials/radio_playlist.html').render(
        session=radio_ui.ready, tracks=radio_ui.tracks)
    radio_ui.state = radio_ui.ready
    expect(page.locator('.radio-session')).to_be_visible(timeout=6000)
    expect(page.locator('.radio-record-cover')).to_have_attribute('data-loaded', radio_ui.tracks[0]['thumbnail'])
    shapes = []
    for seed in (284, 2654435761, 1013904226, 3668339987):
        page.evaluate('''seed => {
          const model = Alpine.$data(document.querySelector('.radio-home'));
          model.pauseArtworkMotion();
          sessionStorage.setItem('radio-artwork', JSON.stringify({
            playlistId: 'PLRADIO', phase: Math.PI / 3, seed,
          }));
          model.artworkPlaylistId = null;
          model.syncArtworkSession();
        }''', seed)
        page.evaluate('''() => new Promise(resolve =>
          requestAnimationFrame(() => requestAnimationFrame(() => resolve())))''')
        paths = page.evaluate('''() => Array.from({length:14}, (_,i) => {
          const p = Alpine.$data(document.querySelector('.radio-home')).waveLine(i).points;
          const x = p.filter((_,j) => !(j%2)), y = p.filter((_,j) => j%2);
          return {d: Array.from(p), width: Math.max(...x)-Math.min(...x), height: Math.max(...y)-Math.min(...y)};
        })''')
        available_width = page.locator('.radio-engraving').bounding_box()['width']
        xs = [x for path in paths for x in path['d'][::2]]
        assert max(xs) - min(xs) >= available_width
        assert all(path['width'] > 10 and path['height'] > 10 for path in paths)
        shapes.append([tuple(path['d']) for path in paths])
        page.locator('.radio-session').screenshot(path=tmp_path / f'radio-two-minutes-{seed}.png')
    assert len({tuple(shape) for shape in shapes}) == 4


@pytest.mark.parametrize('width,height', [(1440, 1000)])
def test_radio_starts_with_seeded_folds(page, radio_ui, width, height):
    page.set_viewport_size({'width': width, 'height': height})
    page.emulate_media(reduced_motion='reduce')
    page.evaluate('''sessionStorage.setItem('radio-artwork', JSON.stringify({
      playlistId: 'PLRADIO', phase: 0, seed: 284,
    }))''')
    templates = web_templates()
    radio_ui.playlist = templates.get_template('_partials/radio_playlist.html').render(
        session=radio_ui.ready, tracks=radio_ui.tracks)
    radio_ui.state = radio_ui.ready
    expect(page.locator('.radio-session')).to_be_visible(timeout=6000)
    rendered_snapshot = '''() => {
      const model = Alpine.$data(document.querySelector('.radio-home'));
      return {phase: model.artworkPhase, copies: model.recordEchoes,
        width: model.waveFrame.width, height: model.waveFrame.height};
    }'''
    page.wait_for_function("Alpine.$data(document.querySelector('.radio-home')).waveLabel")
    real_start = page.evaluate(rendered_snapshot)
    page.wait_for_function('''before => {
      const model = Alpine.$data(document.querySelector('.radio-home'));
      return model.recordEchoes.some((body, i) => {
        const old = before.copies[i];
        return body.opacity > .1 && Math.hypot(body.x-old.x, body.y-old.y)>2;
      });
    }''', arg=real_start, timeout=8000)
    # Count the folds of the known starting seed. The next track may pick
    # even a simple circle, and rewinding its clock would skip the morph.
    start = page.evaluate('''() => {
      const model = Alpine.$data(document.querySelector('.radio-home'));
      const p = model.waveLine(7).points;
      let turns = 0;
      for (let i = 2; i < p.length - 2; i += 2) {
        if ((p[i] - p[i-2]) * (p[i+2] - p[i]) < 0) turns++;
      }
      return {turns, phase: model.artworkPhase, points: Array.from(p)};
    }''')
    assert start['turns'] > 10
    # Exercise an ordinary status/playlist replacement and a playing-track
    # change; neither may restart the session's motion or freeze its bindings.
    radio_ui.state = {**radio_ui.ready, 'position': 1, 'history_count': 2}
    radio_ui.playlist = templates.get_template('_partials/radio_playlist.html').render(
        session=radio_ui.state, tracks=radio_ui.tracks)
    with page.expect_response('**/radio/playlist', timeout=8000):
        pass
    page.evaluate('''video => window.dispatchEvent(new CustomEvent('bridge-status', {detail: {
      connected: true, now_playing: {video_id: video, playlist_ytm_id: 'PLRADIO'}
    }}))''', radio_ui.tracks[1]['video_id'])
    expect(page.locator('.radio-record-cover')).to_have_attribute('href', radio_ui.tracks[1]['thumbnail'])
    expect(page.locator('.radio-record-cover')).to_have_attribute('data-loaded', radio_ui.tracks[1]['thumbnail'])
    after_poll = page.evaluate(rendered_snapshot)
    assert after_poll['phase'] > real_start['phase']
    displacement, limit = page.evaluate('''start => {
      const model = Alpine.$data(document.querySelector('.radio-home'));
      const p = model.waveLine(7).points;
      const seconds = (model.artworkPhase - start.phase)*720/(2*Math.PI);
      return [Math.max(...p.map((v,i) => Math.abs(v-start.points[i]))),
              seconds * model.waveFrame.width * .00325 + .001];
    }''', start)
    assert 0 < displacement <= limit
    page.clock.install()

    def advance_listening_time(milliseconds):
        # Real wall-clock motion and poll continuity are checked above; the
        # separate motion test checks elapsed-time integration. Jump the long
        # listening timeline here, then render a frame to inspect its geometry.
        page.evaluate('''ms => {
          Alpine.$data(document.querySelector('.radio-home')).artworkPhase += ms * Math.PI * 2 / 720000;
        }''', milliseconds)
        page.clock.run_for(16)

    before = page.evaluate(rendered_snapshot)
    advance_listening_time(30_000)
    after = page.evaluate(rendered_snapshot)
    assert len(after['copies']) == len(before['copies'])
    assert any(abs(copy['x'] - initial['x']) + abs(copy['y'] - initial['y']) > 1
               for copy, initial in zip(after['copies'], before['copies']))
    for copy in (copy for copy in after['copies'] if copy['opacity'] > .005):
        assert 0 <= copy['x'] - copy['r'] < copy['x'] + copy['r'] <= after['width']
        assert 0 <= copy['y'] - copy['r'] < copy['y'] + copy['r'] <= after['height']
    counts = set()
    for step in range(24):
        advance_listening_time(5000)
        snapshot = page.evaluate(rendered_snapshot)
        counts.add(sum(copy['opacity'] > .05 for copy in snapshot['copies']))
    assert len(counts) > 1 and min(counts) > 0
