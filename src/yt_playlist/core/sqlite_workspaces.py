"""Load the empty work databases produced by the schema compiler."""
from base64 import b85decode
from contextlib import closing, contextmanager
from functools import cache
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import zlib

from yt_playlist.repos.sqlite_lifecycle import configure_workspace


_ARTIFACT = Path(__file__).with_name('migrations') / 'workspaces.json'


@cache
def image(name):
    compiled = json.loads(_ARTIFACT.read_bytes())
    return zlib.decompress(b85decode(compiled[name]))


@contextmanager
def open_workspace(name):
    with TemporaryDirectory(prefix=f'tuneconsole-{name.replace("_", "-")}-') as root:
        path = Path(root) / 'work.db'
        path.write_bytes(image(name))
        with closing(sqlite3.connect(path)) as conn:
            configure_workspace(conn)
            yield conn
