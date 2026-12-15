"""Folder choices, scan progress and source-owned captured file facts."""
import json

from yt_playlist.core import fao
from yt_playlist.repos.state_document_files import LOCAL

KEYS = frozenset((*LOCAL.names, 'local_filename_formats'))
FILE_COLUMNS = ('f.file_address AS local_file_address,f.content_digest AS local_file_digest,'
                'f.byte_size AS local_file_bytes')
FILE_JOIN = ("LEFT JOIN collection_file_writes f ON f.kind='local-library-state' "
             "AND f.owner_id='file:'||s.local_id AND f.file_status='ready'")


def read_document(conn, key, default=None):
    value = LOCAL.read(conn, key)
    return default if value is None else value


def get(conn, key, default=None):
    value = read_document(conn, key)
    return json.dumps(value) if value is not None else default


def put(conn, values):
    for key, raw in values.items():
        if raw is None:
            LOCAL.clear(conn, key)
        else:
            LOCAL.write(conn, key, json.loads(raw) if isinstance(raw, str) else raw)


def write_file(conn, identity, document):
    if (not isinstance(document, dict) or set(document) != {'revision', 'details'}
            or not isinstance(document['revision'], list) or not isinstance(document['details'], dict)):
        raise ValueError('Local source facts require a revision array and a metadata object')
    return LOCAL.write(conn, 'file:' + identity, document)


def file_facts(conn, source):
    """Detach the body and comparison digest within the source's SQL snapshot."""
    result = dict(source)
    if source['source_type'] == 'local':
        name = 'file:' + source['local_id']
        if 'local_file_address' in source.keys():
            receipt = (source['local_file_address'], source['local_file_digest'], source['local_file_bytes'])
        else:
            receipt = LOCAL.reference(conn, name)
        if receipt is None or receipt[0] is None:
            raise fao.CorruptFile('Registered local source has no captured file facts')
        result['local_file'] = LOCAL.read_reference(conn, name, receipt)
        result['local_file_digest'] = receipt[1]
    return result
