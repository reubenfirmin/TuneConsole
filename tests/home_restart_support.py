"""Real served asset updates and local audio for isolated restart checks."""
import io
from pathlib import Path
import shutil
import wave

import pytest


@pytest.fixture
def home_asset_builds(tmp_path, monkeypatch):
    from yt_playlist.web import app as webapp

    original = Path(webapp.__file__).parent
    web = tmp_path / 'web'
    static = web / 'static'
    web.mkdir()
    shutil.copytree(original / 'static', static)
    (web / 'templates').symlink_to(original / 'templates', target_is_directory=True)
    sources = {name: (original / 'static' / name).read_text()
               for name in ('home.js', 'radio.js')}
    stylesheet = (static / 'app-styles.css').read_text()
    def publish(build):
        (static / 'app-styles.css').write_text(
            stylesheet + f'\n:root {{ --home-asset-build: {build}; }}\n')
        for name, source in sources.items():
            label = name.removesuffix('.js')
            if name == 'radio.js':
                source = source.replace('function radioHome(initial = {}) {',
                                        'function radioHome(initial = {}) {\n'
                                        f'  window.radioBuildOpened = {build!r};', 1)
                assert source != sources[name]
            (static / name).write_text(source + '\n'
                                      f'window.{label}BuildLoaded = {build!r};\n'
                                      f'window.{label}BuildLoads = (window.{label}BuildLoads || 0) + 1;\n')

    publish('old')
    monkeypatch.setattr(webapp, '__file__', str(web / 'app.py'))
    return publish


def start_local_audio(page):
    """Play an actual silent WAV, entirely within the private test browser."""
    data = io.BytesIO()
    with wave.open(data, 'wb') as audio:
        audio.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        audio.writeframes(b'\0\0' * 8000 * 120)
    page.route('**/local-audio/1891', lambda route: route.fulfill(
        body=data.getvalue(), content_type='audio/wav'))
    page.route('**/bridge/status', lambda route: route.fulfill(json={'connected': False}))
    page.route('**/bridge/track-end', lambda route: route.fulfill(json={'connected': False}))
    page.route('**/commands/local-playback', lambda route: route.fulfill(json={'ok': True}))
    # These checks start a standalone local song, not an On Air handoff. The
    # lightweight Home fixture intentionally omits the radio command router.
    page.route('**/radio/status', lambda route: route.fulfill(json={'active': False}), times=1)
    console = []
    page.on('console', lambda message: console.append(message.text))
    result = page.evaluate('''async () => {
      await window.playbackController.play([{source: 'local', mediaUrl: '/local-audio/1891',
        title: 'Current song', artist: 'Current artist'}], 0, message => { throw new Error(message); });
      window.originalDocument = document;
      window.originalController = window.playbackController;
      window.originalAudio = document.querySelector('body > audio');
      if (!originalAudio) return {state: playbackController.state()};
      window.originalAudioTime = originalAudio.currentTime;
      window.audioInterruptions = [];
      for (const name of ['pause', 'emptied'])
        originalAudio.addEventListener(name, () => audioInterruptions.push(name));
      return {audio: true};
    }''')
    assert result.get('audio'), (result, console)
    page.wait_for_function('originalAudio && !originalAudio.paused && originalAudio.currentTime > originalAudioTime')


def assert_local_audio_continues(page):
    assert page.evaluate('''() => document === originalDocument
      && window.playbackController === originalController
      && document.querySelector('body > audio') === originalAudio
      && !originalAudio.paused && originalAudio.currentTime > originalAudioTime
      && audioInterruptions.length === 0
      && playbackController.state().entry.source === 'local'
      && !playbackController.state().paused''')
