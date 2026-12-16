# Recommendations

Ranking and model fitting run locally on CPU. Requests read prepared output;
background workers fit models or update current group state. Failed or stale
work preserves the last usable output.

## Owners

| Area | Owner |
| --- | --- |
| Collaborative fitting | `embedding_training`: detached baskets and play-count gains into `FittedVectors` |
| Content fitting | `content_model`: genre/audio vocabulary, normalization and model identity |
| Committed vector reads | `embedding_vectors`: ordered `VectorSpace` values and guarded discovery re-encoding |
| Neighbors and graph expansion | `embed`; shared normalization/blending in `vector_math` |
| Taste | `scoring`, `transient`, `layers`; [listening choices](../../../docs/listening-choices.md) |
| Home cards | `home_cards.HomeCards`: lanes, pools, offers, impressions and audits |
| Home | `library.home_board_composition` assembles Mix Tape cards live from published ranks and current groups. `home_prepared` prepares only discovery and revisit collections; shared display publications use `controllers.home_outputs` and `repos.home_cache`. |
| Group mixes | `group_home`, `group_serving`, `group_learning`, `group_viz`; [music groups](../../../docs/music-groups.md) |
| Recaps | `trend_statistics`, `recap_metrics`, `recap_details`, `trend_rollups`; composition in `library/trend_composition` |
| Response metrics | `scorecard`: detached ledger inputs, clustered intervals and experiment eligibility |
| Model publication | `controllers.model_preparation` publishes the results of `rec.model_calculations` in one guarded transaction |

Routes compose pages and controls. They do not own recommendation policy.
Repositories own queries and writes; they do not import recommendation policy,
Store or web orchestration. Shared settings live in `core.recommendation_settings`.

Home reads the current song rankings from SQLite. A mix the listener actually
sees keeps its song order and choice details, so later changes to the rankings
do not change the listening history.

## Musical likeness

`group_similarity.likeness_pair` compares two admitted recordings and returns
relative likeness, shared evidence support and contributing evidence kinds. A
score of 1 means the same canonical recording key. Recognized genre is a modest
prior; independent recording sound can strengthen or contradict it. Compatible
measured Vibe fits share one audio channel with sound evidence from the same
excerpt. Canonical artist, album and independent playlist relationships form one
bounded context vote. An album shared by different artists is weaker evidence
because it may be a compilation. Era only refines an existing comparison.
Missing evidence keeps support low, even when the available score is high.

`group_neighbors` uses this scored-pair interface for the current sparse graph;
`live_group_worker` uses it for bounded grooming and supported membership changes.
The initial discovery cut only seeds the flat groups. See the
[music groups](../../../docs/music-groups.md) for the current workflow.
The score is a relative engineering prior, not a probability of enjoyment.

## Radio

The coordinator applies lifecycle transitions and policy results through explicit
ports. Collaborators do not receive the whole controller.

| Owner | Responsibility |
| --- | --- |
| `radio_genres`, `radio_candidates`, `radio_directions` | Genre policy, bounded prepared pools and observed playback direction |
| `radio_launch` | Seed resolution, initial playlist creation/readback and checkpoint attachment |
| `radio_edits` | One append/replacement operation plus a queued DJ choice |
| `radio_mutations` | Intent/receipt journal, transport, readback, timeout and reconciliation |
| `radio_playlist_tail`, `radio_policy` | Detached edit/feedback calculations without I/O |
| `radio_listening` | Observed history, feedback and visible-menu attribution |
| `radio_preparation` | Candidate upgrades and detached samples; reject stopped/replaced sessions |
| `radio_persistence` | Checkpoints, preserving concurrent Stop and newer choices |

A lost remote reply is reconciled before another mutation. Only confirmed YouTube videos
enter applied state; incomplete reads cannot authorize replay. The coordinator
selects the live session and navigates after persistence.

Fully Eclectic changes genre and favors less-recently heard genres. Fully Themed
pins to the actually playing song's genre; missing metadata or an exhausted genre
cannot satisfy that pin. Intermediate settings blend local similarity and genre
contrast. Energy and familiarity rank within that policy. Tuning changes the
future queue without restarting playback or turning temporary exclusions into dislikes.

[Radio stream planning](radio-stream-planning.md) describes the four continuation
hypotheses, shared candidate facts, Apply lifecycle and performance measurements.

## Vibes

Home assembles Mix Tapes from ranked song pools and track groups when the listener
opens the tab. The Vibe request saves the selection and returns the replacement
cards in one response. Its progress indicator clears when the request finishes.
Replacement cards wait until the listener closes an open mix or its save settles.

`vibe_preparation` selects a direct specialist measurement, then a fitted
AcousticBrainz estimate, then an artist evidence estimate from sampled audio.
Missing scores stay unknown and rank at the midpoint. The bundled AcousticBrainz
fit uses eight native classifier probabilities from a verified recording match.
The worker checks once a day for changes to paired AcousticBrainz inputs and
compatible direct measurements from played recordings. It fits an adjustment to
the bundled coefficients and updates the stored AcousticBrainz estimates when the
coefficients change.

`vibe_heuristic` uses the v2 audio experiment recipe. Each sampled recording
contributes once per Vibe. Related scores are weighted by support, shared artist
credits, specific subgenre and album, then shrunk toward a masked metadata
adjusted catalog score. The worker reuses an immutable evidence index until
measurement or metadata revisions change. Without a sampled artist match, a
missing score stays unknown. This rule has no calibrated interval.

Six independent specialists supply within-vibe suitability. Their scores are not
comparable probabilities and never produce an overall six-way winner. Radio
intensity keeps the stronger activation/force policy, using the Energize and
Release specialists and retaining both components' support and provenance.
Their artist evidence estimates can fill missing components. The AcousticBrainz mapping
supplies the six Vibes and does not supply radio intensity.
Human popup labels are development targets, excluded
from runtime preferences, inference and propagation.

[Audio experiment history](../../../experiments/audio_lab/README.md)
owns recipes, training inputs, adoption decisions and rejected
alternatives. An unavailable specialist leaves its measurement absent; other
specialists continue independently. Fitted AcousticBrainz and artist evidence
estimates remain available for missing Vibes. New measurements queue bounded
rescoring without audio extraction.

| Relation | Purpose |
| --- | --- |
| `sample_attributes` | Immutable sample-file references |
| `measurements`, `measurement_samples` | Original scores and exact sampled inputs |
| `predictions`, `provenance_file_writes` | Predictions and verified files identifying original contributors |
| `recording_vibes` | Selected direct measurements and artist evidence predictions |
| `rec_musical_links.classifier_*`, `recordings.acousticbrainz_*` | Verified classifier probability columns and fitted estimates |
| `served_vibe_fits` | Current Vibe scores for serving and ranking |

Legacy incomplete lineage remains explicit. Exact-video reassociation changes
current sample links without rewriting historical prediction ownership.

### Audio model settings

All six specialists default active on compatible captures. Optional-model failure
leaves that measurement absent and preserves the other specialists. Set
`YT_PLAYLIST_AUDIO_VIBE_<NAME>_MODE=off` to disable its measurements;
`YT_PLAYLIST_AUDIO_VIBE_<NAME>_MODEL` overrides the artifact path (empty disables
it). Use `FOCUS` for the `concentrate` vibe. Environment values
override the checkout's ignored `.env.local`.

Common bounded artifact reads, validation and prediction helpers belong to
`audio_vibe_runtime`. Each specialist owns its native targets, within-excerpt
source mapping and artifact contract. Controllers capture models once, then run
detached inference independently. Retired correction formats remain available
only in the historical research tools.

`audio_vibe_arc` owns the ordered-excerpt scoring rules. Each
eligible specialist scores every compatible MusiCNN excerpt embedding, then
combines the scores in actual song-position order. Independent model sources
may be combined within one excerpt. Each specialist keeps its native evidence
and its independent suitability scale.
The multi-excerpt `score()` helpers retain the historical research replay API;
production invokes those helpers with exactly one excerpt at a time.

Relax, Focus and Cruise
retain the least suitable observed excerpt; Release retains its observed peak;
Energize and Uplift use the greater of the upper median and final fit, minus a
quarter of any first-to-last decline, with a lower bound of zero.
These are adjustable product rules, not validated musical truth or probabilities.
They describe sampled passages and never interpolate the unheard gaps. Changing
these rules takes effect through cyclic recording preparation and downstream
prediction refresh while installed scores remain readable.

Capture timing remains a heuristic at 30 seconds, halfway and two-thirds, using
ten-second excerpts. This does not establish a preferred 20/30-second cutoff or
an optimal schedule. The [extension contract](../../../extension/README.md#audio-collection)
defines bounded lateness, partial coverage and interruption handling.

## Road Trip and setup

`road_trip_candidates` acquires and ranks eligible candidates. The pure
`road_trip_mix.construct` accepts a fixed request and random source, returning
allocation, ordering and shortfalls. `road_trip` owns drafts, incremental work,
edits, quotas and persistence shape. Routes persist through `repos.road_trip`
and create playlists through `library.generated_acquisition`.

Setup offers usable songs and prepared mixes/albums as they become available;
fitted taste modes are not a universal prerequisite. Feedback alone does not
complete setup. Metadata coverage is a count, not a readiness percentage.

## Persistence and publication

| Repository | Owns |
| --- | --- |
| `rec_query` | Catalog metadata, content inputs and distributions |
| `rec_evidence` | Historical provenance and cutoff training baskets |
| `rec_eligibility` | Generated-play quarantine, exclusions, feedback and length rules |
| `rec_candidates` | Bounded ranked playable candidates |
| `rec_ledger` | Offers, responses, deduplication and attribution |
| `rec_proposals` | Prepared outputs and saved mix selections |
| `playlist_recipes` | Saved recipes and Clusters canvases |
| `rec_signals` | Mood feedback, themes and graduation |
| `artist_similarity` | Last.fm cache and canonical similarity edges |

Model fitting runs separately from ranking. A fit publishes its vectors and
acknowledges the consumed request in one transaction. A failed fit leaves the
previous model available.

Each combination of surface, group and lane has one current list in
`recommendation_pools`. Each entry in `recommendation_candidates` holds a
recording's position, score, explanation and evaluation time. Home, Fresh,
Vibes, On Air and explicit mix requests read these lists. A click can save a
filtered selection. The catalog supplies current metadata and playback sources.
The selection step checks eligibility again, including dislikes and removals.

`recording_ranking` shares the latest personal score distribution across turns.
It takes up to half a batch from new recordings and changed inputs and spends
the remaining places on a descending pass through Library and Discovery.
During the pass it tracks new recording IDs so an import can receive a first
score before metadata preparation catches up. The worker saves its place
with the ranking edits. New imports and listens can arrive
while it runs. Completed edits stand and later passes incorporate new evidence.
Each group turn updates one group's listening relationships. Vibe readiness
checks one preset per turn.

Vector deltas compare serialized bytes on the pinned reader. Unchanged rows keep
their revisions; changed spaces preserve fitted key order and tied scores.
Discovery order changes require replacing that space.

File-backed publication defers automatic WAL checkpointing until after commit
and serving-lock release. A private connection then attempts PASSIVE checkpointing.
Busy checkpoints retry later; checkpoint failure cannot undo a committed generation.
Commit retains its durability policy and can still hold the lock. Diagnostics
separate admission, writes, commit and checkpoint wall/CPU time.

## Preparation limits

`progressive.Preparation` persists changed inputs and publishes content spaces
and reconciled modes atomically. Catalog changes queue later input capture;
prepared-input or competing-model changes reject stale fits.

| Work | Admission budget |
| --- | --- |
| Capture | Up to 32 recordings per five seconds; two-second cooperative budget |
| Basis fit | Ten seconds, 32,768 rows, 128 MiB estimate; at most once per minute |
| Complete model fit | Twenty seconds, 512 MiB estimate; at most once per minute |
| Recording rankings | Up to 64 songs per turn. Every two seconds during initial catch-up or pending changes, then once a minute |
| Detached collaborative fit cache | 64 MiB; reuse only with an exact input fingerprint |
| Missing-input audit | Startup and every 15 minutes, at most 32 keys per slice |

Basis fitting normally needs 10% changed inputs, capped at 128 with a one-row
floor. Complete fitting needs four evidence changes or 10% changed inputs
(floor four, cap 128), or changed settings. Aged changes admit after 15 minutes.
Memory/row limits and three repeated time limits defer fitting for 15 minutes;
other transient failures retry after a minute. Deferred work retains inputs,
checkpoints and last-good output. Estimates cover working data, not total RSS;
native operations can finish after a cooperative deadline.

Playback events do not queue model fits. Track exits, disconnects and
ended events retain their distinct signals. Subsequent ranking passes pick up
expired feedback and changes to taste controls without requiring a new fit.

## Verification

`tests/test_architecture.py` checks import direction, SQL-free preparation and
publication ownership. Focused model/repository tests cover stale inputs,
equivalence, notifications and rollback. On an isolated library copy,
`tests/bench_svd_background.py` checks that all five model spaces finish,
recommendations change and Home stays responsive. The separate
`tests/schema/check_progressive_surfaces_actual.py` check measures a new
song’s first ranking before metadata catches up, a full catalog pass and peak
process memory.

See [test commands](../../../tests/README.md),
[database maintenance](../core/README.md) and the
[Charts and listening analytics](../../../docs/listening-analytics.md).
