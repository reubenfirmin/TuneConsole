import functools
import math
import re
import unicodedata
from rapidfuzz import fuzz

_FEAT_RE = re.compile(r"\((?:feat|ft|with)\.?[^)]*\)|\[(?:feat|ft|with)\.?[^\]]*\]", re.I)
_VIDEO_NOISE_RE = re.compile(
    r"[\(\[]\s*(?:official\s+)?(?:music\s+video|lyric\s+video|video|audio|visualizer|lyrics)\s*[\)\]]"
    r"|[\(\[]\s*(?:hd|hq|4k)\s*[\)\]]", re.I)
_PAREN_NOISE_RE = re.compile(
    r"[\(\[][^)\]]*\b(remaster(?:ed)?|remix|radio edit|explicit|clean|deluxe|"
    r"bonus|live|mono|stereo|version|edit|anniversary)\b[^)\]]*[\)\]]", re.I)
_PUNCT_RE = re.compile(r"[^\w\s]|_", re.UNICODE)
_WS_RE = re.compile(r"\s+")

def normalize(s: str) -> str:
    if not s:
        return ""
    # Fold accented Latin to ASCII (café -> cafe). For an all-non-Latin string (Cyrillic, CJK,
    # Greek, emoji) the ASCII fold is empty. Keep the original there so distinct songs keep
    # distinct identity_keys instead of every one collapsing to "" (and the key to "|").
    ascii_s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")
    s = ascii_s if ascii_s.strip() else s
    s = s.lower()
    s = _FEAT_RE.sub(" ", s)
    s = _PAREN_NOISE_RE.sub(" ", s)
    s = _PUNCT_RE.sub(" ", s)
    s = _WS_RE.sub(" ", s).strip()
    return s

def identity_key(title: str, artist: str) -> str:
    return f"{normalize(title)}|{normalize(artist)}"


_ARTIST_DISAMBIGUATION_RE = re.compile(r"\s+\(\d+\)")


def artist_key(artist: str) -> str:
    """Matching key for an artist credit/name, e.g. for cross-provider or ledger lookup.

    Strips a trailing Discogs-style disambiguation suffix ("Automatic (4)") before the
    normal fold; a plain artist name has nothing to strip."""
    return normalize(_ARTIST_DISAMBIGUATION_RE.sub("", artist or ""))


def recording_title(title: str) -> str:
    """Matching evidence that retains live, remix, edit, and version qualifiers.

    A remaster or YouTube upload-format tag (Official Video / Official Audio / Lyric Video)
    can describe the same performance; its mastering measurements still belong to
    provider/item evidence. Search normalization is deliberately broader than this check.
    """
    title = _VIDEO_NOISE_RE.sub(" ", title or "")
    title = re.sub(r"[\(\[]\s*(?:\d{4}\s+)?remaster(?:ed)?(?:\s+\d{4})?\s*[\)\]]", " ", title, flags=re.I)
    folded = unicodedata.normalize("NFKD", title).casefold()
    folded = "".join(c for c in folded if not unicodedata.combining(c))
    return _WS_RE.sub(" ", _PUNCT_RE.sub(" ", folded)).strip()


def lookup_title(title: str, *, strip_feat: bool = False) -> str:
    """Clean YouTube upload-format noise (and optionally feat. credits) for provider search queries."""
    cleaned = _VIDEO_NOISE_RE.sub(" ", title or "")
    if strip_feat:
        cleaned = _FEAT_RE.sub(" ", cleaned)
    return _WS_RE.sub(" ", cleaned).strip()


def split_artists(artist: str) -> list[str]:
    """Split comma-joined multi-artist credits into individual non-empty artist names."""
    parts = [part.strip() for part in (artist or "").split(",") if part.strip()]
    return parts if len(parts) > 1 else ([artist.strip()] if (artist or "").strip() else [])


def primary_artist(artist: str) -> str:
    """Return the lead artist name from a comma-joined credit string."""
    parts = split_artists(artist)
    return parts[0] if parts else ""


def artist_matches(wanted: str, candidates) -> bool:
    """Match an artist string against candidate credit names, supporting comma- and ampersand-joined credits."""
    norm_wanted = normalize(wanted)
    if not norm_wanted:
        return False
    norm_candidates = {normalize(name) for name in candidates if normalize(name)}
    if norm_wanted in norm_candidates:
        return True
    parts = [normalize(part) for part in split_artists(wanted)]
    parts = [part for part in parts if part]
    if len(parts) > 1:
        # Primary artist must match one of the candidate credits (either directly or as a combined credit).
        if parts[0] in norm_candidates:
            return True
        combined = " ".join(parts)
        if combined in norm_candidates:
            return True
    if "&" in wanted:
        ampersand_parts = [
            normalize(part)
            for segment in split_artists(wanted)
            for part in re.split(r"\s*&\s*", segment)
            if normalize(part)
        ]
        if len(ampersand_parts) > 1 and all(part in norm_candidates for part in ampersand_parts):
            return True
    return False


def recording_duration_matches(expected, candidate):
    """Use positive durations as supporting evidence for a recording match."""
    def seconds(value):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if number > 0 and math.isfinite(number) else None

    expected, candidate = seconds(expected), seconds(candidate)
    return not expected or not candidate or abs(expected - candidate) <= max(3, expected * .02)


def is_remix(title: str) -> bool:
    """A credited mix or rework can change genre independently of its original artist."""
    title = title or ""
    return bool(re.search(r"\b(?:remix(?:ed)?|rework(?:ed)?)\b", title, re.I)
                or re.search(r"[\(\[][^\)\]]*\b(?:mix|mixed)\b", title, re.I)
                or re.search(r"\s[-–—]\s.*\b(?:mix|mixed)\b", title, re.I)
                or re.search(r"\bmix\s*$", title, re.I))


# Each keystroke reads current rows. Reuse only the normalization of identical text.
@functools.lru_cache(maxsize=65536)
def search_squash(s: str) -> str:
    """Punctuation/space/accent-insensitive key for substring search: 'L.S.D.' -> 'lsd',
    'Café del Mar' -> 'cafedelmar'. Builds on normalize() (accent fold, feat/remaster noise removed,
    punctuation -> space) and then drops the spaces, so a query typed WITHOUT the punctuation still
    matches (#48: typing 'LSD' should find the track titled 'L.S.D.'). Registered as the SQLite
    `searchnorm()` function so it can be applied column-side in seed lookup."""
    return normalize(s).replace(" ", "")

def fuzzy_ratio(a: str, b: str) -> float:
    return fuzz.token_sort_ratio(a, b) / 100.0

def track_artist(track: dict) -> str:
    artists = track.get("artists") or []
    return ", ".join(a['name'] for a in artists if isinstance(a,dict) and a.get('name'))

def track_album(track: dict):
    alb = track.get("album")
    return alb.get("name") if isinstance(alb, dict) else None


@functools.lru_cache(maxsize=16384)
def candidate_name(value):
    """Nominate spelling variants for investigation; this is not identity proof."""
    return artist_key(value or '').replace(' ', '')
