"""Applied numbered history, retained as data without historical converters."""
from typing import NamedTuple

from ..destination_schema import release_definition


class NumberedEntry(NamedTuple):
    version: int
    name: str


MIGRATIONS = tuple(NumberedEntry(*entry) for entry in release_definition()['numbered_history'])
