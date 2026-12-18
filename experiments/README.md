# Experiments

Keep research code, reproducible protocols and concise decision history here.
The [audio history](audio_lab/README.md) records the sequence of studies;
[retained-copy experiments](retained_copy/README.md) record storage measurements
and decisions. Current [storage contracts](../src/yt_playlist/core/storage-contracts.md)
live with the implementation. `investigations/` contains executable diagnostic checks.

The [intent-based recommendation plan](INTENT_RECOMMENDATIONS.md) starts with
three replacement experiments. See the [findings and limits](INTENT_RESULTS.md).
The [follow-up experiments](INTENT_FOLLOWUP.md) test additional choices,
listening memory, time and session context, and transfer between surfaces.
The [behavior experiments](BEHAVIOR_RESULTS.md) test listening on generated
lists and albums, exposure, multiple interests, transfer and fatigue.
The [calibration checks](CALIBRATION.md) compare per-listener response
estimates and test how a preference for variety can change across listeners.
The [selection replay](CALIBRATION.md#selection-replay) checks which songs those estimates
would pick, actual menu choices and the effect of missing outcomes.
The [listener dimension tests](LISTENER_DIMENSIONS.md) separate enduring
responses, recent interest, exposure, confidence and list purpose.
The earlier
[recommendation optimization plan](RECOMMENDATION_PLAN.md) covers listening
memory, ranking comparisons and the four CPU model studies. See the
[decisions and reproduction steps](RECOMMENDATION_RESULTS.md).

## Audio research code

`audio_lab_tools/` is a Python package organized by responsibility:

| Package | Contents |
| --- | --- |
| `datasets` | Dataset discovery, acquisition, annotations and aligned windows |
| `audio` | Audio decoding, feature extraction, browser comparisons and encoder workers |
| `training` | Shared fitting, calibration, learner comparisons and model exports |
| `evaluation` | Metrics, cross-corpus transfer, identity exclusions and score contracts |
| `focus`, `cruise`, `release`, `relax`, `uplift`, `energize` | Each vibe's model recipes, exports and production replay checks |
| `replay` | Isolated library runtimes and downstream consumer comparisons |
| `studies` | Campaigns and candidate studies built on the shared tools |
| `support` | Evidence receipts, provenance, caches and research coordination |

Tests live with the corresponding tools. Package membership describes the code's
role; adoption and rejection decisions remain in the audio history.

Use `./experiments/run.py COMMAND` for the existing command names, and
`./experiments/run.py check` for focused research tests. `check --test FILENAME`
continues to accept test basenames. Direct module invocations include the package,
for example `uv run python -m experiments.audio_lab_tools.training.train_vibes --help`.

Historical source archives retain their original layout and hashes. Inspect those
archives to reproduce frozen runs; changed source requires a new run directory.

## Local audio identification

Use FFmpeg built with Chromaprint to produce an identification report. Set
`ACOUSTID_CLIENT_KEY` to an AcoustID application key when using `--lookup`.

```sh
uv run python -m experiments.investigations.local_audio_identification ~/music \
  --lookup --output /tmp/tuneconsole-local.jsonl
```

To read tags before fingerprinting, add `--with 'tinytag>=2,<3'` after `uv run`
and pass `--read-tags`. Omit `--lookup` for an offline report. Playback is in the
[TuneConsole app](../README.md#local-music-proof-of-concept).

The retired recording benchmark separated
publisher-linked local/YouTube positives, controlled encodings, labeled version
negatives and unverified owner observations. Its [source reference](audio_lab/datasets/recording-associations.md)
documents each label's authority. NCS release pages identify the original MP3
and official YouTube video independently of the matcher; per-pair decisions and page
snapshots are saved before audio comparison. Filename IDs alone supply no label.

YouTube audio acquisition and the associated source-matching experiments have
been removed because this app does not support downloading YouTube audio.
YouTube videos are playback references in Local recording review. Identification
uses the local file's own fingerprint and MusicBrainz metadata. Retained results
below document the rejected approach; they do not authorize new acquisition.

The November 27 replay used five NCS release pages that independently link each
original MP3 to an official YouTube video. The original 1% overall / 2% window policy
rejected all five, including a pair whose lengths differ by only 6 ms. The
current 3% overall / 5% window policy accepts that pair, Deep In Paris, and the
WAV/FLAC and unedited MP3 encoding controls. The other four publisher pairs
remain conservatively unresolved. All 26 labeled negatives stay unlinked:
20 unrelated publisher cross-pairs, album/single, live/studio, original/remix,
cover, and two equal-duration controlled edits. The one-second edit differs by
only 31 ms in duration but has 8.447% differing bits in its worst window.

The original twelve filename-selected owner pairs remain accepted observations,
with 132 rejected cross-pair observations. Their original report lacks independent
ground-truth evidence, so neither contributes to labeled precision or recall.
The earlier 12/12 precision claim is withdrawn. Among independently labeled
cross-source pairs, one accepted link is correct and none of the 24 labeled
cross-source negatives link: observed precision 1/1 and positive coverage 1/5.
The encoding controls are reported separately. The controlled catalog discovery
check returned eleven review candidates for seven labeled inputs: six correct
and five incorrect, so candidate suggestion precision is 6/11 in that constructed
catalog. It does not estimate suggestion quality in the installed library. The
historical library count of ten linked and two unresolved files measures association
coverage for that capture only; those twelve lack independent correct/incorrect labels. This
selected corpus does not establish population precision. Publication-guard tests
separately cover metadata conflicts, corrections and stale evidence with
controlled inputs.

The retired automatic policy required complete zero-offset Chromaprint agreement:
at most 3% differing bits overall, 5% in every 64-frame window, 100 ms duration
difference and one frame of length difference. At least 64 frames and sixteen
distinct frame values are required. Version/credit contradictions veto a link;
ambiguous MusicBrainz identification was left for informed review. AAC produced a
conservative rejection on one known pair. Saved source confirmations still
validate their retained observations without fetching audio. The catalog-review
browser check verifies that references remain visible and keep their recording
identity separate from the unresolved local file.

## Research records

- Keep [dataset references](audio_lab/datasets/README.md) separate from experiment
  history. Define the collection, native labels and scales, supplied audio,
  source/version URLs, and the subset used here. Link publisher releases and
  exact acquired mirrors. Keep dated results, ticket narration and run diaries
  out of dataset pages; ignored artifact paths are not dataset source URLs.
- Keep the audio history in one chronological document, one paragraph per study:
  question/recipe, decisive result, adoption or rejection, and a reproducible
  command or evidence location. Include dataset coverage or exclusions when they
  affect the conclusion. Keep exact acquisition and model provenance in the
  referenced artifacts and bundled model metadata.
- Record a decision once. Update superseded conclusions and distinguish an
  experiment's result from a later product adoption decision. Keep setup and
  current runtime behavior in the owning extension or recommendation reference.
- Keep full predictions, per-fold tables, source snapshots, receipts, timing
  transcripts and run logs in ignored research artifacts. Preserve failed runs
  there when they explain a result. Do not copy them into narrative source docs.
- Keep ticket descriptions, handoffs, review queues and progress diaries in
  tickets. Do not maintain repository copies or add per-ticket Markdown files.
- Freeze experiment settings in machine-readable plans alongside their source
  snapshots. Historical documents required by old evidence hashes belong in
  ignored artifacts (`audio_lab/local/protocols/`), not separate tracked plans.
  Preserve those bytes; a changed experiment needs a new frozen plan.

The audio history summarizes the previous reports. Historical prose remains in Git
history; detailed machine-readable evidence remains under the existing ignored
`audio_lab/local/` paths. Local evidence paths are relative to `audio_lab/` and
are not guaranteed to exist in a fresh checkout. A source archive or receipt
check establishes integrity, not model quality or independent acceptance.

## Provider genre coverage

The December 3, 2026 Wikidata experiment sampled 100 distinct Library recording
MBIDs with seed 1882 from baseline `4772dbfed33d4b108e8d494366893bb6` (schema
277). Direct recording links supplied no items; a separate known recording
control supplied Electronic. On the same sample, MusicBrainz details verified
44 recording-to-work relationships. Fourteen recording identities failed the
current title/artist check and were excluded; 42 verified recordings had no
work relationship. Wikidata linked seven of the 44 works, all with genre claims;
six had labels recognized by the captured enabled genre catalogue. Lithium's
remaining claim, protest song, did not map to a musical genre.

This establishes additional work-level coverage, not recording-level accuracy.
For example, the sampled Mysterious Ways recording has a live-performance
relationship to the Rock-tagged work. A work link does not prove that every
performance, cover or remix retains that genre. Artist and album inference were
not used. Production lookup keeps direct recording evidence first and excludes
identified altered performances from the work fallback. Its runtime contract is in
[Genre sources](../docs/genre-sources.md).

Replaying these captured responses through production enrichment on a private
copy admits three of the 100 recordings: To Lose My Life (Post-Punk Revival),
Jessica (Southern Rock), and Pearl's Girl (Trance). The three other mapped song
claims belong to live recordings and are excluded. Inconclusive checks preserve
the current genre. This measures the conservative fallback's coverage on this
sample, not classification accuracy or catalog-wide coverage.

The opt-in checks in
[`check_provider_hits_actual.py`](../tests/schema/check_provider_hits_actual.py)
capture the canonical Library sample, compare direct and verified work links,
and census Wikidata's MusicBrainz-linked populations. Run the capture through
`./scripts/test-library.py run ... -- pytest` and the host-only live checks with
`uv run pytest tests/schema/check_provider_hits_actual.py::test_live_wikidata_works_100 --no-cov -q -s`.
The exact sample, enabled mappings, native responses, queries and timestamps are
in `build/test-reports/wikidata-100/test-0001/`; the reverse census is in
`build/test-reports/wikidata-catalog.json`.

## Recurring NOW

The November 19, 2026 [session replay](investigations/now_patterns.py) used a
read-only actual-library snapshot. Hard four- and six-hour buckets, with or
without a weekday/weekend split, had higher loss than ordinary NOW group scoring
on 32 retrospective first plays. The retained group publications yielded no
point-in-time test starts, and only two attributed choices had enough evidence to
compare the visible options at the branch level. These results measure hard-bucket
predictions of first-play groups. The [recurring NOW design](https://github.com/reubenfirmin/TuneConsole/issues/1314#issuecomment-7013275310)
learns continuously from deliberate choices among alternatives shown during normal
use. The frozen protocol, source and fold results are in
`build/test-reports/now-patterns-four-hour-branches/`. The replay accepts
`--hour-bin 6` for the time-window sensitivity check.

## Musical likeness

The November 25 frozen Library snapshot had 8,072 prepared recordings. Replaying
13,577 retained source profiles under the current musical-profile code restored
independent sound for 1,718 recordings; the installed publications had none at
the current profile revision. Compatible measured Vibe fits were also absent at
capture. The [bounded pair replay](investigations/group_likeness_replay.py)
compares random, shared-relation and adjacent-sound pairs without scanning all
recording pairs. Its score is a relative engineering prior, not a validated
listener preference probability.

```sh
./scripts/test-library.py run --baseline b276713ff26342a0924526dca9cfacbc \
  --report /tmp/tuneconsole-1742-pairs-final -- \
  python3 -u experiments/investigations/group_likeness_replay.py
```

The former genre-only score gave different same-genre recordings a perfect
match without shared sound. The scored-pair proposal rejects that interpretation,
counts correlated sound and Vibe evidence in one channel, and limits shared
artist, album and playlist facts to one context vote. Album membership alone is
weak when artists differ: the snapshot includes three albums with more than 50
recordings, the largest with 118. Sparse coverage and coarse sound descriptors
remain limitations for later group moves, which must use the support signal and
independent evaluation rather than treating every high score as certain.

## Sparse musical neighbors

The November 26 Library snapshot had 8,086 eligible recordings, of which 8,069
were prepared. The [neighbor replay](investigations/group_neighbors_replay.py)
reconstructed current sound from retained source profiles and used the shared
Library scope, compatible direct measured Vibe fits, eligible playlist and album
relationships, and the active 360 leaf groups as boundary labels. It admitted
158 current measured Vibe recordings. Its bounded retrieval scored 781,682
candidates (96.9 per recording), retained 47,526 undirected edges, including
18,673 cross-group edges. The build took 9.30 seconds after input loading,
peaked at 124 MB process RSS, serialized keys and edges to 1.19 MB, and occupied 3.87 MB
in an in-memory SQLite table with the target endpoint index. Of the retained
edges, 25,637 had score below .52 or support below .5; the old cutoff is not an
admission rule. All 360 groups had a crossing; the twelve least-connected had
two to six, often with support .25. An exhaustive best-neighbor probe over
sampled small and large groups, low-metadata recordings, newly measured sound,
and groups with few crossings found best-score regret up to .027. These are
retrieval diagnostics, not listener preference labels or proof of useful On Air
transitions. The low-support boundary links need later traversal evaluation.
The supported-edge graph has 90 connected components: the largest contains
7,945 recordings, while 80 recordings are isolated. A fully traversable On Air
graph therefore needs an explicit treatment for recordings without a supported
link; the replay builder has no such fallback. One isolate,
`Ritmo de la noche`, had three ready audio samples from November 17. Its stored
Vibe measurements used an older input version, so this replay did not admit
their sound evidence while the current-version rebuild was pending.

On the refreshed C243 library snapshot `d6e6bd00792a4689bff08377cfa7be45`,
direct measured Vibes were available for 837 recordings. Adding bounded nearby
Vibe-fit postings to candidate retrieval raised inspected pairs from 781,426 to
821,349 and retained edges from 47,550 to 47,608. All 23 recordings with direct
Vibes but no recognized genre or provider sound gained supported neighbors;
the isolated count fell from 77 to 74. `Ritmo de la noche` gained three reported
neighbors, with scores .398, .388 and .387 at support .35. The build took 9.97
seconds after input loading. These measurements establish retrieval coverage,
not that those neighbors predict listening preference. Full results are in
`/tmp/tuneconsole-1743-measured-retrieval-detail/output.log`.

```sh
./scripts/test-library.py run --baseline 87db85f09a45453d97a6c5e57ed8321d \
  --report /tmp/tuneconsole-1743-neighbor-replay-current -- \
  python3 -u experiments/investigations/group_neighbors_replay.py
```

Publishing adjacency inside the immutable musical-group generation was rejected:
new playlist, artist or measured-sound evidence would rotate every group version
even when membership did not change. The graph uses one mutable edge table;
rejected candidate scores are discarded. Current membership lives in flat
`taste_groups` and `group_members` tables.

The [grooming probe](investigations/group_grooming_replay.py) used the same
November 26 snapshot. Of 13,808 directed links supported by independent sound
or measured Vibes, 9,324 crossed current group boundaries. A diagnostic rule
requiring two sound-supported neighbors and a relative .05 fit advantage found
403 possible moves. A stricter rule requiring the destination's second-best
sound-backed link to beat the source's strongest sound-backed home link still
found 321. That probe counted two tracks by one artist as two confirmations and
ignored useful style and artist links in the current group. The refined
[placement rule](../src/yt_playlist/rec/group_grooming.py) counts destination
links from distinct artists, compares them with all supported home links, and
uses a small move margin. It proposed 130 placements on this snapshot. These
are still diagnostic proposals: among 84 with enough independent sound evidence
in bounded samples of other members from both groups, 55 had better sampled
destination fit and 29 had better sampled current-group fit. That held-out
comparison uses the same likeness scorer, so it tests whether sparse selected
neighbors represent the broader group, not whether the scorer predicts the
listener's preference. The implemented decision probe now checks up to 32 other
members per group, excluding the links that nominated the move, and rotates
that sample on later visits. On refreshed baseline
`d6e6bd00792a4689bff08377cfa7be45` (November 26, schema C243), it proposed
135 placements among 8,068 graph recordings. The broader check confirmed 29
moves between populated groups and one move from a singleton group; 22 lacked
enough sound evidence in the current group, four in the destination, and 66
did not improve sampled fit by the move margin. Thirteen further singleton
moves were deferred because the broader destination sample was far weaker than
the two selected links. Checking every locally eligible adjacent group rather
than only the first local choice produced 34 supported selections, eight with
a different destination than that first choice. Size only breaks ties between
close broader fits. These are diagnostic results;
membership writing and the flat-group cutover remain pending. For a small
group with no unlinked peers, the check uses the already scored strongest home
link as its baseline, while still requiring a separate destination sample.
The replay took 34 seconds including graph construction and pair checks. Group
labels are not genres, and
a cross-label match does not by itself establish a bad move. A pair's capped
support of 1.0 is input weight, not a confidence estimate. The initial probe
was rejected as a membership decision rule; group moves are not rejected.

A group name uses a sufficiently covered majority of known genre tags, a supported
pair of distinct styles, a measured sound trait, or artists represented across
the group. Distinct secondary genres can separate groups with the same broad
style. Existing small groups can use named member artists as examples when
tags are sparse; this does not license a weakly described new group. Missing
tags cannot erase a previously supported description, and new labels do not
use numbers or individual song titles to distinguish groups. When existing
labels block a supported name, reassign the shortest chain of supported
alternatives instead of retaining an old song-title label. Unrelated names
and group identities stay unchanged; names reserved for new groups remain
unavailable to the refresh.

A private 128-recording edge grooming batch took 25.3 seconds after first graph
publication and left 47,533 edges, compared with 47,605 before the batch. The
two-ended nomination check retained links that one endpoint still favored. An
identical repeated batch left the same 47,533 edges.

A four-artist split probe was rejected because it proposed 181 new four-track
groups on the November 26 baseline, worsening fragmentation and leaving too few
tracks for a Mix Tape. Requiring four measured artists and strict improvement
for every member also failed: on the December 3 baseline
`0af0ddac8aef45ad8aaa81603ae800c7`, normal worker replay made 52 join attempts
and 418 split attempts without a join or split. Those coherence requirements
are superseded. The [current splitter](../src/yt_playlist/rec/group_fission.py)
divides oversized groups into similarly sized parts using relative fit to two
contrasting members, retaining at least twelve songs in each part. Small-group
joins prefer musical destinations with room without requiring every member to
improve its fit. Balancing precedes individual refinement; later cyclic passes
improve membership. Musical metadata can support balancing before audio arrives.

A private C243-to-current upgrade, flat migration and first live grooming batch
on that baseline exercised the draft publication path. The initial graph took
30.64 seconds; the 128-recording batch took 20.25 seconds and left 47,536
edges and 361 current groups, one more than the migrated starting set. All
foreign keys passed. Batch publication unions links nominated by either
endpoint before updating both endpoints. Report:
`/tmp/tuneconsole-1744-live-worker-coherent`.

Current grooming admission allows 120 seconds of cumulative runtime per ten
minutes. Each bounded batch returns to the serialized worker so other jobs
can run; the existing one-minute admission spacing still applies. Failed,
cancelled and successful attempts all consume the allowance, which survives
restart alongside the committed sweep cursor. A deadline bounds the remaining
allowance, without publishing an incomplete batch or changing ranked pools.
Sweep estimates must use measured visits under this budget, including reserved
periodic progress and ongoing enrichment, rather than counting publications.

The [flat Home capacity replay](investigations/group_flat_home_replay.py) joined
the current Home ranked pools to the active leaf memberships and the replayed
sparse graph on the same baseline. Among 360 groups, Explore had twelve ranked
recordings in 106 own groups, 310 after adding the strongest adjacent group,
and all 360 after four adjacent groups. Wheelhouse had 104, 307, and 357 at
those steps, then all 360 after eight. Comfort had 31, 200, and 309, with 46
still short after eight. Combined counts do not establish a truthful card from
one group. A separate ready-destination check found Explore and Wheelhouse had
356 groups with a complete own or direct-neighbor pool and all 360 within two
group hops. Comfort had 289 and 360 respectively. These are upper bounds before
playback exclusions, artist and album variety, and any active Vibe filter.
On a private flat-migrated snapshot with the current sparse graph, deriving all
weighted group adjacency from current Library membership and 47,000-plus stored
edges took 0.263 seconds and returned 6,452 directed group links across all
360 groups. This is a one-workspace read cost, not a Home end-to-end timing.
Report: `/tmp/tuneconsole-1744-adjacency-read`.
Flat Home serving should route a small group's allocation to a nearby group
that itself has a full eligible card, keeping the displayed group name
truthful; it must check eligibility at selection time. Report:
`/tmp/tuneconsole-1744-flat-home-single-group`.
