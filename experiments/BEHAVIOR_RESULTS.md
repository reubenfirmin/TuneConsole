# Listening on generated lists and albums

**The first combined model needs revision.** The combined behavioral model
ranked Likes better. It lost on completion, early exits, listening time
and subsequent plays. The most promising narrower uses are accounting
for repeated exposure when predicting early exits and deliberately
spreading a selection across interests. Both have tradeoffs. The
[replacement decision and calibration study](CALIBRATION.md) follow this replay.

## What was observable

The 2026 window contained 4,416 live starts. Exclude 1,607 attributed
to radio, 294 without a list and 143 other starts. Of the remaining
2,372, exclude 72 outside the frozen catalog, unresolved or with changed
identity. Collapse 726 additional same-song starts on the same list and
date lacking corroborating telemetry. Two recordings alone accounted for
389 starts on September 15. Preserve repeats with an exit, audio, state
coverage or confirmed feedback. The resulting 1,574 starts covered 1,234
recordings and 69 dates. Of those starts, 730 had a generated flag, 777
had reconstructed list provenance and 67 used an album playlist.

Match once by account and video, requiring the same list when recorded.
Stop at the next live start or 30 minutes, allowing three seconds for
a delayed exit. Next takes precedence over exit and goodbye. The player
position exceeded elapsed time by over 45 seconds on **895 of 1,225**
exits with a known track length. Use track-source duration and audible
seconds where available, otherwise elapsed time to exit. On 180 overlaps
the median absolute difference was 2.08 seconds and 176 agreed about
completion. Seeking and pauses can still distort elapsed time.

There were 1,048 completions at the existing 85% boundary, 86 early
exits after removing rating advances, 79 partial listens and 8 bounces.
Missing exits stay unknown. Keep explicit Next separate, including 12
after 30% progress. Pause telemetry covered 385 starts with 82 pauses.
During rating coverage there were 74 Likes and 5 skulls. Count these as
events, never turn a missing Like into a dislike. Of 1,536 starts with
seven full later days, 82 had another play and 5 had a single-song
request proxy. The latter uses the guarded commands from the
[action study](INTENT_FOLLOWUP.md) only as outcomes.

## Results

### 8. Individual behavior

Across the full window, earlier frequency ranked completions correctly
51.6% of the time, early exits 51.9%, seconds 50.5%, later plays 51.5%
and Likes 46.8%. Only 100 of 422 completion pairs differed in prior
count. Earlier completion ranked later completion at 51.2%. Prior progress
ranked later plays at 55.7%. Prior replay and Like distinguished only
8 and 10 completion pairs. Prior late skips distinguished one, pauses
and skulls none. This measures predictive coverage on subsequent songs,
not the importance of honoring explicit feedback. Treat frequency as a
useful input to test alongside the observed response.

### 9. Exposure

On the generated comparison below, fitting play counts or distinct
dates yielded 51.5% for completion. Adding prior list placements and
response rates yielded 51.8%. Only 11 starts had a recoverable earlier
placement on another list. In a separate sensitivity test, 370 starts
had an earlier Home impression. Adding served counts, dates, front
positions and plays near impressions raised early-exit ranking from
49.1% to 64.6%, against 56.7% for the incumbent. The paired difference
against the incumbent ranged from −14.3 to +31.4 points. After dropping
pauses, bounces and missing list identifiers it was 57.4% versus 58.5%.

Among Home impressions with seven days left, 124/1,717 first-day
placements at ranks 1–5 preceded listening versus 125/2,270 on later
dates. Further down the list the counts were 287/4,271 and 183/4,588.
Impressions can share a later play. Serving proves neither visibility
nor causation. Home data only enters the separate exposure test.

### 10. Multiple interests

On 44 dates with more than five eligible played songs, using each song's
first outcome, the three selections gave the following daily averages.
Only 42 dates had measured exits for every method.

| Selection | Groups | Artists | Largest share | Selected before | Rested 30 days | Completion | Early exit |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Pooled | 4.57 | 4.68 | 27.7% | 0.39 | 1.14 | 87.7% | 5.5% |
| Separate group history | 4.41 | 4.68 | 31.4% | 0.52 | 1.11 | 84.4% | 8.1% |
| One per group first | 4.91 | 4.89 | 21.8% | 0.57 | 1.02 | 85.2% | 7.7% |

The breadth gain against pooled scoring was 0.34 groups [0.18, 0.52].
Completion changed by −2.6 points [−7.6, +1.9]. More variety within a
selection still allowed more repeats across dates. Group estimates alone
concentrated selections. These are hypothetical selections from played
music, so the playback outcomes remain conditional on historical exposure.

### 11. Transfer

Each cell gives percent correct and the number of differently scored
pairs. Other sources exclude the recording being predicted. Two links
exclude immediate neighbors and paths back to the target.

| Earlier evidence | Completion predicting completion | Early exit predicting early exit |
| --- | ---: | ---: |
| Same recording | 51.2 / 89 | 48.5 / 4 |
| Same artist | 47.4 / 235 | 51.6 / 13 |
| Same album | 52.4 / 125 | 50.9 / 7 |
| One link | 50.7 / 260 | 55.6 / 31 |
| Two links | 43.9 / 406 | 49.1 / 78 |

One-link early-exit ranking was 5.6 points above neutral [−0.1, +12.5].
Only 20 starts had any earlier neighbor evidence when requiring links
scored before the cutoff. Just one had another skull by the same artist
and none had a prior skull one or two links away. There is no case here
for penalizing a neighborhood after a skull or spreading preference broadly.

### 12. Appetite and fatigue

Only 1/18 measured repeats within a session completed, compared with
33/54 in another session that day, 30/32 on a later date under a week
away, 60/66 after 7–30 days and 77/83 after at least 30 days. The
within-session sample spans five dates. October 25 alone supplied
seven skips and five bounces. These may include navigation or retries.
On generated plays the past week ranked completion at 56.1%, older
history at 42.4% and their combination at 47.8%. The week alone ranked
later plays at 38.7%. December 8 onward supplied only 13 contrasting
completion pairs over two dates, with 50.0% for the combined model
against 67.9% for the incumbent. Avoid deriving a fixed cooldown from this.

### 13. Matched recommendation comparisons

Percent of differing outcomes ordered correctly within a generated-list
session, after warmup and with both predictions available. Higher is
better on every row. The last column is a paired 95% interval for the
behavioral model minus the incumbent in percentage points.

| Outcome | Dates | Pairs | SVD + PageRank | Behavior | Difference interval |
| --- | ---: | ---: | ---: | ---: | ---: |
| Completion | 26 | 363 | 58.9 | 43.8 | −32.1 to +2.8 |
| Progress | 36 | 2,467 | 53.4 | 46.8 | −15.5 to +2.8 |
| Seconds up to track length | 36 | 2,536 | 51.2 | 42.3 | −16.3 to −2.9 |
| Audible seconds alone | 2 | 56 | 58.9 | 57.1 | −12.5 to +8.9 |
| Early exit | 17 | 207 | 56.7 | 44.5 | −30.6 to +7.0 |
| Explicit Next | 11 | 134 | 43.7 | 57.2 | −21.2 to +49.8 |
| Late Next | 7 | 97 | 41.6 | 51.8 | −26.6 to +51.8 |
| Like | 18 | 528 | 50.9 | 62.9 | −2.6 to +28.3 |
| Skull | 2 | 19 | 36.4 | 50.0 | 0 to +27.3 |
| Later play | 10 | 180 | 66.2 | 47.1 | −39.8 to −0.4 |
| Request proxy | 4 | 39 | 63.1 | 50.0 | −50.0 to +25.0 |
| Two subsequent starts | 36 | 995 | 54.0 | 51.2 | −13.9 to +7.6 |

Freezing both histories on the same Tuesdays gave 56.6% versus 58.9%
on completion and 50.7% versus 66.2% on later plays. Omitting inferred
lists from training gave 51.1% versus 61.2% on completion. Keeping all
raw starts gave 45.4% versus 58.9%. Requiring both incumbent components
to cover both songs gave 47.8% versus 67.3%. Among audio-backed exits
alone the behavioral model led 55.9% to 50.1% over five dates.

Archived playlist order reached 57.0% on completion versus 59.9% for
behavior on five dates. Actual creation receipts supplied only ten pairs
on two dates. Earlier playback order mechanically predicts continuation.
It is unsuitable as a preference signal. Across 44 group choices on
12 dates, prior group plays ranked selections at 48.6%, response at
39.7% and stored baseline at 39.3%. On three visible album choices,
artist plays scored 55.6%, equal to display order, versus 44.4% for the
issued ranking. Only 17 album exits had usable duration, with 13
completions and three contrasting pairs. Album ranking remains unresolved.

## Comparison design

Use the existing July 16 to December 16 window in Costa Rica, end exclusive.
Use only earlier generated-list and album listening for behavioral features.
Include historical lists with TuneConsole origin and Generated scope when
the contemporaneous flag is missing. Repeat without those lists. Exclude
known radio lists, including lists traced through On Air events, in both.
Take the existing catalog, artist credits, albums, groups and likeness links
as fixed retrospective metadata. No graph training or group changes.

1. **Behavior** (#2740). Compare individual signals and a combined model.
   Judge each later response separately on historically played candidates.
   Compare two songs on the same list in the same session, giving half credit
   to tied predictions. Include a date and source comparison for broader
   coverage. Count a later direct request separately from another play.
2. **Exposure** (#2741). Compare play count, distinct dates, repeated plays,
   counts of placements and response rates. Inspect the logged position
   subset and earlier placements on surviving list versions. Distinguish
   playlist order, playback order and an observed reaction.
3. **Breadth** (#2742). Replay a five-song selection per eligible date.
   Compare pooled predictions, interest-specific history and a first pass
   taking one song per interest before filling by score. Track repeat
   selections, returns after 30 days away, concentration and responses.
4. **Transfer** (#2743). Test prior completions and rejections separately
   on the same song and on other songs by artist, release, one link away
   or exactly two links away. Exclude the target from every transfer path.
5. **Time** (#2744). Compare the past week, older listening and their
   combination. Inspect same-session, later-session and rested repeats.
   Check December 8 onward separately, as a stability check on known dates.
6. **Recommendation quality** (#2745). Refit the original weekly SVD
   and PageRank comparison on its available dates. Use the same candidates
   and outcomes for each arm. Compare card choices with visible alternatives
   separately. An improvement over the incumbent is sufficient. Report
   disagreement between outcomes and uncertainty without an accuracy floor.

Freeze history at local midnight. Train separate ridge regressions weekly
on earlier, fully observed outcomes, standardizing with training data and
using a fixed penalty of 30. Use a two-week warmup. Weight evaluation dates
equally and bootstrap paired dates 5,000 times. No tuning on the later weeks.
The full model uses log-transformed recording, artist, album, group,
neighbor, time and earlier list evidence. The pooled model stops at
recording, artist and album. The interest variant adds separate group
estimates. Use the [earlier replay](INTENT_RESULTS.md) for the incumbent
and average its component percentiles, placing missing scores at midpoint.
Each target gets a separate fit. No single aggregate preference target
or new production score is implied. Intervals are exploratory across
multiple outcomes on one account.

## Reproduction

Start with the pinned [choice inputs](INTENT_FOLLOWUP.md). Capture once
from the matching read-only database, then repeat the report offline.
The output directory is private and ignored by Git. The input SHA-256 is
`09fdb6d77df04b71826e55f4b18ba227000395386394ed44604c1dfc9c8caee3`.
The receipt also binds the original audit, catalog replay and choice data.

```sh
base=build/test-reports/intent-groups-20261216
.venv/bin/python -B -m experiments.investigations.listening_inputs \
  ~/.local/share/yt-playlist/state.db build/test-reports/recommendation-5months/observations.json "$base"
.venv/bin/python -B -m experiments.investigations.listening_report "$base"
./experiments/run.py check --test investigations/test_listening_behavior.py
```
