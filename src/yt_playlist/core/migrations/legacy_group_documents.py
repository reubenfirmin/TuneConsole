"""Read the former packed group definition during the flat-group upgrade."""
import json

from yt_playlist.core import fao, file_pack
from yt_playlist.core.evidence_ledger import canonical

FORMAT = 'musical-group-document-1'
HEADER = b'TuneConsole musical groups 1\n'
MAX_BYTES = 64 * 1024 * 1024
MAX_PACK_BYTES = MAX_BYTES + len(HEADER) + 128


def read(filename, digest, size, offset, kind):
    if (type(size) is not int or not 0 < size <= MAX_BYTES or type(offset) is not int
            or offset < len(HEADER) or kind != 'definition'):
        raise ValueError('Invalid former musical group file reference')
    with fao.read(filename, max_bytes=MAX_PACK_BYTES) as stream:
        encoded = file_pack.PackReader(stream, header=HEADER, max_bytes=MAX_BYTES,
                                      max_pack_bytes=MAX_PACK_BYTES).read(offset, size, digest)
    value = json.loads(encoded)
    if (not isinstance(value, dict) or set(value) != {'format', 'kind', 'value'}
            or value['format'] != FORMAT or value['kind'] != kind or not isinstance(value['value'], dict)
            or canonical(value) != encoded):
        raise ValueError('Unsupported former musical group document')
    return value['value']
