"""Explicit recording-version labels, without erasing composition qualifiers."""
from functools import lru_cache
import re


VERSION_LABEL = re.compile(r'(?i)^(?:mixed|unmixed|live|acoustic|instrumental)\b|\b(?:mix|remix|edit|version|remaster(?:ed)?)\b')
TITLE_QUALIFIER = re.compile(r'[\[(]([^()\[\]]+)[\])]')
PART_LABEL = re.compile(r'(?i)\b(?:medley|excerpt|snippet|part\s+(?:\d+|[ivx]+))\b')
VERSION_YEAR = re.compile(r"\s+['’]\d{2}$")


@lru_cache(maxsize=32768)
def song_title(title):
    """Return the exact underlying title and whether a version was labelled.

    Punctuation, named parts and other qualifiers can distinguish compositions.
    This deliberately does not use the fuzzy search normalizer.
    """
    version = False

    def qualifier(match):
        nonlocal version
        if VERSION_LABEL.search(match.group(1)) and not PART_LABEL.search(match.group(1)):
            version = True
            return ''
        return match.group(0)

    title = TITLE_QUALIFIER.sub(qualifier, title)
    parts = re.split(r'\s+[-–—]\s+', title)
    if len(parts) > 1 and VERSION_LABEL.search(parts[-1]) and not PART_LABEL.search(parts[-1]):
        version = True
        title = ' - '.join(parts[:-1])
    return ' '.join(title.split()).casefold(), version


@lru_cache(maxsize=32768)
def song_family(title):
    """Widen candidate discovery for dated versions, without accepting links.

    This is not composition proof. Keep song_title exact; linking a dated title
    to its undated peer additionally requires both videos' attributed writers
    and the same complete, provider-backed performing credit.
    """
    underlying, _ = song_title(title)
    return VERSION_YEAR.sub('', underlying)
