"""Audio inference, independent vibe heads, and recording-level propagation."""
from .contracts import Edge, Node


GROUP = "Audio & musical character"

MODELS = (
    Node("audio-excerpts", "Captured audio excerpts", GROUP, "Observed audio",
         "A shared input for local audio analysis",
         "Audible playback excerpts with sample rate and positions within the recording.",
         "The selected YouTube Music media and the active sampling window.",
         "Capture bounded excerpts during audible playback, including when a retained run lacks compatible embeddings. "
         "Release each capture before scheduling its successor. Retain identities and positions with derived observations.",
         "Excerpt positions within a recording.",
         ("extension/worker/audio_collection.js", "extension/worker/audio_capture.js", "extension/audio_model/model_worker.js")),
    Node("musicnn", "MusiCNN", GROUP, "Frozen neural model",
         "50 music tags and a 200-dimensional audio representation",
         "Music-tag scores and frozen dense-layer features describing an excerpt's sound.",
         "Audible playback excerpts, downmixed and resampled in the YouTube Music tab; the bundled MSD MusiCNN graph.",
         "The extension checks the versioned weights and runtime against integrity manifests and runs inference locally. "
         "Captures keep artifact hashes and excerpt positions. After restart the collector retries queued metadata by "
         "sample ID and allows a replacement for an unqueued capture within its sampling window.",
         "A recording property, independent of listener history. Excerpt position captures within-song change, not a taste time layer.",
         ("extension/audio_model/model_worker.js", "extension/worker/audio_collection.js", "src/yt_playlist/core/audio_embedding.py", "scripts/audio_model/README.md")),
    Node("audio-descriptors", "Audio descriptors", GROUP, "Measurement policy",
         "Tempo, loudness, spectrum and dynamics",
         "Measured BPM, beat regularity, loudness and spectral descriptors; these are measurements, not learned taste predictions.",
         "The same audible excerpts, processed by the packaged Essentia and Meyda runtime.",
         "Capture and derivation versions accompany each observation. Recompute when measurements or runtime versions change; absent measurements remain unknown.",
         "Excerpt and recording scale; outside the listener's four time layers.",
         ("extension/audio_model/audio_attributes.js", "extension/audio_model/features.js")),
    Node("vibe-intensity", "On Air intensity", GROUP, "Intensity policy",
         "Activation, cathartic force and evidence of calmness",
         "Keep the stronger supported Energize or Release score as raw intensity. Chill selection also uses high Relax or confidently low Energize/Release. A strong Energize or Release score still rules out a song beyond the session range, even with high Relax. These are engineering signals, not enjoyment probabilities.",
         "Current Relax, Energize and Release specialist measurements from captured audio, or artist evidence estimates with separate confidence. Missing scores stay unknown. Relax alone can supply positive evidence for Chill; missing activation scores never count as measured zeroes. Both and Full On retain their broad range and existing mix balance.",
         "On Air reads current scores and confidence on Apply, background fill, automatic continuation, exploration and fallback selection. In Chill slots below Both, calm strength is the greater of confidence*Relax and the weakest confidence*(1-score) among available activation/force axes. Unknown confidence cannot establish low activation. Weak evidence ranks near the least preferred permitted Chill band without a confidence cutoff. Raw intensity independently limits the opposite extreme. Track content continues to encode raw intensity under its own admission rules.",
         "Recording character and within-song arc, outside the listener's four taste layers.",
         ("src/yt_playlist/rec/vibe_intensity.py", "src/yt_playlist/rec/musical_character.py", "src/yt_playlist/rec/vibe_recording_rules.py")),
    Node("joint-vibe", "Vibe artist evidence rule", GROUP, "Heuristic from sampled songs",
         "Estimates a song's missing Vibe scores using sampled songs by the same artist.",
         "Missing Relax, Focus, Cruise, Energize, Uplift and Release scores, confidence and source. More relevant agreeing songs raise confidence; conflicting scores lower it. Mix Tapes temper uncertain scores toward neutral instead of filtering them out.",
         "Direct audio scores from other songs by the same artist, weighted by excerpt support, current recording artist credits, specific subgenre and album. Read credits from the existing recording/source relationships; Vibe scores do not store another artist list. Store their weighted mean without a catalog prior or confidence shrinkage. The song's own audio score never enters its estimate. Without a sampled artist match, the score stays unknown.",
         "Changed direct audio scores refresh affected artists in small batches, including a return to an earlier measurement after a missing sample is restored. Every fifteen minutes the worker queues a bounded, resumable pass over recordings to incorporate current specialist results and artist evidence. It retains useful completed scores between passes and reuses unchanged measurements. Scores have no version stamp. It reuses a read-only evidence index until measurement, album or metadata inputs change. Direct audio takes priority. When a song receives its first audio score, compare its last two saved pre-audio predictions with that same measurement and retain the result. Count songs with two, one or no prior predictions separately.",
         "A recording property outside NOW and TODAY. New audio or corrected artist, genre and album information can replace a prediction. Credit replacements and source moves queue former and current artists within the repository transaction and invalidate the evidence cache. The content worker resumes interrupted passes and queues another pass at startup and every fifteen minutes. Completed scores publish while inputs continue changing, and later passes incorporate newer evidence. Publication checks canonical recording owners, and vectors require their original encoder. Prediction files retain historical target artist conditioning, which is checked when reusing a calculation.",
         ("src/yt_playlist/rec/vibe_heuristic.py", "src/yt_playlist/rec/vibe_recording_rules.py",
          "src/yt_playlist/controllers/vibe_recording_preparation.py", "src/yt_playlist/repos/vibe_predictions.py",
          "src/yt_playlist/composition/vibe_provenance.py", "src/yt_playlist/rec/vibe_accuracy.py",
          "src/yt_playlist/repos/artist_credit_storage.py", "src/yt_playlist/repos/track_sources.py",
          "src/yt_playlist/repos/vibe_model_queries.py",
          "src/yt_playlist/core/migrations/vibe_estimate_refresh.py"),
         caution="Vibe fit and confidence are separate. Confidence describes evidence strength and agreement; it is not a calibrated probability of accuracy or enjoyment. The Vibes page charts confidence separately from predicted fit.",
         example=(("Audio score", "Song A by Artist X has a Relax score measured from sampled audio."),
                  ("Missing score", "Song B by Artist X has no Relax audio score. The rule estimates it; a shared subgenre adds weight."),
                  ("Later audio check", "Song B gets an audio score. It takes priority, and TuneConsole checks the earlier estimate against it.")),
         technical_notes="Each recording contributes at most one original measurement per Vibe, weighted by the usable fraction of three audio excerpts. The prediction is the weighted mean; more agreeing evidence raises confidence without moving that mean. Other subgenres receive 0.7 weight and the same album receives 1.25 weight. Confidence is evidence strength times agreement: mass/(mass+2) times (1-variance/0.25), bounded at zero. Variance 0.25 is the maximum for scores in [0,1]. Mix Tape ranking uses 0.5+confidence*(score-0.5), consistently in SQL and Python. Directional selection can request high or low evidence using confidence*score or confidence*(1-score). These selection weights never change the stored prediction. Direct audio retains its actual score; unsupported confidence stays unknown. Prediction provenance names its original measurements. No Bayesian fitting or prediction interval is used."),
    Node("acousticbrainz-vibes", "AcousticBrainz Vibe estimates", GROUP, "Linear regression",
         "Estimates for the six Vibes from matched classifier scores",
         "Estimates each specialist score independently. Direct audio measurements take priority, followed by artist evidence predictions; AcousticBrainz supplies scores when neither is available.",
         "Eight native AcousticBrainz classifier probabilities saved as nullable numerical columns on the verified recording-to-source link. The bundled fit uses paired direct specialist measurements. Played recordings with both inputs supply the local adjustment.",
         "The worker checks at most once a day and stores the listener adjustment in a managed fit file. When eligible observations change, fit an adjustment constrained by the bundled coefficients. Recalculate affected estimates when their model or classifier inputs change. Six nullable numerical columns on each recording retain these estimates independently of the selected Vibe scores; missing scores stay unknown.",
         "Recording properties. Listening history determines which direct measurements can adjust the local fit.",
         ("src/yt_playlist/rec/acousticbrainz_vibes.py", "src/yt_playlist/rec/acousticbrainz_vibe_preparation.py",
          "src/yt_playlist/repos/acousticbrainz_projection.py", "src/yt_playlist/repos/acousticbrainz_vibes.py",
          "src/yt_playlist/repos/vibe_predictions.py", "src/yt_playlist/repos/state_document_files.py",
          "experiments/audio_lab_tools/studies/acousticbrainz_vibe_export.py",
          "experiments/audio_lab_tools/uplift/uplift_acousticbrainz_export.py")),
    Node("musical-profile", "Musical character profile", GROUP, "Evidence policy",
         "A source-aware description of each recording",
         "Supported recording dimensions such as intensity, relaxation, happiness, sadness and aggression, plus vibe suitability and provenance.",
         "Source-native recording observations such as AcousticBrainz mood scores, genre priors, user corrections, specialist scores and qualified recording-level estimates.",
         "Preparation resolves each vibe in order of direct specialist measurement, artist evidence estimate, then fitted AcousticBrainz estimate. Vibe scores are read from the database; profile files keep musical dimensions and source evidence. Scores in older files are ignored. Each provider source keeps its field selections and references the original observations. Missing evidence stays unknown.",
         "Recording properties. A user's listening changes which profiles are requested, not the definition of the sound.",
         ("src/yt_playlist/rec/musical_profiles.py", "src/yt_playlist/rec/musical_preparation.py", "src/yt_playlist/rec/musical_character.py",
          "src/yt_playlist/controllers/musical_profiles.py", "src/yt_playlist/controllers/vibe_predictions.py")),
)

SPECIALISTS = (
    ("relax", "Relax", "Calm, low-tension suitability", "Emotify, Soundtracks, ManyMusic and Memo native emotion targets."),
    ("focus", "Focus", "Unobtrusive reading / studying suitability",
     "Frozen Reading and Studying activity heads estimate how often listeners gave each tag. Their mean supplies each excerpt score."),
    ("cruise", "Cruise", "Easygoing listening suitability", "PMEmo and DEAM heads estimate valence and arousal. Each excerpt's score combines positive affect with gentle movement. The median excerpt score represents the recording."),
    ("energize", "Energize", "Momentum and activation suitability", "Trained on arousal labels from DEAM and PMEmo and activation labels from Soundtracks, Emotify, ManyMusic and Memo."),
    ("uplift", "Uplift", "Positive, uplifting suitability", "A frozen PMEmo valence head scores positive affect in each excerpt. Retained listening judgments selected this mapping over the broader positivity blend; they are not runtime overrides or catalog propagation seeds. The existing sustained-or-building excerpt rule produces the recording score. Valence remains a proxy for lifting a listener's mood."),
    ("release", "Release", "Cathartic force suitability", "The source-native emotion and force targets recorded in the bundled Release artifact."),
)

MODELS += tuple(Node(
    "vibe-" + key, title + " specialist", GROUP, "Frozen specialist", output,
    output + ". An independent score for ranking within this selected purpose.",
    "Compatible frozen MusiCNN embeddings from saved excerpts and the bundled specialist artifact.",
    "Artifact provenance comes from offline fitting, evaluation and export. " + data + " "
    "Runtime validates the artifact. Supported modes are " + ("active/shadow/off" if key == "cruise" else "active/off")
    + ". Remeasure from verified compatible excerpts in a single playback. Prefer more usable excerpts, then the newest run. "
    "Keep looking through older runs when newer excerpts lack compatible embeddings. If no retained run is usable, fresh playback capture supplies new evidence. "
    "Support reflects the fraction of the three excerpts captured.",
    "Within-song temporal structure. Relax and Focus retain the weakest excerpt. Cruise uses the median. Release retains the peak. Energize and Uplift reward sustained or building character.",
    ("src/yt_playlist/rec/audio_vibe_" + key + ".py", "src/yt_playlist/rec/audio_vibe_arc.py",
     "src/yt_playlist/controllers/vibe_prediction.py", "src/yt_playlist/controllers/vibe_predictions.py",
     "src/yt_playlist/rec/audio_vibe_values.py",
     "experiments/audio_lab/models/" + key + ".md"),
    caution="Suitability is not calibrated enjoyment, and independent specialist scores should not be compared across purposes."
) for key, title, output, data in SPECIALISTS)

EDGES = (
    Edge("audio-excerpts", "musicnn", "Run the frozen tagger and embedding on the captured excerpt."),
    Edge("audio-excerpts", "audio-descriptors", "Measure supported tempo, spectrum and dynamics from the same excerpt."),
    Edge("musicnn", "vibe-feedback", "Show native music tags for each saved excerpt.", "Developer feedback enabled"),
    Edge("audio-descriptors", "vibe-feedback", "Show measurements and their availability for each captured excerpt.", "Developer feedback enabled"),
    Edge("musical-profile", "vibe-intensity", "Read current Relax, Energize and Release scores and their separate confidence; retain raw intensity and evidence of calmness separately."),
    Edge("vibe-intensity", "content", "Encode a supported intensity value using the content encoder's own admission rules.", "Compatible component fits"),
    Edge("joint-vibe", "musical-profile", "Supply missing Vibe scores and confidence before AcousticBrainz, with exact original measurement lineage.", "A sampled song by the same artist"),
    Edge("acousticbrainz-vibes", "musical-profile", "Supply an estimate when direct audio and artist evidence are unavailable on a verified match."),
    Edge("listening-evidence", "acousticbrainz-vibes", "Admit one verified pair per played recording for the local adjustment."),
) + tuple(edge for key, *_ in SPECIALISTS for edge in (
    Edge("musicnn", "vibe-" + key, "Score each compatible frozen MusiCNN excerpt embedding."),
    Edge("vibe-" + key, "vibe-feedback", "Compare this Vibe’s current score with the higher range of its Library and Discovery sample scores. Show the individual excerpt scores in Audio details.", "Developer feedback enabled"),
    Edge("vibe-" + key, "joint-vibe", "Learn this Vibe from scores measured in sampled audio. Keep the song's own score out of the inputs when checking a prediction.", "A usable audio score is available"),
    Edge("vibe-" + key, "acousticbrainz-vibes", "Use direct scores as the target for this vibe on matched recordings."),
    Edge("vibe-" + key, "musical-profile", "Supply within-purpose suitability after ordered excerpt aggregation.", "Specialist enabled and compatible audio"),
    Edge("vibe-" + key, "recording-likeness", "Supply a direct measurement for relative likeness without counting it as independent of the same audio excerpt.", "Measured fit available"),
    Edge("vibe-" + key, "sparse-neighbors", "Retrieve bounded nearby measured Vibe fit buckets before scoring candidate recording pairs.", "Measured fit available"),
    Edge("vibe-" + key, "taste-page", "Use retained sampled scores to define the higher scoring range for this Vibe. Show the full measured and estimated score distributions, fit counts and share of plays."),
))
