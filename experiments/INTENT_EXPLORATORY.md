# Exploratory recommendation tests, December 16, 2026

Use the [paired comparison](INTENT_RESULTS.md) for the decision. This first
pass used different candidate sets, a separate graph rebuild and frozen
list inputs. It lacked a matched comparison against SVD and PageRank.
The On Air trials here are excluded from the preference study. On Air
should only walk the likeness graph.

## 1. Predicting explicit ratings

Each value is the fraction of Like–Dislike pairs ordered correctly, counting
ties as half. A constant scores .500. Compare within a row.

| Evaluation | Scored Likes / Dislikes | Closest Likes | Subtract closest Dislikes | Logistic | Trees |
| --- | ---: | ---: | ---: | ---: | ---: |
| Dec 1–7, trained through Nov 30 | 48 / 3 | .424 | .521 | .604 | .479 |
| Dec 8–15, trained through Dec 7 | 32 / 9 | .524 | .583 | .667 | .399 |
| Current ratings, unseen primary artists | 698 / 76 | .556 | .544 | .626 | .766 |
| Same test excluding synced Likes | 481 / 76 | .569 | .556 | .645 | .859 |

Five months contained 232 dated Likes, 15 Dislikes and 16 withdrawals. All
263 resolved to recordings. The first dated actions were in October and
14 Dislikes came in December. After resolving changes, the two training sets
had 137 / 1 and 184 / 4. Restrict evaluation to new rating subjects. One
confirmation Like had no usable content. Of 27 linked intentional starts,
zero and three extra distinct seeds qualified before the respective cutoffs.
Adding them left both positive-neighbor results unchanged.

Logistic regression led both forward tests. Its confirmation score had a
95% day bootstrap interval of .250–.782. Its paired difference from closest
Likes ranged from −.063 to +.288. Each period covered six rating days.
Resample whole days 2,000 times, keeping draws with both outcomes. Treat
these intervals as descriptive given the few independent dates. Trees won
every current artist fold and failed both forward checks. Removing sync
did not explain the gap. Today's artist test answers a different question
and cannot substitute for predicting later choices.

The current test matched 786 of 870 rating keys in scope, including 226
synced Likes. Twelve Likes lacked content. Pool predictions from five
stratified folds keeping each primary artist together, with 480 artist
groups and artist-level resampling. Use normalized 255-column content
vectors, five nearest examples per sign, balanced L2 logistic regression
and 60 depth-two boosting rounds. The confirmation fit and catalog score
took about 7 ms for logistic regression and 137 ms for trees on one thread.
Unrated songs never served as negatives.

## 2. Finding candidates

On 9,243 currently unrated recordings, starting from 710 active Likes, count
any positive link as reach. Weak links can still yield poor choices.

| Retrieval | Reach | Discovery-only of 90 | Artists in first 500 | Tracks by artists without a seed in first 500 |
| --- | ---: | ---: | ---: | ---: |
| Sparse musical links without playlists | 3,850 | 25 | 136 | 45 |
| Content cosine | 9,084 | 90 | 345 | 366 |
| Interleaved ranks | 9,107 | 90 | 291 | 223 |

The graph added 23 otherwise unreachable recordings. Of 171 recordings
with missing or zero content, 155 lacked a genre. The rebuild checked
887,673 candidate pairs in 6.9 seconds and retained 61,914 undirected
links. Reading features took another 3.7 seconds. Computing all three
shortlists took 27–42 ms per cutoff.

Exclude previously rated subjects and verified starts from every candidate
set. The entries below count later Likes in the first 100 / 500 slots.
No method returned a later Dislike in the first 500. There were only three
and nine such ratings.

| Cutoff | Later Likes | Graph | Content | Interleaved | Shared graph and content in first 500 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Dec 1 | 48 | 1 / 1 | 0 / 4 | 0 / 2 | 25 |
| Dec 8 | 33 | 1 / 2 | 0 / 2 | 0 / 2 | 10 |

For confirmation, a uniform 500 from 9,831 candidates would average 1.68
later Likes. Adding the three extra starts reduced the combined result to
one. Even at unlimited depth, the graph reached only five confirmation
Likes. Of the other 28, content reached 27, including 22 by artists absent
from the seed set. One lacked both genre and usable content. Current
metadata and eligibility cannot reconstruct what was available or heard
at each historical cutoff. These are retrieval diagnostics, not exposure
adjusted estimates of satisfaction.

## 3. What changes in final selections

Compare current order, nearest Likes and logistic scores in that order.
Count changed songs by set difference per card, ignoring reordering.
Count distinct recordings and primary artists across all draws per method.
Similarity is mean adjacent content cosine, or seed to next song for On Air,
where both vectors exist. It favors content-based methods by construction.

| Surface | Slots | Replaced by Likes / logistic | Unique recordings | Artists | Genres | Similarity |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Wheelhouse | 144 | 40 / 48 | 144 / 144 / 144 | 112 / 110 / 110 | 21 / 20 / 26 | .422 / .426 / .397 |
| Explore | 144 | 50 / 48 | 132 / 132 / 132 | 98 / 101 / 102 | 24 / 23 / 26 | .381 / .394 / .408 |
| Comfort | 144 | 126 / 126 | 144 / 97 / 97 | 124 / 81 / 81 | 21 / 19 / 19 | .353 / .330 / .312 |
| Fresh | 12 | 8 / 8 | 12 / 12 / 12 | 4 / 4 / 4 | 4 / 3 / 3 | .545 / .758 / .758 |
| On Air | 100 | 27 / 27 | 96 / 95 / 96 | 89 / 89 / 87 | 21 / 20 / 22 | .437 / .449 / .441 |

* **Mix Tapes.** Twelve board draws filled every card. Wheelhouse included
  50 / 55 / 52 unplayed slots and Explore 55 / 56 / 55. One Explore draw
  kept its electronic and trance theme but doubled up on an opening artist.
  Restricting Comfort to rested Likes changed whole groups, including a
  rock mix replaced by a dance-heavy mix. Allowing eligible tracks by liked
  artists in a follow-up recovered 130 unique songs and 94 artists, with
  61 Like slots and .353 similarity. This still inherited today's prepared
  Comfort pool and repeated-play eligibility.
* **Fresh.** All 12 slots were unplayed. One artist took six slots even
  though the leading artist changed. An earlier live read had eight artists
  in the current list. Prepared pools and eligibility can change between
  reads. Only compare methods inside a single pinned read.
* **On Air.** Reusing the earlier protocol's 280 deliberate seeds for
  coverage, the existing graph supported 141 of 571 final candidates,
  the rebuilt graph 134 and content 560. Empty tiers numbered 43, 38 and
  one. Content covered 42 of the original 43 gaps. Coverage only requires
  a positive link. For the separate ranking comparison use current rating
  state, replace the prior and remove the play and Comfort bonuses from
  candidate scoring. Keep identical eligible tiers, random draws, continuity,
  group effects and steering. Some changes selected another track by the
  same artist. Others changed genre, including an electronic follow-up
  replaced by dance after a dance seed. This tests one step per stream.
* **Controls.** No sampled current Dislikes or within-card duplicates.
  Home also passed mute and suppression checks. Removing a fixed random
  tenth of Likes from neighbor scoring changed 3,267 scores, two Wheelhouse,
  eight Explore and two On Air selections. Eligibility stayed fixed.
  Injecting incidental counts and playlist fields into the frozen catalog
  changed zero personal scores. This verifies the isolated score function.
  Existing group formation, upstream pools and other production influences
  still require an end-to-end test.
* **Listening patterns.** Five recorded seed decisions on four days improved
  from mean chosen rank 8.50 to 7.81 of 16 with the existing adjustment,
  weighting days equally. One switch stayed third of three. No paired
  Mix Tape or Home Vibe scores qualified. Keep the adjustment scoped to
  its existing decisions. There is no basis here for a second learner.

## Reproduction

Use the [read-only audit capture](RECOMMENDATION_BASELINE.md#replay-the-decision-audit)
with July 16 inclusive and December 16 exclusive in America/Costa_Rica.
The source observations SHA-256 was
`6bead88337697cf8da4caf3e638b3702a88ba84b5c164f1aba94d907e4b5f929`.
The December 16 working tree used the shared `ENRICHMENT_SQL` scope
(9,939 Library and 90 Discovery-only) and one published content basis.
Use a fresh private report path and a research environment with the project
dependencies and scikit-learn 1.9.0. No fitted model is saved.

```sh
db="$HOME/.local/share/yt-playlist/state.db"
out=build/test-reports/intent-replay
obs=build/test-reports/recommendation-5months/observations.json
python -B -m experiments.investigations.intent_inputs "$db" "$obs" "$out"
python -B -m experiments.investigations.intent_models "$out"
for surface in radio home report
do
  python -B -m experiments.investigations.intent_lists "$out" "$db" --now 1797455840 --surface "$surface"
done
```

The manifest binds the private catalog, rating and choice facts, vectors and
edges. Seeds 2726–2728 control folds and bootstrap, retrieval ties and
withholding. Home uses epochs 0–11 with default steering, current group
allocation, ordering and exclusions. One out-of-scope row was removed from
each of Wheelhouse and Explore. On Air uses 57000 plus sorted mode position.
The list replays require the corresponding live publications. Neither the
timestamp nor the historical observation file freezes those publications.
Results describe behavior on one library. They establish no listener win
for the proposed replacements.
