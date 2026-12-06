# Exact recording associations

This is the source reference for retired source-matching research. YouTube audio
acquisition is unsupported; its reader and acquisition scripts have been removed.
The retained observations and their label provenance remain historical evidence.

These inputs test whether two complete audio files contain the same performance,
mix and edit. A shared song or title is a negative for exact association when the
performance or edit differs. Labels are fixed before comparison; neither filename
IDs nor the fingerprint result supply the ground truth.

The independently sourced positives use publisher-provided original MP3s and
YouTube videos linked from the same release page:

| Publisher release | Original file | YouTube video |
| --- | --- | --- |
| [Cartoon / Jéja / Daniel Levi, On & On](https://ncs.io/onandon) | [NCS download](https://ncs.io/api/download/onandon) | [Official video](https://www.youtube.com/watch?v=K4DyBUG242c) |
| [Elektronomia, Sky High](https://ncs.io/skyhigh) | [NCS original download](https://ncs.io/api/download/skyhigh) | [Official video](https://www.youtube.com/watch?v=TW9d8vYrVFQ) |
| [Egzod, Maestro Chives and Neoni, Royalty](https://ncs.io/royalty) | [NCS original download](https://ncs.io/api/download/royalty) | [Official video](https://www.youtube.com/watch?v=C5fLxtJH2Qs) |
| [Egzod, Maestro Chives and Alaina Cross, No Rival](https://ncs.io/norival) | [NCS original download](https://ncs.io/api/download/norival) | [Official video](https://www.youtube.com/watch?v=KbC5_JEhqL8) |
| [LXNDER, Deep In Paris](https://ncs.io/deepinparis) | [NCS original download](https://ncs.io/api/download/deepinparis) | [Official video](https://www.youtube.com/watch?v=PG4fzMKXxJU) |

The publisher's association supplies identity, independently of the filenames and
matcher. The acquisition requires both links in the release page and the expected
original MP3 redirect. Each pair retains the page snapshot, its digest, extracted
links and a decision record before either audio is analyzed. Only original
versions are selected; Sky High's slowed and sped-up downloads are excluded.
Release identity does not promise identical padding or playback timelines.

The private observations use the owner's twelve electronic-music MP3s and public
YouTube videos selected by IDs in their filenames. Their retained report has no
independent per-pair ground truth. Both corresponding and cross-pair comparisons
are therefore **unverified**, excluded from labeled precision and recall. They
must not be described as independently verified positives or encoding controls.
The retained replay reports preserve those observations without inheriting the
original report's unsupported labels.

The public version set uses complete audio from these official artist videos:

| Label | Artist and release | Source |
| --- | --- | --- |
| Album | Depeche Mode, Enjoy the Silence, Violator (Deluxe) | [Official video](https://www.youtube.com/watch?v=Vd_nkokQwnQ) |
| Single | Depeche Mode, Enjoy the Silence, Violator / The 12" Singles | [Official video](https://www.youtube.com/watch?v=UZMKzZyDvqY) |
| Live | Depeche Mode, Enjoy the Silence (Live), Live in Berlin Soundtrack | [Official video](https://www.youtube.com/watch?v=gT66YftqxyM) |
| Remix | Depeche Mode, Enjoy the Silence (Hands and Feet Mix), Violator / The 12" Singles | [Official video](https://www.youtube.com/watch?v=sRg5vHIjF_A) |
| Cover | Tori Amos, Enjoy the Silence, Strange Little Girls | [Official video](https://www.youtube.com/watch?v=1OmT2KVTkGU) |

[Depeche Mode's release archive](https://www.archives.depechemode.com/audio/releases/enjoythesilence.html)
distinguishes the album, single, live and Hands and Feet versions. The negative
album/single case concerns the released single edit, not a video explicitly
labeled “radio edit.” The [Covers80 collection](https://www.ee.columbia.edu/~dpwe/LabROSA/projects/coversongs/covers80/)
independently labels the Depeche Mode / Tori Amos pair in corresponding rows of
[list1](https://www.ee.columbia.edu/~dpwe/LabROSA/projects/coversongs/covers80/list1.txt)
and [list2](https://www.ee.columbia.edu/~dpwe/LabROSA/projects/coversongs/covers80/list2.txt).
Only that pair's labels are used here; this is not an evaluation on Covers80's
160 supplied low-bitrate MP3s.

Encoding controls decode the complete album video to mono 44.1 kHz WAV and
encode that PCM as lossless FLAC and 192 kbps MP3 without edits. WAV/FLAC tests
identical audio in different containers; MP3/video tests a lossy encoding.
These have known derivation, separately from publisher-linked source pairs.
The negative exchanges the complete 45–60 and 90–105 second sections before MP3
encoding, retaining the duration while changing the edit. Its filename carries
the original YouTube video ID and its tags copy the original artist/title. These are
deliberately misleading local tags and an ID, not observed provider errors.
This equal-duration case is a controlled edit of real audio, not an independently
released equal-duration recording.
Another controlled negative exchanges one second at 45–46 and 90–91 seconds,
then encodes MP3. It probes whether a brief equal-duration edit survives the
audio gate. The catalog suggestion check uses the five publisher files, the
unedited album video as a local control, and the misleading edit. It calls the
production catalog candidate query with those known identities and reports
correct and incorrect suggestions separately from audio decisions. This small
constructed catalog is not an estimate of suggestion quality in a user's library.

The retired acquisition used a bounded reader for YouTube audio. Publisher MP3s
used explicit research-only requests to the listed download destinations.
Both were independently decoded. Reports retain label evidence, fingerprints,
content digests, source metadata and explicit transformation recipes. Each run
also freezes its protocol sources. Downloaded and derived audio stays in a
temporary directory and is
deleted after the run. The corpus covers named failure modes; its small selected
sample does not establish general precision across arbitrary recordings.
