# Radio stream planning

Each of the four streams is a hypothesis about how to continue the current
playlist. Its anchor, preferred track groups and proposed song sequence describe
a musical trajectory. Streams may share track groups and still
offer meaningful alternatives. Discovery/Comfort, Eclectic/Themed and
Chill/Full On steer all four hypotheses.

Chill/Full On balances calm and energetic choices within a session range. Both
opens the full range; moving toward either end limits the opposite extreme.
The slider never sets a minimum or target song score. Chill can include modest
lifts, while high settings retain softer variety. The range and missing-evidence
policy live in `radio_intensity.py` and apply to exploration and fallbacks too.

Below Both, calm slots use high Relax or reliable low Energize/Release.
The strength of high evidence is `confidence * score`; low evidence is
`confidence * (1 - score)`. Use the greater of Relax evidence and the weakest
low-score evidence among the available Energize/Release axes. An axis with
unknown confidence cannot establish low activation. A direct audio output has
confidence one; sparse or conflicting artist evidence has less influence.
Missing scores remain unknown. Relax alone can establish positive evidence.

Keep the raw maximum of Energize/Release as a separate range check, so high
Relax cannot excuse a strongly energetic song. Calm evidence orders Chill
bands; it never modifies a stored prediction or becomes a confidence cutoff.
Both, Full On and their softer variety retain their existing band policy.
Current SQL ranks include all three axes before group shortlisting; persisted
raw-intensity headings cannot bound Relax or prediction confidence.

Each new choice draws an order for the permitted intensity bands. Calm positions
give more weight to lower bands; energetic positions give more weight to higher
bands. Weight is the cube of distance toward the requested end, with a half-band
floor so every permitted band remains possible. Choose the first occupied,
eligible band in that order after choosing the due listening category and
checking artist spacing. A band's song count does not increase its weight. Its
best-rested song restores its drawing weight as time passes after a play or
visible offer. Use elapsed rest directly here; the capped score penalty would
leave even a just-played singleton band with a large chance. A small positive
weight keeps recent favorites available when alternatives run out. This keeps
abundant moderate songs from filling a strongly directional session and still
allows a broad mix. Softer variety at high settings favors songs below the
preceding song when available. Keep the draw fixed through group probes and the
final choice; each new choice gets a new draw, including the four Apply heads.

The session owns one song-change count. Starting the seed does not advance it.
Inactive streams initially expire after five, four and three changes, then
refresh one at a time. Live and saved decay bars read that same count, including
while planning or preview fill is pending. A deferred transition stays pending
until the fill finishes so expiry can catch up. The active stream does not expire.
Likes, skips, exclusion repairs and explicit retuning do not restart the expiry
schedule. A repaired preview keeps its deadline; an expired alternative takes
the next free beat within three changes. Stream switches transfer the selected
alternative's deadline to the stream that stopped playing. All inactive bars use
the same five-change scale, so their lengths compare changes remaining rather
than percentages of different lifetimes.

## Four listening directions

At launch, choose the active card uniformly among all four positions. Use that
position even while the previews are loading. Save it with the session and
keep it through resume and tuning until the listener switches streams.

The active stream continues from recent listening and its committed queue.
For a full refresh the other cards offer three ways to steer the mix.

* **Adjacent** follows the same close group nominations as ordinary continuation.
* **Nearby** aims for an eligible group beyond the immediate neighbors.
* **Distant** heads toward a remote group in the listening graph.

For each guided route, the [route planner](radio_candidates.py) holds out a
reference recording twelve songs ahead. The six visible songs should already
make progress along the route. Prefer different opening groups for the two
guides where the graph permits. Favor the current waypoint within the eligible
listening category and intensity band. Widen when a waypoint runs out of songs.
The destination recording stays out of its preview and creates no future
playback commitment.

The [job coordinator](../web/radio_direction_jobs.py) draws roles once per
regeneration, before the sequential alternative jobs run. A single replacement
gets equal odds, two get distinct roles and three cover all roles. Keep the
draw through retries. A refill preserves useful songs. Never save or display
a strategy or target. Later individual replacements can change the mix of
roles. Publish each ready stream independently of active queue maintenance.

Compare each new choice with the same position in the other previews. Give
the listener different opening artists and avoid repeating performers in
later parallel positions too. Use every credited collaborator and normalized
full credits. Other previews do not count as heard songs. Keep committed
successors and relax artist variety when necessary to fill a thin catalog.

On ordinary playback or resume, the eligible next song already confirmed in
the playback queue can carry forward. The active preview's remaining songs are
tentative. At default tuning, recheck their artist spacing against both heard
and committed songs before carrying them forward.

The saved playback queue starts with the current recording and two forthcoming
recordings. At each transition, append the next ordinary selection to keep that
window populated; retries reuse the same saved successor. The four stream
previews remain independent background work. Heard history and listening counts
advance only on observed playback, never when a future song is saved. Local-only
recordings retain their place; YouTube receives the available exact projection.
An unconfirmed mirror write must not turn a continuation into a bare-song URL.
Keep an unchanged confirmed prefix during append readback, or wait for the saved
attempt's confirmation before dispatching the selected occurrence. After restart,
saved successors remain playable while the planner warms in the background.

## Shared facts, separate decisions

One regeneration shares a committed view of catalog eligibility, genre meanings,
prepared recommendation membership, musical profiles and embedding vectors.
Retrieve candidate pages in bounded batches and retain reusable facts for that
planning pass. Fetch display explanations only when presentation needs them.
Release planning caches after the pass; subsequent passes observe catalog and
feedback changes.

Planning retains at most 256 hydrated rank pages and 8,192 entries in each
recording-fact cache. Overlapping pages share current catalog facts, profiles
and score lookups. Listening counts use only each batch's subjects, retaining
the canonical account/day deduplication and generated-playlist exclusions.
These bounds limit retained data; they do not truncate the
search for eligible candidates beyond rejected pages.

Each stream chooses its next song using its own anchor and proposed prefix.
History, artist spacing, genre constraints, feedback, track group preferences and
exclusions remain part of that decision. Reusing candidate facts must not reuse
a final ranking across different hypotheses or sequence prefixes. Candidate
buffers refill when exclusions consume their useful contents; a rejected first
page is not evidence that the library has no eligible continuation.

The planner also coordinates diversity between streams. Distinct anchors and
continuations are preferred, while small libraries can share songs between
alternatives. A continuation never repeats a recording within its own sequence.
Prepared generation ownership and current eligibility remain authoritative.

## Applying tuning

Apply closes the dialog immediately, retains the requested values and dims the
existing streams while replacements are generated. The current song, player,
heard history and useful existing content remain available. Completion replaces
the streams and restores their normal appearance. Reopening tuning retains the
requested or accepted values.

An explicit Apply is computation the listener requested. It must not be rejected
because generation crosses an arbitrary computation deadline. The browser uses
bounded requests and reconciles status after a missing receipt; it never
automatically repeats a mutation. Worker computation can finish after the
request disconnects. Stop, a newer Apply, a new session or a newer explicit
stream/song choice supersedes obsolete work. Ordinary observation requires
rebasing against current listening state rather than silently losing Apply.

Publish each replacement when ready. The active stream can replenish the
saved queue while other cards are still being calculated.
Accepted tuning must agree with the saved checkpoint before it is confirmed.
A failed save or missing response must not manufacture confirmation or
overwrite a newer action. Session steering remains separate from durable taste
feedback.

## Performance evidence

Measure a complete Apply, including candidate preparation and all four
continuations. Separate wall time, CPU, candidate-page hydration, profile/vector
loads and scoring. Compare the same captured library, starting state, requested
settings and random seed. Verify each stream's output and constraints alongside
costs. Profiles and run receipts belong in explicit report destinations; this
document describes the architecture rather than individual run history.

`tests/schema/check_radio_tuning_actual.py` is an explicit opt-in comparison,
excluded from normal test collection. It copies a read-only source and its
owned files, fixes the checkpoint, clock and random seed, and checks identical
continuations against the selected local baseline revision. Both variants use
the corrected worker lifetime so the comparison measures complete operations.
Separate runs collect wall/CPU timings and cProfile diagnostics. Fixture-copy
time is setup and is never reported as Apply time.
