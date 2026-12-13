"""Discard score intervals from the retired Bayesian predictor."""
from ..schema_contract import MigrationError
from .vibe_prediction_intervals import COLUMN

NAME = 'retire_vibe_intervals'


def predecessor(statements):
    return tuple(sql.replace(',UNIQUE(id,recording_id,vibe)',
                             ', ' + COLUMN + ',UNIQUE(id,recording_id,vibe)')
                 if sql.startswith('CREATE TABLE "predictions" (') else sql
                 for sql in statements)


def install(conn, _context):
    conn.execute('ALTER TABLE predictions DROP COLUMN interval90')


def validate(conn):
    if any(row[1] == 'interval90' for row in conn.execute('PRAGMA table_info(predictions)')):
        raise MigrationError('Retired prediction intervals still exist')
