"""Detailed prediction evidence in bounded, calculation-owned FAO chunks (#699).

Current scores and original measurement cohorts remain relational. This owner
contains one compact receipt per calculation, never one SQL row per input edge.
"""
import hashlib
import json
from collections import OrderedDict
from pathlib import Path
import tempfile
from contextlib import contextmanager, nullcontext

from . import fao, file_collection, file_pack, vibe_model_files, vibe_models
from .activity import check_stopping
from .evidence_ledger import canonical
from yt_playlist.repos import provenance_file_writes as provenance_records
from yt_playlist.repos.provenance_file_writes import available, has_sql_links, maintain, next_id
from yt_playlist.repos.sqlite_lifecycle import database_path
from yt_playlist.repos.vibe_model_queries import retain_measurements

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
            relative(pid)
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
        return _chunk_at(self.root, pid, content=fao.Content(raw), file_id=file_id)

    @contextmanager
    def garbage(self, *, limit=256, state=None):
        if type(limit) is not int or not 1 <= limit <= 512:
            raise ValueError('Provenance collection limit must be 1 to 512')
        with file_collection.collector(self.root) as admitted:
            if not admitted:
                if state is not None:
                    state['blocked'] = True
                yield iter(())
                return
            with file_collection.collection(self, self.root, name='.record-collection.json',
                    valid_shard=lambda name: _shard(name) or len(name) == 2 and all(c in '0123456789abcdef' for c in name),
                    prefixes=('', 'by-id')) as work:
                work.finished = False
                def candidates():
                    for _ in range(limit):
                        path = work.next()
                        if work.finished:
                            return
                        if path is None or path.suffix != '.json' or not _shard(path.stem):
                            continue
                        identity = int(path.stem)
                        native = path.relative_to(self.root) == file_relative(identity) if identity else False
                        if not native and path.relative_to(self.root) != relative(identity * CHUNK_ROWS + 1):
                            continue
                        try:
                            content = fao.read(path, max_bytes=MAX_BYTES)
                        except FileNotFoundError:
                            continue
                        yield path, content, identity if native else None, identity if not native else None
                    if state is not None and not work.finished:
                        state['more'] = True
                try:
                    yield candidates()
                finally:
                    work.save()

    @staticmethod
    def prune(path, content, *, file_id, ready, owned, before):
        if file_id is not None:
            if not ready and content.info.mtime_ns / 1e9 <= before:
                return bool(fao.delete(path, expected=content.info.identity, missing_ok=True))
            return False
        records = _calculations(json.loads(content.bytes))
        if any(int(key) // CHUNK_ROWS != int(path.stem) for key in records):
            raise fao.CorruptFile('Prediction provenance differs from its chunk owner')
        if not ready and records.keys() - owned and content.info.mtime_ns / 1e9 > before:
            return False
        retained = {key: value for key, value in records.items() if key in ready}
        if ready - retained.keys():
            raise fao.CorruptFile('Required calculation provenance is missing')
        if retained and retained != records:
            fao.write(path, content.replacing(canonical({'format': 1, 'calculations': retained})))
            return False
        elif not retained:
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

    def stage_many(self, values):
        grouped, markers, originals = {}, [], set()
        for pid, inputs, artists in values:
            shared = vibe_model_files.is_receipt(inputs)
            value = inputs if shared else {'inputs': sorted(set(inputs)), 'artists': sorted(set(artists))}
            grouped.setdefault(pid // CHUNK_ROWS, {})[str(pid)] = value
            markers.append((pid, hashlib.sha256(canonical(value)).digest() if shared else fingerprint(value['inputs']),
                            len(canonical(value))))
            if not shared:
                originals.update(value['inputs'])
        staged = []
        try:
            for pending in grouped.values():
                pid = int(next(iter(pending)))
                path = self.root / relative(pid)
                source = fao.read(path, max_bytes=MAX_BYTES) if path.is_file() else None
                records = _chunk_at(self.root, pid, content=source)
                records.update(pending)
                encoded = canonical({'format': 1, 'calculations': records})
                file_pack.validate(encoded, len(records), max_bytes=MAX_BYTES, max_rows=CHUNK_ROWS)
                staged.append(fao.prepare(path, source.replacing(encoded) if source is not None else encoded))
            return staged, markers, sorted(originals)
        except BaseException:
            for publication in staged:
                publication.close()
            raise


def directory(conn):
    database = database_path(conn)
    if database:
        path = Path(database).resolve()
        return path.with_name(path.name + '.vibe-provenance')
    return Path(tempfile.gettempdir()) / 'tuneconsole-vibe-provenance' / str(getattr(conn, '_policy_memory_key', id(conn)))


def relative(pid):
    if type(pid) is not int or pid < 1:
        raise ValueError('Invalid calculation identity')
    chunk = pid // CHUNK_ROWS
    return Path(str(chunk // 256), str(chunk) + '.json')


def file_relative(identity):
    if type(identity) is not int or identity < 1:
        raise ValueError('Invalid provenance file identity')
    return Path('by-id', f'{identity % 256:02x}', str(identity) + '.json')


def _chunk(conn, pid, *, content=None, file_id=None):
    if file_id is not None:
        row = provenance_records.file_reference(conn, file_id)
        if row is None or row[2] != 'ready':
            raise fao.CorruptFile('Required calculation file is not ready')
        return ProvenanceFiles(directory(conn)).read(pid, file_id, bytes.fromhex(row[0]), row[1])
    return _chunk_at(directory(conn), pid, content=content, file_id=file_id)


def _chunk_at(root, pid, *, content=None, file_id=None):
    path = root / (file_relative(file_id) if file_id is not None else relative(pid))
    try:
        value = json.loads((content if content is not None else fao.read(path, max_bytes=MAX_BYTES)).bytes)
    except FileNotFoundError:
        return {}
    records = _calculations(value)
    if any(relative(int(key)) != relative(pid) for key in records):
        raise fao.CorruptFile('Prediction provenance differs from its chunk owner')
    return records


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


def _read(conn, pid, load, model_load=None, *, receipt_only=False, legacy=False):
    row = provenance_records.provenance_head(conn, pid, legacy=legacy)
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
    return _read(conn, pid, lambda identity, file_id: _chunk(conn, identity, file_id=file_id))


def conditioning(conn, pid, *, file_reads=nullcontext):
    """Read the verified target covariates even if its posterior is unavailable."""
    def load(identity, file_id):
        with file_reads(file_id):
            return _chunk(conn, identity, file_id=file_id)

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
            records = _chunk(conn, pid, file_id=file_id) if file_id is not None else _chunk(conn, pid)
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


def stage_many(conn, values):
    """Prepare complete chunks against a pinned snapshot, before SQL publication.

    The preparation planner validates original subjects and calculation identity.
    Snapshot revisions fence these inputs and the allocation high-water mark.
    The physical identity check additionally fences repacking/conversion races.
    """
    grouped, markers, originals = {}, [], set()
    for pid, inputs, artists in values:
        shared = vibe_model_files.is_receipt(inputs)
        value = inputs if shared else {'inputs':sorted(set(inputs)), 'artists':sorted(set(artists))}
        grouped.setdefault(pid//CHUNK_ROWS,{})[str(pid)] = value
        markers.append((pid,hashlib.sha256(canonical(value)).digest() if shared else fingerprint(value['inputs']),len(canonical(value))))
        if not shared:
            originals.update(value['inputs'])
    staged = []
    try:
        for chunk, pending in grouped.items():
            pid = int(next(iter(pending)))
            path = directory(conn)/relative(pid)
            source = fao.read(path, max_bytes=MAX_BYTES) if path.is_file() else None
            records = _chunk(conn,pid,content=source)
            records.update(pending)
            encoded = canonical({'format':1,'calculations':records})
            file_pack.validate(encoded, len(records), max_bytes=MAX_BYTES, max_rows=CHUNK_ROWS)
            staged.append(fao.prepare(path, source.replacing(encoded) if source is not None else encoded))
        # Existing roots need no repeated write during the guarded publication.
        roots, ordered = [], sorted(originals)
        for start in range(0, len(ordered), 128):
            check_stopping()
            batch = ordered[start:start + 128]
            existing = provenance_records.retained_measurements(conn, batch)
            roots.extend(mid for mid in batch if mid not in existing)
        return staged, markers, roots
    except BaseException:
        for publication in staged:
            publication.close()
        raise


def publish_many(conn, values, *, legacy=False):
    if not conn.in_transaction:
        raise RuntimeError('Provenance publication requires the calculation writer reservation')
    grouped, originals = {}, set()
    shared = []
    for pid, inputs, artists in values:
        if vibe_model_files.is_receipt(inputs):
            shared.append((pid, inputs, artists))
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
            originals.add(mid)
        for aid in value['artists']:
            if not provenance_records.artist_exists(conn, aid):
                raise ValueError('Unknown conditioning artist')
        pending = grouped.setdefault(pid // CHUNK_ROWS, {})
        if str(pid) in pending and pending[str(pid)] != value:
            raise ValueError('Conflicting calculation provenance')
        pending[str(pid)] = value
    retain_measurements(conn, originals)
    for values in grouped.values():
        pid = int(next(iter(values)))
        records = _chunk(conn, pid)
        for identity, value in values.items():
            if provenance_records.has_marker(conn, int(identity), legacy=legacy):
                if _read(conn, int(identity), lambda p, f: _chunk(conn, p, file_id=f), legacy=legacy) != value:
                    raise ValueError('Calculation provenance cannot change')
            records[identity] = value
        encoded = canonical({'format': 1, 'calculations': records})
        file_pack.validate(encoded, len(records), max_bytes=MAX_BYTES, max_rows=CHUNK_ROWS)
        fao.write(directory(conn) / relative(pid), encoded)
        markers_to_write = [(fingerprint(value['inputs']), len(canonical(value)), int(identity))
                            for identity, value in values.items()]
        provenance_records.publish_markers(conn, markers_to_write, legacy=legacy)
    if shared:
        # Version changes preserve compact shared identities instead of expanding each
        # manifest into an ordinary contributor graph. Borrowed FAO roots are
        # pinned for the rebuild's full lifetime by file_owners.readers.
        vibe_models.service(conn, ProvenanceFiles(directory(conn))).publish_receipts(shared)


def convert_sql_links(conn, limit=64):
    """Move only predictions that still own SQL lineage, before retiring its tables."""
    values = provenance_records.installed_links(conn, limit)
    publish_many(conn, values, legacy=True)
    for pid, inputs, artists in values:
        if _read(conn, pid, lambda p, f: _chunk(conn, p, file_id=f), legacy=True) != {'inputs': inputs, 'artists': artists}:
            raise fao.CorruptFile('Converted provenance differs from original subjects')
        provenance_records.remove_installed_links(conn, pid)
    return len(values)


def references(conn):
    for chunk, identity in provenance_records.references(conn):
        yield directory(conn) / (file_relative(identity) if identity is not None else relative(chunk*CHUNK_ROWS+1))


def _shard(name):
    return isinstance(name, str) and name.isascii() and name.isdigit() and str(int(name)) == name
