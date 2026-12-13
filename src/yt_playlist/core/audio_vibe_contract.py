"""Vocabulary for internal development annotations collected by the vibe popup.

Human labels are training/evaluation data for developing the audio-to-vibe model.
They are not product preferences, per-track vibe overrides, or direct inputs to
recommendation ranking and artist/genre propagation. Those consumers must use
audio measurements and model-derived scores. Raw labels belong only in the
development collection/inspection and model training/evaluation paths.
"""

TAXONOMY_VERSION = 'audio-session-targets-1'
ACOUSTICBRAINZ_ESTIMATE = 'acousticbrainz_estimate'
ACOUSTICBRAINZ_VIBES = ('cruise', 'release', 'relax', 'uplift', 'energize', 'concentrate')
ACOUSTICBRAINZ_COLUMNS = tuple('acousticbrainz_' + vibe for vibe in ACOUSTICBRAINZ_VIBES)
ACOUSTICBRAINZ_CLASSIFIER_FIELDS = (
    'danceability', 'mood_party', 'mood_aggressive', 'mood_happy',
    'mood_sad', 'mood_relaxed', 'mood_acoustic', 'instrumental',
)
ACOUSTICBRAINZ_CLASSIFIER_COLUMNS = tuple('classifier_' + field for field in ACOUSTICBRAINZ_CLASSIFIER_FIELDS)
POOLED_SOURCES = ('artist_genre', 'artist', 'genre')
JOINT_AUDIO_POLICY = 'sampled-audio-only-1'
EXCERPT_SUPPORT_POLICY = 'excerpt-fraction-1'
METADATA_NUMERIC = ('bpm', 'danceability', 'mood_happy', 'mood_sad', 'mood_relaxed',
                    'mood_acoustic', 'instrumental', 'loudness', 'dynamic_complexity',
                    'mood_aggressive', 'mood_party', 'year')

# Internal measurement channels, not additional user-facing vibes. New identities
# prevent retained shared-classifier fits from entering the specialist ensemble.
# Historical measurements and their immutable lineage remain readable.
INTENSITY_RELEASE = 'specialist_force'
INTENSITY_ENERGIZE = 'specialist_activation'
INTENSITY_CHANNELS = {INTENSITY_RELEASE: 'release', INTENSITY_ENERGIZE: 'energize'}
