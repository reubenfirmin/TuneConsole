# Recommendation evidence and serving paths

The retained menus support an audit of choices and some playback outcomes.
They cannot establish how often retrieval missed a good recording or whether
changing PageRank would improve listening. Use the [optimization plan](RECOMMENDATION_PLAN.md)
to keep the menu, song and sequence questions separate.

## Replay the decision audit

Use a fresh, private report directory under the ignored build tree. The
database must have its accompanying evidence files. Capture opens SQLite
read-only, holds one read transaction and checks ledger files against the
recorded digests. Replay uses only the saved observations.

```sh
report=build/test-reports/recommendation-audit-20261216-full
.venv/bin/python -m experiments.investigations.recommendation_audit \
  --database "$HOME/.local/share/yt-playlist/state.db" \
  --since 2026-11-16 --until 2026-12-16 --timezone America/Costa_Rica --output "$report"
.venv/bin/python -m experiments.investigations.recommendation_audit --output "$report"
sha256sum "$report/observations.json" "$report/audit.json"
```

The reference extract used application source `2da316d3937305eee1af04cf23a3175866b112f3`
and 30 complete local days ending December 15, 2026. Its observations SHA-256 is
`7b6da5a80acfd394d4e114d1ffee10d5fdc677b06f4d91ff0b803fc4fa6296cb`.
It freezes selected evidence from a live read view. It does not include a
historical catalog, all ranker inputs or the app version at each event.
Retention can change a fresh capture. Keep both JSON files private.

## What survives

The first three columns count distinct menus. The remaining columns count
choice events, including repeat selections on the same menu. A visible menu
has an option exposure beyond the panel itself. A comparable choice needs
the selected item and at least one other inactive alternative observed by
decision time. Explicit song clicks on a stream are excluded from heading
comparisons. A forecast needs the issued score order for that visible set.

| Surface | Issued | Visible | Chosen | Choices | Comparable | Forecast | Linked start | Visible with exact start and outcome |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| On Air | 1,280 | 873 | 162 | 172 | 160 | 23 | 72 | 36 |
| Mix Tapes | 459 | 295 | 53 | 54 | 54 | 0 | 20 | 20 |
| Albums | 33 | 6 | 1 | 1 | 1 | 1 | 1 | 1 |

Starts and forecasts are independent checks. The last column requires a
visible selection, an attributed start within six hours, one live play at
the same instant for the same account, video and playlist, and a bound
player exit or confirmed Like on that play. These cases span 7 days and 28
episodes for On Air, 12 days and 20 episodes for Mix Tapes, and one day and
episode for Albums. Only **three** On Air choices have both this chain and
an issued forecast. The report separates nearby timestamps, continuations,
distinct days and episodes, and recurring context scores.

* **On Air.** A seed in display position 6 of 16 ranked 16th by issued
  score and led to a completed play. Another choice selected the first of
  three visible directions without an attributable start. Five seed starts
  preceded their matched choices by 0.57 to 23.47 seconds. In
  `web/radio_launch.py`, launch admission sets the first journal time while
  seed choice recording reads a later clock. Reproduce under a delayed
  launch before changing timestamps. Keep these starts outside the normal
  attribution window.
* **Mix Tapes.** The first of four cards was saved and played, with a partial
  exit. A second-of-four save had no linked start. All 54 choices had saves,
  34 had no attributed start. Their listening outcomes remain unknown.
* **Albums.** A prepared pool of 24 yielded four offers, two visible. The
  first displayed, second by score, led to 14 exact plays with 13 linked
  exits. One play lacked an exit. This is one album decision.

Across the three surfaces, 469 of 1,474 live plays linked exactly, including
continuations. Those links carried 30 Like actions. The extract contains
138 Like and 14 Dislike actions overall. A missing Like link cannot establish
dislike. Independent song evaluation needs both kinds of response and an
eligible play denominator.

For the first scorable choice per menu, 15 On Air seed menus over eight days
yielded one first-place hit by score and two by display order. The mean of
daily differences in reciprocal rank was −0.117 (score minus display).
Position affects attention and the rankings cover only a small subset.
These figures describe the retained menus. They do not compare two
randomized policies or evaluate the next song.

## Consumer map

Paths below are relative to `src/yt_playlist/`. Follow these boundaries when
holding inputs fixed for a comparison.

| Path | Inputs and use | What the score represents |
| --- | --- | --- |
| `controllers/recommendation_evidence.py`, `rec/evidence_baskets.py`, `repos/rec_evidence.py` | Eligible playlist, album, artist, listening-day, genre-family, decade and genre-with-decade relationships | Shared membership. Catalog facts and generated exposure can contribute without a preference. |
| `composition/model_composition.py`, `rec/embedding_training.py`, `rec/model_calculations.py`, `rec/content_projection.py` | Fit recording vectors with PPMI/SVD or Item2Vec, optionally weighted by plays. Canonical credits also feed a separate artist model. Content supports projection into the learned space. | A neighbor can reflect shared baskets or inferred placement. Track the origin separately. |
| `library/personal_scores.py`, `library/mix_listening.py`, `rec/recording_ranking.py` | Personal collaborative and content scores feed prepared recording percentiles. Wheelhouse combines neighborhood and deep cuts. Comfort uses prior listening and rest. Explore discounts fit by one plus plays. Fresh applies family weights to eligible discoveries. | Lane priorities before live eligibility, rotation and selection. |
| `rec/group_graph.py`, `rec/group_neighbors.py`, `repos/live_group_queries.py` | Supported pairs from sound, Vibe, style and bounded artist, playlist and album relationships feed group maintenance and cross-group neighbors. | Musical likeness, with incomplete support. This graph differs from the basket walk. |
| `rec/group_learning.py`, `rec/group_home.py`, `rec/home_prepared.py` | Group allocation, adjacent groups, lanes, variety and version rules assemble Mix Tapes. The offer records displayed card descriptors and recurring cues. | Card positions survive. Full numeric predictions and internal song order are absent from the card choice record. `present_mix_choices` sets `ranker_controlled=False`. |
| `rec/ppr.py`, `rec/group_ranking.py`, `repos/individual_rankings.py`, `rec/stored_radio.py` | Random walk over the recording baskets, restarted at current group members. The radio pool retains up to 100 positions per group. | A group-specific prior. The Home experiment description in `ppr.py` does not match current Mix Tape serving. |
| `rec/radio_candidates.py`, `rec/radio_ranking.py`, `web/radio_listening.py` | Combine 70% pool order with 30% reciprocal PageRank position. The candidate score uses 0.2 times that prior plus group, recent content similarity, tuning and feedback. Eligibility, repetition and sequencing still intervene. | A seed offer may record a starter score or prior. Neither reconstructs the live next-song order. Direction headings and explicit song clicks have different alternatives. |
| `rec/album_choices.py`, `core/album_choice_capture.py` | Saved and discovered releases, content and collaborative taste, and companion recordings feed a prepared pool. Live eligibility, controls and rotation select the menu. | Expand the retained pool with per-menu differences before inspecting the offer. An album selection supplies one choice. |
| `composition/discovery_composition.py`, `rec/artist_bridges.py`, `rec/artist_model.py`, `rec/discover.py`, `rec/road_trip_candidates.py` | Artist neighbors and bridges use artist evidence and recording context. Provider candidates, album discovery and facet selection feed the catalog. Road Trip also consumes artist neighbors. | Separate candidate sourcing from later Fresh or album ranking. |
| `rec/embed.py`, `rec/cluster_ranking.py`, `controllers/suggestions.py`, `rec/surfaces.py` | Similar tracks interleave collaborative and content neighbors with an artist fallback. Clusters use connection geometry and positive and negative seeds. Playlist completion uses artist neighbors, genre overlap, feedback, artist rotation and versions. | Different retrieval and ordering rules for each entry point. |
| `controllers/taste_readings.py`, `library/taste_share.py`, `library/listening_effect_inputs.py` | Taste, sharing and listening explanations read vector spaces and derived profiles. | Descriptions of modeled relationships and coverage. |
| `rec/daily_model_selection.py`, `controllers/model_selection.py`, `rec/model_health.py`, `rec/eval_recs.py`, `rec/experiments.py` | Automatic selection compares reconstructable prior context against new organic activity over 30 days and can publish a fit. Health reports playlist, projection and temporal recall at 20. Experiment decisions require controlled assignments. | Retain these diagnostics separately from deliberate preference and actual served outcomes. |

## Frozen evaluation cases

Both historical partitions are exploratory because the audit inspected the
whole window. All dates use America/Costa_Rica. Keep December 17, 2026
through January 15, 2027 inclusive untouched for confirmation. That future
period has no observations in this freeze. Finalize the comparison rules
before examining it. Report any change in capture or serving by version.

| Evidence | Development, Nov 16–Dec 5 | Validation, Dec 6–15 |
| --- | ---: | ---: |
| Live plays with recording IDs | 1,020 | 454 |
| Directly bound Likes / Dislikes | 5 / 0 | 25 / 0 |
| Additional interval-only Likes / Dislikes | 35 / 1 | 6 / 9 |
| Distinct comparable menus | 150 | 54 |
| Menus with complete issued forecasts | 12 | 4 |
| Adjacent transitions in one episode | 57 | 350 |
| Explicit next-song clicks within those transitions | 0 | 0 |

The [case generator](investigations/recommendation_cases.py) checks the
reference extract hash and uses no sampling or random seed. It filters offers
and responses by occurrence and observation time before attribution, cuts
plays and outcomes by event time and resets history at each partition.
No episode was shared across partitions. SQL rows lack an independent
ingestion clock. Use recording IDs as frozen join keys. Do not backfill
historical inputs from today's library, models, groups or rating state.

* **Preference.** Each live play is one exposure. Direct ratings require
  matching action, playback binding and raw confirmation. The current save
  path captures Likes. Separate diagnostics require the same account,
  playlist and video with a rating strictly between onset and exit before
  the next play. Keep reversals and neutral actions. Of 152 Like or Dislike
  actions, 30 linked directly, 51 matched only by interval and 71 lacked
  either link. Unknown outcomes carry no preference label.
* **Menu.** Use the first comparable choice per menu, the visible alternatives
  in display order and the issued forecast when complete. From 227 choices
  exclude nine song clicks, three with insufficient timely visibility and
  eleven repeats. Only three On Air seeds and one Album menu have forecasts
  in validation. Compare on that common subset and report its size.
* **Continuity.** Keep up to eight prior recording IDs from consecutive exact
  plays within an account, playlist, surface and episode. Break on ambiguous
  attribution, inconsistent continuation links or gaps above the recap's
  30-minute limit. The 407 transitions cover 301 On Air continuations, ten
  direction changes and 96 plays following the same Mix Tape or Album
  selection. Both observed song clicks with an adjacent linked predecessor
  crossed the time limit. Development contains only Mix Tape transitions.
  These data cannot validate deliberate next-song ranking.

The private manifest lists the application revision, source and generator
hashes, coverage losses, split bounds and file hashes. Its SHA-256 is
`b3528dd30b6e48d4903747a8793f78e248364e309789b1c526e622793e159f0d`.
Verify all six files from the reference observations with the command below.
Omit `--verify` and use a new output directory to generate another copy.

```sh
.venv/bin/python -m experiments.investigations.recommendation_cases \
  build/test-reports/recommendation-audit-20261216-full/observations.json \
  build/test-reports/recommendation-cases-20261216 --verify
```

## Paired menu replay

The [replay](investigations/recommendation_baseline.py) verifies the frozen
manifest, menu files and source observations. It reconstructs each ranking
from recorded scores on the same visible alternatives, resolving ties by
display order. All 16 complete forecasts reproduced. Add `--pairs` for
private menu IDs and the full predicted orders expressed as display positions.

```sh
.venv/bin/python -m experiments.investigations.recommendation_baseline \
  build/test-reports/recommendation-audit-20261216-full/observations.json \
  build/test-reports/recommendation-cases-20261216
```

Mean reciprocal rank gives the chosen item 1 for first place, ½ for second,
and so on. Average within each local day, then weight each day equally.
Higher values put the chosen item nearer the top.

| Menu and period | Scored / comparable | Days scored | Issued score order | Display order |
| --- | ---: | ---: | ---: | ---: |
| On Air seeds, development | 12 / 71 | 7 | 0.195 | 0.309 |
| On Air seeds, validation | 3 / 31 | 1 | 0.138 | 0.278 |
| Albums, validation | 1 / 1 | 1 | 0.500 | 1.000 |

Across both periods, all 48 direction menus and 53 Mix Tape menus lacked
forecasts. Among the 15 scored On Air menus, the selected seed ranked
higher by score four times, lower ten times and the same once. On November
19 the fifth displayed item won a selection and scored first. On November
17 the first displayed item won and scored eighth. Omitting November 17
reverses the development difference. Omitting each day in turn gives
differences from −0.157 to +0.014. This measures sensitivity to individual
days. There is only one validation day per scored surface.

The three validation seeds appeared in positions 2, 6 and 6 and ranked
10th, 4th and 16th by score. Attention depends on placement. The sample
cannot establish that changing the order would improve choices or isolate
PageRank's contribution.

## Song outcomes and returns

The [outcome audit](investigations/recommendation_outcomes.py) joins the
frozen preference cases to exact playback links. It supplements the private
extract with generated-play flags, player start ratings and retained On Air
session evidence. Capture checks play identities and session file digests.
Replay reads the private files only.

```sh
audit=build/test-reports/recommendation-audit-20261216-full
.venv/bin/python -m experiments.investigations.recommendation_outcomes \
  "$audit/observations.json" build/test-reports/recommendation-cases-20261216 \
  "$audit/outcome-facts.json"
```

For a fresh supplement, use an unused private output filename and append
`--database "$HOME/.local/share/yt-playlist/state.db"`. The reference
supplement SHA-256 is `7874cb2af1821180d43a84b3e6dbe2887b4fea21415e35ea0538d48f8a9d298d`.

* **Song ratings.** Of 469 linked plays, 84 started with a Like, 187
  with an indifferent reading and 198 with no known initial rating. Of
  30 directly linked Like actions, 15 had an indifferent reading at start
  and 15 had unknown initial state. Neither proves this was a first-ever
  Like. Both rating paths in `composition/playback_feedback.py` only
  credit Likes to the choice ledger. Eight Dislikes fall within matching
  play intervals in this subset. Keep them separate from direct links.
* **Returns.** Count the first linked exposure per account and recording
  in this extract. Within 24 hours, 15 of 451 recordings played again.
  One was explicitly selected from another visible On Air seed menu and
  started in a different episode. That establishes a deliberate selection
  when offered again. It cannot show the listener independently sought it.
  With seven full days available, 16 of 169 recordings repeated, two
  outside generated playback. Their initiation source is unknown. Only
  six of 93 retained session records updated within the window contained
  journals. None recorded a replay request. Do not infer automatic playback
  from a missing request or compare the two windows as identical cohorts.
* **Clock ordering.** A [controlled launch](investigations/test_recommendation_outcomes.py)
  with admission at 10 seconds and playback at 12 linked when publication
  occurred at 11 and lost attribution at 15. The start carried the same
  episode and choice identity in both cases. Of five historical early starts,
  four fell between session start and choice publication. One preceded
  session start. Trace the initiating play request before assigning it.

### Proposed evidence to review

1. Preserve the initiating action ID and request time through launch, choice
   publication and actual onset. Keep observation time distinct. Test delayed
   publication, already playing seeds, cancellation and replaced sessions.
2. Carry the exact play identity on both confirmed rating directions and
   withdrawals. Preserve the prior rating when known. Keep off-player
   actions separate and never attach them by recording and time alone.
3. For returns, retain the initiating action category alongside the play,
   including manual replay, explicit search or library selection, another
   recommendation and automatic continuation. Allow unknown origins.
4. Keep missing predictions explicit. Review how much candidate history is
   needed for retrieval evaluation before expanding storage.

## Retrieval coverage

Count missing candidates separately from poor ranks. Full historical
eligibility, retrieval and final next-song orders are unavailable in this
extract. For prospective comparison, prioritize reliable choice and playback
clocks, both rating directions, candidate and policy versions, filtered ranks
and final order. Review capture and any randomized comparison before
changing the player.
