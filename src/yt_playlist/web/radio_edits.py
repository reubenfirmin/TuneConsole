"""Retained saved tails used only to identify retired output for presentation."""
from dataclasses import dataclass, field


@dataclass
class RadioEdits:
    recent_states: list = field(default_factory=list)
