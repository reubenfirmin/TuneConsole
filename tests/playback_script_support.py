"""Load the split playback controller scripts in app-shell bundle order."""
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parents[1] / 'src/yt_playlist/web/static'
PLAYBACK_CONTROLLER_FILES = (
    'playback-sources.js',
    'playback-storage.js',
    'playback-radio.js',
    'playback-controller.js',
)
PLAYBACK_CONTROLLER_PATHS = tuple(STATIC_DIR / name for name in PLAYBACK_CONTROLLER_FILES)


def playback_controller_source() -> str:
    return '\n;\n'.join(path.read_text(encoding='utf-8') for path in PLAYBACK_CONTROLLER_PATHS)


def load_playback_controller(page, *, use_path: bool = False):
    for path in PLAYBACK_CONTROLLER_PATHS:
        if use_path:
            page.add_script_tag(path=path)
        else:
            page.add_script_tag(content=path.read_text(encoding='utf-8'))
