# Recommendation optimization plan

Improve the music a listener deliberately chooses, enjoys and returns to.
Preserve variety, discovery, explicit controls and responsive local playback.
Measure musical likeness, personal preference and the fit of the next song
separately so we can tell which change helped.

## Working order

Finish the evidence audit before tuning anything. Then
design listening memory and run the musical similarity study independently.
Compare ranking methods first with today's inputs, then change one input at
a time. The sequence, metadata and Vibe studies can each reach a decision
without waiting for production changes.

| Step | Deliverable | Depends on |
| --- | --- | --- |
| 1 | A reproducible baseline and a list of questions the data can answer | Current serving paths |
| 2 | Agreed rules for learning, forgetting and correcting preferences | Evidence audit |
| 3 | Musical neighbor comparison and CPU cost | Matched recordings and independent judgments |
| 4 | Separate decisions on co-occurrence and PageRank | Baseline, then repeat with promising changes from 2 and 3 |
| 5 | Decisions on sequence, metadata and Vibe models | Relevant evidence from 1, with similarity first among transformer studies |
| 6 | Approved changes verified in the listening experience | A decision for each affected component |

The owner approved the implementation sequence. See the
[results and decisions](RECOMMENDATION_RESULTS.md) for evidence, scope and
remaining limits. Preserve the existing settings and playback session.

## 1. Establish what we can measure

Shared work for [#1853](https://github.com/reubenfirmin/TuneConsole/issues/1853),
[#57](https://github.com/reubenfirmin/TuneConsole/issues/57) and
[#2193](https://github.com/reubenfirmin/TuneConsole/issues/2193).

See the [decision traces and consumer map](RECOMMENDATION_BASELINE.md) for
the replay procedure and limits on historical reconstruction.

- [x] **1.1 Trace one real decision per surface.** On a private
  [library snapshot](../tests/README.md#local-actual-library-workspaces), start
  with On Air, then Home Mix Tapes and Albums. Follow eligible recordings,
  retrieved candidates, final order, visible alternatives, selection, playback
  and exact rating or exit. Show a complete example and a broken link wherever
  available. Count how many decisions survive each step, by day and episode.
- [x] **1.2 Map every consumer.** Trace basket inputs, song vectors, graph
  edges and saved PageRank positions through prepared and live paths. Include
  Explore, Fresh, artist and recording discovery, similar tracks, playlist
  completion, Taste, automatic model selection and Model health. Identify
  where a score describes a pool versus the final choice.
- [x] **1.3 Freeze [separate evaluation cases](RECOMMENDATION_BASELINE.md#frozen-evaluation-cases)**
  for song preference, menu selection and listening continuity. Record the source revision, snapshot,
  recording identities, candidate scopes, exclusion rules, random seeds and
  chronological splits. At each cutoff use only evidence available then.
  Exclude unreconstructable historical features and report lost coverage.
  Reserve untouched cases for confirmation. Keep personal data in ignored
  artifacts.
- [x] **1.4a Reproduce [visible menu rankings](RECOMMENDATION_BASELINE.md#paired-menu-replay).**
  Compare issued scores and display order on identical visible candidates.
  Report sensitivity by day and inspect lists where the orders disagree.
- [x] **1.4b Measure retrieval misses separately from ranking mistakes.**
  The current On Air replay distinguishes missing graph support from
  supported alternatives that lost within a tier. Historical retrieval
  and preference for unplayed songs remain unknown.
- [x] **1.5 [Audit song outcomes](RECOMMENDATION_BASELINE.md#song-outcomes-and-returns).** Trace recommended recordings through
  playback to new Likes and Dislikes. Separately check for deliberate replays
  and independent returns, such as finding the song through search. Require
  evidence of how the listener started the return. Keep ambiguous repeats
  unknown. Reproduce early On Air starts. Treat menu prediction coverage as
  a secondary check.
- [x] **1.6 Review proposed capture changes.** Carry launch clocks and both
  rating directions through the playback link. Keep unknown returns explicit.
  Capture candidate sets in isolated replay without expanding live storage.

| Question | Primary evidence | Also inspect |
| --- | --- | --- |
| Did I like the song? | New Likes and Dislikes tied to an exact play, with eligible play counts | Early skips, completion and unknown outcomes separately |
| Did I seek it out again? | Deliberate replays and independent returns by recording and account | Prior familiarity, time since exposure and follow-up time available |
| Which menu option would I choose? | Rank of the deliberate choice among options actually visible | Position bias, verified starts and saves |
| Does the music fit? | Blind judgments of neighbors and transitions on matched examples | Weak same-genre matches, missing audio, unfamiliar artists |
| Did the experience improve? | Changes to actual lists and later choices by surface | Artist repetition, discovery, coverage and time to first usable output |

An unplayed alternative has no observed listening outcome. Playback chosen by
the system measures exposure. A completed play can inform continuity, but it
cannot by itself establish endorsement. Report observational findings as such.

## 2. Define the listening memory handoffs

[#1694](https://github.com/reubenfirmin/TuneConsole/issues/1694) covers one
forward learning pipeline. Current short windows, choice interests and
historical replay still make separate decisions about the same evidence.

- [x] **2.1 Write the rules by source.** Cover Likes, withdrawals, dislikes,
  explicit song and menu choices, organic plays, generated completions, skips,
  steering and imports. Preserve account, original age, recording, episode,
  context and scope. Keep direct controls immediate. Never invent an order for
  date-only history or an action time for a synced Like.
- [x] **2.2 Specify each handoff.** NOW tracks the active session. TODAY
  carries earlier sessions on the listening day. RECENT consolidates independent
  support with source-specific decay. PERMANENT accepts only preferences that
  qualified while active in RECENT. Define what each stage stores, passes on,
  expires and contributes to scores. Activity counts may overlap. A learning
  vote must not multiply as it moves.
- [x] **2.3 Compare graduation rules.** Start with the current three agreeing
  days, deliberate support and net strength requirements. Compare allowing
  repeated independent organic listening alone. Test contradictory feedback,
  inactivity and withdrawal. Keep generated-only evidence from graduating.
  Preserve patterns such as choosing Relax in the morning.
- [x] **2.4 Walk through boundary cases.** Replay midnight, downtime, late
  completion proof, late metadata, group moves, duplicate imports and worker
  restarts. Compare continuous and interrupted processing. Expired support
  cannot qualify retroactively from evidence learned later.
- [x] **2.5 Agree on migration and calibration.** Show which existing learned
  weights have defensible provenance and how proposed rules change actual
  picks. Decide how to handle unprovable weights and undated imports before
  migration. Preserve raw history, saved music and explicit controls.

## 3. Test musical similarity first

[#2194](https://github.com/reubenfirmin/TuneConsole/issues/2194) builds on the
[sparse neighbor replay](README.md#sparse-musical-neighbors).

- [ ] **3.1** Freeze Library and Discovery examples spanning strong neighbors,
  misleading genre matches, different artists, group boundaries and sparse
  evidence. Obtain judgments independent of the current graph and model scores.
  The 214 blind trials are frozen. Independent listener judgments are missing.
- [x] **3.2** Compare current likeness and content scoring, full 200-dimensional
  MusiCNN vectors and one frozen MERT representation. Verify retained feature
  provenance and overlap before reuse. Compare on common audio first, then
  measure whole-library coverage with the missing-audio fallback.
- [x] **3.3** Inspect selected neighbors, group moves and discovery suggestions.
  Report whether better matches justify extraction and storage costs and
  whether group balancing and playback remain practical.
  Cross-group neighbors and Discovery overlap were inspected offline.
  No group changes were justified. Discovery-only audio was unavailable.

## 4. Decide which ranking components earn their cost

Judge recommendations first by subsequent song ratings and deliberate
returns. Report each outcome separately on comparable exposures with equal
follow-up time. Use menu choices to evaluate the options presented.

- [x] **4.1** Compare production with a baseline that retrieves supported
  musical neighbors of Likes and deliberate choices within each interest.
  Preserve exclusions, steering, rotation and sparse-library fallback.
- [x] **4.2** Add co-occurrence vectors alone, PageRank alone and both together.
  Compare catalog and listening-day baskets with deliberate-choice evidence.
  Hold the listener history and candidate pool fixed for scoring comparisons.
  Separately measure which useful candidates each method retrieves.
- [x] **4.3** Reconcile the original PageRank versus centroid comparison with
  current serving. Home uses group assembly. On Air uses PageRank in its
  starting score. Compare On Air with and without that contribution through
  the final selection. Use linked variation choices and listening for the
  original verdict where available. Keep the two conclusions separate.
- [x] **4.4** Present a decision per component and surface. Consider a distinct
  diversity benefit, uncertainty and CPU cost. Allow limited use or an
  inconclusive result. Remove the fixed experiment decision gate when revising
  that workflow. A missing comparison cannot establish a winner.

## 5. Run the remaining independent CPU studies

For every study in steps 3 and 5, follow the [experiment conventions](README.md).
Record extraction and fitting time, cold and warm inference, cached scoring,
peak memory and storage on the same CPU. Assess browser feasibility separately.
Keep training off the playback path. Use supported local evidence only, with
no YouTube audio downloads.

- [x] **5.1 Next track** ([#2195](https://github.com/reubenfirmin/TuneConsole/issues/2195)).
  Separate exact imported sequences, automatic playback and deliberate next
  choices. Compare current order-sensitive On Air scoring, last-song similarity,
  a decaying average, simple transitions and one small transformer. Test opposite
  orders of the same songs and later deliberate selections. Stop if the data
  only establishes how well we reproduce autoplay.
- [x] **5.2 Metadata** ([#2196](https://github.com/reubenfirmin/TuneConsole/issues/2196)).
  Rerank local-file metadata candidates against independently verified matches.
  Compare the current matcher, normalized text similarity and one small text
  encoder. Count missed candidates, false matches and unresolved cases,
  especially live versions, remixes and covers. Preserve identity checks.
- [x] **5.3 Vibes** ([#2197](https://github.com/reubenfirmin/TuneConsole/issues/2197)).
  Test whether frozen audio features add information where existing specialists
  disagree with independent human suitability judgments. Compare against a
  matched inexpensive predictor with fixed labels and mappings. Hold out
  artists and recordings. Report each of the six Vibes by domain. If suitable
  judgments are unavailable, retain the specialists and document the gap.
  Avoid repeating the [previous MERT studies](audio_lab/README.md).
- [x] **5.4** Summarize all four studies for #2193. Give a recommendation,
  strongest regression, evidence limits and cost for each. Keep adoption
  decisions independent.

## 6. Deliver approved changes one decision at a time

- [x] **6.1** Migrate learning state and move every affected consumer together,
  including choice interests, contextual learning, prepared pools and live
  scoring. Verify the agreed handoffs before changing ranking inputs.
- [x] **6.2** Apply each approved ranking decision. Remove superseded workers,
  stored ranks, experiment paths, settings and tests in the same delivery.
  Preserve saved playlists, active sessions and listening history.
- [x] **6.3** Update the [model map](../src/yt_playlist/model_catalog/) with
  every dependency change. Coordinate Model health with
  [#1695](https://github.com/reubenfirmin/TuneConsole/issues/1695) and the
  coverage findings in [#1843](https://github.com/reubenfirmin/TuneConsole/issues/1843).
  Keep detailed Learning charts in [#1866](https://github.com/reubenfirmin/TuneConsole/issues/1866).
- [x] **6.4** For each delivery, run affected tests and repository invariants.
  Repeat the frozen comparison and inspect actual output on a private library.
  Exercise cold start, partial enrichment, changing preferences, restart and
  ongoing grooming. Record regressions and unresolved evidence before review.
