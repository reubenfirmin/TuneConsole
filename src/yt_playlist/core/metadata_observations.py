"""Source-native evidence contract shared by providers, controllers and persistence.

Classifier probabilities are values, not calibrated reliability. Entity IDs and
match evidence describe the lookup without asserting a verified recording match.
Unknown provider/model versions remain unknown rather than borrowing app versions.
"""
from dataclasses import asdict, dataclass, field
import json

SCHEMA = 1
SCOPES = frozenset({'recording', 'work', 'release', 'artist', 'genre', 'item'})
KINDS = frozenset({'reported', 'measurement', 'prediction', 'curated', 'inherited', 'derived'})


class SubjectChanged(ValueError):
    """The lookup's catalog entry no longer belongs to its original recording."""


@dataclass(frozen=True)
class MetadataObservation:
    field: str
    value: object
    scope: str
    entity_id: str
    kind: str
    unit: str | None = None
    source_path: str | None = None
    provider_version: object = None
    model_version: object = None
    derivation_version: str | None = None
    dependencies: tuple[str, ...] = ()
    match_evidence: dict = field(default_factory=dict)

    def payload(self):
        if not isinstance(self.field, str) or not self.field.strip():
            raise ValueError('Observation field is required')
        if self.scope not in SCOPES or self.kind not in KINDS:
            raise ValueError('Unknown observation scope or evidence kind')
        if not isinstance(self.entity_id, str) or not self.entity_id.strip():
            raise ValueError('Observation source entity ID is required')
        if self.kind in {'derived', 'inherited'} and (
                not isinstance(self.derivation_version, str) or not self.derivation_version.strip()):
            raise ValueError('Derived evidence requires a derivation version')
        if not isinstance(self.match_evidence, dict):
            raise ValueError('Recording-match evidence must be an object')
        payload = {'schema': SCHEMA, **asdict(self)}
        # Detach caller-owned mappings and reject non-JSON/nonfinite evidence.
        return json.loads(json.dumps(payload, sort_keys=True, allow_nan=False))
