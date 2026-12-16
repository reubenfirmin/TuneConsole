"""Keep comparison artifacts in files and their two queried scalars in SQLite."""
from base64 import b64decode, b64encode
import json
import zlib

from yt_playlist.core.schema_contract import MigrationError
from yt_playlist.repos.state_document_files import MODEL_RUNS

NAME = 'model_run_files'
OLD = ('result_json TEXT NOT NULL',
       "forecast_series TEXT NOT NULL DEFAULT '[]' CHECK(json_type(forecast_series) IS 'array')",
       "restore_artifact BLOB CHECK(restore_artifact IS NULL OR (typeof(restore_artifact)='blob' AND length(restore_artifact)>0))")
NEW = ('result_kind TEXT', 'forecast_started_at REAL')


def restore_vectors(value):
    """Read the retired compressed SQLite artifact only during upgrade."""
    if value is None:
        return []
    return [(key, b64decode(vector, validate=True)) for key, vector in json.loads(zlib.decompress(value))]


def predecessor(statements):
    result = []
    for sql in statements:
        if sql.startswith('CREATE TABLE rec_model_selection_runs ('):
            for column in NEW:
                sql = sql.replace(', ' + column, '')
            start = sql.index('(') + 1
            sql = sql[:start] + ', '.join(OLD) + ',' + sql[start:]
        result.append(sql)
    return tuple(result)


def install(conn, _context):
    for column in NEW:
        conn.execute('ALTER TABLE rec_model_selection_runs ADD COLUMN ' + column)
    for identity, raw, forecasts, restore in list(conn.execute(
            'SELECT id,result_json,forecast_series,restore_artifact FROM rec_model_selection_runs')):
        value = json.loads(raw)
        series = json.loads(forecasts)
        documents = {f'result:{identity}': value}
        if series:
            documents[f'forecast:{identity}'] = series
        vectors = restore_vectors(restore)
        if vectors:
            documents[f'restore:{identity}'] = [(key, b64encode(vector).decode('ascii')) for key, vector in vectors]
        for name, document in documents.items():
            MODEL_RUNS.write(conn, name, document)
            if MODEL_RUNS.read(conn, name) != json.loads(json.dumps(document)):
                raise MigrationError('Model-run artifact conversion was incomplete')
        conn.execute('UPDATE rec_model_selection_runs SET result_kind=?,forecast_started_at=? WHERE id=?',
                     (value.get('kind'), series[0][0] if series else None, identity))
    for column in ('result_json', 'forecast_series', 'restore_artifact'):
        conn.execute(f'ALTER TABLE rec_model_selection_runs DROP COLUMN {column}')


def validate(conn):
    if {'result_json', 'forecast_series', 'restore_artifact'} & {
            row[1] for row in conn.execute('PRAGMA table_info(rec_model_selection_runs)')}:
        raise MigrationError('Model-run artifacts remain in SQLite')
