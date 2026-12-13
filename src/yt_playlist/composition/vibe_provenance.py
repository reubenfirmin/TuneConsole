"""Detailed prediction evidence in bounded, calculation-owned FAO chunks (#699).

Current scores and original measurement cohorts remain relational. This owner
contains one compact receipt per calculation, never one SQL row per input edge.
"""
import hashlib
import json
from collections import OrderedDict
from pathlib import Path
from contextlib import contextmanager, nullcontext

from yt_playlist.core import fao, file_collection, file_pack, file_paths, vibe_model_files
from yt_playlist.composition import vibe_models
from yt_playlist.core.evidence_ledger import canonical
from yt_playlist.repos import provenance_file_writes as provenance_records
from yt_playlist.repos.provenance_file_writes import available, maintain, next_id
from yt_playlist.repos.vibe_model_queries import install_receipts

CHUNK_ROWS = file_pack.MAX_ROWS
MAX_BYTES = file_pack.MAX_BYTES
HIGH_WATER = 'vibe_prediction_high_water'


class ProvenanceFiles:
    def __init__(self, root):
        self.root = Path(root)

    @staticmethod
    def describe(values):
        grouped, originals, seen = {}, set(), set()
        for pid, inputs, artists in values:
            if type(pid) is not int or pid < 1:
                raise ValueError('Invalid calculation identity')
            if pid in seen:
                raise ValueError('Duplicate calculation provenance')
            seen.add(pid)
            shared = vibe_model_files.is_receipt(inputs)
            value = inputs if shared else {'inputs': sorted(set(inputs)), 'artists': sorted(set(artists))}
            if not shared:
                if any(type(identity) is not int or identity < 1 for identity in value['inputs'] + value['artists']):
                    raise ValueError('Invalid calculation provenance subjects')
                originals.update(value['inputs'])
            grouped.setdefault(pid // CHUNK_ROWS, {})[str(pid)] = value
        records = []
        for calculations in grouped.values():
            raw = canonical({'format': 1, 'calculations': calculations})
            file_pack.validate(raw, len(calculations), max_bytes=MAX_BYTES, max_rows=CHUNK_ROWS)
            markers = [(int(pid), hashlib.sha256(canonical(value)).digest()
                        if vibe_model_files.is_receipt(value) else fingerprint(value['inputs']),
                        len(canonical(value))) for pid, value in sorted(calculations.items(), key=lambda row: int(row[0]))]
            records.append({'raw': raw, 'digest': hashlib.sha256(raw).digest(), 'size': len(raw),
                            'markers': markers})
        return records, sorted(originals)

    def stage_reserved(self, records):
        staged, markers = [], []
        try:
            for record in records:
                raw = record['raw']
                if (not 0 < len(raw) <= MAX_BYTES or len(raw) != record['size']
                        or hashlib.sha256(raw).digest() != record['digest']):
                    raise ValueError('Prediction provenance changed after reservation')
                value = json.loads(raw)
                calculations = _calculations(value)
                expected, _roots = self.describe((int(pid), calculation if vibe_model_files.is_receipt(calculation)
                    else calculation['inputs'], calculation['artists']) for pid, calculation in calculations.items())
                if len(expected) != 1 or any(expected[0][key] != record[key]
                                            for key in ('raw', 'digest', 'size', 'markers')):
                    raise ValueError('Prediction provenance changed after reservation')
                staged.append(fao.prepare(self.root / file_relative(record['file_id']), raw))
                markers.extend((*marker, record['file_id']) for marker in record['markers'])
            return staged, markers
        except BaseException:
            for publication in staged:
                publication.close()
            raise

    def read(self, pid, file_id, digest, size):
        content = fao.read(self.root / file_relative(file_id), max_bytes=MAX_BYTES)
        with content as stream:
            try:
                raw = file_pack.PackReader(stream, header=b'', max_bytes=MAX_BYTES,
                                          max_pack_bytes=MAX_BYTES).read(0, size, digest.hex())
            except fao.CorruptFile as exc:
                raise fao.CorruptFile('Prediction provenance differs from its reserved bytes') from exc
        records = _calculations(json.loads(raw))
        if any(int(key) // CHUNK_ROWS != pid // CHUNK_ROWS for key in records):
            raise fao.CorruptFile('Prediction provenance differs from its chunk owner')
        return records

    def target_artists(self, references):
        """Read current calculations' target credits once per verified pack."""
        result, owner, records = {}, None, None
        for reference in sorted(references, key=lambda row: (row['provenance_file_id'], row['id'])):
            pid, file_id = reference['id'], reference['provenance_file_id']
            if reference['file_status'] != 'ready':
                raise fao.CorruptFile('Required calculation file is not ready')
            if file_id != owner:
                records = self.read(pid, file_id, bytes.fromhex(reference['content_digest']), reference['byte_size'])
                owner = file_id
            value = records.get(str(pid))
            if not isinstance(value, dict) or not isinstance(value.get('artists'), list):
                raise fao.CorruptFile('Required calculation artist conditioning is missing')
            artists = value['artists']
            if (any(type(artist) is not int or artist < 1 for artist in artists)
                    or artists != sorted(set(artists))):
                raise fao.CorruptFile('Invalid calculation artist conditioning')
            result[pid] = artists
        return result

    def garbage(self, *, limit=256, state=None):
        def classify(path):
            identity = file_paths.parse_sharded_id(path)
            if identity is None:
                return None
            try:
                content = fao.read(path, max_bytes=MAX_BYTES)
            except FileNotFoundError:
                return None
            return path, content, identity

        return file_collection.scan_garbage(
            self, self.root, name='.pack-collection.json', valid_shard=file_paths.is_shard_dir,
            prefixes=('by-id',), limit=limit, state=state,
            budget_error='Provenance collection limit must be 1 to 512', classify=classify)

    @staticmethod
    def prune(path, content, *, ready, before):
        if not ready and content.info.mtime_ns / 1e9 <= before:
            return bool(fao.delete(path, expected=content.info.identity, missing_ok=True))
        return False

    @contextmanager
    def history(self):
        with file_collection.collector(self.root) as admitted:
            if not admitted:
                yield None
                return
            cursor = self.root / '.history-collection.json'
            after = json.loads(fao.read(cursor).bytes)['after'] if cursor.exists() else 0
            if type(after) is not int or after < 0:
                raise ValueError('Invalid prediction history cursor')
            yield after

    def save_history(self, after):
        fao.write(self.root / '.history-collection.json', canonical({'after': after}))


def directory(conn):
    return file_paths.directory(conn, 'vibe-provenance')


def file_relative(identity):
    return file_paths.sharded_id_path(identity, error='Invalid provenance file identity')


def _chunk(conn, pid, file_id):
    row = provenance_records.file_reference(conn, file_id)
    if row is None or row[2] != 'ready':
        raise fao.CorruptFile('Required calculation file is not ready')
    return ProvenanceFiles(directory(conn)).read(pid, file_id, bytes.fromhex(row[0]), row[1])


def _calculations(value):
    if not isinstance(value, dict) or value.get('format') != 1 or not isinstance(value.get('calculations'), dict):
        raise fao.CorruptFile('Invalid prediction provenance chunk')
    records = value['calculations']
    if len(records) > CHUNK_ROWS or any(not _shard(key) or int(key) < 1 for key in records):
        raise fao.CorruptFile('Prediction provenance differs from its chunk owner')
    return records


def fingerprint(inputs):
    return hashlib.sha256(canonical(sorted(inputs))).digest()


def _model_manifest(conn, generation):
    value = vibe_models.read(conn, generation)
    return {'vibe': value['vibe'], 'inputs': sorted(vibe_model_files.measurement_ids(value)),
            'recordings': {row['recording'] for row in value['inputs']}}


def _read(conn, pid, load, model_load=None, *, receipt_only=False):
    row = provenance_records.provenance_head(conn, pid)
    if row is None:
        return None
    if row[2] is None:
        return None if receipt_only else {'inputs': [], 'artists': []}
    if row[2] == 'expired':
        return None
    value = load(pid, row[3]).get(str(pid))
    if vibe_model_files.is_receipt(value):
        try:
            normalized = vibe_model_files.receipt(value['generation'], value['artists'], value['mean_variance'],
                value['new_track_variance'], conditioning=value.get('conditioning'))
        except (KeyError, TypeError, ValueError) as exc:
            raise fao.CorruptFile('Invalid shared model receipt conditioning') from exc
        if normalized != value:
            raise fao.CorruptFile('Invalid shared model receipt conditioning')
        if (len(canonical(value)) != row[1] or hashlib.sha256(canonical(value)).digest() != row[0]
                or row[4] is None or row[4].hex() != value['generation']):
            raise fao.CorruptFile('Required shared model receipt is missing or corrupt')
        if receipt_only:
            return normalized
        model = model_load(value['generation']) if model_load else _model_manifest(conn, value['generation'])
        prediction = vibe_models.subject(conn, pid)
        if (not prediction or prediction[0] != model['vibe']
                or prediction[1] in model['recordings']):
            raise fao.CorruptFile('Shared model does not match its prediction conditioning')
        return {**value, 'inputs': model['inputs']}
    if receipt_only:
        return None
    if (not isinstance(value, dict) or set(value) != {'inputs', 'artists'}
            or len(canonical(value)) != row[1] or fingerprint(value['inputs']) != row[0]):
        raise fao.CorruptFile('Required calculation provenance is missing or corrupt')
    return value


def read(conn, pid):
    return _read(conn, pid, lambda identity, file_id: _chunk(conn, identity, file_id))


def conditioning(conn, pid, *, file_reads=nullcontext):
    """Read the verified target covariates even if its posterior is unavailable."""
    def load(identity, file_id):
        with file_reads(file_id):
            return _chunk(conn, identity, file_id)

    value = _read(conn, pid, load, receipt_only=True)
    return value.get('conditioning') if value else None


def read_many(conn, identities):
    """Verify each calculation while retaining at most one shared file chunk."""
    chunk, records = None, None
    manifests = OrderedDict()
    def model_load(generation):
        if generation not in manifests:
            manifests[generation] = _model_manifest(conn, generation)
            if len(manifests) > 8:
                manifests.popitem(last=False)
        manifests.move_to_end(generation)
        return manifests[generation]
    def load(pid, file_id):
        nonlocal chunk, records
        key = pid // CHUNK_ROWS, file_id
        if key != chunk:
            records = _chunk(conn, pid, file_id)
            chunk = key
        return records
    for pid in identities:
        yield pid, _read(conn, pid, load, model_load)


def same_inputs(conn, pid, inputs):
    row = provenance_records.ready_marker(conn, pid)
    if row is None:
        return False
    if row[1] != 'ready':
        raise fao.CorruptFile('Current calculation provenance expired while referenced')
    return row[0] == fingerprint(inputs)


def same_receipt(conn, pid, receipt):
    return vibe_models.same_receipt(conn, pid, receipt)


def publish_many(conn, values):
    """Rebuild receipts using the same immutable packs as ordinary publication."""
    if not conn.in_transaction:
        raise RuntimeError('Provenance publication requires the calculation writer reservation')
    pending = {}
    shared = []
    for pid, inputs, artists in values:
        if vibe_model_files.is_receipt(inputs):
            shared.append((pid, inputs, artists))
            if pid in pending and pending[pid] != inputs:
                raise ValueError('Conflicting calculation provenance')
            if not provenance_records.has_marker(conn, pid):
                pending[pid] = inputs
            continue
        prediction = provenance_records.prediction(conn, pid)
        if not prediction:
            raise ValueError('Unknown prediction owner')
        value = {'inputs': sorted(set(inputs)), 'artists': sorted(set(artists))}
        if any(type(i) is not int or i < 1 for i in value['inputs'] + value['artists']):
            raise ValueError('Invalid calculation provenance subjects')
        if prediction[2] and (not value['inputs'] or prediction[3] != 'genre' and not value['artists']):
            raise ValueError('Complete calculation requires original inputs and conditioning')
        subjects = set()
        for mid in value['inputs']:
            original = provenance_records.measurement(conn, mid)
            if original is None or original[0] != prediction[0] or original[1] == prediction[1] or original[1] in subjects:
                raise ValueError('Prediction inputs require distinct original recordings of the same vibe')
            subjects.add(original[1])
        for aid in value['artists']:
            if not provenance_records.artist_exists(conn, aid):
                raise ValueError('Unknown conditioning artist')
        if pid in pending and pending[pid] != value:
            raise ValueError('Conflicting calculation provenance')
        if provenance_records.has_marker(conn, pid):
            if read(conn, pid) != value:
                raise ValueError('Calculation provenance cannot change')
        else:
            pending[pid] = value
    generations, roots = vibe_models.service(conn).validate_receipts(shared)
    if not pending:
        return
    files = ProvenanceFiles(directory(conn))
    records, originals = files.describe((pid, value.get('inputs', value), value['artists'])
                                        for pid, value in pending.items())
    for record, identity in zip(records, provenance_records.reserve(conn, records), strict=True):
        record['file_id'] = identity
    staged, markers = files.stage_reserved(records)
    try:
        for publication in staged:
            publication.publish()
        provenance_records.complete(conn, records)
        install_receipts(conn, generations, sorted(roots.union(originals)), markers)
    finally:
        for publication in staged:
            publication.close()


def references(conn):
    for identity, in provenance_records.references(conn):
        yield directory(conn) / file_relative(identity)


def _shard(name):
    return isinstance(name, str) and name.isascii() and name.isdigit() and str(int(name)) == name
