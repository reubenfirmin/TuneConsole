"""Decompose the established mode-bundle message into explicit ranked slots.

This boundary accepts one privately calculated or legacy bundle. Catalog fields
are resolved by canonical recording ownership. Only generated explanations and
unresolved historical rows enter bounded opaque output chunks.
"""
import hashlib
from dataclasses import replace

from yt_playlist.core import recommendation_outputs as outputs, recommendation_pools as pools
from yt_playlist.core import artist_policy
from yt_playlist.core.activity import check_cancellable_work
from yt_playlist.core.evidence_ledger import canonical
from . import recommendation_plan as publication

LANES = frozenset({'wheelhouse', 'explore', 'comfort', 'fresh', 'temporal'})
ITEM_FIELDS = frozenset({'key', 'video_id', 'local_id', 'title', 'artist', 'album', 'thumbnail', 'plays', 'reason',
                        'lane', 'genre', 'year', 'score', 'musical', 'artist_ids'})
EXPLANATION_BYTES = 64 * 1024
REUSE_GENERATIONS = 4


def _object(value, label):
    if not isinstance(value, dict):
        raise ValueError(f'{label} must be an object')
    return value


def _keys(value, allowed, label):
    _object(value, label)
    if value.keys() - allowed:
        raise ValueError(f'Unsupported {label} fields: ' + ', '.join(sorted(value.keys() - allowed)))


def _candidate(value):
    _keys(value, ITEM_FIELDS, 'candidate')
    # Current performing identities travel with detached ranking inputs. They
    # remain owned by entry_artists and are resolved again when pools are read.
    identities = value.get('artist_ids', [])
    if (not isinstance(identities, list) or len(identities) > 128
            or any(not isinstance(identity, str)
                   or (number := artist_policy.reference_id(identity)) is None or number <= 0
                   or artist_policy.token(number) != identity for identity in identities)):
        raise ValueError('Invalid candidate performing identities')


def _framing(bundle):
    meta = _object(bundle.get('_meta', {}), 'Bundle metadata')
    radio = _object(bundle.get('_radio', {}), 'Radio catalog')
    intensity = _object(radio.get('intensity', {}), 'Radio intensity index')
    vibes = _object(bundle.get('_vibes', {}), 'Vibe pools')
    _keys(radio, {'generation', 'space', 'members', 'scores', 'intensity'}, 'radio catalog')
    _keys(intensity, {'version', 'profile_version', 'clusters'}, 'radio intensity index')
    _keys(vibes, {'version', 'profile_version', 'pools', 'genres'}, 'vibe pools')
    fields = [(meta, 'comfort_pool'), (meta, 'year_cuts'), (meta, 'full_pools'), (meta, 'unmodeled'),
              (meta, 'musical_generation'), (radio, 'generation'), (radio, 'space'), (intensity, 'version'),
              (intensity, 'profile_version'), (vibes, 'version'), (vibes, 'profile_version')]
    presence = sum(1 << position for position, (owner, key) in enumerate(fields) if key in owner)
    years = meta.get('year_cuts')
    if years is not None and (not isinstance(years, list) or len(years) != 2):
        raise ValueError('Invalid prepared release-year cuts')
    framing = publication.Framing(presence, meta.get('comfort_pool'), years[0] if years else None,
        years[1] if years else None, meta.get('full_pools'), meta.get('unmodeled'), meta.get('musical_generation'),
        radio.get('generation'), radio.get('space'), intensity.get('version'), intensity.get('profile_version'),
        vibes.get('version'), vibes.get('profile_version'))
    # These metadata fields are opaque evidence. Every field used to query or
    # filter membership above has a typed owner instead of a JSON-only copy.
    opaque = {key: value for key, value in meta.items()
              if key not in {'comfort_pool', 'year_cuts', 'full_pools', 'unmodeled', 'musical_generation'}}
    return framing, opaque


def prepare(bundle, fresh, *, recording_ids, external_key, input_revision, created_at,
            home_surface='home', surface_prefix='', allow_unobserved=False,
            reuse_existing=False):
    _object(bundle, 'Mode bundle')
    framing, metadata = _framing(bundle)
    if any(key.startswith('_') and key not in {'_meta', '_radio', '_ppr', '_vibes'} for key in bundle):
        raise ValueError('Unsupported mode-bundle owner')
    slots, documents, explanations, distinct = [], [], set(), set()
    prepared_sizes = {}
    admitted = 0
    def recording(key):
        if not isinstance(key, str) or not key:
            raise ValueError('Invalid exact recommendation recording key')
        return recording_ids.get(key)

    def chunks(surface, digest, values):
        pending, used = [], 0
        for value in values:
            size = len(canonical(value))
            if pending and used + size > EXPLANATION_BYTES:
                key = canonical(['pool-display', digest, pending[0][0]]).decode()
                document(surface, key, {'rows': pending}, digest, pending[0][0], pending[-1][0])
                pending, used = [], 0
            pending.append(value)
            used += size
        if pending:
            key = canonical(['pool-display', digest, pending[0][0]]).decode()
            document(surface, key, {'rows': pending}, digest, pending[0][0], pending[-1][0])

    def document(surface, key, value, pool_digest=None, first_rank=None, last_rank=None):
        nonlocal admitted
        surface = surface_prefix + (home_surface if surface == 'home' else surface)
        encoded = outputs.encode(surface, key, value)
        admitted += len(encoded)
        if admitted > publication.MAX_PLAN_BYTES or len(slots) + len(documents) >= publication.MAX_SLOTS:
            raise ValueError('Recommendation bundle exceeds its admitted publication budget')
        documents.append(publication.Output(surface, key, encoded, pool_digest=pool_digest,
                                             first_rank=first_rank, last_rank=last_rank))

    # The whole-bundle musical digest changes when an unrelated pool gains a
    # candidate. Native reuse hashes each local candidate's musical input below;
    # the complete musical generation remains immutable generation framing.
    dependencies = ([framing.radio_generation, framing.radio_space] if reuse_existing else
                    [framing.musical_generation, framing.radio_generation, framing.radio_space])

    def ranked(surface, mode, lane, values, purpose, *, bands=None):
        nonlocal admitted
        if not isinstance(values, list):
            raise ValueError('Prepared candidates must be a ranked array')
        candidates, display = [], []
        has_display = False
        inputs = hashlib.sha256(canonical([
            'prepared-pool-inputs-2' if reuse_existing else 'prepared-pool-inputs-1', dependencies]))
        for rank, value in enumerate(values):
            check_cancellable_work()
            _candidate(value)
            key = value.get('key')
            owner = recording(key)
            band, genre = bands.get(key, (None, None)) if bands is not None else (None, None)
            candidate = (pools.Candidate(owner, value.get('score'), band, genre) if owner is not None
                         else pools.UnresolvedCandidate(key, value.get('score'), band, genre))
            candidates.append(candidate)
            # Old musical input evidence contributes its exact canonical digest;
            # the copied profile/sample history itself is never pool metadata.
            musical = value.get('musical')
            inputs.update(canonical([pools.owner(candidate), musical.get('digest') if isinstance(musical, dict) else None]))
            # Readers already supply these defaults from the selected slot.
            # Only publish display data that adds to the canonical pool.
            has_display |= owner is None or 'reason' in value or 'lane' in value
            opaque = {field: value[field] for field, default in (('reason', ''), ('lane', lane))
                      if field in value and value[field] != default}
            if owner is None:
                opaque = {'unresolved_candidate': {field: item for field, item in value.items()
                                                   if field != 'artist_ids'}, 'reason': 'missing_recording'}
            if opaque:
                display.append([rank, pools.owner(candidate), opaque])
        fingerprint = inputs.hexdigest()
        prepared, size = pools.prepare_with_size(lane, fingerprint, purpose, candidates)
        prepared_sizes[id(prepared)] = size
        selected_surface = surface_prefix + (home_surface if surface == 'home' else surface)
        if prepared.content_digest not in distinct:
            admitted += size
            distinct.add(prepared.content_digest)
        if admitted > publication.MAX_PLAN_BYTES or len(slots) + len(documents) >= publication.MAX_SLOTS:
            raise ValueError('Recommendation bundle exceeds its admitted publication budget')
        slots.append(publication.Slot(selected_surface, mode, lane, prepared))
        if has_display and (surface, prepared.content_digest) not in explanations:
            if display:
                chunks(surface, prepared.content_digest, display)
            explanations.add((surface, prepared.content_digest))

    for surface, mode, lane, candidates, purpose, bands in rankings(bundle, fresh):
        ranked(surface, mode, lane, candidates, purpose, bands=bands)
    if metadata:
        document('home', 'ranking-evidence', metadata)
    if (not any(slot.surface == surface_prefix + home_surface for slot in slots)
            and not any(output.surface == surface_prefix + home_surface for output in documents)):
        document('home', 'empty', {})
    prepared = publication.Plan(external_key, input_revision, created_at,
                                tuple(slots), tuple(documents), framing)
    publication.validate(prepared, allow_unobserved=allow_unobserved, _prepared_sizes=prepared_sizes)
    return prepared


def rankings(bundle, fresh):
    """Visit every supported ranking without consulting database owners."""
    for mode, bucket in bundle.items():
        if mode.startswith('_'):
            continue
        _keys(bucket, LANES, 'mode bucket')
        for lane, candidates in bucket.items():
            yield ('home', mode, lane, candidates,
                   'temporal' if lane == 'temporal' else 'fresh' if lane == 'fresh' else 'card', None)
    if fresh is not None:
        yield 'fresh', 'all', 'fresh', fresh, 'fresh', None
    radio = bundle.get('_radio', {})
    members = _object(radio.get('members', {}), 'Radio membership')
    clusters = _object(radio.get('intensity', {}).get('clusters', {}), 'Radio intensity clusters')
    scores = _object(radio.get('scores', {}), 'Radio catalog scores')
    if clusters.keys() - members.keys():
        raise ValueError('Radio intensity index has no matching member pool')
    for mode, keys in members.items():
        if not isinstance(keys, list) or any(not isinstance(key, str) for key in keys):
            raise ValueError('Invalid radio member pool')
        bands = {}
        for band, genres in _object(clusters.get(mode, {}), 'Radio intensity bands').items():
            if not isinstance(band, str) or not band.isascii() or not band.isdigit() or str(int(band)) != band or not 0 <= int(band) <= 50:
                raise ValueError('Invalid radio intensity band')
            for genre, owners in _object(genres, 'Radio genre bands').items():
                if not isinstance(owners, list) or not isinstance(genre, str):
                    raise ValueError('Invalid radio genre membership')
                for key in owners:
                    if not isinstance(key, str) or key in bands:
                        raise ValueError('Duplicate radio intensity owner')
                    bands[key] = int(band), genre
        if bands and set(bands) != set(keys):
            raise ValueError('Radio intensity index does not match complete membership')
        yield ('radio', mode, 'membership', [{'key': key, 'score': scores.get(key)} for key in keys],
               'radio', bands)
    if scores:
        yield ('radio', 'all', 'scores', [{'key': key, 'score': score} for key, score in sorted(scores.items())],
               'radio', None)
    for mode, keys in _object(bundle.get('_ppr', {}), 'Mode PPR rankings').items():
        if not isinstance(keys, list) or any(not isinstance(key, str) for key in keys):
            raise ValueError('Invalid mode PPR ranking')
        yield 'radio', mode, 'ppr', [{'key': key} for key in keys], 'ppr', None
    vibes = bundle.get('_vibes', {})
    for preset, lanes in _object(vibes.get('pools', {}), 'Vibe candidate pools').items():
        for lane, candidates in _object(lanes, 'Vibe lanes').items():
            yield 'vibe:' + preset, '', lane, candidates, 'vibe', None
    for preset, lanes in _object(vibes.get('genres', {}), 'Vibe genre pools').items():
        for lane, genres in _object(lanes, 'Vibe genre lanes').items():
            for genre, candidates in _object(genres, 'Vibe genre membership').items():
                yield 'vibe:' + preset, genre, lane, candidates, 'vibe', None


def requirements(bundle, fresh):
    _object(bundle, 'Mode bundle')
    _framing(bundle)
    keys = {}
    for _, _, _, values, _, _ in rankings(bundle, fresh):
        if not isinstance(values, list):
            raise ValueError('Prepared candidates must be a ranked array')
        for value in values:
            _candidate(value)
            key = value.get('key')
            if not isinstance(key, str) or not key:
                raise ValueError('Invalid exact recommendation recording key')
            keys[key] = None
    return list(keys)


def reuse_options(plan, recent):
    seen = set()
    for slot in plan.slots:
        prepared = slot.pool
        if prepared.content_digest in seen:
            continue
        seen.add(prepared.content_digest)
        if any(isinstance(candidate, pools.UnresolvedCandidate) for candidate in prepared.candidates):
            continue
        expected = (prepared.pool_key, prepared.input_fingerprint,
                    prepared.purpose, len(prepared.candidates))
        candidates = []
        for old in recent.get((slot.surface, slot.mode_key, slot.purpose), ()):
            identity, key, fingerprint, purpose, count, digest = old
            if (key, fingerprint, purpose, count) == expected and digest == prepared.content_digest:
                # Older pool formats can share these visible inputs while
                # hashing different content. Their digest is not reusable.
                candidates.append((identity, prepared))
        yield prepared.content_digest, candidates


def reuse(plan, reused, *, allow_unobserved=False):
    """Reuse only identical ranked content under the current pool format."""
    slots = []
    for slot in plan.slots:
        old = reused.get(slot.pool.content_digest, slot.pool)
        slots.append(replace(slot, pool=old))
    documents, seen = [], set()
    for output in plan.outputs:
        selected = reused.get(output.pool_digest)
        if selected is not None:
            key = canonical(['pool-display', selected.content_digest, output.first_rank]).decode()
            value = outputs._decode(output.encoded, output.surface, output.chunk_key)['output']
            output = replace(output, chunk_key=key, encoded=outputs.encode(output.surface, key, value),
                             pool_digest=selected.content_digest)
        if (output.surface, output.chunk_key) not in seen:
            documents.append(output)
            seen.add((output.surface, output.chunk_key))
    plan = replace(plan, slots=tuple(slots), outputs=tuple(documents))
    publication.validate(plan, allow_unobserved=allow_unobserved)
    return plan
