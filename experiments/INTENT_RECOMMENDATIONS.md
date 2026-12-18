# Recommendations from listening and deliberate choices

## Decision and direction

**[Model plan](#model-plan).** Replace SVD and personalized PageRank
for preference with a model of how each listener responds to music.
Keep the [artist similarity ensemble](#artist-similarity-and-discovery)
and [track SVD](#track-svd-and-listening-days) for finding related
music. Retain NOW, TODAY, RECENT and PERMANENT
as the four evidence layers. Keep the likeness graph and its dynamically
balanced groups.
The replacement must work for someone who uses only generated lists
and albums, someone who plays their own playlists, and someone who
listens to one artist. Many unrelated interests can coexist and change.

The [Taste Model UI plan](#taste-model-ui-plan) is part of the model
migration. Update each explanation, setting and preview alongside the
model it describes. Track the work in the [UI checklist](#taste-model-checklist).

The [listener model](LISTENER_DIMENSIONS.md) came close to the reconstructed
SVD and PageRank benchmark on generated lists. It edged ahead when we
removed direct playlist inputs from the benchmark. That makes a model independent of
playlist membership worth pursuing. The criterion for switching is better
recommendations for the intended use. This replay alone cannot establish
an improvement in live recommendations.

### What to learn about a listener

| Question | Evidence and implications |
| --- | --- |
| What do they keep coming back to? | Estimate lasting affinity from independent returns, repeated listening dates, deliberate choices and responses to recordings, artists and releases. Removing older responses and commands cost 1.65 points of weekly top-three completion. |
| What do they want now? | Honor current requests and controls immediately. [Adding direct choices](INTENT_FOLLOWUP.md) improved the share of alternatives beaten on later requests from 57.8% to 62.0%, with little change on later ratings. The tested four-stage scoring formula showed no consistent ranking advantage. |
| When is a repeat unwelcome? | Track time and intervening plays separately from affinity. Only 2 of 19 same-session repeats finished, versus 185 of 199 on later dates. One date supplied 13 of those 19 and some may be retries. No fixed cooldown follows. |
| How familiar is this music? | Playback frequency and distinct listening dates carry information, even on generated lists. Interpret them alongside opportunities to listen, completions, skips, Next, pauses, Likes, skulls and returns. Placement or playlist membership alone supplies no vote. |
| How much evidence is there? | Start with the listener's usual rate for each response. Discount sparse or conflicting evidence. This improved daily completion forecasts over undiscounted estimates, though the listener's overall rate was just as competitive. |

Predict outcomes separately. A pause, an early exit and a skull have
different meanings. Keep missing observations unknown. Let the listener's
choices and responses guide breadth, discovery and tolerance for repeats.
The [calibration study](CALIBRATION.md) tested nine simulated listening
patterns. It supports avoiding a universal variety quota. The best time
scales and weights for different listeners remain open.

Use these estimates according to the listening goal. Wheelhouse can
balance lasting affinity, current interest and rest. Comfort can revisit
rested favorites. Explore can find unfamiliar library music near an
interest. Fresh can look outside the library. Album listening should
respect the chosen release and artist. These are proposed uses. In the
[purpose-specific tests](LISTENER_DIMENSIONS.md#24-contextual-decisions),
Explore Likes rose from 18.3% to 20.0% in just 11 sessions, while daily
Wheelhouse completion fell and the weekly comparison went the other way.
No single formula or target for each surface is settled.

### Matched results and the role of playlists

The [playback audit](BEHAVIOR_RESULTS.md) and [calibration study](CALIBRATION.md)
cover July 16 through December 15, 2026. The expanded sample contained
1,643 deduplicated starts from one listener on 69 dates, including 1,507
on generated lists, 67 on albums and 69 on ordinary playlists.

The [weekly replay](CALIBRATION.md#selection-replay) and
[listener model comparison](LISTENER_DIMENSIONS.md#25-integrated-selection) used eight cutoffs
from October 20 through December 8 and observed outcomes through December 15.
All rows below use the same **64 generated-list sessions on 32 dates**.
Take the first start per recording and rank three picks from at least
four eligible recordings with measured exits. Completion means reaching
85% of the recording. Average over ties, then sessions within each date,
giving dates equal weight.

| Weekly ranking method | Top-three completion |
| --- | ---: |
| Reconstructed SVD + personalized PageRank with playlist inputs | 90.4% |
| Same combination without direct playlist inputs | 87.6% |
| Listener model ranked by predicted completion | 88.1% |
| Earlier fixed combination of behavioral predictions | 84.1% |
| Earlier learned combination of behavioral predictions | 84.4% |

The listener model trailed the full benchmark by **2.3 percentage points**
(paired 95% interval −5.7 to +0.6). Removing direct playlist inputs cost
the combined benchmark **2.8 points** (0.6 to 5.6), enough to account
for the observed gap. The listener model's 0.5-point lead in that
comparison is a point estimate. The benefit appeared in the combination.
Neither SVD nor PageRank improved individually with playlist inputs.

Ranking specifically for Likes produced 12.5% versus 9.1% for the full
benchmark. That comparison included missing exits and selected different
songs on 31 dates. Ranking for returns trailed the benchmark. These
outcomes describe tradeoffs across different lists.

**Playlist coverage.** The current library had 132 eligible playlists
with at least two eligible recordings and no device-generated flag.
The eight historical cutoffs had 7, 11, 13, 14, 17, 21, 85 and 97
eligible unchanged playlists respectively. Neither count verifies
ownership or manual creation. The replay reorders music this listener
already heard. Their history and the shared catalog and graph can still
reflect playlist use. Results for listeners without curated playlists
and for album-only listening remain uncertain.

**Separate sensitivity check.** We ran the comparison without playlist
inputs separately from the standard trials. To reproduce it, load the
frozen `build/test-reports/intent-groups-20261216`
inputs with `selection_replay.inputs`. Copy each weekly fold, remove one
matching basket per playlist from `baskets` and clear `playlists`. This
preserves listening-day baskets and uses the heard-song fallback for
playlist centroids. Rerun `listening_inputs.incumbent` on the original
scored start times and recording IDs. Keep eligibility, groups, histories
and active dislike exclusions fixed. Average the two percentile ranks
with missing scores at the midpoint. Apply the same top-three calculation
and resample paired dates for the difference.

## What must stay fixed

All observations used to learn preferences pass through the
[four evidence layers](#four-evidence-layers). They determine how long
an observation matters and what qualifies for lasting influence.

Keep the live likeness graph and dynamically balanced music groups. A Like
can move a song up the list or increase interest in its group. It must
never move a song between groups or change a likeness score. Preserve
grooming, splits, joins, sizes and boundary traversal. Recompute personal
support against current membership after a move. Any review of playlist
evidence in likeness is a separate question from replacing preference.
Musical attributes describe likeness. Adding group history as another
preference input reduced weekly completion and breadth in the
[group comparison](LISTENER_DIMENSIONS.md#23-multiple-interests).
Keep On Air exclusively on graph traversal and exclude it from preference
training and evaluation.

## Original paired comparison protocol

The first tests below did not directly compare the proposed preference
layer against SVD and PageRank. Use **better relative ranking** as the
decision criterion. Report uncertainty and conflicting outcomes separately.
Keep the same music groups for all methods. No accuracy threshold.

1. Use new recording ratings as the primary preference outcome. Compare
   the first observable Mix Tape selection per offer against visible
   alternatives with recorded group identity as a separate allocation
   check. Measure the fraction of alternatives beaten, ties worth half.
   Give each listening date equal weight. Never train on headings as songs.
   Exclude On Air from preference training and evaluation. On Air is for
   graph traversal only and its behavior is outside this experiment.
2. Replay weekly from October 20 through December 15, with a December 8
   boundary. Use only earlier confirmed decisions and earlier safe
   co-occurrence evidence. Refit the installed SVD configuration. Use
   playlist contexts, and restart PageRank on group members, not Likes.
   Report both components and their rank average. Include a richer
   retrospective SVD comparison with musical baskets to check sensitivity.
   Compare neutral order, structural graph support, proximity to Likes,
   and signed preferences from explicit ratings at artist and group level.
   Score each artist and group as (Likes minus Dislikes) divided by
   (ratings plus two). Average those two estimates. Also report a blend
   giving half the rank weight to proximity to Likes. Freeze the formula
   before looking at results.
3. Independently check new explicit ratings, by rank within the same group
   and across the eligible catalog. Keep Likes and Dislikes separate.
   Report candidate losses, shortlist hits and full rankings. Repeat
   within the common modeled subset. Use an artist-held-out comparison
   for generalization. Current metadata and group assignments are a shared
   retrospective reference. No claim that these were the groups seen then.
   As secondary diagnostics compare ranks among that day's heard songs
   with an explicit action within ten minutes of playback, and test
   whether SVD trained on artist, album and musical facts alone can carry
   the useful part of the old model. Use the same five-neighbor rule as
   for content. Keep this exploratory comparison separate.
4. Rebuild current pools from the eligible catalog. Compare the production
   personal scorer with the alternatives on identical musical geography.
   Separate changes to group allocation from changes within groups.
   Inspect variety, repetition, exclusions and response to independent
   perturbations of playlist, play and explicit preference inputs.
   Verify Home assembly separately from outcome tests.
5. Exploratory follow-up after the first paired comparison. Measure
   signed support from earlier ratings one and two steps away on the
   existing likeness graph. Average the two steps with equal weights,
   normalizing each node's outgoing likeness times support to sum to one.
   Compare alone, with music-only SVD as a tie-breaker and on surviving
   links dated before the cutoff. Keep all edges and groups unchanged.

## Original experiment questions

Use the existing private library and five months of dated observations.
Run offline. Keep the installed library, user controls, workers and UI unchanged.
The [first pass](INTENT_EXPLORATORY.md) tested individual components.
The paired protocol above covered the initial ranking questions. The
later listening experiments and current direction are summarized at the top.

1. **[#2726](https://github.com/reubenfirmin/TuneConsole/issues/2726) Can we predict a listener's ratings?** Compare similarity to liked
   recordings, regularized logistic regression and shallow gradient-boosted
   trees on the same musical attributes. Compare with a constant predictor.
   Fit on explicit Likes and Dislikes only. Resolve reversals, remove withdrawals,
   group alternate uploads by recording, and keep untimed sync state out of
   historical training. Report class balance, ranking of later Likes versus
   Dislikes, uncertainty and performance for unseen artists. Check whether
   authentic choices add useful information. Do not interpret a classifier of
   rated songs as a calibrated estimate of enjoyment across all music.
2. **[#2727](https://github.com/reubenfirmin/TuneConsole/issues/2727) Can we find good candidates without playlist or play co-occurrence?**
   As a diagnostic only, rebuild sparse musical neighbors without playlist evidence. Compare those
   neighbors, content cosine neighbors and their union from identical deliberate
   seeds. Use comparable shortlist budgets. Measure later Like and Dislike
   retrieval separately, catalog reach, missing features, different artists,
   cold recordings and overlap. Include Discovery in the scope and report
   Discovery-only results. Inspect the cases the graph misses. Measure CPU cost.
3. **[#2728](https://github.com/reubenfirmin/TuneConsole/issues/2728) Do the resulting lists work?** Generate paired Mix Tapes, Fresh
   and Explore selections on the same library. Compare current output to the
   simplest viable intent-based approach and inspect actual songs, artist and
   genre spread, novelty, repetitions, gaps and exclusions. Check sensitivity
   to changed Likes, incidental plays and playlist membership. Replay visible
   choices with and without the existing contextual adjustment where recorded.
   Keep historical choice outcomes separate from present-day list diagnostics.
   Identify effects of holding any prepared pools or groups fixed.

Use the shared canonical Library and Library-plus-Discovery scopes. Record input
hashes, cutoffs, seeds, identity and eligibility losses. Freeze methods before
examining results. Use chronological evaluation with a later confirmation
period and a separate grouped check on current ratings. Today's metadata can
reconstruct musical attributes imperfectly. Never backdate current ratings,
feedback, group assignments or held-out behavior. An unchosen or unrated song
has no known preference label. Keep all song-level material private.

Use December 1 through 7 for the first forward check and December 8 through
15 for confirmation, with training frozen at the start of each period.
Use five primary-artist folds for the separate current-state check. Compare
pairwise ordering of Likes and Dislikes. Score the mean of the closest five
positive content vectors, a signed variant, logistic regression and 60
depth-two boosting rounds. Use equal class weights for fitted models.
Compare the first 100 and 500 unique retrievals. Rank by the strongest
seed link within each method and interleave by rank for the combined list.
Report both pure Likes and Likes plus verified intentional starts.

**Decision rule.** Prefer better relative ranking. Report coverage and
losses on actual lists alongside it.

## Earlier ranking results

The [additional experiments](INTENT_FOLLOWUP.md) cover deliberate
actions, memory, Listening Patterns and transfer between surfaces.
They support a distinction between predicting the next request and
predicting a lasting preference. The proposed combined replacement
did not outperform the baseline on both outcomes.

The [paired results](INTENT_RESULTS.md) separate within-group ranking,
group selection and list quality. The remaining design choices concern
calibration, allocation and the details of the cutover.
The graph and its automatic balancing are fixed throughout. Unchecked
items below are earlier proposals for review during planning.

- [x] Compare prediction, retrieval and final selections. Inspect losses
  from limiting recommendations to favorites.
- [ ] Separate exposure from intent in attribution and across time.
  Trace every consumer, including eligibility, artist affinity,
  list construction, group allocation, fallback, explanations and settings.
  Preserve explicit controls and the use of listening history for rotation.
- [x] Rebuild Home pools and test preference ordering separately from
  group allocation, keeping musical groups fixed.
- [ ] Match variety across consecutive boards to the listener. For Comfort, include rested
  music from supported artists and test rotation independently of rank.
  For Fresh, inspect available artists before relaxing caps to fill a card.
  Check that Explore retains unfamiliar artists.
- [ ] Compare **fully regenerated** lists on the same library with playlist
  membership and playback changed independently. Require identical preference
  scores for membership edits alone, preserved bans and working cold starts. Check repeated
  boards, group shares and contextual steering. Inspect the music. The current
  input perturbations isolate preference scores only.
- [ ] Switch consumers together, removing each superseded dependency with its
  last caller. Verify migration, audit and Taste Model screens against the
  serving path. No parallel replacement stack or permanent experiment switch.

## Model plan

### Four evidence layers

Keep all four layers and replace their vector-based scoring. Each layer
owns the qualification, decay, promotion and withdrawal of its evidence.
The listener model reads qualified evidence from all four. It cannot
reconstruct lasting preferences directly from raw history.

| Layer | Evidence it maintains |
| --- | --- |
| NOW | Active session observations, immediate requests and current intent. |
| TODAY | Evidence from earlier sessions today, with diminishing influence as listening changes. |
| RECENT | Temporary interests across days. Let them decay without reinforcement and check for independent returns over time. |
| PERMANENT | Established preferences that have earned lasting support. Allow sustained changes in behavior to weaken earlier preferences. |

Apply the same qualification principles to positive and negative behavior.
Many plays in one session count toward frequency but cannot substitute
for independent returns. Promotion carries the original evidence forward
without counting it again. Explicit feedback and exclusions take effect
immediately within their stated scope and remain correctable.

Two cases define the intended behavior for implicit listening.

- Playing Bob Dylan for a guest one afternoon can influence that session.
  Volume alone must not drive Dylan recommendations for the next two weeks.
- Exploring jazz for a few days can influence RECENT. Let it fade unless
  the listener keeps returning to it over time. Only then can it qualify
  for PERMANENT.

### Evidence and ownership

| Signal | Meaning and limits |
| --- | --- |
| Likes, Dislikes and withdrawals | Signed recording preference. Honor active exclusions immediately. A withdrawal cancels the vote. A synced Like supplies current state without a fabricated time. |
| Search selections, exact song clicks and independent deliberate returns | Evidence for that recording and current intent. Require an identifiable initiated action. A bare query or automatic continuation earns no approval. |
| Saved releases, album choices and returns | Interest in that release. Its individual tracks do not inherit a Like. |
| Mix choices | Use the alternatives actually visible and the musical promise shown. Assign credit at the chosen level. A heading is different from a song. |
| More, Less, dismiss, mute, snooze, known and direct controls | Respect direction, expiry and scope. Playlist feedback stays attached to that playlist. Familiarity alone has no preference sign. |
| Vibe selections, clears, time and situation | Context for this decision. A recurring morning Relax choice should affect matching situations only. |
| Imports and playlist membership | Placement, availability and task context. Membership alone carries no personal preference vote. |
| Listening on generated lists, albums and personal playlists | Use play frequency, independent listening dates, duration, completions, skips, pauses, replays and returns alongside explicit feedback. Keep missing observations unknown. |

Normalize actions once, preserving account, canonical recording, source,
episode, action identity, original time and when proof arrived. Deduplicate
linked events. Keep immediate controls separate from learned behavior.
Retain correction, expiry, replay across restarts and withdrawal.

### A. New models

| Model | Responsibility |
| --- | --- |
| Listener calibration | Estimate each listener's usual response rates and how much weight to give each qualified signal. Reduce the influence of sparse or conflicting evidence. |
| Listener model | Estimate affinity, current appetite, fatigue, familiarity and confidence for recordings, artists and releases. Keep simultaneous interests distinct. |
| Response predictors | Estimate completion, early exit, late Next, Like, skull, pause and seven-day return separately. Start with the [regularized regressions tested in replay](LISTENER_DIMENSIONS.md#method-and-reproduction). Fall back to the listener's usual rate when evidence is sparse. |

Share calibration across predictors and maintain these models together.
Recommendation strategies use the predictions as inputs to decision rules.
Their exact weights remain open.

### B. Models and supporting components to retire

| Retire | Reason and scope |
| --- | --- |
| Item2Vec | It competes with track SVD for the same job. It recovered fewer related recordings in [both checks](#relationship-retrieval-check) and has no separate consumer. |
| Track co-occurrence selector and daily embedding selection | Retired in #2784. Predicting first plays over 30 days could not tell us which model gave better neighbors or Cluster explanations. |
| Group-restart personalized PageRank | The [group ranks](../src/yt_playlist/rec/group_ranking.py) feed On Air through a co-occurrence graph. On Air must walk the likeness graph. Ordinary Home uses group assembly. The separate seed test below found little added value from repeated walks. |
| PageRank versus centroid experiment | Retire the allocation controls and comparison job with the two preference approaches. [Historical assignments](RECOMMENDATION_RESULTS.md#ranking-1853-and-57) were uncontrolled. Preserve past observations, general evaluation tools and paired previews. |
| Cold-track collaborative projection for Fresh | The [ridge projection](../src/yt_playlist/rec/content_projection.py) maps discoveries into the old track preference space. Use shared content, artist relationships and qualified listener evidence directly. Preserve the separate [placement of Library recordings without baskets](../src/yt_playlist/rec/model_calculations.py) for similarity. |
| Playlist taste centroids and played-track centroid fallback | Retire both collaborative and content versions of playlist-based preference and the fallback that averages past plays. Preserve distinct album and choice evidence in the four layers. Keep centroids of explicit seeds and Cluster branches for the requested task. |

Move each caller before deleting its dependencies. Remove only workers,
ranks, vector chunks, comparison jobs, settings and caches exclusive to
retired uses. Preserve playlists, listening history and explicit controls.

**Fresh coverage check.** In a pinned read of the local library, all
146 discoveries had both content vectors and projected vectors. Running
[Fresh selection](../src/yt_playlist/rec/surfaces.py) at the same time
with and without projection returned the same 142 scored recordings
after filters and caps. Only seven of the first 20 overlapped. Check
ranking quality separately and verify artist-only discoveries with
missing content before cutover. This sample contained no such gap.

### C. Models and policies to change

| Component | Change |
| --- | --- |
| Listening evidence | Normalize observations across generated lists, albums, personal playlists and direct selections. |
| Choice outcome attribution | Link visible offers, choices and subsequent outcomes to one episode. Keep exposure separate from the response. |
| Deliberate-choice interests | Route each action through the evidence layers at its actual scope. |
| NOW, TODAY, RECENT and PERMANENT | Extend the [evidence each layer handles](#four-evidence-layers) and remove obsolete scoring dependencies. |
| Listening patterns | Learn situational preferences from qualified evidence, time, weekday, session stage, listening gaps and musical trajectory. Account for visible alternatives and display position. Apply one contextual adjustment per decision. Explicit steering wins. |
| Adaptive group allocation | Allocate space across supported interests according to listener behavior. Keep unobserved groups neutral. Group size affects availability. |
| Personalized track scoring | Use listener dimensions and predicted responses according to the listening goal. |
| Wheelhouse and Comfort | Wheelhouse balances affinity, current appetite and freshness. Comfort favors rested, familiar favorites with established affinity. |
| Explore and Fresh | Explore ranks unfamiliar Library recordings. Fresh finds discoveries outside the Library through likeness and supported interests. |
| Album ranker | Use release and artist preferences while respecting the selected album. |
| Artist discovery | Keep the full artist ensemble. Use qualified artist interests to choose starting artists and rank discoveries. Replace the current track-vector and playlist-taste checks in [discovery ranking](../src/yt_playlist/rec/artist_bridges.py). |
| Track SVD | Restrict its use to recording relationships. Remove its influence on learned preference, including session tilts, taste centroids, album fit, discovery ranking and guest preference scores. |
| Similar Tracks and Clusters | Preserve [blended track neighbors and bridge explanations](../src/yt_playlist/rec/embed.py) and [Cluster expansion](../src/yt_playlist/rec/cluster_ranking.py) using track SVD and content. Keep the artist fallback for missing seed vectors. |
| Prepared candidate pools | Rebuild Library, Fresh and Vibe rankings with the replacement policies. Keep preference-ranked pools out of On Air. |
| On Air | Use graph traversal alone for selection, including startup, switches and replenishment. Remove preference and PageRank dependencies. |

### D. Models and capabilities to preserve

- Recording likeness, sparse musical neighbors, candidate nomination,
  dynamically balanced music groups, group placement and grooming.
- Artist similarity, including artist SVD, artist content, Last.fm and
  YouTube Music.
- Track SVD for explicitly seeded exploration. Retain the training
  baskets, shared co-occurrence fitting code, vector publication and
  coverage diagnostics for both SVD models.
- Track and artist content representations, metadata reconciliation,
  genre taxonomy and external discovery services. Keep Library and
  Discovery on a shared content basis.
- Musical character profiles, MusiCNN, audio descriptors and all six
  Vibe specialists.
- Eclecticism as a descriptive measure and DJ sequencing for ordering.

The original musical-attribute classifiers remain deferred. Neither
cleared the forward comparison.

#### Artist similarity and discovery

The [artist ensemble](../src/yt_playlist/rec/artist_model.py) answers
which artists are related. [Artist SVD](../src/yt_playlist/rec/model_calculations.py)
fits its own 48-dimensional vectors from distinct artist credits in each
eligible basket. It shares inputs with track SVD and can train independently
of the track vectors. Single-artist baskets drop out.

When both local scores exist, the defaults give 70% of the local rank
to co-occurrence and 30% to genre, era and audio similarity. Last.fm
and YouTube Music can add matches, including artists outside the Library.
The local snapshot had 4,221 artists with SVD vectors, 4,748 with content
vectors and 4,180 with both. Coverage establishes reach. The preference
replays did not isolate artist SVD's contribution to discovery quality.

The Related artists settings control the local blend and both provider
weights. For locally scored artists, add the Last.fm match multiplied
by 0.10 and the inverse square root of YouTube Music position multiplied
by 0.20 at default settings. For artists found only through providers,
average the available signals using those weights. Keep 65% of that
average when an eligible local alternative exists and the full average
otherwise. Zero provider weight removes that source. These controls
affect the next relationship query without refitting either SVD.

The [December 17 retrieval check](investigations/artist_retrieval.py)
held out 136 playlists, reduced each basket to distinct artist credits
and dropped singletons. Compare 111 unique playlists with at least five
of the 3,060 artists covered by both refits and published content. Draw
three seeds per list with NumPy seed 20261216, exclude those seeds and
share credit for tied results at rank 20. All runs used the same
candidate artists and omitted provider and preference signals.

| Local artist signals | Mean other playlist artists in top 20 |
| --- | ---: |
| Genre, era and sound | 1.28 |
| SVD without listening days | 1.15 |
| SVD with listening days | 5.34 |
| 70/30 blend without listening days | 1.49 |
| 70/30 blend with listening days | 3.91 |

The 1,282 multi-artist listening days can reflect playback of the same
lists. SVD recovered more of those collections. This does not establish
which blend produces better discoveries. Keep the existing defaults.
Published coverage was 4,271 SVD artists, 4,765 content artists and
4,233 in both. Reproduce with
`python -m experiments.investigations.artist_retrieval PATH_TO_STATE_DB`.
The canonical artist baskets had SHA-256
`fd7cb2f3387fb71b6c0f3dc7dc4ce20ffa87c756dce6dec723cf58304dbf8ea0`.

Keep these relationships available to artist discovery, onboarding,
playlist completion and Road Trip. [Discovery](../src/yt_playlist/controllers/discovery_preparation.py)
also supplies artists whose discographies can enter the album pool.
The [album ranker](../src/yt_playlist/rec/album_choices.py) separately
judges the release using qualified artist and release interests. A related
artist earns no automatic preference vote.

#### Track SVD and listening days

**Keep track SVD for Similar Tracks and Clusters.** It supports explicit
seed queries, expansion around multiple songs and finding a recording
that connects two parts of a branch.

**Retain listening-day baskets.** Keep all seven [sources of shared
membership](../src/yt_playlist/controllers/recommendation_evidence.py)
in the fit. These are eligible playlists, albums, artists, listening
days, genre families, decades and genre–decade combinations. A daily
basket includes each eligible recording once per account and local day.
The separate play-count weighting option was off in the local snapshot.

The [training code](../src/yt_playlist/rec/embedding_training.py) gives
each pair less weight in larger baskets. Positive pointwise mutual
information (PPMI) measures how much more often two recordings occur
together than their individual frequencies would predict. Truncated SVD
compresses those associations into vectors. Similar Tracks compares
the vectors using cosine similarity.

A morning of Bach and an afternoon of Slayer can create a shared
listening-day association. If those recordings repeatedly appear with
other music on separate days, their direct association can weaken on
refitting. There is no time decay. Unrelated listening alone does not
guarantee dilution, and the final vector similarity also depends on
indirect relationships. Accept occasional incidental links for seeded
exploration. Any personal preference inferred from those plays must
still qualify through the [four evidence layers](#four-evidence-layers).

#### Relationship retrieval check

Of 9,670 eligible recordings in the local snapshot, 9,592
had both published track SVD and content vectors, 62 had only SVD,
three had only content and 13 had neither. The published track SVD
covered 9,656 recordings at 128 dimensions.

The table reports the average number of other playlist members found
in the first 20 results from three seeds. Each playlist counts equally.

| Inputs excluded from fitting | Content | Track SVD | Item2Vec | SVD with content | One co-occurrence step | Seed PageRank |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| All playlist baskets | 0.243 | 9.208 | 6.568 | 2.524 | 9.965 | 9.984 |
| All playlist and listening-day baskets | 0.243 | 0.968 | 0.464 | 0.730 | 1.025 | 0.968 |

Listening days can reveal which songs were played together from the
same list. Removing them erased most of the apparent advantage. Even
then, the SVD and content blend beat content alone on 41 lists and
lost on nine. A single step from the seeds recovered about as many
members as PageRank. Neither walk used the production group restarts.
This test measures reconstruction of collections on one account. It
cannot establish musical likeness, enjoyment or the best blend weight.
Keep the existing likeness graph and balancing unchanged.

**Method.** On the December 16 local snapshot, remove one basket for
each of 132 eligible playlists, then repeat without the 1,386 daily
baskets. Deduplicate sorted playlists with at least five eligible
recordings, leaving 125 lists. In sorted order, shuffle each with one
NumPy generator seeded with `20261216` and take the first three songs.
Exclude those seeds from results. The original experiment refit [SVD](../src/yt_playlist/rec/embedding_training.py) and Item2Vec
at 128 and 64 dimensions respectively. Keep the published content vectors.
Average similarity to the closest seed and the seed centroid, then blend
percentiles at 70% SVD and 30% content for the combined column. Compare
one step and [PageRank](../src/yt_playlist/rec/ppr.py) from equal seed
weights on the same co-occurrence graph. Split credit at tied cutoffs
and count only positive walk scores. These are offline retrieval checks
before live list filters.

The SHA-256 of the compact JSON array containing the sorted test lists,
canonical baskets after playlist removal and sorted eligible recording
keys was `8465903c1fa1cbb0945bc7ea1390ddec6094e70f006bc578a245ea23d820623a`.

**Matched SVD check (#2781).** The [December 17 rerun](investigations/track_retrieval.py)
held out all 136 playlist baskets. With 1,386 listening-day baskets the
128-dimensional fit covered 9,232 recordings. Without days it covered
8,558. Restricting both seeds and results to the same 8,558 recordings
left 114 distinct playlists with at least five songs. Using the shuffle
and tie policy above and equal weight for the nearest seed and centroid,
SVD recovered **7.07** other members per 20 results with days and **1.28**
without. Cluster expansion with 30% content recovered **2.49** and **0.96**
respectively. Keep daily associations for retrieval. Playing a list
can explain this advantage without establishing a preference for its songs.

Published coverage was 9,697 track vectors and 9,645 content vectors
across 9,712 eligible recordings, with 9,643 in both spaces. These counts
measure availability independently of listener evidence. Reproduce with
`python -m experiments.investigations.track_retrieval PATH_TO_STATE_DB`.
The canonical source baskets had SHA-256
`f6f6c31476cecd0991afacd0f3f9ebdeb0409603c4ad2f6af45fc4d2d6ae12bd`.

### E. Dependencies and serving

- Listening evidence and choice attribution supply deduplicated
  observations to the four evidence layers.
- Listener calibration uses qualified evidence from the layers. The
  listener model uses that calibration and each layer's evidence to
  estimate its five dimensions within the permitted time horizons.
- Response predictors use those dimensions and share the listener's
  calibrated baselines.
- Relationship baskets feed independent track and artist SVD fits.
  Track vectors support Similar Tracks and Clusters. The artist ensemble
  supplies neighbors for discovery. The listener model determines which
  artists to explore and how to rank the resulting candidates. Shared
  membership and co-listening cannot bypass the four evidence layers
  to become personal affinity.
- The likeness graph supplies related candidates and music groups.
  Listening patterns supply context. Adaptive group allocation uses
  supported interests and context to distribute space across groups.
- Each recommendation strategy combines eligible candidates, predictions,
  context and explicit controls. Vibe specialists supply musical suitability
  when requested. DJ sequencing orders the selections.
- Subsequent responses return through attribution and the evidence layers.
  On Air stays outside preference learning and ranking.

Workers maintain musical features, neighbors, groups and each listener's
response history. Prepare eligible candidates and personal scores.
Live selection applies the matching context, explicit requests, bans, diversity,
version exclusions, rotation and sequencing. Let the listener's scope and
the evidence for different interests determine the breadth of selection.
Respect a single artist or album request throughout. Resolve
playable sources after selecting canonical recordings. Feed subsequent actions
back through attribution. Keep training off the playback path.

| Surface | Use of shared models |
| --- | --- |
| Home Mix Tapes | Allocate interests, then select and sequence songs. Keep familiar deep cuts, rediscovery, Fresh and favorites. Use supported favorites and artists for affinity, exposure for novelty and rotation. |
| On Air | Graph traversal only. Outside preference ranking. |
| Fresh, Explore and discovery | Score unfamiliar music in the common space. Explore can move further from the seed. Preserve the distinction between rediscovering the library and new discoveries. |
| Artists and albums | Combine musical proximity with supported artist or release interests and feedback. |
| Similar tracks, Clusters and playlist completion | Use the requested seed or playlist for task-specific similarity. Apply personal ranking only where intended. |
| Road Trip, Revisit, TV, guest snapshots and other consumers | Trace vector and prepared-pool dependencies, migrate explanations and portable snapshots, and retain each feature's eligibility and sequencing rules. |

### Dependency inventory for the cutover

Start at [catalog scope](../src/yt_playlist/repos/catalog_query.py).
`library_recordings_sql` includes a saved source, eligible listening or a
current Collection album track. `enrichment_recordings_sql` adds Discovery
and retains the two membership flags. Both exclude redirected recordings.
Compare by recording before resolving a playable upload or local file.
A change to a candidate's eligibility is different from a change to its
preference score.

| Current input and preparation | Consumers and behavior to compare | Migration owner |
| --- | --- | --- |
| Exact plays and calendar history, player responses and commands | [Listening evidence](../src/yt_playlist/library/listening_evidence.py) supplies session, recent and durable evidence. Choice reports supply mix, album and track interests. Preserve occurrence counts, date precision, withdrawals, steering and scoped exclusions. | #2764 through #2771 |
| [Taste contexts](../src/yt_playlist/rec/taste_context.py) weight playlist centroids by listening in both vector spaces, using uniform weights if no list has plays. Only the collaborative path falls back to the heard-song centroid when all contexts are empty. | [Personal scores](../src/yt_playlist/library/personal_scores.py) caches both spaces. [Pool preparation](../src/yt_playlist/composition/pool_composition.py) and live surface queries consume them. Preserve independent album and choice evidence and remove the vector tilts. | #2785, #2795 and finally #2820 |
| Group learning, context, candidate pools and [Home assembly](../src/yt_playlist/rec/group_home.py) | Compare group shares separately from Wheelhouse, Explore, Fresh and Comfort ordering. Check successive boards, artist and version limits, steering, bans, rotation, Vibe fit and DJ order. Preserve likeness, grooming and balancing. | #2780 and #2786 through #2793 |
| [Album choices](../src/yt_playlist/rec/album_choices.py) read collaborative taste. [Discovery](../src/yt_playlist/composition/discovery_composition.py) passes it to artist bridges. | Replace playlist fit and the personal vector check. Keep saved releases, returns, artist neighbors, discographies and temporary album controls separate. | #2791 and #2792 |
| [Fresh selection](../src/yt_playlist/rec/surfaces.py) and discovery evaluation use the cold-track projection. | Compare Library and external candidates separately, including missing content. Remove projection use in discovery, evaluation and health. Preserve Library orphan placement. | #2789, #2794 and #2814 |
| [Daily model decisions](../src/yt_playlist/rec/worker_tasks.py) and embedding publication | Remove Item2Vec, daily selector, first-play forecasts and exclusive artifacts. Keep independent artist and track fits, all seven baskets, coverage, Similar Tracks, Cluster seed and bridge scoring. | #2781, #2782 and #2784 |
| [Playlist suggestions](../src/yt_playlist/composition/suggestion_composition.py) read members, genre regions and artist neighbors. | Completion already uses artist relationships within compatible regions. Preserve scoped suppression, muted artists, version checks and playlist-specific feedback. | #2796 |
| [GroupPass](../src/yt_playlist/rec/group_ranking.py) publishes group PageRank. On Air seed offers and candidate scores use personal priors, context and recent history. | Check startup, switch and refill independently of preference. Retire the worker pass, transition cache, ranks, PageRank controls and allocation experiment. Retain historical assignments. | #2733 and #2783 |
| [Road Trip](../src/yt_playlist/composition/road_trip_composition.py) reads cached driver scores. [Revisit](../src/yt_playlist/rec/home_prepared.py) prepares playlist, album and track pools separately. | Preserve passenger and artist constraints, recency, exclusions and page rotation. Do not introduce a personal score where selection only needs recency. | #2797 and #2798 |
| [TV](../src/yt_playlist/rec/tv.py) interleaves ranked Home lanes and draws Fresh seeds. [Guest export](../src/yt_playlist/library/taste_share.py) serializes contexts and vectors. | Rebuild the video pool with playable video filters. Replace portable preference inputs while retaining seeded musical connections and guest isolation. | #2800 and #2799 |
| Taste readings, choice snapshots, [listening comparisons](../src/yt_playlist/library/listening_effect_inputs.py) and [Experiment](../src/yt_playlist/library/taste_experiment_preview.py) | Replace centroid readiness, influence charts, old score deltas and reconstruction on request. Compare saved reasons and effective settings with production output. | #2801 through #2819 |

#### Final callers to check before deletion

- **Track and artist relationships (#2781, #2782, #2784).** The [worker](../src/yt_playlist/rec/rec_worker.py)
  publishes [independent track and artist fits](../src/yt_playlist/rec/model_calculations.py).
  The upgrade removes daily comparisons, forecasts and restore points.
  Libraries serving Item2Vec need a new track fit. Existing SVD and artist
  vectors survive the upgrade. [Held-out checks](../src/yt_playlist/rec/eval_recs.py) remain available.
- **Radio (#2733, #2783).** [Stored positions](../src/yt_playlist/rec/stored_radio.py)
  reach [candidate priors](../src/yt_playlist/rec/radio_candidates.py) on
  initial selection and refresh. Once both stop reading them, remove
  `GroupPass.run`, its transition matrix, saved ranks and the alpha, iteration,
  tolerance and depth settings. The [Taste routes](../src/yt_playlist/web/routes/taste.py)
  expose a separate [experiment](../src/yt_playlist/rec/experiments.py).
  Retire card allocation and decision writes while retaining past results.
- **Personal scores (#2785, #2795, #2797, #2799, #2820).** The scheduled pool
  job prepares mix listening and personal scores before
  [recording ranking](../src/yt_playlist/rec/recording_ranking.py). Check
  explicit pool builds and live fallback reads separately. Move Road Trip
  off `driver_scores`, including its collaborative fallback, and change guest
  export before deleting the two cached score arrays and their refresh job.
- **Fresh (#2789, #2794, #2814).** Follow `cold_candidates` into
  `project_discoveries`. Remove the cached fit after Fresh, evaluation and
  health stop using it. Retain `_place_orphans` for Library similarity.

After these callers move, #2820 removes the remaining preference-only
readers and caches. #2821 owns upgrade and rebuild, #2822 checks Audit and
worker edges, and #2823 through #2825 compare independent input changes and
regenerated lists. Keep individual playback and ranking examples private.

## Taste Model UI plan

Replace the [current eleven tabs](../src/yt_playlist/web/templates/taste.html)
with nine. The five new views belong within those tabs. Their detailed
layouts remain open.

### Screen changes

| Tab | Current screens and changes |
| --- | --- |
| Overview | Keep the Library and activity summaries. Separate what played today from what changed in lasting taste. Link a change to its supporting evidence. |
| Listening & learning | Combine Recent & learning, the source history from Listening choices and Listening patterns. Give Activity, the four evidence layers and Patterns their own views. Move the duplicated layer explanation here from Taste profile. Coordinate with #1866. |
| Taste profile | Keep genre, era and artist summaries, eclecticism, Likes heatmaps and related groups. Replace the playlist influence chart with the listener model. Move group examples to Music. |
| Recommendations | Repurpose the rest of Listening choices. Keep the adaptive group allocation chart and four mix strategies. Show how context, predictions and controls affect actual selections, including albums and Revisit. |
| Music | Keep Music groups and Vibes as separate views here. Preserve group search, membership, automatic balancing and the fit and accuracy of all six Vibe specialists. Add track and artist relationships. |
| Feedback | Keep review, clear, unban, album feedback and mute controls. Bring playlist-specific feedback here from Recent & learning. Show scope, expiry and the effect of withdrawal. |
| Model health | Keep import, metadata, build and coverage checks. Separate track and artist retrieval quality from listener predictions and results by strategy. Remove automatic model selection, its first-play comparison and Fresh projection checks. Coordinate with #1695 and #1843. |
| Settings | Group controls by the decision they change. Link each explanation to the relevant controls here. |
| Experiment | Keep saved profiles, backup, restore, reset and paired previews. Remove comparisons tied to retired preference scores. The PageRank experiment can go without losing this tab. |

### New views to reserve

- **Evidence by layer** in Listening & learning. Follow one observation
  through NOW, TODAY, RECENT and PERMANENT. Show what counted, independent
  returns, why it qualified or expired and whether a recommendation changed.
- **Listener model** in Taste profile. Inspect a recording, artist or release
  for affinity, current appetite, fatigue, familiarity and confidence.
  Link each estimate to the evidence behind it.
- **Why this pick?** in Recommendations. Trace an actual pick or exclusion
  through candidate source, group allocation, context, response predictions,
  strategy, filters, rotation and DJ ordering where applicable.
- **Track and artist relationships** in Music. Explain a connection using
  likeness, co-occurrence and provider evidence as applicable. Identify which
  model supplied it and where it is used. A connection carries no approval.
- **Calibration and predictions** in Model health. Show the listener's usual
  rates, evidence available and predicted versus observed outcomes for all
  [seven responses](#a-new-models). Show where sparse evidence required a
  fallback. Assess recommendation results separately by strategy.

### Where listening preferences enter the engine

**Activity** covers albums, generated lists, personal playlists and direct
choices. Include play frequency, duration, completions, skips, pauses,
Likes, skulls and returns. Show which observations the layers accepted
and at what scope. A search needs an identifiable selection to supply a
seed. Playlist membership alone earns no preference. On Air can appear
in activity totals only. Remove learned startup and switch effects from
Patterns and exclude On Air from preference training, ranking and evaluation.

**Recommendations** explains four uses of shared listener estimates,
followed by shared variety and DJ ordering.

| Strategy | Revised selection and explanation |
| --- | --- |
| Wheelhouse | Find overlooked music within supported interests and by deliberately chosen artists. Remove the shared-playlist fallback and most-played artist test. |
| Explore | Prioritize little-heard library tracks within those interests. A low count means an opportunity for rediscovery. |
| Fresh | Retrieve outside the Library using the same musical attributes and preference evidence. Explain which interests and controls applied. |
| Comfort | Rotate rested favorites and music by supported artists. Preserve the release-era fallback for insufficient candidates. Remove the minimum play count as proof of affinity. |

**Listening patterns** estimates when an interest matters. The existing
Mix Tape group draw tries its own context, then Home Vibe evidence, then
listening context.
The first applicable correction wins. Explicit steering and supported live
intent suppress it. Keep this precedence and show the affected decision,
visible alternatives, evidence days and paired rank. Distinguish automatic
placement from the listener's subsequent response when migrating context.

### Settings and Experiment

| Current Settings view | Changes |
| --- | --- |
| Main controls and Genres | Keep breadth, explicit steering and genre preferences. Move recent play and Like weights to Evidence. Remove controls tied exclusively to retired vector scoring. |
| Learning | Split into Evidence and Listener model. Evidence owns attribution, signal strengths, time windows, decay and promotion across the four layers. Listener model owns calibration, confidence, fatigue and prediction settings. |
| By feature | Split Ranking & feedback by purpose. Put allocation, Home, mix and album ranking, variety and sequencing under Strategies. Put group, Vibe, track, artist and Cluster tuning under Music. Keep discovery limits, pool preparation and playlist cleanup under Library & discovery. |
| Mix sources | Remove this screen and its shared-playlist fallback. Move surviving Wheelhouse controls to Strategies. Retire Experimental ranking, playlist-based album fit and Comfort's minimum plays as proof of affinity. |

Every tunable model weight, threshold, window and limit belongs in the
[parameter registry](../src/yt_playlist/rec/parameter_specs.py) and in
Settings. Give each one a single home, units, bounds, default, reset,
affected decisions and when changes take effect. Display learned estimates
alongside their evidence. Keep implementation details such as batch sizes
out of listener controls.

Gaps to address when migrating the relevant models include the following.

- The [Settings builder](../src/yt_playlist/web/routes/taste_views.py)
  exposes 73 of 77 registered scalar parameters with adaptive groups and
  74 otherwise. The menu size is conditional and the retired experiment
  share is hidden. Learned adjustment fade and the current listening
  window are missing in both layouts. Expose the active fade and reconcile
  the window with the actual session clock before offering a control.
- The [lasting preference check](../src/yt_playlist/rec/permanent_taste.py)
  hardcodes three agreeing days, 1.5 net support and one deliberate-strength
  contribution. Plays alone cannot pass this check. Make promotion rules
  visible and adjustable. Verify independent returns over time can qualify
  for album-only and generated-list listeners without requiring ratings,
  while a single burst and a short-lived exploration still fade.
- The [artist ensemble](../src/yt_playlist/rec/artist_model.py) fixes
  YouTube's weight at 20%. [Discovery](../src/yt_playlist/rec/score_weights.py)
  uses default recent-influence settings and a fixed reduction. Expose
  retained weights and either honor shared settings or give a distinct
  discovery setting a clear scope.

Build Experiment profiles from the same registry in place of the current
handpicked 30 numeric parameters. Keep full settings backup separate.
Extend the [24-song Wheelhouse preview](../src/yt_playlist/library/taste_experiment_preview.py)
to the other strategies and Albums. Compare the same evidence and candidate
pool for ranking changes. Identify settings that require rebuilding or
refitting before their effects can be compared. Verify each active control
reaches its production calculation, survives backup and restore and resets
to its registered default.

### Taste Model checklist

- [ ] Map every tunable parameter to its calculation and Settings group.
  Resolve the missing controls, hardcoded weights and ignored overrides
  identified in [Settings and Experiment](#settings-and-experiment).
- [ ] Apply the [nine-tab layout](#screen-changes). Move existing features
  to their new homes and remove obsolete panels and controls as their
  models retire.
- [ ] Connect the [five new views](#new-views-to-reserve) to the evidence,
  estimates and decisions used in production. Check an actual recommendation
  against its explanation and the settings in effect when it was made.
- [ ] Verify that independent returns can build lasting taste without ratings,
  temporary interests fade and On Air stays outside preference learning.
- [ ] Extend Experiment profiles and paired previews across strategies and
  Albums. Test parameter changes, reset, backup and restore against the
  calculations they affect.

### Cutover checks

Update Audit's Model map and worker dependencies with every adopted change.
Migrate derived state without losing history, explicit controls, playlists,
active sessions or valid settings. Rebuild and compare real outputs before
cutover. Verify cold start, incomplete catalog, changed tastes, interrupted
grooming, direct overrides and removal of all retired dependencies. A fixed
catalog with playlist edits alone must keep the same personal preference
scores. Playback can change preference estimates and rotation.
