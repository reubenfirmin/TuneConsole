# Recommendation decisions, 16 December 2026

Use deliberate choices and confirmed ratings to learn personal preferences.
Keep co-occurrence as a source of relationships and keep the current limited
PageRank contribution on On Air. No transformer earned a production change.
The [decision audit](RECOMMENDATION_BASELINE.md) describes attribution and
the [plan](RECOMMENDATION_PLAN.md) tracks implementation and verification.

## Listening memory (#1694)

| Input | Immediate use | What can persist |
| --- | --- | --- |
| Timed Like or Dislike | Preserve the recording control | Latest confirmed action per account and source, signed 1. Withdrawal removes the vote. |
| Menu choice | Keep the selected interest and listening context | A choice supplies 0.5, corroboration raises it to 1. A recording needs its own verified onset. |
| Ordinary exact play | Active and same-day listening, then decaying recent influence | 0.25 per independent day and episode |
| Generated playback | Exposure until verified progress or local completion | 0.125 on the original play day, available once proven. Never deliberate by itself. |
| Skips and steering | Recent response or direct control in its scope | Repeated steering and recommendation feedback retain their direction and scope. A skip alone cannot qualify. |
| Imports | Preserve dates, distinguish live sessions, reduce confidence for calendar-only history | No fabricated times for undated or synchronized observations. Date-only history supplies no exact playback order. |

NOW holds the active session. TODAY receives earlier sessions on the account's
listening day. RECENT holds older admitted observations. Summaries can overlap,
but each exact play has one stored location. The worker retains original onsets,
identity and completion proof, reads the tail, and checks the prior input
signature for corrections. Late proof can invalidate a checkpoint.

In each rolling 30-day window a facet needs three agreeing independent days,
one deliberate day and net support of at least 1.5. Opposing votes subtract.
An earned preference survives inactivity, with at most 16 explanation days.
Contradictions can bring it back to neutral. A new qualification then needs
active support. Historical catch-up advances dated windows even over downtime.
The old publication serves during initial catch-up. The replacement is derived
from dated evidence. Saved releases, bans, direct controls and raw history stay
intact. Playlist, album and fallback contexts use admitted recording days and
positive earned support once the first stage document exists. Recurring choices
retain their time context.

The initial calibration found support in a 30-day window for 143 of 441
existing facets from the bounded summaries alone. Replaying the five months
with current metadata found 62 more. A six-day organic-only rule admitted
no additional artists. In a separate day-frozen check of 1,406 first plays,
the subsequent Like rates were 10.6% for qualified artists and 10.4% for
historical-only artists. This does not establish a quality gain. The worker
replay uses all available history, active ratings and signed opposition, so
the calibration counts are not the migration totals.

Full-history replay retained 198 of the published 441 preferences and added
none. These covered 82 groups, 59 artists, 52 genres and five eras. The
entire publication agreed across 59 pages of 512 and 15 pages of 2,048,
including a JSON round trip between pages. Substituting the learned baseline
while holding the prepared generation fixed changed zero of 100 final On Air
picks. The arms traversed 148 and 149 pools. This isolates the baseline
effect and cannot establish the effect of rebuilding all prepared lists.

## Ranking (#1853 and #57)

The frozen July 16 through December 15 extract contains 4,416 live plays,
2,927 issued menus and 263 rating actions. There were 30 directly bound Likes,
41 additional interval-only Likes and 10 interval-only Dislikes. The revised
capture preserves launch request and observation clocks separately and carries
confirmed playback ratings in both directions plus withdrawals. Only Likes
receive save credit. Historical gaps remain unknown.

Freeze 29 distinct seeds from active Likes and verified explicit starts before
November 1. For the main account, compare the first eligible play per recording
on the same day, allowing ten minutes for a new rating. Of 1,636 exposures,
155 had a Like over 37 days, including 24 directly bound Likes. There were ten
Dislikes and one eligible explicit return within seven days. Unrated plays
are comparison exposures, never negative training labels.

| Score added to the seed-neighbor graph | Exposures with positive support | Mean percentile of later Likes |
| --- | ---: | ---: |
| None | 30 | 50.71 |
| Catalog vectors | 656 | 52.00 |
| Catalog PageRank | 575 | 60.04 |
| Both catalog components | 865 | 56.48 |
| Albums alone, PageRank | 59 | 50.95 |
| Listening-day vectors | 178 | 47.37 |
| Listening-day PageRank | 239 | 47.08 |
| Both listening components | 239 | 46.98 |
| Deliberate baskets, either or both | 30 | 50.71 |

On 966 current catalog baskets, fitting took 0.89 s, cosine scoring 5 ms
and graph construction plus walking 68 ms. Five deliberate baskets covered
28 recordings and added no held-out support. The published vector centroid
scored 56.84 as a separate diagnostic. The graph alone reached only five
Likes in comparable supported pools. Historical eligibility and retrieval
lists are missing. These support counts cannot measure historical recall.

The catalog walk gained 9.33 percentile points (95% day bootstrap 5.16 to
13.50, 2,000 draws, seed 1853). On directly bound Likes the scores were
62.35 versus 51.02. Removing current playlist membership erased most of the
gain. Current playlists, graph links and published vectors can reflect later
choices. Neither the interval nor the bound subset corrects this leakage.
Keep the relationship coverage. Do not expand PageRank or replace production
with the sparse graph on this evidence.

The historical card ledger has 4,123 PageRank impressions and 2,834 cosine
impressions, 36 versus 2 starts and 24 versus 5 completions. Neither arm has
controlled assignment. Ordinary Home uses group assembly. The decision API
now records a reason, evidence provenance and a partial diversity allocation
without a fixed impression gate. No live allocation was changed.

For On Air, replay the first available seed in each of 100 groups with the
same random stream per pair (57000 plus group index). Removing the PageRank
term from the prior changed six final picks and five artists. With PageRank
there were 91 distinct artists versus 90 without it, and 22 genres in each.
Both arms read 148 pools and 2,654 positions. Whole batches took 147 and
156 seconds including I/O. The change demonstrates reach, with no proof of
listener benefit. Keep the current contribution of 0.2 × 0.3 / (1 + position).

In a separate matched-tier comparison, 276 active Like and recent deliberate
seeds supplied 1,739 neighbors. On Air tried 124 candidate lists to select
100 songs. Only 152 of 669 final-tier entries had graph support. In 43 tiers
there was no supported recording, requiring the existing fallback. In the
other 57 the current scorer selected 23 supported songs, leaving 34 cases
where a supported candidate was available but another song won. Replacing
only the prior with maximum supported likeness and replaying identical
rotation, steering and random draws selected 36 supported songs, changed 19
songs and 17 artists, and reduced distinct artists from 91 to 86. This is
conditional on the accepted tier. Support cannot establish whether the
listener would have liked the alternative.

## Four CPU decisions (#2193)

**Musical neighbors (#2194).** Keep current likeness and content scoring.
Match three 10-second excerpts per local recording at 20%, 50% and 80%.
The shared Library and Discovery query yielded 214 local recordings across
155 artists, 36 genres and 131 groups. Five were also in Discovery. None
were Discovery-only. Installed MusiCNN coverage was 1,561 of 9,881 Library
recordings. No retained MERT result established matching audio by hash.

| Method | Different-artist result | Same genre | Across groups | Same neighbor as likeness |
| --- | ---: | ---: | ---: | ---: |
| Likeness | 191 | 31 | 163 | 191 |
| Content | 210 | 171 | 180 | 1 |
| MusiCNN | 214 | 35 | 174 | 5 |
| MERT | 214 | 38 | 169 | 1 |

MERT found the same recording from a different excerpt 126 times versus
91 for MusiCNN. This tests identity. In the first two randomized trials,
MERT paired an electronic seed with alternative rock and an electro seed
with ambient. Likeness and MusiCNN returned electronic neighbors for both.
All those neighbors crossed group boundaries. Even among same-genre results,
31 of 31 likeness, 163 of 171 content, 35 of 35 MusiCNN and 37 of 38 MERT
neighbors crossed groups. In that same method order, 1, 5, 10 and 7 selected
neighbors also appeared in Discovery. Leave group balancing unchanged.

The 214 randomized blind trials have
no independent votes yet. Same genre, agreement and boundary crossings cannot
decide musical quality or justify moving groups. Retain existing fallbacks on
missing audio. No Discovery-only quality conclusion is possible.

Median per-recording extraction took 1.47 s for 200-dimensional MusiCNN
versus 16.93 s for 768-dimensional MERT with four concurrent workers.
Mean vectors require 800 versus 3,072 bytes. Peak MERT worker memory was
988 MiB. Cached all-pairs scoring took 53 and 50 ms on a repeat run.
The price is in background extraction. Browser capture and export remain
untested. No new audio work runs on playback.

**Sequence (#2195).** Keep current order-sensitive scoring. Reversing two
recent similarities of 0.8 and 0.2 at half breadth changed the production
score from 0.180 to 0.095 while the unweighted mean stayed at 0.5.
The five-month window had 4,416 live, one local and two unknown-source plays.
No dated Spotify or Takeout imports fell in that window. The linked trace
has 301 automatic continuations, 96 further plays within the same choice,
ten new heading choices and zero attributable deliberate next-song clicks.
Two song clicks followed a session gap. Training on this target would measure
imitation of automatic selection. Stop before fitting or timing a transformer.

**Metadata (#2196).** Keep the current identity safeguards and manual review.
Four manually confirmed queries had ten candidates and all four targets were
retrieved. Current matching got two correct, one wrong and one unresolved.
Normalized text and MiniLM each got two correct and abstained twice. A version
with a similar duration was the false match. The encoder added no success over
normalized text. Of 106 separate fingerprint controls, 96 had a retained list
and ten lacked one. Exclude 46 derived and 61 unresolved cases. Singleton
controls cannot establish reranking quality. One CPU thread took 6.33 s cold
and 1.25 s warm for 206 texts, 451 MiB peak, 316,416 bytes cached. Cached
scoring took 1.04 ms versus 3.70 ms current and 3.49 ms normalized. No case
for quantization, automatic merging or changing identity rules.

**Vibes (#2197).** Retain the specialists. Of 137 human judgments only 14
matched the local audio, four in the archived evaluation split. Positive
counts overlap across labels.

| Vibe | All judgments | Matched local audio |
| --- | ---: | ---: |
| Energize | 58 | 5 |
| Cruise | 49 | 6 |
| Concentrate | 26 | 1 |
| Uplift | 24 | 0 |
| Relax | 17 | 3 |
| Release | 13 | 3 |

There is no credible artist-held-out comparison of specialist disagreements
per domain. No new Vibe fit, browser claim or propagation change. The matched
audio costs above describe feature extraction only.

## Reproduce privately

Run from the repository root with a read-only library including its sidecar
files. Results above used the working tree based on `2da316d`. Retain personal
artifacts locally under ignored build directories. Ranking reuses frozen
observations but reads the supplied catalog and ratings on each run. Use a
fixed snapshot for cross-revision comparisons.

```sh
db="$HOME/.local/share/yt-playlist/state.db"
d=build/test-reports/recommendation-5months
a=build/test-reports/recommendation-audio
.venv/bin/python -B -m experiments.investigations.recommendation_ranking "$db" "$d"
.venv/bin/python -B -m experiments.investigations.recommendation_library "$db" --now 1797400800
.venv/bin/python -B -m experiments.investigations.recommendation_library "$db" --now 1797400800 --memory
.venv/bin/python -B -m experiments.investigations.recommendation_tiers "$db" --now 1797400800
.venv/bin/python -B -m experiments.investigations.recommendation_audio "$db" "$a" --workers 4
.venv/bin/python -B -m experiments.investigations.recommendation_neighbors "$db" "$a"
.venv/bin/python -B -m experiments.investigations.recommendation_metadata "$db" "$d/minilm"
```

Audio uses the existing audio lab assets and verifies hashes against its
plan. Open `listen.html` locally to judge without the method names. Keep
`key.json` separate. Metadata requires the six verified files listed in
`recommendation_metadata.py` from all-MiniLM-L6-v2 revision
`1110a243fdf4706b3f48f1d95db1a4f5529b4d41` and the matching model file
manifest in `minilm.json`. Inference runs offline.
