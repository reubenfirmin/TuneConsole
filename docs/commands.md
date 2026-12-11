# Custom commands

Open **Tools / Custom commands** to add an executable, arguments and events.
Select any number of **Run when** events; the command runs when any selected
event occurs. **Manual only** clears the automatic events. Every enabled command
can also run manually.
Arguments are one per line and are passed directly, without shell quoting or
expansion. Scripts run asynchronously on the machine running TuneConsole.

Use **Run command** in a song's menu. For several songs, open a playlist,
choose **Select tracks**, select its rows, then choose **Run command**. The
dialog shows the selected count before you run it. Each invocation receives
one track. A disabled command cannot run manually or automatically.

## Script input

The script receives one UTF-8 JSON document on stdin:

```json
{
  "contract_version": "tuneconsole.command.v2",
  "metadata": {
    "track_id": 123,
    "identity_key": "song|artist",
    "title": "Song",
    "artist": "Artist",
    "identifiers": {"scheme": "musicbrainz", "values": ["dce7d23b-1852-4d2a-aea7-8a72091952a8"]},
    "listening": [{"timestamp": 1700000000, "duration_seconds": 123.5}],
    "feedback": [{"kind": "like", "created_at": 1700000000}],
    "genres": [{"value": "Dub", "source": "musicbrainz", "kind": "provider_observation"}],
    "vibes": {"relax": {"value": 0.74, "kind": "measurement", "source": "audio_measurement", "unit": "fit"}},
    "sources": [{"source_id": 42, "type": "youtube", "video_id": "youtube-video-id", "available": true, "preferred": false}]
  },
  "event": {
    "id": "a unique event ID",
    "kind": "manual",
    "timestamp": 1700000000,
    "recording_id": 123
  }
}
```

The example is abbreviated. `metadata` is a compact projection of the shared
[music API](mcp.md) snapshot, read just before the script starts. It has one
canonical `track_id` for the recording, regardless of where its audio is stored.
Version 2 replaces the previous full diagnostic response. Scripts written for
version 1 must switch `playback_sources` / `source_metadata` to `sources` and
read Vibes only from `vibes`.

| Field | Contents |
| --- | --- |
| `track_id`, `identity_key`, `title`, `artist` | Canonical recording and display names |
| `year`, `duration_seconds`, `artwork`, `href` | Known year, duration and display links |
| `artist_credits` | Ordered credits: position, artist ID, credited name and source |
| `identifiers` | MusicBrainz IDs once each: `{"scheme": "musicbrainz", "values": ["…"]}`; omitted when none are known |
| `genres` | Current genre values with source and kind |
| `releases` | Album ID, title, artist, year and thumbnail when known |
| `playlists` | Playlist ID/title and each occurrence's ID and position |
| `groups` | Current track-group ID, key and name |
| `listening` | All recorded individual listens, oldest first: `timestamp` and `duration_seconds` |
| `feedback` | Recording likes/dislikes and other exclusions, with scope and dates when applicable |
| `audio_attributes` | Known attributes, keyed by name, with value, kind, source and unit when known |
| `vibes` | One effective value per Vibe, with kind, source and optional support |
| `character` | Available musical-character dimensions, each with value and support |
| `sources` | One entry per playback source, as described below |

Missing optional values and empty attribute blocks are omitted. Membership and
feedback lists can be empty; a zero value is still present. Values are never
guessed. Vibe fits use the range 0–1. `kind` distinguishes `measurement` from
`estimate`; an unknown kind is omitted. Sources can identify audio measurement, AcousticBrainz or an
artist/subgenre estimate. The selected Vibe appears once, without a second
prediction copy. Vibe keys are `relax`, `concentrate`, `cruise`, `energize`,
`uplift` and `release`; internal specialist measurement channels are omitted.
No raw catalog rows, model stamps, diagnostic provenance or
recommendation candidate rankings are included.

Listening timestamps are Unix seconds. `duration_seconds` is the recorded audible
time for that listen, or null when it was not captured. A song's length is not
substituted for time listened. Browser playback measures advancing audio time,
excluding pause, media mute, seeking, buffering and advertisements. Muted-tab or
player-owner transitions discard the uncertain boundary interval. Captured time
updates while the song plays and on media events; an abrupt close can lose the
interval since the last sample. Calendar-day-only history does not establish an
individual timestamp and is not expanded into invented listens. Separate events
at the same timestamp remain separate. Ratings use the recording's combined
feedback; underlying account and source copies and internal learning markers are
omitted. The full music API retains diagnostic identifier and rating rows.

Each source has `source_id`, `type`, `available` and `preferred`. A YouTube source
has `video_id`. A local source has `local_id` and, when registered, `path`,
`original_tags` and `audio_layout`. Source availability and an explicit preference
are separate facts. A matched local file and a YouTube video can belong to the
same recording; an unidentified local file still has its own canonical track ID.

The event is separate from that snapshot. It keeps the ID and timestamp assigned
when the action happened. Playback events include `playback_source`, identifying
the actual YouTube video or local file. Its source ID is not also repeated at
the event's top level. Other source-specific actions can have `video_id` or
`local_id`; absent source IDs are omitted. Enrichment includes `provider` and
`fields`. Group changes include previous and current group IDs.
Action data is preserved, including an explicit null in `fields` when a field
was cleared, and ordered playlist entries and changes.

`playlist_changed` runs once per edit. Its event contains the ordered
`playlist.entries` and `changes` with `before`, `added`, `removed` and `reordered`.
Its top-level metadata is null because the event concerns a whole playlist.
The per-track add triggers remain available. Republishing unchanged contents
does not produce another playlist event.

`now_playing` announces a track start. Repeated player heartbeats do not repeat
it. `play_complete` fires when the player reports an exit after at least 85% of
the song; leaving early instead fires `skip`. `playback_ended` announces a media
end or stop, including closure of the local player page, regardless of how much
was heard. A finished song can fire both `play_complete` and `playback_ended`;
leaving before completion can fire `skip` and `playback_ended`. Pausing alone
does not finish a listen. History imports and replay of captured playback
evidence do not execute scripts.

`play_complete_already_liked` fires only for a completed song with a current
recording-level like. It can cover songs you liked before configuring a Like
command. If a Like-triggered definition with exactly the same executable and
arguments already ran for that recording in the past 24 hours, the completed
play does not run that script again. Execution history supplies this check
across app restarts; a different script can still run.
Selecting both completion options runs once per completed listen, using the
ordinary `play_complete` event, which also covers songs without a like.

An exit-code trigger selects a specific upstream command and code. The next
script receives `event.upstream` containing its `command_id`, `run_id` and
`exit_code`, plus `original_event`. Chaining uses the process result directly;
it does not search the log. Cyclic command definitions are rejected.

Open **Preview input** in Tools and search for a real track to inspect or copy
its JSON. Previewing uses the same input builder without executing a script.
Preview choices are separate from the checked tracks in **Run on tracks**.
Choosing a preview trigger
does not perform that action. The preview supplies the event name, a new ID and
time; selecting a playlist includes its current ordered contents.

**Extra test fields (optional)** is a manual JSON editor, initially `{}`. Nothing
automatically fills it. Use it to test event-specific fields such as enrichment
changes or an upstream command result. These fields affect only the preview;
they are not saved in a command definition or used by manual or automatic runs.
Real automatic runs receive details from the action itself, as described above.
The preview does not guess what a future event will change.

For example, this Python script prints the title and exits successfully:

```python
import json
import sys

data = json.load(sys.stdin)
print((data["metadata"] or {}).get("title", "Playlist changed"))
```

## Storage and execution history

Definitions are user configuration in existing settings entries named
`command_definition:<id>`. Execution results are appended to
`logs/command-executions.jsonl` under the application data directory.
No command tables or playback-event schema changes are needed.

The Tools history reads this file newest first, one page at a time. Each result
keeps the command name and arguments used, event, track or playlist, start and
finish times, exit code and status. Each stdout/stderr excerpt keeps at most
16 KiB; excess output is drained without retaining it in memory.

Scripts run sequentially. Application shutdown cancels the running process and
records queued invocations as cancelled. The queue is in memory: a forced exit
can lose pending work, and work is never automatically replayed after restart.
