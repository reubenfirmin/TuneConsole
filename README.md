# TuneConsole

A local music library manager and recommender for YouTube Music. Browse your
library, make mixes, listen to radio, explore related songs and import Spotify
playlists or saved albums. Recommendations run on your computer; your YouTube
Music sign-in stays in your browser.

[Install TuneConsole](https://tuneconsole.com/#install) ·
[Screenshots](https://tuneconsole.com) · [Privacy](https://tuneconsole.com/privacy)

## Run from source

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12 or later.

```sh
uv sync
uv run yt-playlist
```

Open <http://127.0.0.1:8765>. In Chrome, Chromium or Edge, open
`chrome://extensions`, enable **Developer mode**, choose **Load unpacked** and
select this checkout's `extension/` directory. Keep a signed-in
<https://music.youtube.com> tab open. The extension connects automatically.

For audio analysis in a source checkout, prepare the
[model assets](scripts/audio_model/README.md) and reload the extension.
Packaged extension builds include those assets. Playback audio and inference
stay in the music tab; only measurements and embeddings reach the backend.
Collection runs independently of open app pages and developer ratings.

For development reloads, use `uv run yt-playlist --reload`.
Templates stay fixed for each backend run; restart the backend after template-only edits.

### Local music

In **Tools > Setup > Local music**, enter the path to a music folder on the
computer running TuneConsole and click **Scan folder**. Add or rescan each
folder separately. Removing a folder from TuneConsole keeps its files on disk.
TuneConsole checks registered folders every minute and scans files that change,
including new files, for background song matching. It accepts AAC, FLAC, M4A,
M4B, MP3, Ogg, Opus, WAV and WebM audio. Rescan a folder to resume an
interrupted scan or reconnect a drive. Previously confirmed recordings stay
in the library when a drive is unavailable.
For a container install, use the [mounted path](packaging/README.md#local-music-in-a-container).
TuneConsole uses `ffprobe` to read the tags and duration. Add your AcoustID user API key in
**Setup > Enrichment > AcoustID**. TuneConsole ships its own application key.
Fingerprint lookup uses `ffmpeg` with Chromaprint or with `fpcalc` installed alongside it.

In **Setup > Local music > Filename formats**, choose the formats used by files
without artist or title tags. Standard formats cover artist/title names and
track or disc numbers. Add custom formats using `{artist}`, `{title}`, `{track}`
and `{disc}`, and preview a sample filename before saving. Embedded artist or
title tags always take precedence. Filename matches help distinguish verified
fingerprint candidates; they cannot identify a recording on their own.

Open **Library > Local** to browse and play indexed files, including files that
have not been identified, and to edit their metadata. After an AcoustID key is
configured, TuneConsole checks recordings in the background after startup and
folder scans. The Local table shows the identification result. Ambiguous files
remain unidentified; **Track Info** lets you review a specific recording match,
reject it, unlink it, or undo a decision. Temporary provider outages retry in
the background. Rescans follow renamed files. Copies have their own recording
identities until independently matched. Rewriting or replacing a file can
require identification again.

Confirmed recordings appear in **Artists**, **Albums**, and **My library**
search. Use the **Song source** filter to show local files or YouTube videos.
Local playback works without a YouTube account or extension. Track details
show verified sources of the recording and related versions confirmed through
MusicBrainz or a catalog review. On a YouTube track's **Track Info**, open
**Relationships > MusicBrainz recording** and enter the recording link or ID
after verifying the video's performance, mix and edit. Matching local files
appear under **Local sources and versions**.

Local files and YouTube videos can appear in the same playlist. Play the
playlist or start from a specific row. If a recording has more than one source,
its song menu lets you choose one. YouTube playback needs the extension from
this checkout. WAV (PCM), MP3, and FLAC playback have been checked in Chromium.
Local playback uses the browser's codecs without server-side transcoding.
TuneConsole runs in one tab. With the extension installed, select **Use the other
tab** to return to the player and close the duplicate. Without the extension,
close the original tab to use the remaining one.
Playback requires Web Locks, available on localhost or HTTPS. Chromium is the
tested browser.
If tab coordination is unavailable, playback stays stopped and its controls
offer the supported browser setup.
In-app navigation keeps the current track and queue. After reloading the
playback tab, press **Play** in the dock to resume the queue from its last local
position. If you close the tab and open a new one, start playback from the
library or from **Library > Local**.

### Review catalog versions

Audit an existing database for likely original, remix, and edit pairs. The audit
leaves the database unchanged.

```sh
uv run python scripts/catalog-version-groups.py audit --db /path/to/state.db --output candidates.json
```

To import reviewed pairs, put their `base` and `version` entries in a JSON object
with a `links` array. Give each link a `kind` such as `remix_of` or `version_group`
and `evidence` with a URL to the supporting credits or release. Leave ambiguous
pairs out. Check the manifest on a private copy of the library first.

```sh
uv run python scripts/catalog-version-groups.py apply --db /path/to/state.db --manifest reviewed-links.json --output applied.json
```

The report identifies unchanged links, source metadata that has changed, and
manual decisions that prevent an import.

## Run in a container

Run on the same computer as your browser:

```sh
docker run -d --name tuneconsole \
  -p 127.0.0.1:8765:8765 \
  -v tuneconsole-data:/data \
  ghcr.io/reubenfirmin/tuneconsole:latest
```

Podman uses the same arguments. The volume retains your library, configuration,
logs and backups across container replacements. Images support Linux x86-64
and ARM64. See [packaging](packaging/README.md) for updates and local builds.

## Development

FastAPI serves Jinja templates with HTMX and Alpine.js. SQLite and managed local
files hold application data. The browser extension executes authenticated
YouTube Music requests. Frontend libraries are vendored.

Run a focused check:

```sh
uv run pytest tests/test_radio_recovery.py
```

| Reference | Contents |
| --- | --- |
| [Tests](tests/README.md) | Commands, fixtures, diagnostics and benchmark ownership |
| [Database maintenance](src/yt_playlist/core/README.md) | Migrations, audit and worker ownership |
| [Data model](docs/data-model.md) | Recording/source identity, Library scope and evidence meanings |
| [Database diagnostics](docs/database-performance.md) | SQL timings, lock waits and private-library profiling |
| [Recommendations](src/yt_playlist/rec/README.md) | Model, serving and publication boundaries |
| [Listening choices](docs/listening-choices.md) | Shared taste, album choices and model comparisons |
| [Music groups](docs/music-groups.md) | Musical evidence, iterative balancing and group learning |
| [Charts and listening analytics](docs/listening-analytics.md) | Listening measures, findings and investigation |
| [Integrations](src/yt_playlist/integrations/README.md) | Provider access and retry contracts |
| [Local MCP clients](docs/mcp.md) | Music search, metadata, playlist creation and playback |
| [Custom commands](docs/commands.md) | Run local scripts from music events or selected tracks |
| [Frontend](src/yt_playlist/web/static/README.md) | JavaScript ownership and fragment lifecycle |
| [Extension](extension/README.md) | Pairing, capture, messages and diagnostics |
| [Packaging](packaging/README.md) | Builds, releases and updates |
| [Experiments](experiments/README.md) | Experiment results and model decisions |

HTTP access logging defaults off; set `YT_PLAYLIST_ACCESS_LOG=1` to enable it.
Set `YT_PLAYLIST_LISTENING_CHARTS=0` to disable the Charts journal and Listening
analytics and their background work. Developer vibe ratings default off;
`YT_PLAYLIST_AUDIO_VIBES=1` enables them without changing normal collection.
Use the [audio model settings](src/yt_playlist/rec/README.md#audio-model-settings).
