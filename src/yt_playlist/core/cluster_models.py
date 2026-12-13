"""Detached value types for cluster seed lookup and track relationships."""
from dataclasses import dataclass

MAX_EVIDENCE_PLAYLIST = 120


@dataclass(frozen=True)
class PlaylistNeighbor:
    playlist_id: int
    artist: str


@dataclass(frozen=True)
class AlbumNeighbor:
    title: str
    artist: str


@dataclass(frozen=True)
class ConnectionEvidence:
    artist: str = ""
    genre: str = ""
    year: str = ""
    same_artist: str | None = None
    playlists: tuple[PlaylistNeighbor, ...] = ()
    album: AlbumNeighbor | None = None
    same_day: bool = False
    path_genres: tuple[str, ...] = ()
    path_years: tuple[str, ...] = ()
    family: str | None = None
    path_families: tuple[str, ...] | None = None


@dataclass(frozen=True)
class SeedGroup:
    name: str
    count: int
    keys: tuple[str, ...]


@dataclass(frozen=True)
class SeedSong:
    title: str
    artist: str
    key: str


@dataclass(frozen=True)
class SeedMatches:
    artists: tuple[SeedGroup, ...] = ()
    playlists: tuple[SeedGroup, ...] = ()
    songs: tuple[SeedSong, ...] = ()
