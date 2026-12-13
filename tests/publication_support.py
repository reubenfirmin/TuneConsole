"""Controlled list fixtures and historical migration values."""
from dataclasses import dataclass
from hashlib import sha256
from yt_playlist.repos import recommendation_outputs as outputs, individual_rankings
from yt_playlist.repos.track_sources import save_to_library

@dataclass(frozen=True)
class Candidate:
    recording_id: int
    score: float | None = None
    intensity_band: int | None = None
    genre_key: str | None = None
    reason: str | None = None
    lane: str | None = None


@dataclass(frozen=True)
class UnresolvedCandidate:
    raw_key: str
    score: float | None = None
    intensity_band: int | None = None
    genre_key: str | None = None
    original: dict | None = None


@dataclass(frozen=True)
class Pool:
    pool_key: str
    input_fingerprint: str
    purpose: str
    candidates: tuple[Candidate | UnresolvedCandidate, ...]
    content_digest: str


@dataclass(frozen=True)
class Slot:
    surface: str
    mode_key: str
    purpose: str
    pool: Pool


@dataclass(frozen=True)
class Output:
    surface: str
    chunk_key: str
    encoded: bytes
    expires_at: float | None = None


@dataclass(frozen=True)
class Framing:
    presence: int = 0
    comfort_pool: int | None = None
    year_low: int | None = None
    year_high: int | None = None
    full_pools: bool | None = None
    unmodeled: bool | None = None
    musical_generation: str | None = None
    radio_generation: str | None = None
    radio_space: str | None = None
    intensity_version: int | None = None
    radio_profile_version: str | None = None
    vibe_version: str | None = None
    vibe_profile_version: str | None = None


@dataclass(frozen=True)
class Plan:
    external_key: str
    input_revision: int | None
    created_at: float | None
    slots: tuple[Slot, ...] = ()
    outputs: tuple[Output, ...] = ()
    framing: Framing | None = None



def prepare(lane, fingerprint, purpose, candidates):
    rows = tuple(candidates)
    return Pool(lane, fingerprint, purpose, rows, sha256(repr(rows).encode()).hexdigest())


def _subjects(store, count):
    """Seed catalog membership in one transaction for publication contracts.

    These tests own candidate staging, cutover and retirement. Artist-credit
    observation and catalog ingestion have separate owners; neither is needed
    to construct their existing playable subjects.
    """
    existing = dict(store.conn.execute(
        "SELECT identity_key,id FROM recordings WHERE identity_key LIKE 'staged-%'"))
    first_recording = store.conn.execute('SELECT coalesce(max(id),0)+1 FROM recordings').fetchone()[0]
    first_entry = store.conn.execute('SELECT coalesce(max(id),0)+1 FROM track_sources').fetchone()[0]
    missing = [n for n in range(count) if f'staged-{n}' not in existing]
    rows = [(first_recording + offset, first_entry + offset, f'staged-{n}',
             f'staged-video-{n}', f'Café {n}', f'Artist {n}') for offset, n in enumerate(missing)]
    with store.conn:
        store.conn.executemany('INSERT INTO recordings(id,identity_key,title,artist) VALUES (?,?,?,?)',
            [(rid, key, title, artist) for rid, _, key, _, title, artist in rows])
        columns = 'video_id,recording_id,title,artist,orig_title,orig_artist,source_type'
        sources = [(video, rid, title, artist, title, artist, 'youtube') for rid, _, _, video, title, artist in rows]
        store.conn.executemany(f'INSERT INTO track_sources(id,{columns}) VALUES (?,?,?,?,?,?,?,?)',
            [(row[1], *source) for row, source in zip(rows, sources)])
        from yt_playlist.repos import source_metadata
        source_metadata.refresh_entries(store.conn, [entry for _, entry, _, _, _, _ in rows])
        save_to_library(store.conn, (entry for _, entry, _, _, _, _ in rows), None, origin='fixture')
    existing.update((key, rid) for rid, _, key, _, _, _ in rows)
    return [Candidate(existing[f'staged-{n}'], n / max(count, 1)) for n in range(count)]


def plan(store, key, *, count=2, value=None):
    subjects = _subjects(store, count)
    pool = prepare('fixture', 'a' * 64, 'card', subjects)
    body = {'title': key} if value is None else value
    return Plan(key, 1, 10,
        (Slot('home', 'all', 'wheelhouse', pool),
         Slot('fresh', 'all', 'fresh', pool)),
        (Output('home', 'fixture', outputs.encode('home', 'fixture', body)),),
        Framing(presence=1))


def ranked_plan(store, key='one'):
    pool = prepare('wheelhouse', 'a' * 64, 'card', [Candidate(1, .9), Candidate(2, .7)])
    return Plan(key, 1, 10, (Slot('home', 'all', 'wheelhouse', pool),))


def publish(store, prepared):
    with store.conn.atomic():
        for surface in {slot.surface for slot in prepared.slots}:
            for identity, in store.conn.execute('SELECT id FROM recommendation_pools WHERE surface=?', (surface,)).fetchall():
                individual_rankings.remove(store.conn, identity)
        for slot in prepared.slots:
            pool = individual_rankings.ensure(store.conn, slot.surface, slot.mode_key, slot.purpose)
            store.conn.executemany("""INSERT INTO recommendation_candidates
                (pool_id,recording_id,order_key,score,intensity_band,genre_key) VALUES (?,?,?,?,?,?)""",
                ((pool, item.recording_id, rank, item.score, item.intensity_band, item.genre_key)
                 for rank, item in enumerate(slot.pool.candidates)))
            store.conn.execute('UPDATE recommendation_pools SET eligible_count=? WHERE id=?',
                               (len(slot.pool.candidates), pool))
    return pool
