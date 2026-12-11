"""The frozen v0.1.21 baseline and the compiled current database schema."""
from functools import lru_cache
import json
from pathlib import Path

from .schema_contract import MigrationError


FORMAT = 1
RELEASE_CHANGE = 228
DEFINITION = Path(__file__).with_name('migrations') / 'schema' / 'current.json'
RELEASE_DEFINITION = DEFINITION.with_name('release-0.1.21.json')


@lru_cache(maxsize=1)
def definition():
    try:
        document = json.loads(DEFINITION.read_text())
    except (OSError, ValueError) as error:
        raise MigrationError('Cannot read the shipped destination definition') from error
    if (not isinstance(document, dict) or type(document.get('format')) is not int
            or document['format'] != FORMAT):
        raise MigrationError('Unsupported shipped destination definition')
    for key in ('numbered_history', 'regular_history'):
        rows = document.get(key)
        if (not isinstance(rows, list) or not rows
                or any(not isinstance(row, list) or len(row) != 2
                       or type(row[0]) is not int or row[0] != index
                       or not isinstance(row[1], str) or not row[1]
                       for index, row in enumerate(rows, 1))
                or len({row[1] for row in rows}) != len(rows)):
            raise MigrationError('Incomplete shipped destination history: '+key)
    for key in ('destination_statements', 'destination_seeds'):
        values = document.get(key)
        if not isinstance(values, list) or not values or any(not isinstance(sql, str) or not sql.strip() for sql in values):
            raise MigrationError('Incomplete shipped destination definition: '+key)
    return document


def statements():
    yield from definition()['destination_statements']


@lru_cache(maxsize=1)
def release_definition():
    """The schema and seeds produced by the published v0.1.21 migration runner."""
    try:
        document = json.loads(RELEASE_DEFINITION.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise MigrationError('Cannot read the shipped 0.1.21 baseline') from error
    if not isinstance(document, dict) or len(document.get('regular_history', ())) != RELEASE_CHANGE:
        raise MigrationError('Incomplete shipped 0.1.21 change history')
    return document
