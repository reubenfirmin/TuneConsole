"""Content-addressed writes shared by independent bounded file owners."""
import hashlib
from pathlib import Path

from . import fao, file_pack
from .evidence_ledger import canonical


def publish_encoded(root, encoded, digest, *, age=None, max_bytes=file_pack.MAX_BYTES):
    path = Path(root) / digest[:2] / (digest + '.json')
    fao.write(path, fao.Content(encoded, metadata=age, max_bytes=max_bytes))
    return str(path)


def _pack_header(header, age):
    # Equal records can come from packs with different custody clocks. Keep
    # those clocks in the pack identity without adding a file registry.
    if age is None:
        return header
    return header + b'Custody clocks 1 ' + canonical([age.mtime_ns, age.ctime_ns]) + b'\n'


def pack_encoded(root, records, *, header, pack_bytes, age=None, max_bytes=file_pack.MAX_BYTES):
    header = _pack_header(header, age)
    for pack in file_pack.encode(records, header=header, target_bytes=pack_bytes, max_bytes=max_bytes):
        filename = publish_encoded(root, pack.raw, hashlib.sha256(pack.raw).hexdigest(),
                                   age=age, max_bytes=max_bytes)
        for record in pack.records:
            yield filename, record.digest, record.size, record.offset
