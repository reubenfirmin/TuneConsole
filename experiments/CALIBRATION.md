# Calibrating the replacement for each listener

**Use each listener's usual response rate as a starting point for each
outcome.** Give a recording or artist more influence as it accumulates
independent evidence and improves predictions for that listener. Preserve
explicit choices and exclusions immediately. Let several interests
coexist. A listener who repeatedly chooses one artist has no obligation
to explore. Hearing only that artist tells us little about the rest.

## Observed listening

One account supplied 1,643 deduplicated starts over 69 dates. These
included 1,507 generated, 67 album and 69 ordinary playlist starts.
Ordinary means an identified shared playlist with no generated flag,
generated provenance, radio marker or album grouping. Ownership is
unknown. Exclude contradictory sources including 43 app-list starts
marked non-generated. No external listener data entered these tests.

Later results use earlier dates only. Scores are probability errors,
so smaller values are better. The personal column uses only that
listener's past rate for the outcome. The artist columns use the same
rate as prior evidence equivalent to 2, 12 or 48 observations.

| Outcome | Observed | Personal forecast | Personal | Artist 2 | Artist 12 | Artist 48 | All signals |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Completion | 280/325 | 87.5% | .11963 | .12874 | .12111 | .11993 | .11966 |
| Early exit | 19/325 | 6.2% | .05517 | .05933 | .05585 | .05530 | .05526 |
| Late Next | 1/325 | 2.2% | .00347 | .00447 | .00355 | .00347 | .00343 |
| Like | 37/352 | 9.7% | .09441 | .10713 | .09694 | .09501 | .09448 |
| Skull | 4/352 | 0.1% | .01133 | .01139 | .01134 | .01133 | .01132 |
| Pause | 74/341 | 19.3% | .17275 | .18256 | .17473 | .17325 | .17315 |
| Seven-day return | 9/317 | 6.4% | .02882 | .03089 | .02954 | .02901 | .02862 |

Weak prior weight let a few artist observations dominate. Even the
combined predictor barely changed the personal baseline. Prior play
frequency at weight 12 improved completion error to .11922, with no
corresponding improvement for early exits. A seven-day half-life on the
personal rate improved later return error to .0277 but worsened completion
to .1206. Preserve a separate recent estimate. A well-calibrated average
alone cannot choose songs.

With each source isolated, updating after resolved plays instead of
waiting until midnight changed personal completion error from .1152 to
.1124 on generated lists, .5382 to .0764 on ordinary playlists and
.2199 to .2275 on albums. The ordinary result is dominated by a cold
start across only two dates with 51/54 completions. Albums supplied
13/17 over five dates. Neither establishes a source-specific constant.
When measuring returns inside a single source, recompute both the
history and the outcome inside that source. The generated-only result
was 64/1,396, albums 12/67 and ordinary playlists 0/54. Counting
returns via any source gave 69, 13 and 4 respectively.

## Controlled checks

Nine simulated schedules each use 48 seeds, 60 days and six starts per
day. Evaluate days 31–60 against known completion probabilities. At each
step, compare five slots drawn from previously heard artists. Forced
variety cycles through distinct available artists. Adaptive selection
cycles among artists within five percentage points of the best estimate.
Ties are shuffled. Results are expected completion under the stipulated
probabilities, not improvements measured in the app.

| Schedule | Forced | Adaptive | Artists per five adaptive slots |
| --- | ---: | ---: | ---: |
| One artist available on albums | 95.0% | 95.0% | 1.00 |
| Three-artist personal rotation | 91.7% | 92.2% | 2.59 |
| One strong favorite among ten | 43.0% | 95.0% | 1.00 |
| Ten equally enjoyed artists | 85.0% | 85.0% | 4.99 |
| Equal enjoyment, one gets 73% of starts | 85.0% | 85.0% | 4.97 |
| Favorite changes halfway | 41.8% | 54.7% | 1.28 |
| Only 10% of outcomes observed | 64.2% | 81.2% | 2.64 |
| No feedback | 36.3% | 36.3% | 5.00 |
| Low completion across all artists | 35.0% | 35.0% | 4.42 |

With one strong favorite, choosing by play count scored 35.8% because
the list exposed artists uniformly. With no response evidence, neither
rule could identify the favorite. In the switch test the recent artist
estimate alone achieved 72.5%. Shortening the blend's memory raised
54.7% to 63.2% but reduced breadth for equally enjoyed artists. Widening
the five-point band to ten reduced sparse-feedback completion from 81.2%
to 74.7%. Treat the band as a sensitivity check. There is no universal
number of artists to prescribe. The schedules model artist exposure and
feedback only. They cannot validate album sequencing or playlist ownership.

## Protocol

Estimate the probability of a particular response given an observed start.
Keep completion, early exits, late Next, pauses, Likes, skulls and a return
on another date separate. A repeat reflects availability too. Playlist
membership never contributes a vote. The likeness graph and its balancing
stay fixed. Exclude On Air. These experiments choose how much to trust
each listener's history. The retirement of SVD and PageRank is decided.

Use the [audited playback windows](BEHAVIOR_RESULTS.md) and add identified
ordinary playlists as an ownership proxy. Keep contradictory provenance
out. Score the first observed outcome per song and date, delaying updates
until verification and any seven-day return window have closed. Never
update from an unobserved outcome. Limit confidence from a long session
by comparing play counts with a cap of one observation per subject per
date. Preserve distinct-day frequency. Use July 16 through November 21
for development and November 22 through December 15 for the later check.
These dates were previously studied. Report coverage and reliability
by source and run each source in isolation.

Compare a personal rate with source, recording, artist, album, group,
prior play frequency and earlier behavior estimates. Compare 2, 12 and
48 observations of prior weight and full versus shorter histories.
Measure mean squared probability error (Brier score, lower is better),
mean prediction versus observed rate and log loss.

Use controlled listening schedules for the cross-listener checks. Vary
the number of preferred artists, source, exposure skew, repetition,
feedback coverage and changes of interest. Compare forced variety to
selection among artists with similar predicted response. Keep the same
offered recordings for every method. Report simulated responses separately.

Start each binary rate with half an observation per outcome. An unobserved
subject falls back to the listener. At each level use the count of positive
outcomes plus prior weight times personal rate, divided by observed count
plus prior weight. Compare first evidence per date and a seven-day decay.
The all-signals forecast averages these estimates with weights proportional
to exp(−2 times cumulative past squared error). Inputs include source,
recording, artist, unambiguous album, fixed group, distinct listening
dates capped at three, previous response, pause and rating state. The
selection simulation uses the personal and artist estimates alone.
It samples the same history for every rule, without feeding simulated
selections back into history. No model infers dislikes from unplayed items.

## Selection replay

**Neither tested ordering beat the reconstructed SVD and PageRank
combination on completion.** The daily score found more Likes, with
a smaller advantage on later dates. This rules out treating calibration
alone as evidence that the replacement picks better songs.

Use the first start per recording in each generated-list session, split
at list changes, local midnight or a 30-minute gap. Compare three picks
from at least four distinct songs with measured exits. Average over
ties exactly, then average sessions within each date and weight dates
equally. The fixed score adds predicted completion, Like and seven-day
return rates and subtracts early exit, late Next and skull rates. Exclude
recordings with an active skull observed in earlier study playback.
The graph, membership and recording credits are frozen. Exclude On Air.

An exploratory second score learns weights for those six forecasts
and prior listening dates. Within each earlier session compare mean
percentile ranks of songs with and without a completion, a Like or a
skull, reversing the last comparison. Use observed contrasts only.
Average by date and then by outcome, after all session responses resolve.
Both scores use the same past-only forecasts. A missing Like during
rating coverage counts as no action, never a negative rating.

| Top-three result | Sessions / dates | SVD + PageRank | Fixed | Learned |
| --- | ---: | ---: | ---: | ---: |
| Completion, identical weekly cutoffs | 64 / 32 | 90.4% | 84.1% | 84.4% |
| Completion, weekly, both old scores present per song | 43 / 25 | 95.7% | 89.2% | 89.2% |
| Completion, daily updates | 64 / 32 | 90.4% | 87.3% | 86.6% |
| Completion, daily from November 22 | 29 / 12 | 95.5% | 91.6% | 89.2% |
| Early exit, daily | 64 / 32 | 4.9% | 6.2% | 6.9% |
| Seconds listened, daily | 64 / 32 | 319 | 304 | 301 |
| Two subsequent starts, daily | 64 / 32 | 84.6% | 77.4% | 76.6% |
| Seven-day return, daily | 61 / 29 | 5.2% | 4.5% | 4.5% |
| Likes, daily, measured exits | 58 / 29 | 7.0% | 13.1% | 8.7% |
| Likes, daily, including missing exits | 64 / 31 | 9.1% | 15.7% | 10.2% |
| Likes, daily from November 22, including missing exits | 32 / 13 | 7.9% | 9.9% | 7.1% |

The benchmark averages weekly percentiles from October 20 onward,
using the midpoint for unavailable predictions except in the strict
coverage check. Daily updates give the experimental scores more recent
evidence. Across 5,000 paired date resamples, the 95% intervals for the
weekly completion differences were −10.0 to −2.9 points for fixed and
−10.5 to −2.0 for learned. Daily fixed picked 2.81 artists and 2.57
groups per three songs, against 2.89 and 2.63. Completion alone as
a score gave 85.8% daily. Playback sequence gave 88.4%.

### Checks on interpretation

* Across all 122 sessions on 53 dates, daily fixed beat prior listening
  dates by 91.6% to 89.4% (difference interval −0.04 to +4.49 points).
  Using generated history alone gave 91.6% versus 89.3%, with returns
  recomputed inside that source. Adding albums gave 91.0% versus 89.4%.
  On 110 sessions restricted to songs unseen in the study it was 91.7% versus
  89.2%. On the 17 sessions with audible measurements it reversed to
  87.0% versus 91.0%. A faster artist estimate changed ten selections
  and improved completion in two, with eight ties.
* Of 66 Likes with measured generated exits, 65 already counted as
  completions. Counting either outcome unless skulled gave 89.2% daily
  versus 91.5% for the benchmark. Predicting that joint outcome
  directly gave 88.3%. Removing rated songs gave 87.5% versus 92.5%.
* The daily Like gain including missing exits was +6.6 points [+0.4,
  +13.7]. The first three played songs scored 16.8%. Randomizing the
  daily selections within each three playback positions while preserving
  their familiar-song count gave 12.4%. The remaining difference was
  +3.3 points [−0.4, +7.5]. Playback order is an observational control.
* Include unknown exits and assign each unknown both possible values,
  cancelling common selections. Across 73 matched sessions the weekly
  completion difference stays negative [−9.7, −1.6 points]. The daily
  range is [−6.8, +1.0]. These are bounds, separate from sampling error.
  Only 20 of 108 songs on nine original complete lists had known
  first-date outcomes. Against the original first three, daily fixed
  ranged from −76.9 to +35.0 points. The 22 later backups with unique
  tracks gave −32.7 to +19.7. Unplayed songs remain unresolved.
* On 49 visible Mix Tape choices across 15 dates, the daily group
  estimate picked the selected interest first 22.5% of the time.
  Adding earlier choices adjusted for equal opportunity gave 33.8%,
  against 33.3% for ties and 64.5% for first displayed among the three
  group options. On 44 with stored scores the corresponding combined
  and stored results were 33.0% and 17.4%. Position and preference
  remain confounded. Only three album decisions, one eligible album
  session and three ordinary playlist sessions on one date qualified.

### Limits across listeners

Repeat the nine controlled schedules above, taking three of each day's
six new songs and revealing only the simulated completion evidence.
With one strong favorite, fixed and learned achieved 43.4% and 43.3%
expected completion versus 36.7% for ties. When the favorite switched
these were 41.4%, 41.2% and 36.4%. Under sparse feedback they were
61.8%, 51.9% and 48.0%. Neither found the favorite without feedback.
Both preserved the one-artist case. With ten equally enjoyed artists,
all scored 85%, but fixed reduced distinct artists from 2.72 to 2.48.
These simulations assume artist determines completion. They cannot
establish generalization from one real listener.

The five months were previously examined. The separate December 16
capture through 16:55 local time had 46 radio starts, two without a
list, three outside the frozen catalog and no eligible menu choice.
There is no independent later sample here. The replay describes songs
already heard in their original contexts. It cannot estimate the causal
effect of issuing a different list.

## Reproduction

Use the pinned behavior-study directory. On a fresh capture supply
`--database ~/.local/share/yt-playlist/state.db --audit build/test-reports/recommendation-5months/observations.json`
to the first command once. The private sample SHA-256 is
`ca575bc124fe459c163f020f933982ad6e6fc185928ff361e0659b74b7e223b3`.
Keep song-level data under the ignored report directory.

```sh
base=build/test-reports/intent-groups-20261216
.venv/bin/python -B -m experiments.investigations.listener_calibration "$base"
.venv/bin/python -B -m experiments.investigations.calibration_scenarios "$base"
.venv/bin/python -B -m experiments.investigations.selection_replay "$base"
.venv/bin/python -B -m experiments.investigations.calibration_scenarios "$base" --selection
./experiments/run.py check --test investigations/test_listener_calibration.py --test investigations/test_selection_replay.py
```

For a fresh selection capture only, supply the same database to
`selection_replay` with `--database`. The replay checks the input
receipts, including the extra capture with SHA-256
`c80b59bb1afcc37da0130f2ce140d0ffa12ff6e79007067b10b7bf05a6ef8b0c`.
The ignored `selection/` directory retains settings, results and simulations.
