"""Registry of every user-tunable *result-shaping* knob in the recommender.

One source of truth for the Taste Model control panel: each knob's label, plain-English
explanation, range, step, and default live here. Tunable consumers read through
`get_param(store, name)`; outward discovery's facet shape deliberately uses fixed registry defaults.
This replaces magic numbers scattered across recommend.py, so the page can render and reset knobs.

Lane and genre *weights* are NOT here - those are multiplicative weights stored in the
`taste_axes` rows (axes `lane:*` / `genre:*`); see LANES below for their labels/help. This
module owns the scalar params (windows, ratios, counts, penalties), stored in the `settings`
table as `rec_param:<name>` keys.

"""
from dataclasses import dataclass
from yt_playlist.library.listen_derive import ExitRules
from yt_playlist.core.recommendation_settings import LANES, LANE_NAMES, MAX_TRACK_MINUTES
from yt_playlist.core.taste_settings import CHECKPOINT as CHECKPOINT_SETTING
from yt_playlist.rec.vector_math import clamp

SETTING_PREFIX = "rec_param:"


@dataclass(frozen=True)
class ParamSpec:
    name: str
    label: str
    group: str          # section the knob renders under ("discovery")
    explanation: str    # one-line, user-facing
    min: float
    max: float
    step: float
    default: float
    integer: bool = False
    low: str = ""
    high: str = ""
    percentage: bool = False


TRACK_WEIGHTS = (
    ('affinity', 'Lasting interest', 'Favor recordings with established support or direct feedback.', 1.),
    ('appetite', 'Current interest', 'Give temporary requests and recent responses more influence.', .75),
    ('fatigue', 'Repeat pressure', 'Give recently repeated music more time to rest.', .75),
    ('artist', 'Artist evidence', 'Carry some of an artist’s interest and repeat pressure to their songs.', .3),
    ('release', 'Album evidence', 'Carry some of a known release’s interest and repeat pressure to its songs.', .2),
    ('wheelhouse', 'Wheelhouse freshness', 'Give less exposed songs an advantage among familiar interests.', .15),
    ('explore', 'Explore freshness', 'Give less exposed Library recordings more room in Explore.', 1.),
    ('complete', 'Predicted completion', 'Favor a higher than usual chance of finishing a song.', .5),
    ('early', 'Predicted early exit', 'Reduce the rank when an early exit is unusually likely.', 1.),
    ('late', 'Predicted late Next', 'Reduce the rank when skipping near the end is unusually likely.', .25),
    ('like', 'Predicted Like', 'Favor songs more likely than usual to earn a Like.', 1.),
    ('skull', 'Predicted skull', 'Reduce the rank when a skull is unusually likely.', 1.),
    ('pause', 'Predicted pause', 'Reduce the rank for likely pauses. Off by default because pauses can be interruptions.', 0.),
    ('return', 'Predicted return', 'Favor songs more likely to be played again within seven days.', 1.),
)

PARAMS = [
    *(ParamSpec('track_rank_' + name, label, 'graduation', help_text, 0., 3., .05, default)
      for name, label, help_text, default in TRACK_WEIGHTS),
    ParamSpec('album_collab_weight', 'Album fit: playlist patterns', 'discovery',
              'Share of album affinity supplied by the track embedding when both playlist patterns '
              'and content features are available. Releases without one source use the available source.',
              0, 1, .05, .5, percentage=True),
    ParamSpec("album_menu_novelty", "Album menus: comfort and novelty", "discovery",
              "Comfort favors familiar releases and close model fits. Novelty reserves more places for "
              "unsaved releases and reaches further within the model-ranked frontier. Half requests two "
              "unsaved releases; unsaved does not mean unheard. Genres are chosen explicitly in the "
              "Albums tuner. Temporary adjustments last four hours without changing lasting taste.",
              0, 1, .05, .5, low="Comfort", high="Novelty", percentage=True),
    ParamSpec("bandit_reward_choice", "Mix response: deliberate choice", "discovery",
              "Positive support for the selected mix and relative choice evidence for its visible alternatives. "
              "Capped per group and UTC day; unchosen music is not a general dislike.", 0, 1, .05, .25),
    ParamSpec("bandit_reward_open", "Mix response: opening details", "discovery",
              "Weak positive allocation support for an observed opening. Missing opens supply no failure. "
              "Shares the same group-day cap as other mix responses.", 0, 1, .05, .05),
    ParamSpec("bandit_reward_start", "Mix response: confirmed start", "discovery",
              "Additional support after exact-context playback is confirmed. Successful creation alone "
              "does not supply this support. Shared response mass is capped per group and UTC day.", 0, 1, .05, .25),
    ParamSpec("bandit_reward_completion", "Mix response: observed track completion", "discovery",
              "Additional support when listening reaches the completion threshold. "
              "Completions share one daily limit for each group.", 0, 1, .05, .5),
    ParamSpec("bandit_reward_promotion", "Mix response: explicit adoption", "discovery",
              "Support for explicitly adopting a generated playlist into the collection. Saving a generated "
              "copy alone is not adoption. Shared response mass is capped per group and UTC day.", 0, 1, .05, 1),
    ParamSpec("bandit_reward_early_exit", "Mix response: observed early exit", "discovery",
              "Contextual counterevidence for an attributed early track exit under the existing skip rule. "
              "Closing a tab or a missing ending supplies no counterevidence; no artist or genre dislike is inferred.", 0, 1, .05, .25),
    ParamSpec("bandit_window_d", "Mix choice evidence window (days)", "discovery",
              "Mix choice evidence uses offers and successful creations within this wall-clock window. "
              "Older evidence expires; this does not remove saved musical interests.", 1, 365, 1, 90, integer=True),
    ParamSpec("choice_completion_ratio", "Completion fraction", "discovery",
              "Share of a song heard before a verified ending counts as complete.",
              .55, 1, .05, ExitRules().completion_ratio),
    ParamSpec("choice_bounce_s", "Accidental start (seconds)", "discovery",
              "Leaving before this much listening counts as a bounce and carries no rejection.",
              0, 15, 1, ExitRules().bounce_s),
    ParamSpec("choice_skip_ratio", "Early exit fraction", "discovery",
              "An early skip must fall within both this share of the song and the time limit.",
              .05, .5, .05, ExitRules().skip_ratio),
    ParamSpec("choice_skip_max_s", "Early exit limit (seconds)", "discovery",
              "Maximum listening time for an early skip. Later Next presses are separate.",
              15, 300, 5, ExitRules().skip_max_s),
    ParamSpec("choice_recent_w", "Recent listening choices", "discovery",
              "Shared interest support from deliberate album, mix and song choices. "
              "Episode influence is capped; passive generated tracks add no separate support.",
              0, 2, .05, .3),
    ParamSpec("choice_retention_d", "Unanswered choice retention (days)", "discovery",
              "Maintenance retires older unanswered menus, or the oldest after an hour when capacity is tight. "
              "Chosen menus and corrections remain within the storage budget. Reports cover retained evidence.",
              7, 730, 1, 180, integer=True),
    ParamSpec("choice_halflife_d", "Choice memory half-life (days)", "discovery",
              "Recent choice influence halves after this many days of wall time. NOW and TODAY "
              "use their existing hour-scale controls; saved support requires separate return days.",
              1, 90, 1, 7, integer=True),
    ParamSpec("choice_saved_days", "Choice days for saved support", "discovery",
              "Distinct local listening days before a confirmed interest earns lasting support across formats. "
              "Repeated choices within a listening episode share support.",
              2, 30, 1, 3, integer=True),
    ParamSpec("choice_saved_w", "Saved choice support", "discovery",
              "Standing support after repeated choice days clear the threshold. Removing source "
              "choices removes their contribution when the worker compiles evidence again.",
              0, 2, .05, .5),
    ParamSpec("choice_attribution_h", "Playback observation window (hours)", "discovery",
              "Maximum time after an album choice to link its exact queue, and after a confirmed "
              "context start to link a raw track exit. Applies across formats; missing exits remain unknown. "
              "Navigation alone is never confirmed listening.",
              1, 48, 1, 6, integer=True),
    ParamSpec("album_saved_weight", "Saved album interest", "discovery",
              "Standing support per saved record in shared taste contexts, in both scoring spaces. "
              "Albums share recommendation slots with curated playlists. Zero removes saved-only support.",
              0, 3, 0.1, 1),
    ParamSpec("album_feedback_weight", "More like this album", "discovery",
              "Standing multiplier for a saved or repeatedly heard album marked More like this. "
              "It changes that record's shared context weight; clearing album feedback removes it. "
              "Individual track ratings remain separate.", 1, 3, .1, 1.5),
    ParamSpec("album_return_weight", "Album return days", "discovery",
              "Standing support from tracks heard on multiple days, scaled by their share of the complete "
              "album tracklist. One repeated favorite gives a small boost; returning to most or all tracks "
              "gives more. Growth across days is logarithmic; same-day replays add no return support. "
              "Unknown tracklists supply no coverage boost. Shared across listening formats.",
              0, 3, 0.1, 1),
    ParamSpec("max_track_minutes", "Maximum track length (minutes)", "discovery",
              "Longest track allowed in generated song playlists. Lower limits keep DJ mixes and "
              "concerts out. Tracks with unknown length remain eligible.",
              MAX_TRACK_MINUTES.minimum, MAX_TRACK_MINUTES.maximum, 1, MAX_TRACK_MINUTES.default, integer=True),
    ParamSpec("comfort_min_plays", "Comfort Listening: minimum plays", "discovery",
              "Minimum past plays for an unliked forgotten favorite to appear in Comfort Listening. "
              "Liked songs also qualify after the listening rest.",
              1, 50, 1, 4, integer=True),
    ParamSpec("comfort_recency_full_days", "Comfort Listening: minimum listening rest (days)", "discovery",
              "How long a favorite must go unplayed before it can appear. All actual listening "
              "counts, including generated playlists and radio.",
              1, 365, 1, 30, integer=True),
    ParamSpec("erosion_view_cap", "Home visits before suggestions refresh", "discovery",
              "Number of Home visits before cards show a new set of suggestions. Lower refreshes them sooner.",
              1, 10, 1, 3, integer=True),
    ParamSpec("generated_gc_days", "Generated playlist cleanup (days)", "discovery",
              "Generated playlists are removed here and on YouTube if you haven’t played them "
              "in this many days. Promoted playlists are kept.",
              1, 365, 1, 7, integer=True),
    ParamSpec("discovery_artist_limit", "Discovery: artists scanned", "discovery",
              "Number of your most-listened-to artists checked for albums to recommend. "
              "Lower keeps discovery closer to your current favorites.",
              10, 1000, 10, 100, integer=True),
    ParamSpec("discovery_albums_per_artist", "Discovery: albums per artist", "discovery",
              "Maximum albums from one artist available for discovery at once. "
              "The selection rotates through their catalog, including older releases.",
              1, 10, 1, 3, integer=True),
    ParamSpec("discovery_gc_days", "Unsaved discovery cleanup (days)", "discovery",
              "How long a discovered album, artist, or track stays in the pool after it is first shown "
              "to you. Items not yet shown have no expiry date. Later views and rediscovery do not restart the clock. "
              "If you have not added it by then, it is removed. A track held in a generated "
              "playlist stays until that playlist is cleaned up.",
              1, 365, 1, 30, integer=True),
    ParamSpec("candidate_pool_factor", "Suggestions prepared per slot", "discovery",
              "Tracks prepared for each displayed recommendation. Higher gives rotating suggestions "
              "more variety and requires more processing.",
              2, 10, 1, 4, integer=True),
    ParamSpec("dislike_suppress_days", "Dislike ban length (days)", "discovery",
              "How long a thumbs-down hides a track before it can resurface.",
              1, 3650, 1, 365, integer=True),
    ParamSpec("cluster_content_weight", "Clusters: musical similarity", "discovery",
              "Balance musical similarity against shared playlist membership on the Clusters canvas. "
              "0 uses only playlists; higher gives genre and era more influence.",
              0.0, 1.0, 0.05, 0.30),
    # Cluster-ring shaping (defaults mirror cluster_ranking.CLUSTER_BETA / cluster_ranking.SEED_FANOUT; both apply at query
    # time, so a change takes effect on the next grow with no rebuild).
    ParamSpec("cluster_beta", "Clusters: effect of removing a track", "discovery",
              "How much removing a track reduces similar suggestions on that branch. "
              "0 only removes the track; higher also moves future suggestions away from its sound.",
              0.0, 2.0, 0.05, 0.60),
    ParamSpec("cluster_seed_spread", "Clusters: variety across starting tracks", "discovery",
              "How much each starting track shapes new suggestions. 0 uses their average sound; "
              "higher also finds music similar to each track individually.",
              0.0, 1.0, 0.05, 0.50),
    # --- Artist relationship model (#28). How its blocks combine when relating artists. content_weight
    # is the §B (genre/era/audio) fraction vs the §A co-curation block (collab = 1 - content, the
    # cluster_content_weight convention); edge_weight adds the §C Last.fm-edge bonus on top. ---
    ParamSpec("artist_content_weight", "Related artists: musical similarity", "discovery",
              "Balance genre, era and sound against how often artists appear together in collections "
              "and listening days. Set to zero to turn off musical similarity.",
              0.0, 1.0, 0.05, 0.30),
    ParamSpec("artist_edge_weight", "Related artists: Last.fm influence", "discovery",
              "Add weight to Last.fm matches and balance them against YouTube Music when both services "
              "suggest an artist. Set to zero to ignore Last.fm.",
              0.0, 1.0, 0.05, 0.10),
    ParamSpec("artist_youtube_weight", "Related artists: YouTube Music influence", "discovery",
              "Give more weight to artists near the top of YouTube Music’s related lists. "
              "Set to zero to ignore those lists.",
              0.0, 1.0, 0.05, 0.20),
    ParamSpec("artist_provider_scale", "Related artists: matches from services alone", "discovery",
              "When local matches exist, keep this share of the score for artists suggested only by "
              "Last.fm or YouTube Music. Zero hides those suggestions. Without local matches, keep the full score.",
              0.0, 1.0, 0.05, 0.65, percentage=True),
    # --- Breadth steering (#7). The interactive Breadth bar on the Home fingerprint binds to
    # breadth_bias; breadth_gain is its sensitivity. Default 0 == today's behaviour. ---
    ParamSpec("breadth_bias", "Genre variety", "discovery",
              "Give the genres you play less often more chances, or stick to your usual favorites. "
              "The middle keeps your usual balance. This draws from genres already in your library.",
              -1.0, 1.0, 0.05, 0.0, low="Usual favorites", high="Less-played genres"),
    ParamSpec("breadth_gain", "Genre variety sensitivity", "discovery",
              "How strongly the Genre variety slider changes recommendations. Higher makes each adjustment stronger.",
              0.2, 3.0, 0.05, 1.0),
    # --- Right-now responsiveness (transient model). ---
    ParamSpec("play_transient_w", "Follow recent plays", "transient",
              "Adds extra preference for music like your recent plays. Off removes this boost; "
              "your listening history still counts. Stronger settings can let one session take over.",
              0.0, 2.0, 0.05, 0.30, low="0% · Off", high="100% · Strongest", percentage=True),
    ParamSpec("like_transient_w", "Follow recent likes", "transient",
              "Adds extra preference for music like your recent likes. Off removes this boost "
              "without undoing likes. Stronger settings can crowd out other music you enjoy.",
              0.0, 2.0, 0.05, 0.45, low="0% · Off", high="100% · Strongest", percentage=True),
    ParamSpec("audio_transient_w", "Follow recent sound", "transient",
              "Adds extra preference for similar tempo, energy, and mood. Off removes this boost. "
              "Stronger settings can make picks sound alike. Requires sound information.",
              0.0, 2.0, 0.05, 0.30, low="0% · Off", high="100% · Strongest", percentage=True),
    ParamSpec("axis_weight_cap", "Preference strength", "discovery",
              "Higher lets your genre, era, and artist preferences override how well a track otherwise "
              "matches your taste. Too high can promote weaker matches just because their tags fit. "
              "Excluded genres stay excluded at every setting.",
              1.0, 16.0, 0.1, 1.4),
    ParamSpec("facet_gain", "Recent genre, era, and artist influence", "transient",
              "Move right to let your recent listening and choices about genres, eras, and artists change picks more. Move left to rely more on your usual taste; 0 turns off this extra effect.", 0.0, 1.0, 0.05, 0.35),
    ParamSpec("play_halflife_d", "Time for plays to fade halfway (days)", "transient",
              "After this many days, a play affects your picks half as much. Move right to keep older plays relevant longer.",
              0.5, 30, 0.5, 3),
    ParamSpec("mood_halflife_d", "Time for More/Less choices to fade halfway (days)", "transient",
              "After this many days, a More/Less request affects your picks half as much. Move right to keep older requests relevant longer. This also applies to earlier genre and artist requests.", 1, 60, 1, 7, integer=True),
    ParamSpec("like_halflife_d", "Time for likes to fade halfway (days)", "transient",
              "After this many days, a like affects your picks half as much. Move right to keep older likes relevant longer.", 1, 90, 1, 21, integer=True),
    ParamSpec("mood_alpha", "Recent music similarity influence", "transient",
              "Move right to let recent plays, likes, skips, and More/Less requests favor or avoid similar music more strongly. Move left to rely more on saved taste; 0 turns off this extra effect. Current listening and sound have separate controls.",
              0.0, 1.0, 0.05, 0.35),
    ParamSpec("weight_revert_halflife_d", "Learned adjustment fade time (days)", "transient",
              "Days for saved genre and recommendation-mix weights to move halfway back to neutral (1). "
              "Applies to learned and manual changes. Genre weights set to 0 stay muted until changed. "
              "Higher keeps adjustments longer.", 7, 365, 7, 60, integer=True),
    ParamSpec("facet_mult_min", "Strongest recent reduction", "transient",
              "When recent activity suggests less of an artist, genre, or era, this limits how far matching songs can move down. Move left for a bigger reduction; 1 prevents this kind of reduction.",
              0.0, 1.0, 0.05, 0.35),
    ParamSpec("facet_mult_max", "Strongest recent increase", "transient",
              "When recent activity suggests more of an artist, genre, or era, this limits how far matching songs can move up. Move right for a bigger increase; 1 prevents this kind of increase.", 1.0, 4.0, 0.1, 2.5),
    # --- NOW/session layers (#88 layered taste model): a confidence-gated posterior over taste modes
    # read from the last few hours of real plays (NOW), plus a slower same-sitting carry-over
    # (session). Defaults tuned so a normal listening session clears the NOW gate within a couple of
    # tracks; a quiet stretch (or one lone play) returns no read rather than guessing. ---
    ParamSpec("now_window_h", "Current listening window (hours)", "transient",
              "Hours of recent plays used to choose your current listening style. "
              "Lower reacts faster; higher includes more of the session.",
              1, 24, 1, 6, integer=True),
    ParamSpec("now_min_events", "Songs needed before this session changes picks", "transient",
              "How many different songs must play before TuneConsole follows this session. Move left to respond sooner; move right to wait for more listening.",
              2, 10, 1, 3, integer=True),
    ParamSpec("now_gain", "How much this session changes picks", "transient",
              "Once enough songs have played, move right to follow this session more strongly on Home and On Air. Move left to rely more on your usual taste; 0 turns off this effect. Your explicit On Air choices still take priority.",
              0.0, 2.0, 0.05, 0.6),
    ParamSpec("session_halflife_h", "Time for today's plays to fade halfway (hours)", "transient",
              "After this many hours, a play from today affects your picks half as much. Move right to keep earlier plays relevant longer. Today resets at local midnight.", 0.5, 24, 0.5, 4),
    ParamSpec("session_alpha", "How much earlier listening today changes picks", "transient",
              "Move right to follow songs you played earlier today more strongly. Move left to rely more on your usual taste; 0 turns off this extra effect.",
              0.0, 1.0, 0.05, 0.25),
    ParamSpec("recent_horizon_days", "How far back recent listening reaches (days)", "transient",
              "Only activity within this many days can shape recent picks. Move right to include older activity; move left to focus on the newest activity.", 7, 90, 1, 30, integer=True),
    ParamSpec("fatigue_half_plays", "Other plays to halve repeat fatigue", "transient",
              "Hearing other songs, artists or albums gives each one a rest. Higher values keep repeat fatigue longer.",
              1, 100, 1, 6, integer=True),
    # --- Skips (#84 read-time classification of track_exit/bye rows). Defaults mirror the
    # play and like transient channels: a moderate push with a two-week memory. ---
    ParamSpec("skip_transient_w", "Recent skips: influence", "transient",
              "Move right to let recent skips reduce similar music more. Move left to keep more of it; 0 ignores skips when choosing similar music.", 0.0, 2.0, 0.05, 0.6),
    ParamSpec("skip_halflife_d", "Time for skips to fade halfway (days)", "transient",
              "After this many days, a skip affects your picks half as much. Move right to keep older skips relevant longer.",
              1, 60, 1, 14, integer=True),
    # --- Learning (graduation: recent signals become permanent preferences). ---
    ParamSpec("calibration_smoothing", "Response rate smoothing", "graduation",
              "Equivalent observations shared equally between both outcomes. Higher values temper estimates from a few plays.",
              .25, 12, .25, 1.),
    ParamSpec("calibration_confidence_days", "Days for half confidence", "graduation",
              "Independent listening days needed for half confidence when responses agree. Mixed responses reduce confidence in a direction.",
              1, 90, 1, 12, integer=True),
    ParamSpec("confidence_days", "Days for half confidence in one song, artist or album", "graduation",
              "Raise this to rely longer on your usual listening habits while learning about each song, artist or album.",
              1, 90, 1, 2, integer=True),
    ParamSpec("confidence_conflict", "Confidence lost when responses disagree", "graduation",
              "An even split reduces confidence by this fraction. Set to 0 to give mixed responses the same weight as consistent ones.",
              0., 1., .05, .5),
    ParamSpec("forecast_penalty", "Response forecast regularization", "graduation",
              "Raise this to keep forecasts closer to your usual response rates.",
              1, 200, 1, 30, integer=True),
    ParamSpec("forecast_scale_floor", "Minimum variation for forecast inputs", "graduation",
              "Raise this to reduce the influence of small differences in your listening history.",
              .01, 1., .01, .1),
    ParamSpec("permanent_days", "Independent listening days", "graduation",
              "Minimum separate days supporting the same preference within recent memory.",
              2, 14, 1, 3, integer=True),
    ParamSpec("permanent_support", "Net support needed", "graduation",
              "Opposing days subtract from support. Repeating songs in one session adds no extra days.",
              .25, 5, .125, 1.5),
    ParamSpec("permanent_play", "Support per listening day", "graduation",
              "Strength of a day of listening toward a lasting preference.", 0, 1, .025, .25),
    ParamSpec("permanent_generated", "Completed generated play strength", "graduation",
              "Share of ordinary listening support earned by completing a generated selection.",
              0, 1, .05, .5, percentage=True),
    ParamSpec("permanent_fade_days", "Lasting preference half-life (days)", "graduation",
              "After recent memory ends, continued listening to other music halves old support in this many days.",
              7, 730, 1, 180, integer=True),
    ParamSpec("permanent_gain", "Maximum lasting adjustment", "graduation",
              "Limit how much sustained listening can raise or lower a preference.",
              .05, 1, .05, .8, percentage=True),
    ParamSpec("permanent_scale", "Support for half the adjustment", "graduation",
              "Higher values require more independent support for the same change.",
              .25, 20, .25, 4.),
    ParamSpec("theme_threshold", "Learning threshold", "graduation",
              "Amount of repeated activity needed to change a saved genre, era, or artist preference. "
              "Higher requires more evidence and learns more slowly.", 0.2, 5.0, 0.1, 1.2),
    ParamSpec("graduate_up", "Learned preference increase", "graduation",
              "Multiplier applied to a saved weight after enough positive evidence. Higher makes each increase larger.",
              1.0, 1.5, 0.01, 1.05),
    ParamSpec("graduate_down", "Learned preference decrease", "graduation",
              "Multiplier applied to a saved weight after enough negative evidence. Lower makes each decrease larger.",
              0.5, 1.0, 0.01, 0.95),
    ParamSpec("source_w_like", "Speed: likes (in the player)", "graduation",
              "How quickly likes made while listening update saved preferences. "
              "These likes also affect current recommendations immediately.", 0.0, 2.0, 0.05, 1.0),
    ParamSpec("source_w_like_synced", "Speed: likes (found by sync)", "graduation",
              "How quickly likes found during sync update saved preferences. Their original dates "
              "are unknown, so they do not affect current preferences. At the default, about three similar "
              "likes produce one saved preference update.",
              0.0, 2.0, 0.05, 0.4),
    ParamSpec("source_w_vibe", "Speed: More/less like this requests", "graduation",
              "How quickly More/less like this requests update saved preferences.", 0.0, 2.0, 0.05, 1.0),
    ParamSpec("source_w_feedback", "Speed: suggestion feedback", "graduation",
              "How quickly dismissed suggestions and Home feedback choices update saved preferences.", 0.0, 2.0, 0.05, 1.0),
    ParamSpec("pop_mainstream_min", "Mainstream threshold", "discovery",
              "Minimum Deezer popularity score for a track to count as mainstream when you choose "
              "'too mainstream' feedback. Tracks without a popularity score are excluded from that category.",
              0, 1000000, 50000, 500000, integer=True),
    # The intent-vs-behavior graduation balance: two visible knobs. Both channels now
    # graduate by the same daily-exposure mechanic, so the weights are directly comparable (per-day vs
    # per-day). The default ratio 0.5 : 0.08 (~6:1) encodes "explicit steering moves long-term taste
    # faster than passive listening" (spec §2).
    ParamSpec("source_w_slider", "Learning rate: slider choices", "graduation",
              "How much each day with an active Home slider adjustment changes saved preferences.",
              0.0, 2.0, 0.05, 0.5),
    ParamSpec("source_w_play", "Learning rate: listening", "graduation",
              "How much each day of repeated listening changes saved preferences. "
              "The default learns more slowly from plays than from deliberate slider choices.",
              0.0, 1.0, 0.01, 0.08),
    ParamSpec("modes_pool_limit", "Listening styles: tracks considered", "discovery",
              "Minimum ranked tracks requested when grouping recommendations by listening style. "
              "Library recommendations also consider every modeled track so smaller genres can fill a mix.",
              50, 2000, 50, 400, integer=True),
    ParamSpec("modes_cand_per_mode", "Listening styles: tracks prepared per card", "discovery",
              "Tracks saved for each listening-style card to rotate through before repeating.",
              12, 200, 4, 40, integer=True),
    ParamSpec("modes_menu_size", "Listening styles: Home cards", "discovery",
              "Number of different listening-style cards shown on Home at once.",
              2, 6, 1, 4, integer=True),
    ParamSpec("fresh_artist_cap", "Fresh songs: max per artist", "discovery",
              "Maximum tracks from one artist on the Fresh card. Lower includes a wider range of artists.",
              1, 12, 1, 2, integer=True),
    ParamSpec("modes_artist_cap", "Listening styles: tracks per artist", "discovery",
              "Maximum tracks from one artist on a listening-style card.",
              1, 12, 1, 2, integer=True),
    ParamSpec("modes_album_cap", "Listening styles: tracks per album", "discovery",
              "Maximum tracks from one album on a listening-style card. Tracks without an album are not limited.",
              1, 12, 1, 2, integer=True),
    ParamSpec("comfort_min_pool", "Comfort Listening: minimum suggestions", "discovery",
              "Minimum forgotten favorites needed to show Comfort Listening. "
              "Until then, Throwback, Time Flies, or Recent Picks fills the fourth card.",
              0, 500, 4, 36, integer=True),
    # --- Per-mode Personalized PageRank ranker (#57). Experimental A/B: PPR walk vs the current
    # in-mode ordering. ---
    ParamSpec("ppr_alpha", "Experimental ranking: exploration distance", "discovery",
              "How far the experimental ranking follows shared-listening connections before restarting "
              "from a style's starting tracks. Higher explores farther.",
              0.5, 0.99, 0.01, 0.85),
    ParamSpec("ppr_iters", "Experimental ranking: calculation limit", "discovery",
              "Maximum calculation rounds for experimental ranking. It stops sooner if rankings stabilize.",
              10, 200, 5, 50, integer=True),
    ParamSpec("ppr_tol", "Experimental ranking: calculation precision", "discovery",
              "How small a change counts as finished. Lower calculates more precisely but can take "
              "longer. The default is enough for normal use.",
              0.0, 0.01, 0.000001, 0.000001),
    ParamSpec("ppr_rank_depth", "Experimental ranking: tracks saved", "discovery",
              "Top-ranked tracks saved for each listening-style card by experimental ranking.",
              50, 2000, 50, 200, integer=True),
    ParamSpec("ppr_ab_share", "Experimental ranking: share of cards", "discovery",
              "Share of listening-style cards using experimental ranking. 0 uses standard ranking "
              "for all cards with shadow replay; 1 retains experimental ranking for all. The default "
              "0.5 is a live experiment. Recorded retirement disables shadow replay at 0.",
              0.0, 1.0, 0.05, 0.5),
]

PARAMS_BY_NAME = {p.name: p for p in PARAMS}

# Installed preferences and historical comparisons can still read these values.
LEGACY_MODE_PARAMS = frozenset({'ppr_ab_share'})

# #114: the everyday controls. Other discovery knobs are grouped into visible feature sections.
SEMANTIC_PARAMS = ("breadth_bias", "play_transient_w", "like_transient_w", "audio_transient_w")


# Lane weights (axis `lane:<name>`): labels + help for the page. Clamp [0.2, 3.0].
LANE_MIN, LANE_MAX, LANE_DEFAULT = 0.2, 3.0, 1.0

# Genre-family weights (axis `genre:<family>`): 0 mutes, 1 neutral, 2 favors.
GENRE_MIN, GENRE_MAX, GENRE_DEFAULT, GENRE_STEP = 0.0, 2.0, 1.0, 0.1

# #18: how much of the transient facet lean reaches OUTWARD discovery (new artists/albums). Damped
# (<1) vs the in-library surfaces, so the deliberately-stable discovery pool isn't yanked around by a
# single mood gesture; permanent genre weights still apply at full strength (and 0 hard-excludes).
DISCOVERY_TRANSIENT_DAMP = 0.5


def _clamp(spec, value):
    v = clamp(float(value), spec.min, spec.max)
    return int(round(v)) if spec.integer else v


def parameter_value(name, raw):
    spec = PARAMS_BY_NAME[name]
    if raw is None or raw == "":
        return spec.default
    try:
        return _clamp(spec, raw)
    except (TypeError, ValueError):
        return spec.default


def checkpoint_keys():
    """Every setting key a taste checkpoint captures/restores: one scalar knob per registered param."""
    return tuple(SETTING_PREFIX + p.name for p in PARAMS)


# --- Transient model (lifecycle / recency) ---
SYNC_STALE_S = 24 * 3600       # sync older than this is "stale" (also used by actions.sync_status)
