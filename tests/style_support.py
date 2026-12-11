"""Read application styles, optionally limiting source checks to one section."""
from pathlib import Path
import re


STYLESHEET = Path(__file__).resolve().parents[1] / 'src/yt_playlist/web/static/app-styles.css'


def styles(section=None):
    source = STYLESHEET.read_text()
    if section is None:
        return source
    sections = re.split(r'^/\* Section: ([a-z-]+) \*/\n', source, flags=re.M)
    return dict(zip(sections[1::2], sections[2::2]))[section]
