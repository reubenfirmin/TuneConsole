# Which parts of a listener model improve selection?

**The clearest gains were local.** Older responses helped choose three
songs, and discounting weak evidence improved probability estimates.
Neither advantage translated into a general win over the reconstructed
SVD and PageRank comparison. The strongest difference in observed
listening was between repeats in the same session and on a later day.

## Evidence

Use the [calibration sample](CALIBRATION.md) from July 16 through
December 15, 2026. One listener supplied 1,643 starts over 69 dates,
including 1,507 generated-list, 67 album and 69 ordinary playlist starts.
Ordinary playlist ownership is unknown. The dates have been studied
before. Keep the catalog, likeness graph and balanced groups fixed.
Exclude On Air. The comparison uses an offline reconstruction of the
two preference components, without the live engine's other adjustments.

Estimate completion, early exit, late Next, Like, skull, pause and
seven-day return separately. Compare probability forecasts using mean
squared error, where lower is better. Give each date equal weight.
Predict from earlier dates, waiting for each observation and the full
return window. Use the first verified outcome of each kind per recording
and date. The source-only runs recompute returns and omit external
commands and Home appearances.

For selection, compare three picks among at least four distinct songs
started in the same session, taking the first start per song. Apply
known active recording dislikes to all methods. Use the expected result
across score ties. Weight sessions equally within dates and resample
paired dates 5,000 times. Intervals are exploratory across many tests
on one account. Reordering songs already heard cannot reveal what would
have happened with a new list.

## 17–21. What each dimension contributes

The table shows the change in top-three completion in percentage points
when removing one input family and refitting. Negative numbers mean
removal hurt. Both columns use the same 64 generated sessions on 32 dates.

| Omitted evidence | Weekly change | Weekly 95% interval | Daily change |
| --- | ---: | ---: | ---: |
| Older responses and commands | −1.65 | −3.14 to −0.46 | −1.21 |
| Recent responses, activity and commands | −0.69 | −2.11 to +0.87 | −0.56 |
| Recent repeat pressure | +1.06 | −0.41 to +3.65 | −0.63 |
| Earlier play counts and distinct dates | −0.78 | −6.25 to +3.62 | +1.62 |
| Discounting weak evidence | −0.52 | −1.37 to 0 | −1.08 |
| Group history | +1.89 | −0.46 to +4.85 | −0.22 |

**17. Affinity.** Adding responses older than a week to exposure
controls slightly worsened daily errors for completion (.14542 to
.14611), Likes (.10424 to .10662) and early exits (.07608 to .07637).
In the full model, older responses helped top-three selection. Removing
all artist inputs reduced completion by 2.20 points weekly and 2.75
daily. Removing recording inputs cost 0.72 and 0.80 points. Removing
album inputs gained 1.04 and 0.98 points. Those tests remove all time
windows at that level. They cannot isolate a permanent taste trait.

**18. Appetite.** Adding the last week of responses and activity to
older evidence left daily completion error at .14611 and worsened
Like error to .10886. The small selection gains above were uncertain.
This tests between-date changes. It does not measure an immediate
change of mind inside a session.

**19. Fatigue.** Of repeats with measured exits, 2/19 completed within
the same session, 47/68 in another session that date and 185/199 on
later dates. October 25 supplied 13 of the 19. Removing bounces, explicit
Next events, rating actions and gaps under 30 seconds left 2/12 within
the session. Completion was 25/37 with no intervening eligible starts,
7/29 with one to five and 202/220 with six or more. With zero, one,
two or at least three previous starts in the last week, the counts
were 147/159, 75/97, 9/19 and 3/11. Navigation, time and exposure
overlap. The daily and weekly selection tests cannot use repeats
later in the same session. These observations establish no fixed cooldown.

**20. Familiarity.** Earlier frequency improved daily completion error
from .17178 to .16679 on 211 observations of previously heard songs, and from
.14579 to .14439 on 1,035 observations of songs with no prior start in
the sample. Artist, album and group exposure can exist for unheard songs.
The ordering effect changed direction with update frequency.

**21. Confidence.** Discounting sparse or inconsistent responses reduced
daily completion error from .15126 to .14611. The improvement interval
was .0011 to .0105. Classify support by the most observed of recording,
artist and album. For two or more prior dates with conflicting outcomes,
error fell from .15819 to .13300. With consistent outcomes it fell from
.12224 to .11656. One date alone got slightly worse (.12637 to .12823).
The listener's overall rate still scored .14594 across all dates.

## 22. Differences in listening patterns

Compare an expanding history with a seven-day half-life fit and a blend
weighted by their earlier prediction errors. Daily completion error fell
from .14611 to .14268 with the blend. On the later dates from November 22
it was .13315 fixed and .13320 adaptive. Isolating generated lists gave
.14247 and .14067. With albums included these were .14158 and .14075.
Album-only had 17 measured exits on five dates, ordinary-only 54 on two.

No date with at least 30 prior starts had one artist accounting for
20% of earlier known-artist plays. A follow-up compared the chance of
two starts sharing an artist in the past week against earlier history,
requiring ten starts in each window. On ten dates with equal or lower
concentration the blend improved error from .14639 to .11547. On 48
more concentrated dates it worsened from .15013 to .15179. These are
periods in one person's history.

In the [nine simulations](CALIBRATION.md#controlled-checks), repeat 48
seeds per schedule and select three of six new songs on days 31–60.
Only the artist determines simulated completion, so use the artist
history terms alone. The adaptive and fixed fits both reached 43.4%
with a strong favorite and 85% with broad taste. After a preference
switch they reached 41.4% and 41.5%. With sparse feedback they reached
57.3% and 57.0%. Both preserved the single-artist case and tied random
selection without feedback. No consistent adaptive advantage emerged.

## 23. Multiple interests

Adding independent histories for the existing music groups reduced
weekly completion from 90.0% to 88.1% and distinct groups per three
selections from 2.66 to 2.48. With daily updates, completion changed
from 86.8% to 87.0% and breadth from 2.59 to 2.50. This tests group
history as an extra preference input. The likeness graph and its
balancing never changed.

## 24. Contextual decisions

Match an observed choice to an exact Mix Tape offer, time, position
and unique playlist identity. The 78 matched playlists yielded 377
starts. Compare a purpose-specific score with a universal sum of
completion, Like and return probabilities minus early exit, late Next
and skull probabilities. The table uses earlier daily history.

| Purpose | Starts | Eligible sessions | Universal | Purpose-specific |
| --- | ---: | ---: | ---: | ---: |
| Wheelhouse completion | 170 | 12 | 94.4% | 91.7% |
| Explore Likes | 115 | 11 | 18.3% | 20.0% |
| Fresh Likes | 44 | 4 | 0% | 0% |
| Comfort seven-day returns | 48 | 5 | 0% | 0% |
| Album completion | 67 | 1 | 100% | 100% |

The Explore difference ranged from −20.0 to +23.3 points. Weekly
Wheelhouse reversed direction at 90.3% versus 97.2%. Zero means none
among the picks. The goals are experimental assumptions.

Separately link the first guarded request, save or playback rating
to the most recent unambiguous served list containing it within a day.
Across 23 Home links, the chosen song beat 47.4% of alternatives under
purpose scoring, 40.4% under universal scoring and 74.5% in served
order. Five playlist-completion links gave 53.4%, 51.7% and 51.4%.
Visibility and attribution remain uncertain.

## 25. Integrated selection

Rank by the full model's predicted completion and inspect the same
selections across outcomes where all candidates have observations.
The previous two scores come from the [selection replay](CALIBRATION.md#selection-replay).

| Weekly comparison | Sessions | SVD + PageRank | Previous fixed | Previous learned | Full model |
| --- | ---: | ---: | ---: | ---: | ---: |
| Completion | 64 | 90.4% | 84.1% | 84.4% | 88.1% |
| Early exits | 64 | 4.9% | 6.7% | 6.4% | 6.7% |
| Seconds listened | 64 | 319 | 305 | 298 | 303 |
| Likes | 58 | 7.0% | 9.9% | 7.7% | 6.3% |
| Seven-day returns | 61 | 5.2% | 3.3% | 2.7% | 3.7% |

The weekly completion difference was −2.3 points [−5.7, +0.6].
Requiring both benchmark scores for every candidate gave 91.7% versus
95.7% in 43 sessions. November 22 onward gave 94.8% versus 95.5%.
Giving every unknown exit both possible values across 73 sessions
bounded the difference at −6.4 to +2.6 points. Daily updates gave
87.0%, generated-only 87.7% and generated plus album history 87.3%.

When explicitly ranking for Likes, including starts without measured
exits, weekly Like rates reached 12.5% versus 9.1% for the benchmark
across 64 sessions on 31 dates. The difference interval was −1.8 to
+8.7 points. Ranking for returns gave 5.8% versus 7.4% in 70 sessions.
These are different selections. They cannot be credited to one list.

## Method and reproduction

The [protocol](investigations/dimension_protocol.json) fixes the comparisons.
Use recording, primary artist, unambiguous album and group history.
Center earlier completion, skip, late Next and pause rates on the
listener's rate. Multiply each difference by n/(n+2) times 1−2p(1−p)
for n dates with mean response p. Include active rating marks and
guarded earlier command counts, split at seven days. Control for
source and earlier Home appearances. Earlier exposure uses log counts
and distinct dates. Repeat pressure uses recent starts, time and
intervening plays. Fit a separate ridge regression per outcome with
penalty 30, training scale floored at .1 and predictions bounded to
[0,1]. Use a smoothed personal rate until both outcomes occur.

Start with the private calibration inputs. For a fresh capture only,
add `--capture-lanes ~/.local/share/yt-playlist/state.db build/test-reports/recommendation-5months/observations.json`
to the first command after setting the directory, then run it without
that option. The replay checks the original receipts and lane digest.
Keep the inputs and reports in the ignored directory.

```sh
base=build/test-reports/intent-groups-20261216
.venv/bin/python -B -m experiments.investigations.dimension_trials "$base"
.venv/bin/python -B -m experiments.investigations.dimension_trials "$base" --simulate
./experiments/run.py check --test investigations/test_listener_dimensions.py
```
