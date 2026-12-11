"""Load the replay adapter's queries independently of its frozen product runtime."""
from pathlib import Path
from runpy import run_path
from types import SimpleNamespace

from ..support.external_experiment import ROOT, digest


_REPOS = ROOT / 'src/yt_playlist/repos'
SOURCES = (Path(__file__), _REPOS / 'research_audio.py', _REPOS / 'research_replay.py')


def source_hashes():
    return {str(path.relative_to(ROOT)): digest(path) for path in SOURCES}


# The adapter can operate against product snapshots that predate these modules.
# Load only the standalone query sources, without changing yt_playlist imports.
audio = SimpleNamespace(**run_path(str(SOURCES[1])))
replay = SimpleNamespace(**run_path(str(SOURCES[2])))
