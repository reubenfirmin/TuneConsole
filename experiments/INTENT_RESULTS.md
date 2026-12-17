# Preference ranking with musical groups held fixed

**Best average placement** came from scoring the existing likeness graph
with earlier explicit ratings and breaking ties with music-only SVD.
It edged out the reconstructed SVD baseline within groups and across
the catalog. The lead reversed on songs actually heard and on the subset
with common coverage. SVD retrieved more later Likes in the first 500.
The results favor testing this idea specifically for within-group order.
They give no general case for replacing every preference model.

December 16, 2026. [Study design](INTENT_RECOMMENDATIONS.md) and
[exploratory tests](INTENT_EXPLORATORY.md). Use these matched results for
the ranking comparison. The exploratory tests retain the separate
Discovery coverage, missing-feature analysis and model timings.

## What the scores mean

For a later Like, score the fraction of other candidates ranked below it.
For a Dislike, count those above it. Ties count half. Average within date,
then across dates. A neutral order scores 50%. This measures where rated
songs landed. Unrated alternatives have unknown preferences. No historical
Home impression or satisfaction is inferred.

| Method | Within group | Common coverage | Catalog | Heard that day |
| --- | ---: | ---: | ---: | ---: |
| New Likes / Dislikes | 179 / 9 | 130 / 2 | 186 / 10 | 171 / 10 |
| Rating dates | 42 | 38 | 43 | 42 |
| SVD with playlist contexts | 56.0% | 60.5% | 58.3% | 56.6% |
| Group restart PageRank | 45.7% | 41.5% | 45.6% | 48.8% |
| Equal rank average of those two | 51.4% | 50.9% | 53.1% | 53.8% |
| SVD adding current musical baskets | 54.1% | 55.8% | 54.8% | 53.6% |
| Likeness link strength alone | 47.9% | 49.6% | 51.1% | 49.4% |
| Artist and group ratings | 52.2% | 54.0% | 57.2% | 51.9% |
| Five closest Likes by content | 54.3% | 55.0% | 51.2% | 47.3% |
| Equal rank blend of ratings and closest Likes | 54.4% | 55.9% | 55.7% | 49.9% |
| Logistic regression | 53.7% | 51.7% | 53.1% | 50.3% |
| Boosted trees | 49.5% | 49.4% | 49.4% | 48.8% |
| Five closest Likes by music-only SVD | 54.6% | 53.5% | 58.6% | 54.3% |
| Earlier votes one and two links away | 53.7% | 54.0% | 54.1% | 49.9% |
| Nearby votes with music-only SVD breaking ties | **56.7%** | 56.0% | **58.7%** | 52.8% |

The last two rows are exploratory. Average signed votes one and two
steps away, weighting links by likeness times evidence support at each
step. Break equal scores by similarity to prior Likes in an SVD space
fit on artist, album and musical attributes. Neither playlists nor play
counts enter that fit. The existing graph can still reflect shared
playlist context. Nothing feeds preference back into likeness.

Against SVD the tie-breaker gained 0.7 points within groups (95% interval
−7.0 to +8.8) and 0.4 across the catalog (−7.5 to +9.1). It won 19 dates,
lost 22 and tied one within groups. Both December weeks favored SVD
(62.7% versus 59.2%, then 48.2% versus 47.0%). Using only surviving
edges scored before each cutoff reduced nearby votes alone from 53.7%
to 49.6% within groups. That partial graph misses removed and rescored
edges. The full current graph may contain information unavailable then.

The equal SVD/PageRank average is an experimental benchmark. Home uses
personal scoring with additional context, adjustments and fallbacks.
The blend beat that average by 3.0 percentage points within groups
(95% paired interval −6.4 to +12.2), and trailed standalone SVD by 1.6
(−11.3 to +7.7). It won on 22 of 42 dates against SVD. December 1–7
favored SVD 62.7% to 43.9%, December 8–15 favored the blend 59.8% to
48.2%. Removing the cold first week gave SVD 55.7% and the blend 54.6%.
The music-only SVD catalog advantage was 0.2 points before rounding
(−7.1 to +7.7). Intervals resample 5,000 whole paired dates, seed 2726.
They describe variability on one account. Weeks share training data.

## Rating discrimination and retrieval

Among eligible rated songs alone, the fraction of Like–Dislike pairs
ordered correctly was .833 / .708 for SVD, .658 / .767 for logistic
regression, .475 / .400 for trees and .483 / .567 for nearest Likes in
the two December periods. Only 40 / 3 and 30 / 6 Likes / Dislikes qualified.
In the separate five-fold current artist holdout (703 / 76 ratings,
481 artist groups), trees reached .754, logistic .605 and nearest Likes
.549. That test uses current ratings including sync. Trees failed to
generalize forward. The earlier exact-start experiment mixed in On Air
and is excluded. No Mix Tape heading was counted as a song.

Each cell below counts later Likes / Dislikes that made the shortlist
across eight cutoffs. Each recording gets one opportunity, with fractional
credit at tied boundaries. Smaller Dislike counts are better.

| Ranking | First 3 in group | First 100 in catalog | First 500 in catalog |
| --- | ---: | ---: | ---: |
| SVD | 41.8 / 0.3 | 6 / 0 | 30 / 0 |
| PageRank | 26.7 / 0.3 | 3.1 / 0 | 14 / 0 |
| Equal rank average | 31.9 / 0.2 | 6 / 0 | 19 / 0 |
| Closest Likes | 50.5 / 2 | 6.2 / 0 | 12.9 / 1 |
| Intent blend | 43.8 / 1 | 4.2 / 0 | 19.9 / 1 |
| Music-only SVD | 36.6 / 0 | 4.2 / 0 | 21.9 / 1 |
| Nearby votes with music-only SVD | 43.6 / 1 | 1.2 / 0 | 18.9 / 2 |

Closest Likes found more later Likes in the first three within groups
but also more Dislikes. On common coverage the Like advantage reversed
(39.9 versus 42.0). Catalog breadth alone did not predict shortlist hits.

## Group selection and Home

Of 79 first Mix Tape choices, 25 offers lacked group IDs, four picks had
no group and one lacked usable visibility. For 49 comparable decisions
across 15 dates, group rating support scored 47.1%, group size 47.4%
and display order 77.4%. On 44 with logged baseline weights, multiplying
those weights by one plus group support improved chosen rank from 39.3%
to 40.5% (−11.3 to +13.7 points). Two dates improved and one worsened.
19 of 147 group references lacked eligible members at their cutoff.
Restricting to 35 fully mapped decisions with weights gave 35.2% and
41.6%. Display order scored 75.9% across the 44. Allocation weights
are sampling weights. Position and exposure confound choice. No
conclusion about a contextual learner follows from this comparison.

On a separate pinned read, rebuild Home placements using the current
worker scorer and published embeddings, then run the same Home assembly
and completion for eight variants. All filled 24 boards plus one Fresh
card each. No within-card duplicates, active Dislikes, muted artists or
blocked songs surfaced in the checks. Counts cover 288 slots per lane
and 12 Fresh slots. Replacements are set differences per card.

The comparison below tests nearby votes with music-only SVD breaking
ties. It retains the Home pools, allocation and Explore novelty adjustment.

| Lane | Eligible | Replacements | Distinct songs, current / trial | Artists, current / trial | Unplayed slots, current / trial |
| --- | ---: | ---: | ---: | ---: | ---: |
| Wheelhouse | 9,683 | 104 | 288 / 288 | 220 / 223 | 66 / 65 |
| Explore | 9,691 | 76 | 277 / 277 | 214 / 216 | 94 / 97 |
| Comfort | 2,010 | 36 | 252 / 252 | 209 / 214 | 3 / 2 |
| Fresh | 60 | 0 | 12 / 12 | 4 / 4 | 12 / 12 |

The trial preserved all starting groups. Genre counts changed from
30 to 29, 39 to 41, 30 to 31 and 4 to 4 respectively. The separate
intent blend reduced Wheelhouse genres from 30 to 25. Changing only group preference while preserving size and
response estimates changed two Wheelhouse, three Explore and two Comfort
groups. Using rested Likes or positively rated artists for Comfort without
the minimum play gate expanded eligibility to 3,833. With direct rating
order and revised allocation Comfort fell to **251 songs by 126 artists**.
With the original allocation it fell further to 235 songs by 123 artists.
The variety loss came with the changed eligibility and ranking policy.

The current worker comparison retains current listening context and
controls. It uses full in-memory pools, recording ID tie order and no
year fallback. It cannot reproduce every published pool limit or past
board. No listener saw these experimental boards.

## Input checks and limits

* The five months from July 16 through December 15 included 4,416 live
  plays. Dated actions began October 25 (232 Likes, 15 Dislikes, 16
  withdrawals). Resolve changes per recording, omit prior subjects from
  targets and keep untimed sync out of training. Eight weekly fits from
  October 20 through December 8 yielded 218 / 13 new ratings. Dated
  availability and current eligibility excluded 32 / 3. Another 7 / 1
  lacked a group comparison. Pools ranged from 5,985 to 7,592.
* Use the shared `repos.recording_library.ENRICHMENT_SQL` population
  (9,982 Library, 53 additional Discovery). Historical ranking covers
  the Library. Current music facts, identity and eligibility are a
  retrospective projection. Fixed published membership covers 8,439
  recordings in 434 balanced groups. The snapshot has 39,828 likeness
  edges. Shared playlists can contribute to likeness as context.
  Personal scores never modify those edges or group boundaries.
* Fit 128-dimensional SVD on unchanged eligible playlists and earlier
  listening days, including available history before July. Allocate by
  playlist centroids weighted by listening days. The richer variant
  adds current artist, album and musical baskets on the same scope.
  Music-only SVD uses just those extra baskets and earlier Likes.
  PageRank restarts on group members on the co-occurrence graph
  (0.85, 50 iterations, tolerance 0.000001, depth 200). Compare reciprocal
  ranks across groups. These are reconstructed component scores.
* Missing scores get midpoint rank. Common coverage requires both SVD
  versions, content and PageRank graph membership. Heard pools use
  eligible recordings played on the action date. Targets require an
  account-matched start in the previous ten minutes that day. These
  pools condition on exposure and include other starts later that day.
* On 7,592 candidates, removing playlist inputs moved 6,458 richer SVD
  ranks by at least five percentile points. Removing listening inputs
  moved 6,118. Both moved zero direct preference or closest-Like ranks.
  Withholding 17 Likes (seed 2728) moved 596 direct ranks and 731
  closest-Like ranks, with zero SVD changes. These isolate scoring with
  scope and graph fixed. They do not simulate rebuilding the library.

## Reproduce privately

Use the [audit capture](RECOMMENDATION_BASELINE.md#replay-the-decision-audit)
for July 16 inclusive through December 16 exclusive, America/Costa_Rica.
Use Python 3.14, project dependencies and scikit-learn 1.9.0. Capture
into an unused private directory. The commands after capture reuse the
frozen inputs except for Home, which needs the corresponding publications.

```sh
db="$HOME/.local/share/yt-playlist/state.db"
out=build/test-reports/intent-groups-20261216
obs=build/test-reports/recommendation-5months/observations.json
python -B -m experiments.investigations.intent_replay "$out" --capture "$db" "$obs"
python -B -m experiments.investigations.intent_replay "$out" --observations "$obs"
python -B -m experiments.investigations.intent_replay "$out" --interventions
mkdir "$out/home"
python -B -m experiments.investigations.intent_home "$out/home" "$db" --now 1797457173
python -B -m experiments.investigations.intent_replay "$out" --report
python -B -m experiments.investigations.intent_home "$out/home"
```

SHA-256 for the observations was
`6bead88337697cf8da4caf3e638b3702a88ba84b5c164f1aba94d907e4b5f929`.
The replay input was
`58612ef3cd149f7cfa807bca8161ca873f763350df5bf3e180d36b6c98259fd1`.
The Home membership fingerprint was
`512707358222ee0c660c0dc2d229294c9c2210a2004bcd0f62bae480ef6cb3f1`.
