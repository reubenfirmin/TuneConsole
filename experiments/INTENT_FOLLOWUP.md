# Tests of the preference proposal

**The strongest signal was a return to a song requested on a previous
day.** Updating preference after direct song actions improved next-request
ranking. The improvement largely disappeared for later ratings. The
combined proposal lost to the reconstructed SVD baseline at equal update
times on both outcomes. Keep the decision about immediate intent separate
from the decision about learning enduring taste.

## Protocol

The [ranking replay](INTENT_RESULTS.md) supplies the common library,
cutoffs and ratings. Freeze these comparisons before scoring. Keep the
likeness graph fixed. Exclude On Air choices and its recommendations.
Use the five months ending December 16 in America/Costa_Rica. The last
period starts December 8. It is a stability check on previously studied
dates. All calculations are offline.

1. [Additional actions](https://github.com/reubenfirmin/TuneConsole/issues/2735).
   Resolve dated single-song commands and non-generated save actions.
   Suppress duplicates, bulk events, rating echoes and ambiguous sources.
   Distinguish those proxies from ledger-confirmed Search, album and mix
   decisions. Preserve the level of the action. Compare adding each source
   to ratings on later new ratings and later song requests. Use signed
   artist and genre support, plus exact recording history for returns.
   Test music-only SVD neighbors with and without extra seeds separately.
2. [Memory](https://github.com/reubenfirmin/TuneConsole/issues/2736).
   Compare all-history support, independent-day support, 7-day decay and
   a staged model. In the staged trial use a 30-minute gap between actions
   as a session proxy, earlier same-day actions, decayed older history and
   persistent evidence on at least three distinct days in 30. Test two
   days too. Separate same-session, later-day, new and repeat requests.
   Use earlier actions only, including withdrawals when known.
3. [Listening Patterns](https://github.com/reubenfirmin/TuneConsole/issues/2737).
   Replay first choices with proven visibility at decision time. Compare
   position, format preference, displayed music and a single adjustment
   for matching contexts. Estimate each from earlier dates. Include local
   time, weekday, session stage, listening gap and previous genre where
   captured. Compare against position alone and check whether options
   rotate. Separate logged adjustments from reconstructed predictions.
4. [Transfer](https://github.com/reubenfirmin/TuneConsole/issues/2738).
   Compare ratings, choices, combined history, staged memory and available
   incumbent scores on identical candidates. Test song evidence on cards
   and card evidence on songs. Separately link later actions to the latest
   live list within 24 hours. Such links can measure ordering within a
   served list only. Visibility and causal attribution remain unknown.

Score the fraction of alternatives beaten, reversing for Dislikes and
giving ties half credit. Average by local date, resampling paired dates
5,000 times. Report counts, coverage, sensitivity to time and direction
of change. Keep neutral predictions and unseen items in scope. Never
treat unchosen items or missing feedback as dislikes. Plays and playlist
membership are excluded from the proposed preference features. Compare
to the earlier reconstructed SVD baseline on matched weekly scope.

### Timing and attribution checks

After inspecting the weekly results, repeat the rating comparison with
intent frozen ten minutes before the first rating action for each target.
Keep the weekly pool and omit that recording from prior evidence in a
separate check. Compare the first request per recording and date, requests
with a live start within five minutes, and prior-day returns. Live starts
are for corroboration only. The incumbent reconstruction remains weekly.

## Evidence and reconstruction

Use the same July 16 to December 15, 2026 observation receipt and the
same canonical catalog as the ranking replay. Stable recording IDs link
confirmed ratings. The response log stores keys, which must resolve in
that catalog. Its first usable single-song actions were October 21.
The one account in the live play capture matches the dated ratings.
The response log itself lacks account and original surface on many rows.

* Remove generated events, radio receipts and multi-song events. Of 418
  single-song start receipts, 53 missed the catalog, 112 were within two
  minutes of a radio choice or start, eight repeated within ten minutes
  and one overlapped the single Search selection. That left 244 requests
  for 222 recordings over 30 dates. A playback command can be ambiguous.
  In particular, a single-key receipt can represent a one-song playlist.
  Exclude playlist opens and all passive starts as preference labels.
* Of 304 single-key saves, 53 missed the catalog, 148 matched rating
  receipts or a rating within ten minutes and four were near radio.
  Drop another 53 clustered within ten seconds of another remaining
  save. The remaining 46 came from six dates, 37 on just two dates.
  A save can record an explicit addition to a playlist. No membership
  snapshot supplies positive votes. Wait two minutes for requests and
  ten minutes for saves before admitting them to history.
* From 696 Mix Tape offers and 179 album offers, there were 80 and six
  choices respectively. Take the first choice per offer with prior
  visibility. One mix decision lacked alternatives. The resulting 78
  mix and three album comparisons give only the chosen genres credit.
  Repeated actions on the same offer supply no extra vote. Only one
  Search decision had an exact selected song. No dated album saves or
  album feedback qualified. Four Home Vibe selections lacked paired
  alternatives. The 18 generic feedback events lacked direction and
  recording seeds. Two sound events lacked source attribution. Keep
  personal controls separate. No inference from undated sync.

Resolve the latest signed rating before each boundary, removing withdrawals.
Count one direct action per recording and day, suppressing same-day echoes
of a rating and respecting current Dislikes. Each song's score sums net
votes divided by count plus two separately for song, primary artist and
genre. A heading contributes genre evidence only. Missing evidence is
neutral. The artist and genre terms can transfer to unheard songs. The
trials below compare specific scoring rules on one library.

## 4. What direct intent predicts

191 of 244 requests were in the dated Library pool at their week's start.
The other 53 were unavailable for that test. All 196 new rating placements
under SVD matched the previous replay to floating-point precision. These
scores measure rank among alternatives. A random order averages 50%.

| Evidence available at scoring | Next request, 26 dates | New rating, 43 dates |
| --- | ---: | ---: |
| Ratings alone | 57.8% | 56.1% |
| Ratings, requests, Search and saves | **62.0%** | 56.2% |
| Same plus mix and album genres | 61.3% | 56.5% |
| Four memory stages including card genres | 61.5% | 56.1% |

Request predictions used available actions before each request.
Rating predictions stopped ten minutes before the first action on each
target in its week. Removing all prior evidence for that recording also
gave 56.2%. The direct-action improvement was 4.2 percentage points for
requests (95% paired date interval +1.1 to +7.4) and 0.1 for ratings
(−1.9 to +2.1). Use these intervals descriptively. They do not correct
for testing multiple variants or dependence across dates.

* Adding only requests to ratings gave 60.6%, only saves 59.2%, only
  Search 57.8%, only album genres 57.7% and only mix genres 56.8%.
  Removing the exact song term from the direct model gave 60.7%.
* With direct evidence versus ratings alone, the 17 requests repeated
  from another date scored 87.6% versus 53.7%. All five dates improved.
  Among 160 requests with no prior retained action on that song the scores
  were 56.9% versus 54.2% (difference −0.3 to +5.8 points). These subsets
  answer different questions and do not exhaust the requests.
* Of 173 requests followed by a matching live start within five minutes,
  direct actions scored 61.4% versus 56.9%. Using the first request per
  song and day gave 62.0% versus 57.8% on 186 requests. After the first
  confirmed rating, 179 requests scored 62.3% versus 58.8%.
* December 8–15 had eight eligible requests on four dates (64.6% versus
  59.9%) and 36 eligible ratings on six dates (54.2% versus 55.5%).
  The late request comparison is particularly uncertain.

## 5. Does staged memory help?

Refreshing the same direct evidence weekly, daily and before each request
scored **56.7%, 59.6% and 62.0%** respectively. The final comparison
against weekly improved on 16 of 26 dates (+1.4 to +9.9 points).

Using all actions including card genres, a single history scored 61.3%,
one vote per facet per day 61.5%, seven-day decay 61.4% and the four
stages 61.5% (difference from single history −2.9 to +3.3 points).
Staging improved 139 within-session requests from 58.6% to 59.7% and
reduced 44 later-session requests that day from 59.2% to 57.4%. Only
eight requests had no earlier same-day support. Weekly rating ranks
fell from 56.6% to 54.9% with staging.

The trial assigns a day's net sign to the most recent contribution to
that facet. Use weights 3, 2 and 1 for active, earlier today and decayed
prior dates, shrinking each layer's net support by its magnitude plus
two. Add a persistent sign after three net agreeing dates in 30, clearing
it on a contrary date. At the end, one recording, 20 artists and 32 genres
qualified. Two days admitted 19 recordings, 63 artists and 51 genres,
but request ranking fell to 60.4%. This tests one approximation of the
proposed memory rules. It does not validate production session boundaries
or the existing worker's graduation policy.

## 6. Listening Patterns

On 78 Mix Tape choices over 31 dates, the earlier position selection
rate plus genre support scored 65.1%. Adding context scored 66.7%
(−3.4 to +6.7 points), below display order at 69.3%. Restricting the
targets to 69 menus with rendered descriptors gave 64.5% and 66.3%.
Five late choices scored 70.8% and 66.7%. No recorded live adjustment
pair qualified. These are reconstructed scores.

Use the prior dates' average selection rate by displayed position,
adding one selection and four opportunities as a prior. Add 0.1 times
mean genre support. For each context with two earlier matching dates,
subtract the overall rate for the lane from the matching rate. Average
available corrections once. Contexts below are tested separately on
their own matched sets.

| Context | Choices | Before | After |
| --- | ---: | ---: | ---: |
| Weekday or weekend | 73 | 64.2% | 69.6% |
| Four-hour block | 61 | 64.5% | 63.4% |
| Day of week | 52 | 67.2% | 56.7% |
| Listening gap | 12 | 64.8% | 67.6% |
| Session stage | 8 | 40.0% | 46.7% |
| Previous genre | 5 | 74.1% | 63.0% |

Wheelhouse always appeared first and Explore second when present. On
17 choices between Fresh and Comfort where both were shown, the two
lanes could exchange positions. Context fell from 66.7% to 58.3%.
The weekday/weekend adjustment tied the baseline there. On 45 decisions
with the chosen option and alternatives covered by recorded allocation
weights, those weights scored 40.1%, context 69.9% and display 77.7%.
Allocation weights are sampling weights. Neither the position effect nor
the strongest individual context is isolated from the menu design.

## 7. Does the combined proposal transfer?

| Identical weekly refresh | Request | Rating | Top 500 later Likes / Dislikes |
| --- | ---: | ---: | ---: |
| Reconstructed SVD with playlist contexts | 57.4% | 58.3% | 30 / 0 |
| Direct song history | 56.7% | 56.2% | 25.8 / 2 |
| Music-only SVD neighbors of Likes | 52.3% | 58.6% | 21.9 / 1 |
| Music-only neighbors adding direct actions | 49.4% | 58.9% | 17.9 / 0 |
| Equal rank average of the previous row and staged memory | 53.6% | 57.6% | 22.9 / 1 |

The direct-action neighbors edged SVD on average rating rank (−7.5
to +8.7 points) and retrieved fewer later Likes. Ties receive fractional
shortlist credit. With weekly refresh the combined score lost on both
outcomes. Comparing continuously refreshed intent with weekly SVD mixes
two effects. This replay cannot establish a win over the live engine.

On Mix Tape choices, transferring song evidence through genres scored
53.4% versus 60.2% from ratings alone. Transferring only menu interests
to recordings gave 50.3% on requests and 48.7% on ratings. Three visible
album decisions gave 44.4% for issued order and 27.8% for direct evidence.
There is no reliable album, artist-only, Vibe or Search verdict.

The latest unique list in the previous 24 hours containing each song
gave 34 links across 16 dates. Use only the first action per list and
score the common mapped recordings at serving time.

| Lists linked to later actions | Lists | Served order | Direct | Staged |
| --- | ---: | ---: | ---: | ---: |
| Home | 25 | 75.4% | 48.5% | 44.0% |
| Playlist completion | 7 | 64.3% | 43.6% | 56.9% |
| Similar tracks | 2 | 50.0% | 47.7% | 86.4% |
| All | 34 | 69.6% | 46.0% | 53.6% |
| Fully mapped lists | 24 | 69.2% | 52.2% | 63.3% |
| Links within one hour | 18 | 74.3% | 46.4% | 47.9% |

Home had ten Wheelhouse, seven Fresh, five Comfort and three Explore
links. None qualified for Road Trip or Clusters. The earlier Home rebuild
measured variety and exclusions. These links additionally check rank
under the existing exposure policy. They cannot identify which list
caused a choice or how an unseen alternative would have performed.

## Reproduce

Use the [ranking replay inputs](INTENT_RESULTS.md#reproduce-privately)
and an unused private subdirectory. The added evidence SHA-256 was
`8131b5aa8bb8a22d01a7e6fe16f5af9993849c5f77d70f58360200eff9f57e30`.
Only the first command reads the library. Later captures may vary with
retention, identity resolution and current publications.

```sh
out=build/test-reports/intent-groups-20261216/choices
obs=build/test-reports/recommendation-5months/observations.json
python -B -m experiments.investigations.intent_evidence "$HOME/.local/share/yt-playlist/state.db" "$obs" "$out"
python -B -m experiments.investigations.intent_history "$out" "$obs"
python -B -m experiments.investigations.intent_transfer "$out"
./experiments/run.py check --test investigations/test_intent_history.py
```
