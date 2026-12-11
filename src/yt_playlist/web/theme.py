"""Theme lookups for server-rendered colour.

Genre-family colour tokens (`family_hue`, `genre_tint`) live in `util.genre_theme`, a neutral
module, and are re-exported here: both web presenters and detached `rec/` modules need them, and
lower business code must not import its web consumer.
"""

from yt_playlist.util.genre_theme import family_hue, genre_tint  # noqa: F401 (re-exported)
